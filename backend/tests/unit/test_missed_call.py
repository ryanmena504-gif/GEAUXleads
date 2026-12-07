"""Missed-call text: signature gate, lead match, capped one-shot research,
one SMS. No network: Twilio sends, Perplexity, and Airtable are faked."""
from __future__ import annotations

import asyncio
from datetime import datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from services import missed_call_service as mcs

CHICAGO = ZoneInfo("America/Chicago")
NOW = datetime(2026, 11, 13, 14, 5, tzinfo=CHICAGO)
TOKEN = "test-auth-token"
URL = "https://geauxleads.onrender.com/api/twilio/voice/missed-call"

LEADS = [
    {"id": "rec1", "name": "Bath remodel", "decision_maker": "Jane Doe",
     "project_address": "123 Magazine St", "project_type": "Residential",
     "status": "New", "phone": "(504) 555-0142"},
    {"id": "rec2", "name": "Other", "phone_alt": "985-555-0000 / 504-555-0199"},
]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15045550001")
    monkeypatch.setenv("MISSED_CALL_NOTIFY_NUMBER", "+15045559999")
    monkeypatch.setenv("MISSED_CALL_WEBHOOK_URL", URL)
    monkeypatch.delenv("MISSED_CALL_TWIML_MODE", raising=False)
    monkeypatch.setenv("PHONE_MODE", "secretary")
    monkeypatch.setenv("PHONE_RECORD_CALLS", "off")
    monkeypatch.delenv("MISSED_CALL_RESEARCH_DAILY_CAP", raising=False)
    monkeypatch.delenv("MISSED_CALL_GREETING", raising=False)
    monkeypatch.delenv("MISSED_CALL_VOICE", raising=False)
    monkeypatch.delenv("MISSED_CALL_VOICE_LANGUAGE", raising=False)
    monkeypatch.setenv("PHONE_TTS", "off")


def _run(params, *, research=None, leads=LEADS, budget=None, detail=""):
    sent = []

    async def load():
        return leads

    out = asyncio.run(mcs.handle_missed_call(
        params, load_leads=load, research=research,
        send=lambda body: sent.append(body) or "SM1",
        now=NOW, budget=budget or mcs.ResearchBudget(),
        detail=detail,
    ))
    return out, sent


# ------------------------------------------------------------ pure helpers
def test_caller_digits_normalizes_and_drops_hidden_numbers():
    assert mcs.caller_digits("+15045550142") == "5045550142"
    assert mcs.caller_digits("(504) 555-0142") == "5045550142"
    assert mcs.caller_digits("anonymous") is None
    assert mcs.caller_digits("+442071234567") is None
    assert mcs.caller_digits("") is None


def test_match_finds_contact_phone_and_a_second_number_in_one_cell():
    assert [o["id"] for o in mcs.match_leads("5045550142", LEADS)] == ["rec1"]
    assert [o["id"] for o in mcs.match_leads("5045550199", LEADS)] == ["rec2"]
    assert mcs.match_leads("5045551111", LEADS) == []
    assert mcs.match_leads(None, LEADS) == []


def test_parse_caller_line():
    assert mcs.parse_caller("Listed on Yelp.\nCALLER: Big Easy Plumbing LLC") == "Big Easy Plumbing LLC"
    assert mcs.parse_caller("Nothing found.\nCALLER: unknown") is None
    assert mcs.parse_caller("no marker") is None


def _opening_say(xml: str):
    root = ElementTree.fromstring(xml)
    gather = root.find("Gather")
    say = root.find("Gather/Say")
    assert gather is not None and say is not None
    return root, gather, say


