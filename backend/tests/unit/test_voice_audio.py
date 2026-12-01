"""Secretary audio: cached human-sounding lines play at once, <Say> is the
fallback, and a slow TTS never holds the call. OpenAI is faked."""
from __future__ import annotations

import asyncio
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from services import missed_call_service as mcs
from services import phone_secretary_service as sec
from services import voice_audio

ORIGIN = "https://geauxleads.onrender.com"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-auth-token")
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15042300550")
    monkeypatch.setenv("MISSED_CALL_NOTIFY_NUMBER", "+15045559999")
    monkeypatch.setenv("MISSED_CALL_WEBHOOK_URL", ORIGIN + "/api/twilio/voice/missed-call")
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("PHONE_TTS", raising=False)
    monkeypatch.delenv("PHONE_TTS_REPLY_TIMEOUT", raising=False)
    monkeypatch.delenv("PUBLIC_BACKEND_URL", raising=False)
    monkeypatch.delenv("MISSED_CALL_GREETING", raising=False)
    monkeypatch.delenv("MISSED_CALL_TWIML_MODE", raising=False)
    monkeypatch.setenv("PHONE_MODE", "secretary")
    monkeypatch.setenv("PHONE_RECORD_CALLS", "off")
    voice_audio.reset()
    sec.reset_state()
    calls = []

    async def fake_synth(text):
        calls.append(text)
        return b"ID3" + b"\x00" * 400

    monkeypatch.setattr(voice_audio, "_synthesize", fake_synth)
    yield calls
    voice_audio.reset()
    sec.reset_state()


def test_opening_falls_back_to_say_until_audio_is_cached(env):
    root = ElementTree.fromstring(mcs.twiml_response())
    say = root.find("Gather/Say")
    assert say is not None and say.text == mcs.DEFAULT_GREETING
    assert say.get("voice") == mcs.DEFAULT_VOICE
    assert root.find("Gather/Play") is None


def test_prerendered_greeting_plays_inside_the_gather(env):
    ready = asyncio.run(sec.warm_audio())
    assert ready == len(set(" ".join(x.split()) for x in sec.fixed_lines()))
    root = ElementTree.fromstring(mcs.twiml_response())
    gather = root.find("Gather")
    assert gather is not None and gather.get("bargeIn") == "true"
    play = gather.find("Play")
    assert play is not None and gather.find("Say") is None
    assert play.text.startswith(ORIGIN + "/api/twilio/voice/audio/")
    assert play.text.endswith(".mp3")
    # The voicemail prompt and goodbye are cached too: no <Say> at all.
    assert root.find("Say") is None
    assert root.find("Record") is not None


def test_turn_reply_uses_say_by_default_no_tts_wait(env):
    async def model(session):
        return {"say": "Hey Jane, what part of town is the shower in?", "next": "ask"}

    params = {"CallSid": "CA-def", "From": "+15045550142",
              "SpeechResult": "Hi this is Jane, I need a shower redone"}
    twiml, _ = asyncio.run(sec.handle_turn(params, ask=model))
    gather = ElementTree.fromstring(twiml).find("Gather")
    assert gather.find("Say") is not None and gather.find("Play") is None
    assert env == []


def test_turn_renders_reply_in_same_voice_when_fast(env, monkeypatch):
    monkeypatch.setenv("PHONE_TTS_REPLY_TIMEOUT", "1.2")

    async def model(session):
        return {"say": "Hey Jane, what part of town is the shower in?", "next": "ask"}

    params = {"CallSid": "CA-tts", "From": "+15045550142",
              "SpeechResult": "Hi this is Jane, I need a shower redone"}
    twiml, reason = asyncio.run(sec.handle_turn(params, ask=model))
    assert reason is None
    gather = ElementTree.fromstring(twiml).find("Gather")
    assert gather.find("Play") is not None
    assert "Hey Jane, what part of town is the shower in?" in env


def test_slow_tts_falls_back_to_say(env, monkeypatch):
    async def slow(text):
        await asyncio.sleep(1)
        return b"ID3" + b"\x00" * 400

    monkeypatch.setattr(voice_audio, "_synthesize", slow)
    monkeypatch.setenv("PHONE_TTS_REPLY_TIMEOUT", "0.05")

    async def model(session):
        return {"say": "Got it, what's a good time to call back?", "next": "ask"}

    params = {"CallSid": "CA-slow", "From": "+15045550142", "SpeechResult": "Shower job"}
    twiml, _ = asyncio.run(sec.handle_turn(params, ask=model))
    gather = ElementTree.fromstring(twiml).find("Gather")
    assert gather.find("Say") is not None and gather.find("Play") is None


def test_tts_off_or_no_key_means_say(env, monkeypatch):
    asyncio.run(sec.warm_audio())
    monkeypatch.setenv("PHONE_TTS", "off")
    assert ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say") is not None
    monkeypatch.delenv("PHONE_TTS")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say") is not None


def test_tts_failure_never_raises(env, monkeypatch):
    async def boom(text):
        raise RuntimeError("down")

    monkeypatch.setattr(voice_audio, "_synthesize", boom)
    assert asyncio.run(sec.warm_audio()) == 0
    assert asyncio.run(voice_audio.render_within("hello")) is False
    assert ElementTree.fromstring(mcs.twiml_response()).find("Gather/Say") is not None


def test_audio_route_is_public_and_only_serves_known_keys(env, monkeypatch):
    from server import app

    with TestClient(app) as client:
        asyncio.run(sec.warm_audio())
        url = voice_audio.audio_url(sec.fixed_lines()[0])
        path = url[len(ORIGIN):]
        ok = client.get(path)
        assert ok.status_code == 200
        assert ok.headers["content-type"] == "audio/mpeg"
        assert ok.content.startswith(b"ID3")
        assert client.get("/api/twilio/voice/audio/" + "0" * 32 + ".mp3").status_code == 404
        assert client.get("/api/twilio/voice/audio/..%2Fserver.py").status_code == 404
        # Everything else under /api still needs the password.
        assert client.get("/api/twilio/missed-call/status").status_code == 401
