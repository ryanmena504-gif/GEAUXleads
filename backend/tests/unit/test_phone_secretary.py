"""Phone secretary: opening, conversation, voicemail, texts, and the SMS webhook.

Twilio, OpenAI, and Airtable are faked. Nothing here places a call or sends a text.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from services import missed_call_service as mcs
from services import outbound_sms_service as texts
from services import phone_secretary_service as sec
from services.outbound_contact import OPT_OUT_MARKER

CHICAGO = ZoneInfo("America/Chicago")
NOW = datetime(2026, 11, 30, 14, 5, tzinfo=CHICAGO)
TOKEN = "test-auth-token"
ORIGIN = "https://geauxleads.onrender.com"
OPENING = ORIGIN + "/api/twilio/voice/missed-call"


@pytest.fixture(autouse=True)
def _clean():
    sec.reset_state()
    yield
    sec.reset_state()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15042300550")
    monkeypatch.setenv("MISSED_CALL_NOTIFY_NUMBER", "+15045559999")
    monkeypatch.setenv("MISSED_CALL_WEBHOOK_URL", OPENING)
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TWILIO_MESSAGING_SERVICE_SID", raising=False)
    monkeypatch.delenv("MISSED_CALL_TWIML_MODE", raising=False)
    monkeypatch.setenv("PHONE_MODE", "secretary")
    monkeypatch.setenv("PHONE_RECORD_CALLS", "off")
    monkeypatch.delenv("PUBLIC_BACKEND_URL", raising=False)


def _run(coro):
    return asyncio.run(coro)


class Journal:
    def __init__(self, rows):
        self.leads = {row["id"]: dict(row) for row in rows}

    def get(self, lead_id):
        row = self.leads.get(lead_id)
        return dict(row) if row else None

    def add_activity(self, lead_id, type_, note):
        row = self.leads[lead_id]
        line = f"2026-11-30T20:05:00+00:00 | {type_} | {note}"
        current = row.get("activity_log_raw") or ""
        row["activity_log_raw"] = f"{current}\n{line}".strip()
        return dict(row)

    def update_fields(self, lead_id, updates):
        self.leads[lead_id].update(updates)
        return dict(self.leads[lead_id])

    def all(self):
        return [dict(row) for row in self.leads.values()]


def _session(number="+15045550142", sid="CA1"):
    return sec.remember_call({"CallSid": sid, "From": number})


# ---------------------------------------------------------------- speech
def test_scripted_turns_collect_slots_without_a_model(env):
    session = _session()

    async def no_model(session):
        return None

    twiml, reason = _run(sec.handle_turn(
        {"CallSid": "CA1", "From": "+15045550142",
         "SpeechResult": "This is Maria and I need a microcement shower in Uptown"},
        ask=no_model,
    ))
    assert reason is None
    say = ElementTree.fromstring(twiml).find("Gather/Say")
    assert say is not None
    assert "part of town" in say.text or "good time" in say.text
    assert session.name == "Maria"
    assert session.project == "microcement shower"
    assert session.area == "Uptown"

    twiml, reason = _run(sec.handle_turn(
        {"CallSid": "CA1", "From": "+15045550142", "SpeechResult": "Tomorrow afternoon"},
        ask=no_model,
    ))
    assert reason == "goodbye"
    goodbye = ElementTree.fromstring(twiml).find("Say")
    assert goodbye is not None and "call you back" in goodbye.text.lower()
    assert ElementTree.fromstring(twiml).find("Hangup") is not None
    assert session.callback_time.lower().startswith("tomorrow")


def test_silence_and_voicemail_both_record(env):
    silent, _ = _run(sec.handle_turn(
        {"CallSid": "CA-silent", "From": "+15045550142", "SpeechResult": "   "},
    ))
    record = ElementTree.fromstring(silent).find("Record")
    assert record is not None
    assert record.get("playBeep") == "true"
    assert record.get("transcribe") == "true"
    assert "recording" in (record.get("action") or "")
    assert "transcription" in (record.get("transcribeCallback") or "")

    spoken, reason = _run(sec.handle_turn(
        {"CallSid": "CA-vm", "From": "+15045550142",
         "SpeechResult": "Can I just leave a voicemail for him?"},
    ))
    assert reason is None
    assert ElementTree.fromstring(spoken).find("Record") is not None
    assert ElementTree.fromstring(spoken).find("Gather") is None


def test_model_reply_is_spoken_and_a_failure_falls_back(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    async def ask(session):
        return {
            "say": "A microcement shower, nice. What's your name?",
            "project": "microcement shower",
            "next": "ask",
        }

    twiml, reason = _run(sec.handle_turn(
        {"CallSid": "CA-ai", "From": "+15045550142", "SpeechResult": "I need a new shower"},
        ask=ask,
    ))
    assert reason is None
    say = ElementTree.fromstring(twiml).find("Gather/Say")
    assert say is not None and "name" in say.text.lower()
    assert "error" not in twiml.lower()

    async def boom(session):
        raise TimeoutError("slow")

    fallback, reason = _run(sec.handle_turn(
        {"CallSid": "CA-fall", "From": "+15045550142", "SpeechResult": "I need a shower"},
        ask=boom,
    ))
    assert reason is None
    say = ElementTree.fromstring(fallback).find("Gather/Say")
    assert say is not None and say.text
    assert "error" not in fallback.lower()
    assert "traceback" not in fallback.lower()


def test_ask_model_calls_gpt_4o_mini_once_and_a_failure_returns_none(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    seen = {}

    class _Msg:
        content = (
            '{"say": "What\'s your name?", "name": "", "project": "shower", '
            '"area": "", "callback_time": "", "next": "ask"}'
        )

    class _Choice:
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    class _Completions:
        async def create(self, **kwargs):
            seen.update(kwargs)
            return _Resp()

    class _Chat:
        completions = _Completions()

    class _Client:
        def __init__(self, **kwargs):
            seen["client"] = kwargs
            self.chat = _Chat()

    monkeypatch.setattr("openai.AsyncOpenAI", _Client)
    session = _session(sid="CA-model")
    sec.absorb(session, "I need a shower")
    decision = _run(sec.ask_model(session))
    assert decision is not None and decision["next"] == "ask"
    assert seen["model"] == "gpt-4o-mini"
    assert seen["client"]["max_retries"] == 0
    assert seen["response_format"] == {"type": "json_object"}

    class _BadCompletions:
        async def create(self, **kwargs):
            raise RuntimeError("upstream")

    class _BadClient:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": _BadCompletions()})()

    monkeypatch.setattr("openai.AsyncOpenAI", _BadClient)
    assert _run(sec.ask_model(session)) is None


def test_missing_key_uses_the_guided_question(env):
    twiml, reason = _run(sec.handle_turn(
        {"CallSid": "CA-nokey", "From": "+15045550142", "SpeechResult": "Hello there"},
    ))
    assert reason is None
    say = ElementTree.fromstring(twiml).find("Gather/Say")
    assert say is not None
    assert "name" in say.text.lower()
    assert "Gather" in twiml and "Hangup" not in twiml.split("Gather")[0]


def test_price_and_license_rules_replace_the_model(env):
    session = _session(sid="CA-rules")
    session.user_turns = 1
    say, nxt = sec.interpret(session, "how much is a shower", {
        "say": "That'll be $2500 for a shower.",
        "project": "shower",
        "next": "ask",
    })
    assert "$" not in say and "2500" not in say
    assert "photos" in say
    assert nxt == "ask"

    say, nxt = sec.interpret(session, "are you licensed and insured", {
        "say": "Yes, Ryan is fully licensed and insured.",
        "next": "ask",
    })
    assert "fully licensed" not in say.lower()
    assert "in progress" in say
    assert "Louisiana business license" in say


def test_four_turns_wrap_up(env):
    session = _session(sid="CA-max")
    session.user_turns = 4
    session.project = "shower"
    say, nxt = sec.interpret(session, "and another thing", {
        "say": "Tell me more about the tile.",
        "next": "ask",
    })
    assert nxt == "goodbye"
    assert "call you back" in say.lower()


# ---------------------------------------------------------------- after the call
def _finish(session, params, reason="hangup", leads=None, svc=None, research=None):
    sent = []
    caller = []

    async def load():
        return leads or []

    async def lookup(kind, query):
        if research:
            return await research(kind, query)
        return {"answer": "CALLER: unknown"}

    out = _run(sec.finalize(
        session, params, reason,
        load_leads=load,
        research=lookup,
        svc=svc,
        now=NOW,
        send=lambda body: sent.append(body) or "SMr",
        send_caller=lambda to, body: caller.append((to, body)) or "SMc",
    ))
    return out, sent, caller


def test_early_hangup_texts_the_caller_and_not_ryan(env):
    session = _session(number="+15045551111", sid="CA-early")
    out, sent, caller = _finish(session, {"From": "+15045551111", "CallSid": "CA-early"})
    assert sent == []
    assert len(caller) == 1
    assert caller[0][0] == "+15045551111"
    assert "Sorry we missed you" in caller[0][1]
    assert out["caller_sms"] == "SMc"
    assert out["outcome"] == "unknown caller"


def test_a_real_conversation_confirms_the_details(env):
    session = _session(sid="CA-spoke")
    sec.absorb(session, "This is Maria and I need a microcement shower in Uptown tomorrow afternoon")
    out, sent, caller = _finish(session, {"From": "+15045550142", "CallSid": "CA-spoke"}, reason="goodbye")
    # A new caller who names a project is not urgent, so Ryan is not texted.
    # The caller still gets the confirmation, including the project.
    assert sent == []
    assert "Sorry we missed you" not in caller[0][1]
    assert "microcement shower" in caller[0][1]
    assert "photos" in caller[0][1]
    assert out["lead_id"] is None  # Airtable is off; the field builder is tested below


def test_confirmation_guardrails(env):
    owner = _session(number="+15042644919", sid="CA-owner")
    _, _, caller = _finish(owner, {"From": "+15042644919", "CallSid": "CA-owner"})
    assert caller == []

    quinn = _session(number="+15047774678", sid="CA-quinn")
    _, ryan, caller = _finish(quinn, {"From": "+15047774678", "CallSid": "CA-quinn"})
    assert caller == []
    assert ryan == []

    sec.reset_state()
    first = _session(number="+15045550142", sid="CA-a")
    _finish(first, {"From": "+15045550142", "CallSid": "CA-a"})
    second = _session(number="+15045550142", sid="CA-b")
    _, ryan2, caller2 = _finish(
        second, {"From": "+15045550142", "CallSid": "CA-b"},
    )
    assert caller2 == []
    assert ryan2 == []

    sec.reset_state()
    sec.remember_opt_out("5045550142")
    opted = _session(sid="CA-opt")
    _, _, caller3 = _finish(opted, {"From": "+15045550142", "CallSid": "CA-opt"})
    assert caller3 == []

    lead = {
        "id": "recSTOP", "phone": "5045550199", "notes": OPT_OUT_MARKER,
        "activity_log_raw": "",
    }
    stopped = _session(number="+15045550199", sid="CA-stop")
    _, _, caller4 = _finish(
        stopped, {"From": "+15045550199", "CallSid": "CA-stop"}, leads=[lead],
    )
    assert caller4 == []


def test_cooldown_expires_after_a_day(env):
    session = _session(sid="CA-old")
    _finish(session, {"From": "+15045550142", "CallSid": "CA-old"})
    with sec._lock:
        sec._confirmations["5045550142"] = NOW - timedelta(hours=25)
    later = _session(sid="CA-new")
    _, _, caller = _finish(later, {"From": "+15045550142", "CallSid": "CA-new"})
    assert len(caller) == 1


def test_new_lead_uses_existing_choices_and_an_existing_lead_is_updated(env, monkeypatch):
    created = {}

    def create(fields):
        created.update(fields)
        assert "Inbound phone" not in fields.get("Source", "")
        return "recNEW"

    monkeypatch.setattr(sec, "create_inbound_lead", create)
    session = _session(sid="CA-newlead")
    sec.absorb(session, "This is Maria and I need a microcement shower in Uptown tomorrow afternoon")
    lead_id = sec.persist_call(session, [], None, NOW)
    assert lead_id == "recNEW"
    assert created["Priority"] == "Hot"
    assert created["Status"] == "New"
    assert created["Source"] == "Other "
    assert created["Source category"] == "Other"
    assert created["Hunt status"] == "Human needed"
    assert created["Opportunity type"] == "Shower"
    assert created["Contact phone"] == "+15045550142"
    assert created["Contact name"] == "Maria"
    assert created["City"] == "Uptown"
    assert created["Mission Override"] == "Call Today"
    assert created["Lead score"] == 90
    assert "Maria" in created["Notes"]
    assert "microcement shower" in created["Why lead matters"]

    journal = Journal([{
        "id": "recOLD", "phone": "5045550142", "decision_maker": "Maria",
        "notes": "Already here", "mission_override": "Follow Up", "activity_log_raw": "",
    }])
    again = _session(sid="CA-oldlead")
    sec.absorb(again, "Checking on the shower")
    assert sec.persist_call(again, journal.all(), journal, NOW) == "recOLD"
    assert journal.leads["recOLD"]["mission_override"] == "Follow Up"
    assert "Already here" in journal.leads["recOLD"]["notes"]
    assert "Inbound call" in journal.leads["recOLD"]["notes"]
    assert "inbound_call" in journal.leads["recOLD"]["activity_log_raw"]
    assert "recNEW" not in created.get("Leads Name", "")


def test_create_does_not_add_select_options(env, monkeypatch):
    seen = {}

    class _Table:
        def create(self, fields, typecast=True):
            seen["typecast"] = typecast
            return {"id": "recX"}

    class _Api:
        def table(self, base, name):
            return _Table()

    monkeypatch.setenv("AIRTABLE_ENABLED", "true")
    monkeypatch.setenv("AIRTABLE_API_KEY", "key")
    monkeypatch.setenv("AIRTABLE_BASE_ID", "appTestBase000000")
    monkeypatch.setattr("services.airtable_client.make_api", lambda key: _Api())
    assert sec.create_inbound_lead({"Status": "New"}) == "recX"
    assert seen["typecast"] is False


def _capture_sms(monkeypatch):
    sent = []

    class _Msgs:
        def create(self, **kwargs):
            sent.append(kwargs)

            class _Msg:
                sid = "SMmsg"
            return _Msg()

    class _Client:
        messages = _Msgs()

    monkeypatch.setattr("services.outbound_contact.twilio_client", lambda: _Client())
    return sent


def test_caller_text_goes_straight_from_the_shop_number_not_the_messaging_service(env, monkeypatch):
    """A Messaging Service quiet-hours hold delayed a batch 10.8 hours. Never use it by default."""
    sent = _capture_sms(monkeypatch)
    monkeypatch.setenv("TWILIO_MESSAGING_SERVICE_SID", "MG123")
    monkeypatch.delenv("MISSED_CALL_SMS_USE_MESSAGING_SERVICE", raising=False)
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15045550100")
    monkeypatch.delenv("TWILIO_FROM_NUMBER", raising=False)
    assert sec.send_caller_sms("+15045550142", "Hi") == "SMmsg"
    assert "messaging_service_sid" not in sent[0]
    assert sent[0]["from_"] == "+15045550100"


def test_caller_text_uses_the_messaging_service_and_a_stop_line(env, monkeypatch):
    sent = []

    class _Msgs:
        def create(self, **kwargs):
            sent.append(kwargs)

            class _Msg:
                sid = "SMmsg"
            return _Msg()

    class _Client:
        messages = _Msgs()

    monkeypatch.setenv("TWILIO_MESSAGING_SERVICE_SID", "MG123")
    monkeypatch.setenv("MISSED_CALL_SMS_USE_MESSAGING_SERVICE", "true")
    monkeypatch.setattr("services.outbound_contact.twilio_client", lambda: _Client())
    sid = sec.send_caller_sms("+15045550142", "Ryan will call you back soon.")
    assert sid == "SMmsg"
    assert sent[0]["messaging_service_sid"] == "MG123"
    assert "from_" not in sent[0]
    assert sent[0]["body"].endswith("Reply STOP to opt out")
    assert sent[0]["body"].isascii()


def test_recording_callback_includes_the_link(env):
    session = _session(sid="CA-rec")
    sec.take_recording({
        "CallSid": "CA-rec", "From": "+15045550142",
        "RecordingUrl": "https://api.twilio.com/2010-04-01/Accounts/AC/Recordings/RE1",
        "RecordingDuration": "12",
        "TranscriptionText": "There is water damage under the tub",
    })
    _, sent, caller = _finish(
        session,
        {"From": "+15045550142", "CallSid": "CA-rec"},
        reason="voicemail",
    )
    assert len(sent) == 1 and "URGENT" in sent[0] and "Recordings/RE1" in sent[0]
    assert "Sorry we missed you" not in caller[0][1]


def test_late_transcript_follows_up_only_when_ryan_was_told_nobody_spoke(env):
    session = _session(number="+15045551111", sid="CA-late")
    _finish(session, {"From": "+15045551111", "CallSid": "CA-late"})
    assert session.told_ryan_no_message is True
    session.transcription = "It's Dana, please call me about the shower."
    sent = []

    class _Svc:
        def __init__(self):
            self.notes = ""
            self.activity = ""

        def get(self, lead_id):
            return {"notes": self.notes}

        def update_fields(self, lead_id, updates):
            self.notes = updates.get("notes", self.notes)

        def add_activity(self, lead_id, type_, note):
            self.activity += f"| {type_} | {note}\n"

    svc = _Svc()
    session.lead_id = "recLATE"
    out = sec._add_transcription(session, svc, NOW, lambda body: sent.append(body) or "SMf")
    assert out["outcome"] == "transcription added"
    # A shower voicemail from an unknown number is not urgent, so Ryan is not texted.
    assert sent == []
    assert "voicemail" in svc.activity
    assert session.told_ryan_no_message is True

    session.transcription = "The ceiling is leaking, this is an emergency"
    session.told_ryan_no_message = True
    out = sec._add_transcription(session, svc, NOW, lambda body: sent.append(body) or "SMf")
    assert sent and "URGENT" in sent[0] and "leaking" in sent[0]
    assert session.told_ryan_no_message is False


def test_a_recording_that_lands_after_the_hangup_text_is_saved(env):
    session = _session(number="+15045551111", sid="CA-late-rec")
    _finish(session, {"From": "+15045551111", "CallSid": "CA-late-rec"})
    assert session.finalized is True and session.told_ryan_no_message is True
    sec.take_recording({
        "CallSid": "CA-late-rec",
        "From": "+15045551111",
        "RecordingUrl": "https://api.twilio.com/recordings/RE-late",
    })

    class _Svc:
        def __init__(self):
            self.notes = "Hung up before speaking"

        def get(self, lead_id):
            return {"notes": self.notes}

        def update_fields(self, lead_id, updates):
            self.notes = updates.get("notes", self.notes)

        def add_activity(self, lead_id, type_, note):
            self.notes += f"\n{type_}"

    svc = _Svc()
    session.lead_id = "recLATE"
    sent = []
    out = _run(sec.finalize(
        session,
        {"From": "+15045551111", "CallSid": "CA-late-rec"},
        "voicemail",
        load_leads=_empty_leads,
        research=None,
        svc=svc,
        now=NOW,
        send=lambda body: sent.append(body) or "SMlate",
        send_caller=lambda to, body: "SMc",
    ))
    assert out["outcome"] == "recording added"
    assert "RE-late" in svc.notes
    # A late recording with no urgent words, from an unknown number, does not text Ryan.
    assert sent == []
    assert session.told_ryan_no_message is True


async def _empty_leads():
    return []


# ---------------------------------------------------------------- routes
@pytest.fixture
def client(env, monkeypatch):
    monkeypatch.setenv("AIRTABLE_WEBHOOK_ENABLED", "false")

    async def no_research(kind, query):
        return {"answer": "CALLER: unknown"}

    monkeypatch.setattr("services.perplexity_service.research_async", no_research)
    from services.opportunity_service import reset_opportunity_service
    reset_opportunity_service()
    from server import app
    with TestClient(app) as test_client:
        yield test_client


def _sign(path, params):
    return RequestValidator(TOKEN).compute_signature(ORIGIN + path, params)


def test_turn_recording_and_status_require_a_signature(client, monkeypatch):
    monkeypatch.setattr(sec, "arm_status_callback", lambda call_sid: None)
    monkeypatch.setattr(mcs, "send_sms", lambda body: "SMr")
    monkeypatch.setattr(sec, "send_caller_sms", lambda to, body: "SMc")

    params = {"CallSid": "CA-sig", "From": "+15045550142", "SpeechResult": "Hello"}
    bad = client.post("/api/twilio/voice/missed-call/turn", data=params)
    assert bad.status_code == 403

    ok_path = "/api/twilio/voice/missed-call/turn"
    ok = client.post(ok_path, data=params, headers={"X-Twilio-Signature": _sign(ok_path, params)})
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("application/xml")
    assert "Gather" in ok.text

    blank = {"CallSid": "CA-blank", "From": "+15045550142", "SpeechResult": ""}
    recorded = client.post(
        "/api/twilio/voice/missed-call/turn",
        data=blank,
        headers={"X-Twilio-Signature": _sign("/api/twilio/voice/missed-call/turn", blank)},
    )
    assert 'playBeep="true"' in recorded.text

    audio = {
        "CallSid": "CA-audio", "From": "+15045550142",
        "RecordingUrl": "https://api.twilio.com/recordings/RE9",
    }
    saved = client.post(
        "/api/twilio/voice/missed-call/recording",
        data=audio,
        headers={"X-Twilio-Signature": _sign("/api/twilio/voice/missed-call/recording", audio)},
    )
    assert saved.status_code == 200 and "call you back" in saved.text.lower()


def test_inbound_reply_is_logged_and_a_stop_is_not_forwarded(client, monkeypatch):
    journal = Journal([{
        "id": "recLEAD", "phone": "5045550142", "decision_maker": "Jane Doe",
        "notes": "", "activity_log_raw": "",
    }])
    monkeypatch.setattr("server.get_opportunity_service", lambda: journal)
    alerts = []
    monkeypatch.setattr(texts, "send_sms", lambda body: alerts.append(body) or "SMa")

    stop = {"From": "+15045550142", "Body": "STOP", "MessageSid": "SMstop"}
    path = "/api/twilio/sms/inbound"
    stopped = client.post(path, data=stop, headers={"X-Twilio-Signature": _sign(path, stop)})
    assert stopped.status_code == 200
    assert alerts == []
    assert OPT_OUT_MARKER in journal.leads["recLEAD"]["notes"]
    assert sec.caller_sms_block_reason("5045550142", journal.all(), NOW) == "opted out"

    reply = {
        "From": "+15045550142", "Body": "Here's the shower",
        "MessageSid": "SMpic", "NumMedia": "1",
        "MediaUrl0": "https://api.twilio.com/media/photo1.jpg",
    }
    # START them back so the reply is a normal text, not another STOP.
    sec.forget_opt_out("5045550142")
    journal.leads["recLEAD"]["notes"] = ""
    journal.leads["recLEAD"]["activity_log_raw"] = ""
    answered = client.post(path, data=reply, headers={"X-Twilio-Signature": _sign(path, reply)})
    assert answered.status_code == 200
    assert len(alerts) == 1
    assert "Here's the shower" in alerts[0]
    assert "photo" in alerts[0].lower()
    assert "Jane Doe" in alerts[0]
    assert "Here's the shower" in journal.leads["recLEAD"]["notes"]
    assert "photo1.jpg" in journal.leads["recLEAD"]["notes"]
    assert "inbound_sms" in journal.leads["recLEAD"]["activity_log_raw"]
    assert TOKEN not in alerts[0]

    unsigned = client.post(path, data=reply)
    assert unsigned.status_code == 403
