"""AI closer over Twilio ConversationRelay: Twilio does speech-to-text (Deepgram),
turn detection, interruptions and the voice (ElevenLabs). We get the caller's words
as text over a websocket and stream the reply back as text.

Why: on the classic <Gather> path most of the pause was Twilio finishing speech
recognition before it even called us, which no server change could touch.

Same brain, same guardrails as ai_call_service.py (it owns the price book, the
decisions, the wrap-up texts and the Airtable logging):
  * Only code-written lines talk about price, and even those are a vague ballpark
    (never an exact figure or a per-square-foot rate) that steers to a walkthrough.
    The model's own words are streamed only on plain "ask" turns, one sentence at a
    time, and any sentence with a dollar figure, a licensing slip or an identity
    slip is never sent.
  * Asked if it's a robot: the code's AI line goes out first.
  * Opt-out, walkthrough, close, deposit texts: unchanged (decide() and finalize()).

Kill switch: AI_CALLS_RELAY=off sends every call down the classic <Gather> path.
Setting: Settings > AI call voice engine (ai_call_voice_engine: relay | classic).
If ConversationRelay fails to start (for example the AI/ML addendum isn't accepted
yet, or a voice is rejected), the <Connect> action callback falls back to the
classic path on the same call.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple
from urllib.parse import urlencode
from xml.sax.saxutils import escape

from services import ai_call_service as ai

log = logging.getLogger("bloodhound.ai_relay")

ENGINE_RELAY = "relay"
ENGINE_CLASSIC = "classic"
# ElevenLabs "Jessica" (conversational American female) on v4 Turbo, with a slightly
# lower stability so the delivery stays casual, not read-aloud. Rachel (narration)
# sounded computer-generated on the first live call. Override with AI_CALL_RELAY_VOICE.
# Format: VOICE_ID-v4_turbo-stability_similarity  (Twilio ConversationRelay).
DEFAULT_VOICE = "cgSgspJ2msm6clMCkdW9-v4_turbo-0.35_0.75"
DEFAULT_STT_MODEL = "flux"  # Deepgram Flux: its own fast end-of-turn detection
SILENCE_SECONDS = 8.0
GREET_WAIT = 7.0  # seconds of silence after pickup before a soft name-check, if they never speak
_SENTINEL = "\u2063SAY\u2063"
# Actions whose spoken line depends on the model's full sentence: wait for it.
_WAIT_FOR_SAY = frozenset({"visit", "human", "decline", "callback", "goodbye"})
_SENTENCE_END = re.compile(r'(?<=[.!?])\s+')


def relay_allowed() -> bool:
    return ai._env("AI_CALLS_RELAY", "on").lower() not in {"off", "0", "false", "no"}


def normalize_engine(value: Any) -> str:
    text = str(value or "").strip().lower()
    return ENGINE_CLASSIC if text == ENGINE_CLASSIC else ENGINE_RELAY


def voice() -> str:
    return ai._env("AI_CALL_RELAY_VOICE", DEFAULT_VOICE) or DEFAULT_VOICE


def stt_model() -> str:
    return ai._env("AI_CALL_RELAY_STT_MODEL", DEFAULT_STT_MODEL) or DEFAULT_STT_MODEL


def _attr(value: str) -> str:
    return escape(str(value), {'"': "&quot;", "'": "&apos;"})


def ws_url(session: "ai.AICall") -> str:
    """wss:// URL of the relay socket for this call. Empty when no public URL is set."""
    from services.outbound_contact import public_url

    url = public_url("/api/twilio/voice/ai-call/relay", urlencode({"t": session.token}))
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    return ""


