"""Text-first mode (default): short greeting, beep, record; instant text-back;
replies attach to the lead and go to Ryan; at most one follow-up; HELP/STOP.
Twilio and Airtable are faked."""
from __future__ import annotations

import asyncio
from datetime import datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest

from services import missed_call_service as mcs
from services import outbound_sms_service as texts
from services import phone_secretary_service as sec
from services import voice_audio

ORIGIN = "https://geauxleads.onrender.com"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("America/Chicago"))
CALLER = "+15045550142"


class Journal:
    def __init__(self, leads):
        self.leads = {lead["id"]: dict(lead) for lead in leads}

    def all(self):
        return list(self.leads.values())

    def get(self, lead_id):
        return self.leads.get(lead_id)

    def update_fields(self, lead_id, fields):
        self.leads[lead_id].update(fields)
        return self.leads[lead_id]

    def add_activity(self, lead_id, kind, note):
        lead = self.leads[lead_id]
        lead["activity_log_raw"] = (lead.get("activity_log_raw") or "") + f"\n{kind} | {note}"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-auth-token")
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15042300550")
    monkeypatch.setenv("MISSED_CALL_NOTIFY_NUMBER", "+15045559999")
    monkeypatch.setenv("MISSED_CALL_WEBHOOK_URL", ORIGIN + "/api/twilio/voice/missed-call")
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    for name in ("PHONE_MODE", "PHONE_RECORD_CALLS", "OPENAI_API_KEY",
                 "MISSED_CALL_TWIML_MODE", "PUBLIC_BACKEND_URL"):
        monkeypatch.delenv(name, raising=False)
    voice_audio.reset()
    sec.reset_state()
    yield
    voice_audio.reset()
    sec.reset_state()


def test_default_mode_is_text_first_greeting_beep_record(env):
    assert sec.phone_mode() == "text_first"
    root = ElementTree.fromstring(mcs.twiml_response())
    kids = list(root)
    assert root.find("Gather") is None
    assert kids[0].text == sec._TF_GREETING
    assert "Hang up and I'll text you" in sec._TF_GREETING
    assert kids[1].tag == "Record" and kids[1].get("playBeep") == "true"
    assert sec._TF_GREETING in sec.fixed_lines()


def test_fallback_modes_still_work(env, monkeypatch):
    monkeypatch.setenv("PHONE_MODE", "voicemail")
    assert list(ElementTree.fromstring(mcs.twiml_response()))[0].text == sec._VM_GREETING
    monkeypatch.setenv("PHONE_MODE", "secretary")
    assert list(ElementTree.fromstring(mcs.twiml_response()))[0].tag == "Gather"
    monkeypatch.setenv("PHONE_MODE", "TEXT-FIRST")
    assert sec.phone_mode() == "text_first"


def _finalize(session, caller_box, ryan_box, leads=None):
    async def load():
        return leads or []

    return asyncio.run(sec.finalize(
        session, {"CallSid": session.call_sid, "From": session.caller, "To": "+15042300550"},
        "hangup", load_leads=load, research=None, svc=None, now=NOW,
        send=lambda body: ryan_box.append(body) or "SMr",
        send_caller=lambda to, body: caller_box.append((to, body)) or "SMc",
    ))


def test_call_end_texts_caller_then_alerts_ryan_with_text_sent(env):
    session = sec.remember_call({"CallSid": "CAtf1", "From": CALLER})
    session.duration = "4"
    session.call_recording_url = "https://api.twilio.com/2010-04-01/Accounts/AC0/Recordings/RE9"
    caller, ryan = [], []
    out = _finalize(session, caller, ryan)
    assert caller == [(CALLER, sec._TF_CALLER_TEXT)]
    assert "Reply STOP to opt out." in sec._TF_CALLER_TEXT
    assert out["caller_sms"] == "SMc"
    # Unknown hang-up: the caller is texted, Ryan is not.
    assert ryan == []

    # Second call inside 24 h: still no text to the caller, and still none to Ryan.
    again = sec.remember_call({"CallSid": "CAtf2", "From": CALLER})
    caller2, ryan2 = [], []
    _finalize(again, caller2, ryan2)
    assert caller2 == []
    assert ryan2 == []