def test_twiml_listens_at_once_and_reject_still_hangs_up_busy(env, monkeypatch):
    assert mcs.DEFAULT_GREETING == (
        "Hey, this is Ryan's assistant with The Shirtless Handyman. "
        "He's on a job right now. What can I help you with?"
    )
    assert "couldn't grab the phone" not in mcs.DEFAULT_GREETING
    assert len(mcs.DEFAULT_GREETING) <= 400
    root, gather, say = _opening_say(mcs.twiml_response())
    assert list(root)[0].tag == "Gather"
    assert gather.get("input") == "speech"
    assert gather.get("speechTimeout") == "1"
    assert gather.get("timeout") == "4"
    assert gather.get("bargeIn") == "true"
    assert gather.get("actionOnEmptyResult") == "true"
    assert gather.get("action", "").endswith("/api/twilio/voice/missed-call/turn")
    assert say.get("voice") == mcs.DEFAULT_VOICE
    assert say.get("language") == "en-US"
    assert say.text == mcs.DEFAULT_GREETING
    assert root.find("Gather/Hangup") is None
    assert root.find("Record") is not None
    assert root.find("Record").get("playBeep") == "true"

    monkeypatch.setenv("MISSED_CALL_TWIML_MODE", "reject")
    monkeypatch.setenv("MISSED_CALL_VOICE", '"><Hangup/>')
    rejected = mcs.twiml_response()
    assert rejected == (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Response><Reject reason="busy"/></Response>'
    )
    assert "<Say" not in rejected and "voice=" not in rejected

    monkeypatch.setenv("MISSED_CALL_TWIML_MODE", "say")
    monkeypatch.setenv("MISSED_CALL_GREETING", "Tom & Jerry <hi>")
    assert "Tom &amp; Jerry &lt;hi&gt;" in mcs.twiml_response()
    monkeypatch.setenv("MISSED_CALL_GREETING", ("B" * 401) + "<tag>")
    capped = ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say")
    assert capped is not None and capped.text == "B" * 400


def test_twiml_voice_override_and_invalid_fallback(env, monkeypatch):
    monkeypatch.setenv("MISSED_CALL_VOICE", "Polly.Ruth-Generative")
    monkeypatch.setenv("MISSED_CALL_VOICE_LANGUAGE", "en-GB")
    say = ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say")
    assert say is not None
    assert say.get("voice") == "Polly.Ruth-Generative"
    assert say.get("language") == "en-GB"

    monkeypatch.setenv("MISSED_CALL_VOICE", "Google.en-US-Chirp3-HD-Aoede")
    monkeypatch.setenv("MISSED_CALL_VOICE_LANGUAGE", "en-US")
    say = ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say")
    assert say is not None and say.get("voice") == "Google.en-US-Chirp3-HD-Aoede"

    monkeypatch.setenv("MISSED_CALL_VOICE", 'Polly.Joanna"><Hangup/><Say voice="x')
    monkeypatch.setenv("MISSED_CALL_VOICE_LANGUAGE", 'en-US"><Say')
    root = ElementTree.fromstring(mcs.twiml_response())
    say = root.find("Gather/Say")
    assert say is not None
    assert say.get("voice") == mcs.DEFAULT_VOICE
    assert say.get("language") == mcs.DEFAULT_VOICE_LANGUAGE
    assert root.find("Hangup") is not None and root.find("Reject") is None
    assert root.find("Gather/Hangup") is None

    monkeypatch.setenv("MISSED_CALL_VOICE", "   ")
    monkeypatch.setenv("MISSED_CALL_VOICE_LANGUAGE", "not a language")
    say = ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say")
    assert say is not None
    assert say.get("voice") == mcs.DEFAULT_VOICE
    assert say.get("language") == "en-US"


# ------------------------------------------------------------ the job
def test_known_lead_texts_ryan_without_research(env):
    called = []

    async def research(kind, query):
        called.append(query)
        return {"answer": "CALLER: x"}

    out, sent = _run({"From": "+15045550142", "CallSid": "CA1"}, research=research)
    assert called == []
    assert out["matched"] == 1 and out["sms_sid"] == "SM1"
    assert len(sent) == 1
    body = sent[0]
    assert "Missed call 2:05 PM CT from (504) 555-0142" in body
    assert "Jane Doe" in body and "123 Magazine St" in body
    assert "/lookup?phone=%2B15045550142" in body
    assert len(body) <= mcs.SMS_MAX_CHARS


