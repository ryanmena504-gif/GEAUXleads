"""ConversationRelay AI closer: Twilio does speech and voice, we stream text.
Same guardrails as the classic path. Twilio and OpenAI are faked."""
from __future__ import annotations

import asyncio
import json
from xml.etree import ElementTree

import pytest
from twilio.request_validator import RequestValidator

from services import ai_call_service as ai
from services import relay_call as relay
from tests.unit.test_ai_calls import INBOUND_LEAD, NOW, ORIGIN, env, run  # noqa: F401


def deltas_for(*replies, chunk=7):
    """Each call streams the next reply's JSON in small pieces, like the real model."""
    queue = list(replies)

    def make(_session):
        reply = queue.pop(0)

        async def gen():
            if isinstance(reply, Exception):
                raise reply
            text = reply if isinstance(reply, str) else json.dumps(reply)
            for i in range(0, len(text), chunk):
                await asyncio.sleep(0)
                yield text[i:i + chunk]
        return gen()
    return make


class Wire:
    def __init__(self):
        self.sent = []

    async def __call__(self, msg):
        self.sent.append(msg)

    def texts(self):
        return [m for m in self.sent if m["type"] == "text"]

    def spoken(self):
        return "".join(m["token"] for m in self.texts())


def convo_for(*replies, session=None, greeted=True):
    session = session or ai.AICall(INBOUND_LEAD, "+15045550142")
    session.engine = "relay"
    session.greeted = greeted
    wire = Wire()
    convo = relay.RelayConversation(session, wire, deltas=deltas_for(*replies), now=lambda: NOW)
    return session, wire, convo


async def speak(convo, text):
    """Caller says something; the voice 'finishes speaking' each reply right away."""
    await convo.handle({"type": "prompt", "voicePrompt": text, "last": True})
    task = convo.turn_task
    while not task.done():
        await asyncio.sleep(0)
        convo.agent_off.set()
    await task
    convo.agent_off.set()