def answer_twiml(session: "ai.AICall") -> str:
    """Connect the socket only. The greeting waits for a hello or a short silence."""
    socket = ws_url(session)
    if not socket:
        session.engine = ENGINE_CLASSIC
        return ai.answer_twiml(session)
    action = ai._url("relay-done", session)
    relay = (
        f'<ConversationRelay url="{_attr(socket)}" language="en-US" '
        f'ttsProvider="ElevenLabs" voice="{_attr(voice())}" elevenlabsTextNormalization="on" '
        f'transcriptionProvider="Deepgram" speechModel="{_attr(stt_model())}" '
        'interruptible="any" ignoreBackchannel="true" events="speaker-events" '
        f'hints="{_attr(ai._HINTS)}" />'
    )
    return ai._response(f'<Connect action="{_attr(action)}">{relay}</Connect>')


def done_twiml(session: Optional["ai.AICall"], params: Dict[str, str]) -> str:
    """<Connect> ended. A relay that never got going falls back to the classic path."""
    if session is None:
        return ai._response("<Hangup/>")
    status = str(params.get("SessionStatus") or "").lower()
    error = str(params.get("ErrorCode") or params.get("ErrorMessage") or "")
    if status != "ended" and not session.relay_connected and session.user_turns == 0:
        log.warning("ConversationRelay did not start (status=%s error=%s); classic path", status or "-", error or "-")
        session.engine = ENGINE_CLASSIC
        session.turns = []
        return ai.answer_twiml(session)
    if status not in {"ended", "completed", ""}:
        log.warning("ConversationRelay ended early: status=%s error=%s", status, error or "-")
    return ai._response("<Hangup/>")


# ---------------------------------------------------------------- sentence guard
def safe_sentence(sentence: str) -> Tuple[str, bool]:
    """(what may be spoken, keep_streaming). Code lines replace any slip; money stops."""
    text = " ".join(str(sentence or "").split())
    if not text:
        return "", True
    if ai._LICENSE_LIE.search(text):
        return ai._LICENSE_LINE, False
    if ai._CLAIMS_RYAN.search(text) or ai._DENIES_AI.search(text):
        return ai._AI_LINE, False
    if ai._MONEY.search(text):
        return "", False
    return text, True