def test_unknown_caller_does_not_text_ryan_or_research(env):
    async def research(kind, query):  # pragma: no cover
        raise AssertionError("unknown callers are not looked up")

    out, sent = _run(
        {"From": "+15045551111", "CallerName": "BIG EASY PLMB"}, research=research,
    )
    assert out["researched"] is False
    assert out["matched"] == 0
    assert out["outcome"] == "unknown caller"
    assert sent == []
    assert out["sms_sid"] is None


def test_hidden_caller_does_not_text_ryan(env):
    async def research(kind, query):  # pragma: no cover
        raise AssertionError("no research for a hidden number")

    out, sent = _run({"From": "anonymous"}, research=research)
    assert out["researched"] is False
    assert out["outcome"] == "hidden caller"
    assert sent == []


def test_forwarding_that_hides_the_caller_does_not_text_ryan(env):
    out, sent = _run({"From": "+15045559999"})
    assert out["outcome"] == "caller id hidden by forwarding"
    assert sent == []


def test_sms_failure_is_logged_not_raised(env):
    async def load():
        return LEADS

    def boom(body):
        return None  # send_sms returns None after logging a failure

    out = asyncio.run(mcs.handle_missed_call(
        {"From": "+15045550142"}, load_leads=load, research=None, send=boom,
        now=NOW, budget=mcs.ResearchBudget()))
    assert out["outcome"] == "matched"
    assert out["sms_sid"] is None


JUNK = {
    "id": "recJUNK",
    "name": "(504) 555-1111",
    "phone": "(504) 555-1111",
    "source": "Other ",
    "signal_type": "Inbound phone call",
    "status": "New",
    "priority_raw": "Cold",
    "lead_score": 10,
    "notes": (
        "Inbound call 2:04 PM CT from (504) 555-1111.\n"
        "A caller called. Ryan should call them back.\nDuration: 9s"
    ),
    "recommendation_reason": (
        "Parked Dec 4 (missed-call cleanup): 3 short calls, no message, no project. "
        "Not a lead unless they text a project."
    ),
}


def test_junk_missed_call_row_does_not_count_as_a_lead(env):
    hot_stub = dict(
        JUNK,
        id="recHOT",
        priority_raw="Hot",
        lead_score=90,
        recommendation_reason="",
    )
    out, sent = _run({"From": "+15045551111"}, leads=[JUNK, hot_stub])
    assert out["matched"] == 0
    assert out["outcome"] == "junk lead"
    assert sent == []
    assert mcs.is_junk_missed_call_lead(hot_stub)
    # Hot is a fit score, not an urgency flag.
    assert mcs.lead_is_urgent(hot_stub) is False


def test_a_real_lead_still_alerts_when_a_junk_row_shares_the_number(env):
    real = dict(LEADS[0], phone="(504) 555-1111")
    out, sent = _run({"From": "+15045551111"}, leads=[JUNK, real])
    assert out["matched"] == 1 and out["outcome"] == "matched"
    assert len(sent) == 1 and "Jane Doe" in sent[0]


def test_urgent_unknown_caller_alerts_without_research(env):
    async def research(kind, query):  # pragma: no cover
        raise AssertionError("urgent calls are not looked up")

    out, sent = _run(
        {"From": "+15045551111"},
        research=research,
        detail="Caller: the bathroom is flooding and I have water damage",
    )
    assert out["outcome"] == "urgent" and out["researched"] is False
    assert len(sent) == 1 and sent[0].startswith("URGENT")
    assert "flooding" in sent[0]