def test_relay_twiml_uses_jessica_and_does_not_greet_on_connect(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.engine = "relay"
    xml = ai.answer_twiml(session)
    root = ElementTree.fromstring(xml)
    connect = root.find("Connect")
    cr = connect.find("ConversationRelay")
    assert connect.get("action").startswith(ORIGIN + "/api/twilio/voice/ai-call/relay-done?t=")
    assert cr.get("url") == "wss://geauxleads.onrender.com/api/twilio/voice/ai-call/relay?t=" + session.token
    # No welcomeGreeting: stay quiet until they answer (or ~7s), then intro ourselves.
    assert not (cr.get("welcomeGreeting") or "").strip()
    assert cr.get("ttsProvider") == "ElevenLabs"
    # Jessica conversational, v4 Turbo, casual stability/similarity.
    assert cr.get("voice").startswith("cgSgspJ2msm6clMCkdW9-v4_turbo-")
    assert cr.get("transcriptionProvider") == "Deepgram"
    assert cr.get("interruptible") == "any" and "speaker-events" in cr.get("events")
    assert session.turns == [] and session.greeted is False


def test_voice_override_and_classic_default(env, monkeypatch):
    monkeypatch.setenv("AI_CALL_RELAY_VOICE", "abc-flash_v2_5")
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.engine = "relay"
    assert 'voice="abc-flash_v2_5"' in ai.answer_twiml(session)
    classic = ai.AICall(INBOUND_LEAD, "+15045550142")
    xml = ai.answer_twiml(classic)
    assert "<Gather" in xml and "<Say" not in xml.split("<Gather")[0]
    assert classic.greeted is False and classic.turns == []


def test_engine_setting_and_kill_switch(env, monkeypatch):
    from services import user_settings_service as us

    assert us.DEFAULTS["ai_call_voice_engine"] == "relay"
    assert us.validate_patch({"ai_call_voice_engine": "Classic"}) == {"ai_call_voice_engine": "classic"}
    with pytest.raises(ValueError):
        us.validate_patch({"ai_call_voice_engine": "robot"})

    class Store:
        def __init__(self, value):
            self.value = value

        async def get(self):
            return {"ai_call_speech_wait": "2", "ai_call_voice_engine": self.value}

    monkeypatch.setattr(us, "get_user_settings_service", lambda: Store("relay"))
    assert run(ai.current_call_settings()) == ("2", "relay")
    monkeypatch.setattr(us, "get_user_settings_service", lambda: Store(None))
    assert run(ai.current_call_settings())[1] == "relay"
    monkeypatch.setattr(us, "get_user_settings_service", lambda: Store("classic"))
    assert run(ai.current_call_settings())[1] == "classic"
    monkeypatch.setattr(us, "get_user_settings_service", lambda: Store("relay"))
    monkeypatch.setenv("AI_CALLS_RELAY", "off")
    assert run(ai.current_call_settings())[1] == "classic"


def test_ask_streams_sentences_before_the_model_finishes(env):
    session, wire, convo = convo_for(
        {"action": "ask", "job_type": "tub_to_shower", "say": "Love that. How big is the bathroom? Roughly?"})

    async def go():
        await speak(convo, "I want to turn my tub into a shower")
    run(go())
    texts = wire.texts()
    assert texts[0] == {"type": "text", "token": "Love that. ", "last": False, "interruptible": True}
    assert len(texts) >= 2 and texts[-1]["last"] is True
    assert all(not t["last"] for t in texts[:-1])
    assert "Love that." in wire.spoken() and "Roughly?" in wire.spoken()
    assert session.job_type == "tub_to_shower"
    assert session.turns[-1] == {"role": "assistant", "text": wire.spoken().strip()}
    assert session.turns[-2]["role"] == "user"


def test_model_money_never_spoken(env):
    session, wire, convo = convo_for(
        {"action": "ask", "say": "Great question. Most run about $2,500 installed. Want a visit?"})
    run(speak(convo, "how much is it usually"))
    assert "$" not in wire.spoken() and "2,500" not in wire.spoken()
    assert "Great question." in wire.spoken()


def test_quote_is_a_code_line(env):
    session, wire, convo = convo_for({"action": "quote", "job_type": "tub_to_shower", "say": "$1 only!"})
    run(speak(convo, "what would a tub to shower cost"))
    said = wire.spoken()
    assert "$1 only" not in said and "$" not in said and "3,000" not in said
    assert "few-thousand range" in said and "walkthrough" in said.lower()
    assert wire.texts()[-1]["last"] is True


def test_license_slip_replaced_by_truth_line(env):
    session, wire, convo = convo_for({"action": "ask", "say": "Yes, Ryan is fully licensed in New Orleans. Anything else?"})
    run(speak(convo, "are you licensed"))
    assert ai._LICENSE_LINE in wire.spoken()
    assert "fully licensed" not in wire.spoken()


def test_admits_ai_when_asked(env):
    session, wire, convo = convo_for({"action": "ask", "say": "Ha, good one. So, about that shower?"})
    run(speak(convo, "wait am I talking to a robot"))
    assert wire.spoken().startswith(ai._AI_LINE)


def test_ai_denial_replaced(env):
    session, wire, convo = convo_for({"action": "ask", "say": "No, I'm a real person. So, the shower?"})
    run(speak(convo, "tell me about the shower"))
    assert "real person" not in wire.spoken() and ai._AI_LINE in wire.spoken()


def test_optout_ends_the_call(env):
    session, wire, convo = convo_for({"action": "optout", "say": "ok"})
    run(speak(convo, "stop calling me"))
    assert wire.sent[-1]["type"] == "end"
    assert session.outcome.startswith("opted out") or "opt" in session.outcome


def test_model_failure_asks_to_repeat_then_hands_to_ryan(env):
    session, wire, convo = convo_for(RuntimeError("boom"), RuntimeError("boom"),
                                     RuntimeError("boom"), RuntimeError("boom"))
    async def go():
        await speak(convo, "hello")
        assert wire.texts()[-1]["token"] == ai._REPEAT_LINE
        await speak(convo, "hello?")
    run(go())
    assert ai._FALLBACK_LINE in wire.spoken() and wire.sent[-1]["type"] == "end"


def test_retry_after_one_model_failure(env):
    session, wire, convo = convo_for(RuntimeError("slow"), {"action": "ask", "say": "Sure thing. Which room?"})
    run(speak(convo, "I need some work done"))
    assert "Which room?" in wire.spoken()


def test_interrupt_cancels_and_records_what_was_heard(env):
    session, wire, convo = convo_for({"action": "ask", "say": "Okay. Tell me more about it."})

    async def go():
        await speak(convo, "shower")
        await convo.handle({"type": "interrupt", "utteranceUntilInterrupt": "Okay. Tell me",
                            "durationUntilInterruptMs": 900})
    run(go())
    assert session.turns[-1]["text"] == "Okay. Tell me [interrupted]"



def test_opening_line_is_short_name_check(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    line = ai.opening_line(session)
    assert line == "Hi, is this Jane? This is Ryan's assistant with The Shirtless Handyman."
    assert "reached out" not in line and "quick minute" not in line
    assert ai.opening_line(session, soft=True) == "Hi, is this Jane?"


def test_does_not_greet_on_short_silence(env):
    session, wire, convo = convo_for(greeted=False)

    async def go():
        await convo.handle({"type": "setup", "callSid": "CA1"})
        await asyncio.sleep(0.05)
    run(go())
    assert session.greeted is False and wire.texts() == []


def test_soft_name_check_only_after_long_silence(env, monkeypatch):
    monkeypatch.setattr(relay, "GREET_WAIT", 0.02)
    session, wire, convo = convo_for(greeted=False)

    async def go():
        await convo.handle({"type": "setup", "callSid": "CA1"})
        assert wire.texts() == [] and session.greeted is False
        await asyncio.sleep(0.08)
        convo.agent_off.set()
    run(go())
    assert session.greeted is True
    assert wire.spoken() == "Hi, is this Jane?"
    assert "Shirtless Handyman" not in wire.spoken()
    assert all(m["type"] != "end" for m in wire.sent)


def test_any_first_words_get_the_intro_after_the_utterance_ends(env, monkeypatch):
    monkeypatch.setattr(relay, "GREET_WAIT", 5)
    for first in ("Yeah?", "This is Mike", "Hello"):
        session, wire, convo = convo_for({"action": "ask", "say": "Should not be said yet."}, greeted=False)

        async def go(text=first):
            await convo.handle({"type": "setup", "callSid": "CA1"})
            await convo.handle({"type": "prompt", "voicePrompt": text, "last": False})
            assert wire.texts() == [] and session.greeted is False  # still talking; don't speak over them
            await convo.handle({"type": "prompt", "voicePrompt": text, "last": True})
            if convo.turn_task is not None:
                await convo.turn_task
            convo.agent_off.set()
        run(go())
        assert "Should not be said" not in wire.spoken()
        assert wire.spoken() == "Hi, is this Jane? This is Ryan's assistant with The Shirtless Handyman."
        assert session.user_turns == 1
        assert session.turns[0]["text"] == first
        assert session.greeted is True


def test_talking_cancels_the_silence_fallback(env, monkeypatch):
    monkeypatch.setattr(relay, "GREET_WAIT", 0.02)
    session, wire, convo = convo_for(greeted=False)

    async def go():
        await convo.handle({"type": "setup", "callSid": "CA1"})
        await convo.handle({"type": "info", "name": "clientSpeaking", "value": "on"})
        await asyncio.sleep(0.08)  # would have soft-greeted if we had not cancelled
        assert session.greeted is False and wire.texts() == []
    run(go())


def test_silence_ends_politely(env, monkeypatch):
    monkeypatch.setattr(relay, "GREET_WAIT", 0.01)
    monkeypatch.setattr(relay, "SILENCE_SECONDS", 0.01)
    session, wire, convo = convo_for(greeted=False)

    async def go():
        await convo.handle({"type": "setup", "callSid": "CA1"})
        for _ in range(20):
            await asyncio.sleep(0.01)
            if session.greeted:
                break
        convo.agent_off.set()
        await convo.handle({"type": "info", "name": "agentSpeaking", "value": "on"})
        await convo.handle({"type": "info", "name": "agentSpeaking", "value": "off"})
        for _ in range(40):
            await asyncio.sleep(0.01)
            convo.agent_off.set()
            if any(m.get("type") == "end" for m in wire.sent):
                break
    run(go())
    assert wire.spoken().startswith("Hi, is this Jane?")
    assert ai._SILENT_LINE in wire.spoken() and wire.sent[-1]["type"] == "end"
    assert session.outcome == "no response"


def test_timing_log(env, caplog):
    import logging
    session, wire, convo = convo_for({"action": "ask", "say": "Got it. Which room?"})

    async def go():
        await convo.handle({"type": "info", "name": "clientSpeaking", "value": "off"})
        await convo.handle({"type": "prompt", "voicePrompt": "kitchen", "last": True})
        await convo.turn_task
        await convo.handle({"type": "info", "name": "agentSpeaking", "value": "on"})
    with caplog.at_level(logging.INFO, logger="bloodhound.ai_relay"):
        run(go())
    msgs = [r.getMessage() for r in caplog.records if "AI relay turn timing" in r.getMessage()]
    assert msgs and "first_token_ms=" in msgs[-1] and "speech_end_to_audio_ms=" in msgs[-1]
    assert "first_audio_ms=" in msgs[-1]


def test_say_reader_handles_escapes_and_partial_json():
    reader = relay._SayReader()
    buf = '{"action":"ask","say":"He said \\"hi\\". Next'
    assert reader.sentences(buf) == ['He said "hi".']
    assert reader.sentences(buf + ' part? More') == ["Next part?"]
    assert reader.sentences(buf + ' part? More."}') == ["More."]


def test_done_falls_back_to_classic_when_relay_never_started(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.engine = "relay"
    ai.answer_twiml(session)
    xml = relay.done_twiml(session, {"SessionStatus": "failed", "ErrorCode": "64101"})
    assert "<Gather" in xml and session.engine == "classic"
    # Classic fallback also waits to greet; nothing has been spoken yet.
    assert sum(1 for t in session.turns if t["role"] == "assistant") == 0
    session2 = ai.AICall(INBOUND_LEAD, "+15045550142")
    session2.relay_connected = True
    assert "<Hangup/>" in relay.done_twiml(session2, {"SessionStatus": "ended"})


def _client():
    from fastapi.testclient import TestClient
    import server
    return TestClient(server.app)


def test_websocket_rejects_unsigned_and_accepts_signed(env):
    from starlette.websockets import WebSocketDisconnect

    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.engine = "relay"
    ai._keep(session)
    client = _client()
    path = f"/api/twilio/voice/ai-call/relay?t={session.token}"
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(path, headers={"X-Twilio-Signature": "nope"}) as ws:
            ws.receive_json()
    sig = RequestValidator("test-auth-token").compute_signature(
        "wss://geauxleads.onrender.com" + path, {})
    with client.websocket_connect(path, headers={"X-Twilio-Signature": sig}) as ws:
        ws.send_json({"type": "setup", "callSid": "CA123"})
    assert session.relay_connected


def test_relay_done_route_is_signed(env):
    from services.access_control import is_twilio_signed_path
    assert is_twilio_signed_path("/api/twilio/voice/ai-call/relay-done")
    resp = _client().post("/api/twilio/voice/ai-call/relay-done?t=x", data={"SessionStatus": "ended"})
    assert resp.status_code == 403
