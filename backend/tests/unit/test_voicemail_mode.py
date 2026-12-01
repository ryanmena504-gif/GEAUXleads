"""Voicemail mode (default): greeting, beep, record, text-back. No AI.
Twilio, OpenAI and Airtable are faked."""
from __future__ import annotations

import asyncio
from datetime import datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest

from services import missed_call_service as mcs
from services import phone_secretary_service as sec
from services import voice_audio

ORIGIN = "https://geauxleads.onrender.com"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("America/Chicago"))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-auth-token")
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15042300550")
    monkeypatch.setenv("MISSED_CALL_NOTIFY_NUMBER", "+15045559999")
    monkeypatch.setenv("MISSED_CALL_WEBHOOK_URL", ORIGIN + "/api/twilio/voice/missed-call")
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    monkeypatch.delenv("PHONE_MODE", raising=False)
    monkeypatch.delenv("PHONE_RECORD_CALLS", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("MISSED_CALL_TWIML_MODE", raising=False)
    monkeypatch.delenv("PUBLIC_BACKEND_URL", raising=False)
    voice_audio.reset()
    sec.reset_state()
    yield
    voice_audio.reset()
    sec.reset_state()


def test_default_is_voicemail_greeting_then_beep_no_gather(env):
    assert sec.phone_mode() == "voicemail"
    root = ElementTree.fromstring(mcs.twiml_response())
    kids = list(root)
    assert root.find("Gather") is None
    assert kids[0].tag == "Say" and kids[0].text == sec._VM_GREETING
    assert "hang up and we'll text you" in sec._VM_GREETING
    assert "this is Ryan" not in sec._VM_GREETING.lower()
    assert kids[1].tag == "Record" and kids[1].get("playBeep") == "true"
    assert kids[1].get("action", "").endswith("/api/twilio/voice/missed-call/recording")


def test_voicemail_greeting_plays_cached_audio(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    async def fake(text):
        return b"ID3" + b"\x00" * 400

    monkeypatch.setattr(voice_audio, "_synthesize", fake)
    asyncio.run(sec.warm_audio())
    root = ElementTree.fromstring(mcs.twiml_response())
    assert list(root)[0].tag == "Play"
    assert root.find("Say") is None and root.find("Gather") is None


def test_secretary_mode_flag_brings_the_ai_back(env, monkeypatch):
    monkeypatch.setenv("PHONE_MODE", "secretary")
    root = ElementTree.fromstring(mcs.twiml_response())
    assert list(root)[0].tag == "Gather"


def test_caller_text_and_alert_carry_call_recording(env):
    session = sec.remember_call({"CallSid": "CA-vm1", "From": "+15045550142"})
    session.call_recording_url = "https://api.twilio.com/2010-04-01/Accounts/AC0/Recordings/RE1"
    session.duration = "3"
    assert sec.caller_body(session) == sec._VM_CALLER_TEXT
    detail = sec.ryan_detail(session)
    assert "Hung up before speaking" in detail and "RE1" in detail

    sent, caller = [], []

    async def leads():
        return []

    out = asyncio.run(sec.finalize(
        session, {"CallSid": "CA-vm1", "From": "+15045550142", "To": "+15042300550"},
        "hangup", load_leads=leads, research=None, svc=None, now=NOW,
        send=lambda body: sent.append(body) or "SMr",
        send_caller=lambda to, body: caller.append((to, body)) or "SMc",
    ))
    assert caller == [("+15045550142", sec._VM_CALLER_TEXT)]
    assert sent and "RE1" in sent[0]
    assert out["caller_sms"] == "SMc"


def test_start_call_recording_retries_until_call_is_live(env, monkeypatch):
    sec.remember_call({"CallSid": "CA-rec", "From": "+15045550142"})
    tries = []

    class _Rec:
        sid = "RE" + "1" * 32
        account_sid = "AC" + "0" * 32

    class _Recs:
        def create(self, **kwargs):
            tries.append(kwargs)
            if len(tries) < 2:
                raise RuntimeError("call not in progress")
            return _Rec()

    class _Call:
        recordings = _Recs()

    class _Client:
        def calls(self, sid):
            return _Call()

    monkeypatch.setattr("services.outbound_contact.twilio_client", lambda: _Client())
    url = sec.start_call_recording("CA-rec", pause=0)
    assert url.endswith("/Recordings/" + _Rec.sid)
    assert len(tries) == 2
    assert sec.get_session("CA-rec").call_recording_url == url


def test_record_calls_flag(env, monkeypatch):
    assert sec.record_calls() is True
    monkeypatch.setenv("PHONE_RECORD_CALLS", "off")
    assert sec.record_calls() is False