def test_urgent_hidden_caller_alerts(env):
    out, sent = _run(
        {"From": "anonymous"},
        detail="Voicemail: this is an emergency, the pipe burst",
    )
    assert out["outcome"] == "urgent"
    assert len(sent) == 1 and "URGENT" in sent[0] and "emergency" in sent[0]


def test_urgent_does_not_alert_a_do_not_contact_number(env):
    blocked = dict(
        LEADS[0],
        status="Do Not Contact",
        notes="Do not contact. Timeline: ASAP. There is a leak.",
    )
    out, sent = _run(
        {"From": "+15045550142"},
        leads=[blocked],
        detail="Caller: this is urgent, water damage",
    )
    assert out["outcome"] == "opted out"
    assert sent == []


def test_intake_asap_on_a_stub_still_alerts(env):
    asap = dict(JUNK, notes=JUNK["notes"] + "\nTimeline: ASAP")
    out, sent = _run({"From": "+15045551111"}, leads=[asap])
    assert out["outcome"] == "urgent"
    assert len(sent) == 1 and "URGENT" in sent[0] and "ASAP" in sent[0]


def test_budget_resets_on_a_new_day():
    b = mcs.ResearchBudget()
    assert b.claim("5045551111", "2026-11-13", 1) == "ok"
    assert b.claim("5045552222", "2026-11-13", 1).startswith("daily cap")
    assert b.claim("5045552222", "2026-11-14", 1) == "ok"


# ------------------------------------------------------------ the route
@pytest.fixture
def client(monkeypatch, env):
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    monkeypatch.setenv("AIRTABLE_WEBHOOK_ENABLED", "false")
    monkeypatch.setenv("APP_PASSWORD", "pw")
    from services.opportunity_service import reset_opportunity_service
    reset_opportunity_service()
    from server import app
    with TestClient(app) as test_client:
        yield test_client


def _signed(params):
    return RequestValidator(TOKEN).compute_signature(URL, params)


def test_route_needs_no_password_but_a_valid_twilio_signature(client, monkeypatch):
    sent = []
    monkeypatch.setattr(mcs, "send_sms", lambda body: sent.append(body) or "SM9")

    async def no_research(kind, query):
        return {"answer": "CALLER: unknown"}

    import services.perplexity_service as pplx
    monkeypatch.setattr(pplx, "research_async", no_research)

    params = {"CallSid": "CA-route-1", "From": "+15045557777", "To": "+15045550001"}
    bad = client.post("/api/twilio/voice/missed-call", data=params,
                      headers={"X-Twilio-Signature": "nope"})
    assert bad.status_code == 403
    assert sent == []

    import services.phone_secretary_service as secretary
    secretary.reset_state()
    monkeypatch.setattr(secretary, "arm_status_callback", lambda call_sid: None)
    caller_texts = []
    monkeypatch.setattr(
        secretary, "send_caller_sms", lambda to, body, **kw: caller_texts.append((to, body)) or "SMc",
    )

    ok = client.post("/api/twilio/voice/missed-call", data=params,
                     headers={"X-Twilio-Signature": _signed(params)})
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("application/xml")
    assert f'voice="{mcs.DEFAULT_VOICE}"' in ok.text
    assert "Ryan's assistant" in ok.text
    assert 'input="speech"' in ok.text and 'bargeIn="true"' in ok.text
    # Answering does not text anyone. The hangup does.
    assert sent == [] and caller_texts == []

    status = {"CallSid": "CA-route-1", "From": "+15045557777", "CallStatus": "completed", "CallDuration": "3"}
    status_url = "https://geauxleads.onrender.com/api/twilio/voice/missed-call/status"
    done = client.post(
        "/api/twilio/voice/missed-call/status",
        data=status,
        headers={"X-Twilio-Signature": RequestValidator(TOKEN).compute_signature(status_url, status)},
    )
    assert done.status_code == 200
    # Unknown hang-up: the caller still gets the booking text. Ryan does not.
    assert sent == []
    assert len(caller_texts) == 1
    assert caller_texts[0][0] == "+15045557777"
    assert "Sorry we missed you" in caller_texts[0][1]

    # Twilio re-sending the same hangup does not text the caller twice.
    again = client.post(
        "/api/twilio/voice/missed-call/status",
        data=status,
        headers={"X-Twilio-Signature": RequestValidator(TOKEN).compute_signature(status_url, status)},
    )
    assert again.status_code == 200 and sent == [] and len(caller_texts) == 1