class _SayReader:
    """Pulls complete sentences of the JSON "say" string out of a growing buffer."""

    def __init__(self) -> None:
        self.start: Optional[int] = None
        self.done = False
        self.taken = 0  # characters of decoded say already handed out

    def _decoded(self, buf: str) -> Tuple[str, bool]:
        if self.start is None:
            match = re.search(r'"say"\s*:\s*"', buf)
            if not match:
                return "", False
            self.start = match.end()
        raw = buf[self.start:]
        out, i, closed = [], 0, False
        while i < len(raw):
            ch = raw[i]
            if ch == "\\":
                if i + 1 >= len(raw):
                    break
                nxt = raw[i + 1]
                if nxt == "u":
                    if i + 6 > len(raw):
                        break
                    try:
                        out.append(chr(int(raw[i + 2:i + 6], 16)))
                    except ValueError:
                        pass
                    i += 6
                    continue
                out.append({"n": " ", "t": " ", '"': '"', "\\": "\\", "/": "/"}.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                closed = True
                break
            out.append(ch)
            i += 1
        return "".join(out), closed

    def sentences(self, buf: str, final: bool = False) -> list:
        """Complete sentences not handed out yet. At the end of the string, the rest too."""
        text, closed = self._decoded(buf)
        fresh = text[self.taken:]
        if closed or final:
            self.done = True
            self.taken = len(text)
            chunk = fresh
        else:
            cut = 0
            for match in re.finditer(r"[.!?]+\s+", fresh):
                cut = match.end()
            if not cut:
                return []
            self.taken += cut
            chunk = fresh[:cut]
        return [p.strip() for p in _SENTENCE_END.split(chunk) if p.strip()]


# ---------------------------------------------------------------- one conversation
Sender = Callable[[Dict[str, Any]], Awaitable[None]]
Deltas = Callable[["ai.AICall"], Any]


class RelayConversation:
    def __init__(self, session: "ai.AICall", send: Sender, deltas: Optional[Deltas] = None,
                 now: Optional[Callable[[], datetime]] = None) -> None:
        self.session = session
        self.send_json = send
        self.deltas = deltas or self._openai_deltas
        self.now = now or (lambda: datetime.now(ai.CHICAGO))
        self.turn_task: Optional[asyncio.Task] = None
        self.silence_task: Optional[asyncio.Task] = None
        self.greet_task: Optional[asyncio.Task] = None
        self.agent_off = asyncio.Event()
        self.agent_off.set()
        self.ending = False
        self.marks: Dict[str, float] = {}
        self.client_off_at: Optional[float] = None

    # -- inbound ---------------------------------------------------------
    async def handle(self, message: Dict[str, Any]) -> None:
        kind = str(message.get("type") or "")
        if kind == "setup":
            self.session.relay_connected = True
            self.session.sid = self.session.sid or str(message.get("callSid") or "")
            if not self.session.greeted and self.session.outcome != "voicemail":
                self._arm_greet()
            else:
                self._arm_silence()
        elif kind == "info":
            self._on_info(str(message.get("name") or ""), str(message.get("value") or ""))
        elif kind == "prompt":
            if message.get("last") is False:
                return
            self._cancel_silence()
            self._cancel_greet()
            text = " ".join(str(message.get("voicePrompt") or "").split())
            if not text or self.ending:
                return
            await self._cancel_turn()
            if not self.session.greeted:
                self.turn_task = asyncio.ensure_future(self._first_utterance(text))
            else:
                self.turn_task = asyncio.ensure_future(self.turn(text))
        elif kind == "interrupt":
            self._cancel_silence()
            await self._cancel_turn()
            heard = " ".join(str(message.get("utteranceUntilInterrupt") or "").split())
            last = self.session.turns[-1] if self.session.turns else None
            if heard and last and last.get("role") == "assistant":
                last["text"] = heard + " [interrupted]"
        elif kind == "error":
            log.warning("ConversationRelay error: %s", str(message.get("description") or "")[:200])

    def _on_info(self, name: str, value: str) -> None:
        now = time.monotonic()
        if name == "clientSpeaking":
            if value == "on":
                self._cancel_silence()
                self._cancel_greet()  # never talk over them; wait until their utterance ends
            else:
                self.client_off_at = now
                if not self.session.greeted and not self.ending:
                    self._arm_greet()  # restart the 7s fallback only if a prompt never arrives
        elif name == "agentSpeaking":
            if value == "on":
                self.agent_off.clear()
                if "prompt" in self.marks and "audio" not in self.marks:
                    self.marks["audio"] = now
                    self._log_timing()
            else:
                self.agent_off.set()
                if not self.ending:
                    self._arm_silence()

    # -- one turn --------------------------------------------------------
    async def turn(self, text: str) -> None:
        session = self.session
        when = self.now()
        self.marks = {"prompt": time.monotonic()}
        if self.client_off_at is not None:
            self.marks["speech_end"] = self.client_off_at
            self.client_off_at = None
        ai._hear(session, text)
        spoken, nxt = await self._think_and_speak(when)
        session.turns.append({"role": "assistant", "text": spoken[:500]})
        if "audio" not in self.marks:
            self._log_timing(pending_audio=True)
        if nxt == "end":
            await self._finish()
        else:
            self._arm_silence(after_speech=spoken)

    async def _think_and_speak(self, when: datetime) -> Tuple[str, str]:
        session = self.session
        for attempt in (1, 2):
            buf, head, sent_any = "", None, False
            reader = _SayReader()
            deltas = self.deltas(session)
            try:
                first = ai._env("AI_CALL_MODEL_TIMEOUT", "3.5")
                try:
                    budget = max(1.0, min(float(first), 6.0))
                except ValueError:
                    budget = 3.5
                iterator = deltas.__aiter__()
                plan: Optional[Tuple[str, str, str]] = None  # prefix, suffix, nxt
                spoken = []
                keep = True
                while True:
                    try:
                        piece = await asyncio.wait_for(iterator.__anext__(), budget if not buf else 3.0)
                    except StopAsyncIteration:
                        break
                    if not buf:
                        self.marks.setdefault("token", time.monotonic())
                    buf += piece
                    if head is None:
                        head = ai._early_decision(buf)
                        if head is None and re.search(r'"say"\s*:', buf):
                            head = self._head_any(buf)
                        if head is None:
                            continue
                        action = str(head.get("action") or "ask").lower()
                        if action in ai._NO_SAY_ACTIONS:
                            say, nxt = ai.decide(session, head, when)
                            await self._say(say, last=True)
                            return say, nxt
                        if action not in _WAIT_FOR_SAY:
                            plan = self._probe(head, when)
                            if plan is None:
                                continue
                            prefix = plan[0]
                            if prefix.strip():
                                await self._say(prefix.strip() + " ", last=False)
                                spoken.append(prefix.strip())
                                sent_any = True
                    if plan is not None and keep:
                        keep = await self._speak_sentences(reader.sentences(buf), spoken)
                        sent_any = sent_any or bool(spoken)
                if plan is not None:
                    if keep:
                        await self._speak_sentences(reader.sentences(buf, final=True), spoken)
                    tail = plan[1].strip()
                    if not tail and not spoken:
                        tail = "Got it. Tell me a little more about the space?"
                    await self._say(tail or " ", last=True)
                    if tail:
                        spoken.append(tail)
                    return " ".join(spoken), plan[2]
                decision = ai._parse_decision(buf)
                say, nxt = ai.decide(session, decision, when)
                await self._say(say, last=True)
                return say, nxt
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - timeout, API error, bad JSON
                log.warning("Relay model failed (try %s): %s", attempt, type(exc).__name__)
                if sent_any:
                    await self._say(" ", last=True)
                    return "", "ask"
            finally:
                try:
                    await deltas.aclose()
                except Exception:  # noqa: BLE001
                    pass
        say, nxt = ai.decide(session, None, when)
        await self._say(say, last=True)
        return say, nxt

    @staticmethod
    def _head_any(buf: str) -> Optional[Dict[str, Any]]:
        match = re.search(r'"say"\s*:', buf)
        if not match:
            return None
        try:
            parsed = json.loads(buf[: match.start()].rstrip().rstrip(",") + "}")
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _probe(self, head: Dict[str, Any], when: datetime) -> Optional[Tuple[str, str, str]]:
        """Would decide() speak the model's own sentence verbatim? Dry run on a copy,
        then commit on the real session with the same input."""
        probe = copy.copy(self.session)
        probe.turns = list(self.session.turns)
        decision = dict(head, say=_SENTINEL)
        say, nxt = ai.decide(probe, decision, when)
        if nxt != "ask" or _SENTINEL not in say:
            return None
        ai.decide(self.session, decision, when)
        prefix, suffix = say.split(_SENTINEL, 1)
        return prefix, suffix, nxt

    async def _speak_sentences(self, sentences: list, spoken: list) -> bool:
        """Send each guarded sentence the moment it is complete. False = stop the model's text."""
        for sentence in sentences:
            line, keep = safe_sentence(sentence)
            if line:
                await self._say(line + " ", last=False)
                spoken.append(line)
            if not keep:
                return False
        return True

    async def _say(self, token: str, *, last: bool) -> None:
        self.marks.setdefault("text", time.monotonic())
        await self.send_json({"type": "text", "token": token, "last": last, "interruptible": True})
        if last:
            self.agent_off.clear()

    async def _finish(self) -> None:
        self.ending = True
        try:
            await asyncio.wait_for(self.agent_off.wait(), 20.0)
        except asyncio.TimeoutError:
            pass
        await self.send_json({"type": "end", "handoffData": json.dumps({"outcome": self.session.outcome})})

    async def _first_utterance(self, text: str) -> None:
        """They answered with any first words. After that utterance ended, give the short intro only."""
        if self.session.outcome == "voicemail":
            return
        ai._hear(self.session, text)
        await self._deliver_greeting(soft=False)

    async def _deliver_greeting(self, *, soft: bool = False) -> None:
        if self.session.outcome == "voicemail":
            return
        line = ai.mark_greeted(self.session, soft=soft)
        if not line:
            return
        await self._say(line, last=True)

    def _arm_greet(self) -> None:
        self._cancel_greet()
        self.greet_task = asyncio.ensure_future(self._greet_watch())

    def _cancel_greet(self) -> None:
        if self.greet_task is not None and not self.greet_task.done():
            self.greet_task.cancel()
        self.greet_task = None

    async def _greet_watch(self) -> None:
        try:
            await asyncio.sleep(GREET_WAIT)
        except asyncio.CancelledError:
            return
        if self.ending or self.session.greeted or self.session.outcome == "voicemail":
            return
        if self.turn_task is not None and not self.turn_task.done():
            return
        await self._deliver_greeting(soft=True)

    # -- silence ---------------------------------------------------------
    def _arm_silence(self, after_speech: str = "") -> None:
        self._cancel_silence()
        self.silence_task = asyncio.ensure_future(self._silence_watch())

    def _cancel_silence(self) -> None:
        if self.silence_task is not None and not self.silence_task.done():
            self.silence_task.cancel()
        self.silence_task = None

    async def _silence_watch(self) -> None:
        try:
            await asyncio.wait_for(self.agent_off.wait(), 30.0)
            await asyncio.sleep(SILENCE_SECONDS)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            return
        if self.ending or (self.turn_task is not None and not self.turn_task.done()):
            return
        if self.session.outcome == "in progress":
            self.session.outcome = "no response"
        self.session.turns.append({"role": "assistant", "text": ai._SILENT_LINE})
        await self._say(ai._SILENT_LINE, last=True)
        await self._finish()

    async def _cancel_turn(self) -> None:
        task, self.turn_task = self.turn_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - cancelled on purpose
                pass

    async def close(self) -> None:
        self._cancel_greet()
        self._cancel_silence()
        await self._cancel_turn()

    def _log_timing(self, pending_audio: bool = False) -> None:
        m = self.marks
        base = m.get("prompt")
        if base is None:
            return

        def ms(key: str, since: float = base) -> str:
            return str(int((m[key] - since) * 1000)) if key in m else "-"

        end = m.get("speech_end")
        log.info(
            "AI relay turn timing: turn=%s stt_final_ms=%s first_token_ms=%s first_text_ms=%s "
            "first_audio_ms=%s speech_end_to_audio_ms=%s",
            self.session.user_turns,
            str(int((base - end) * 1000)) if end is not None else "-",
            ms("token"), ms("text"), "pending" if pending_audio else ms("audio"),
            str(int((m["audio"] - end) * 1000)) if end is not None and "audio" in m else "-",
        )

    @staticmethod
    def _openai_deltas(session: "ai.AICall"):
        key = ai._env("OPENAI_API_KEY")
        if not key:
            async def nothing():
                raise RuntimeError("OPENAI_API_KEY missing")
                yield ""  # pragma: no cover
            return nothing()
        return ai._model_deltas(session, key)


def signature_ok(path: str, query: str, signature: str) -> bool:
    """Twilio signs the websocket handshake URL. Accept the wss:// form we gave it, or
    the https:// form some Twilio edges sign instead."""
    from services.outbound_contact import public_url
    from services.missed_call_service import signature_valid

    url = public_url(path, query)
    if not url or not signature:
        return False
    variants = [url]
    if url.startswith("https://"):
        variants.insert(0, "wss://" + url[len("https://"):])
    elif url.startswith("http://"):
        variants.insert(0, "ws://" + url[len("http://"):])
    return any(signature_valid(v, {}, signature) for v in variants)