def test_skips_quinn_and_ryan(env):
    for number in ("+15047774678", "+15042644919"):
        session = sec.remember_call({"CallSid": "CA" + number[-4:], "From": number})
        caller, ryan = [], []
        _finalize(session, caller, ryan)
        assert caller == []


def _reply(journal, params, ryan, caller):
    return texts.handle_inbound(
        params, journal.all(), journal,
        alert=lambda body: ryan.append(body) or "SMa",
        reply=lambda to, body: caller.append((to, body)) or "SMf",
    )


def _texted_lead():
    sec._confirmations["5045550142"] = NOW
    return Journal([{"id": "recTF", "phone": "5045550142", "notes": "",
                     "activity_log_raw": "sms | caller confirmation SMS"}])


def test_full_reply_attaches_forwards_and_no_followup(env):
    journal = _texted_lead()
    ryan, caller = [], []
    out = _reply(journal, {
        "From": CALLER, "Body": "Tub to shower in Uptown", "MessageSid": "SM1",
        "NumMedia": "1", "MediaUrl0": "https://api.twilio.com/media/p1.jpg",
    }, ryan, caller)
    assert out["action"] == "reply" and out["followup"] is False
    assert caller == []
    assert "Job: tub-to-shower" in ryan[0] and "Area: Uptown" in ryan[0]
    assert "p1.jpg" in ryan[0]
    notes = journal.leads["recTF"]["notes"]
    assert "Tub to shower in Uptown" in notes and "Photo: https://api.twilio.com/media/p1.jpg" in notes


def test_partial_reply_gets_exactly_one_followup(env):
    journal = _texted_lead()
    ryan, caller = [], []
    _reply(journal, {"From": CALLER, "Body": "shower", "MessageSid": "SM2"}, ryan, caller)
    assert len(caller) == 1
    assert "neighborhood" in caller[0][1] and "photo" in caller[0][1].lower()
    assert "project" not in caller[0][1]
    assert sec._FOLLOWUP_MARKER in journal.leads["recTF"]["activity_log_raw"]
    # Still partial: never a second follow-up, even after memory is lost.
    sec._followups.clear()
    _reply(journal, {"From": CALLER, "Body": "ok", "MessageSid": "SM3"}, ryan, caller)
    assert len(caller) == 1
    # The second text is the same conversation, so Ryan is not texted again.
    assert len(ryan) == 1


def test_followup_wording(env):
    assert sec.followup_text(["photo"]) == "Thanks! Can you send a photo or two of the space?"
    assert sec.followup_text(["project", "area"]) == (
        "Thanks! Quick one: what's the project and what neighborhood are you in?")


def test_no_followup_for_people_we_never_texted(env):
    journal = Journal([{"id": "recX", "phone": "5045550142", "notes": "", "activity_log_raw": ""}])
    ryan, caller = [], []
    _reply(journal, {"From": CALLER, "Body": "hi", "MessageSid": "SM4"}, ryan, caller)
    assert caller == [] and len(ryan) == 1


def test_help_and_stop(env):
    journal = _texted_lead()
    ryan, caller = [], []
    out = _reply(journal, {"From": CALLER, "Body": "HELP", "MessageSid": "SM5"}, ryan, caller)
    assert out["action"] == "help"
    assert caller == [(CALLER, sec._TF_HELP_TEXT)] and ryan == []
    out = _reply(journal, {"From": CALLER, "Body": "STOP", "MessageSid": "SM6"}, ryan, caller)
    assert out["action"] == "stop" and ryan == [] and len(caller) == 1
    assert sec.caller_sms_block_reason("5045550142", [], NOW) == "opted out"