def test_other_routes_stay_locked(client):
    assert client.get("/api/config").status_code == 401
    assert client.get("/api/twilio/voice/missed-call").status_code in (401, 405)


def test_route_refuses_when_not_configured(client, monkeypatch):
    monkeypatch.delenv("MISSED_CALL_NOTIFY_NUMBER")
    r = client.post("/api/twilio/voice/missed-call", data={"From": "+15045557777"})
    assert r.status_code == 503


def test_sms_stays_plain_ascii_and_two_segments_max(env):
    lead = dict(LEADS[0], decision_maker="Jos\u00e9 \u201cJoe\u201d D\u2019Amico \U0001F600",
                project_address="9" * 400)
    body = mcs.build_sms(caller="+15045550142", digits="5045550142", when=NOW, lead=lead)
    assert body.isascii()
    assert len(body) <= 306 and body.endswith("...")
    assert 'Jose "Joe" D\'Amico' in body


def test_twilio_keys_alone_do_not_turn_on_paid_lookup(env, monkeypatch):
    import services.twilio_lookup_service as tls
    monkeypatch.setattr(tls, "_service_singleton", None)
    monkeypatch.delenv("TWILIO_LOOKUP_ENABLED", raising=False)
    assert tls.get_twilio_lookup_service() is None
    assert "TWILIO_LOOKUP_ENABLED" in (tls.twilio_lookup_config_error() or "")


# ------------------------------------------------------------ credentials check
class _FakeTwilio:
    def __init__(self, fail=None, owns=True):
        self.fail, self.owns = fail, owns
        outer = self

        class _Acct:
            def fetch(self_inner):
                if outer.fail:
                    raise outer.fail
                return object()

        class _V2010:
            def accounts(self_inner, sid):
                return _Acct()

        class _Api:
            v2010 = _V2010()

        class _Nums:
            def list(self_inner, phone_number, limit):
                return [object()] if outer.owns else []

        self.api, self.incoming_phone_numbers = _Api(), _Nums()


def _patch_client(monkeypatch, fake):
    import twilio.rest
    monkeypatch.setattr(twilio.rest, "Client", lambda *a, **k: fake)


def test_credentials_check_ok_and_never_echoes_values(env, monkeypatch):
    _patch_client(monkeypatch, _FakeTwilio())
    out = mcs.credentials_check()
    assert out["credentials_ok"] is True and out["from_number_on_account"] is True
    assert TOKEN not in str(out) and "+15045559999" not in str(out)


def test_credentials_check_names_a_mismatched_sid_token_pair(env, monkeypatch):
    from twilio.base.exceptions import TwilioRestException
    _patch_client(monkeypatch, _FakeTwilio(fail=TwilioRestException(401, "/x", "auth failed", 20003)))
    out = mcs.credentials_check()
    assert out["credentials_ok"] is False
    assert "not a pair" in out["error"]


def test_credentials_check_flags_number_on_another_account(env, monkeypatch):
    _patch_client(monkeypatch, _FakeTwilio(owns=False))
    assert mcs.credentials_check()["from_number_on_account"] is False


def test_status_route_is_behind_the_app_password(client, monkeypatch):
    _patch_client(monkeypatch, _FakeTwilio())
    assert client.get("/api/twilio/missed-call/status").status_code == 401
    r = client.get("/api/twilio/missed-call/status", headers={"Authorization": "Bearer pw"})
    assert r.status_code == 200, r.text
    assert r.json()["credentials_ok"] is True
