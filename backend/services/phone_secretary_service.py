"""Warm phone secretary for calls forwarded to the Twilio number.

The opening route answers in one short line and listens immediately
(<Gather input="speech" bargeIn="true">). When OPENAI_API_KEY is set, a
fast model takes the name, the project, the area, and a callback time in
a few short turns. If the key is missing, the model errors, or the caller
goes quiet, the call falls through to a guided question or a <Record>
voicemail. It never plays an error and it never hangs up before the
caller has had a chance to talk.

After the call:
  * one inbound lead is written with fields that already exist
  * Ryan gets one SMS when the caller is already a real lead, or what was
    said is urgent. A hang-up from an unknown number does not text him.
  * the caller gets one confirmation text, unless they are Ryan, a known
    non-lead, opted out, or already texted in the last 24 hours

Nothing here dials the caller back. Twilio webhooks to set once this is
deployed (the voice URL is already correct):

  SmsUrl          POST https://geauxleads.onrender.com/api/twilio/sms/inbound
  StatusCallback  POST https://geauxleads.onrender.com/api/twilio/voice/missed-call/status

The in-progress call also gets that status URL from the REST API, so an
early hangup is caught even before the number's StatusCallback is saved.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

from services import voice_audio
from services.field_norm import format_phone
from services.missed_call_service import (
    NEW_ORLEANS,
    caller_digits,
    handle_missed_call,
    match_leads,
    opening_greeting,
    plain_text,
    say_language,
    say_voice,
    secretary_url,
    send_sms,
    text_is_urgent,
    urgent_excerpt,
)

log = logging.getLogger("bloodhound.phone_secretary")

MODEL = "gpt-4o-mini"
MODEL_TIMEOUT_SECONDS = 2.6
# Seconds of silence that end the caller's sentence. "auto" measured 2-4 s of
# dead air on real calls (Dec 1 recorded test: ~7.5 s from caller stopping to
# her reply). 1 s keeps it conversational; override with PHONE_SPEECH_TIMEOUT.
DEFAULT_SPEECH_TIMEOUT = "1"
# Seconds to wait for the caller to START talking before the voicemail prompt.
DEFAULT_GATHER_TIMEOUT = "4"
MAX_USER_TURNS = 4
CONFIRM_COOLDOWN = timedelta(hours=24)
# Live single-select option. The trailing space is part of the choice name.
SOURCE_INBOUND = "Other "
SOURCE_CATEGORY = "Other"
PRIORITY_HOT = "Hot"
STATUS_NEW = "New"
HUNT_HUMAN = "Human needed"
MISSION_CALL = "Call Today"
LEAD_SCORE = 90

# Numbers that must never get an automatic confirmation text.
_OWNER_DEFAULTS = {"5042644919"}
_NON_LEAD_DEFAULTS = {"5047774678"}

_XML_ATTR = {'"': "&quot;", "'": "&apos;"}
_HINTS = "shower, microcement, plaster, Venetian, tadelakt, tub to shower, voicemail, Uptown, Metairie"
_RECORD_LINE = (
    "No problem. Leave your name and what you need after the beep, "
    "and Ryan will call you back."
)
_PRICE_LINE = (
    "Ryan puts the quote together after he sees the space or some photos, "
    "and he'll call you right back."
)
_LICENSE_LINE = (
    "He holds a Louisiana business license, and his city license and "
    "insurance are in progress. He'll call you right back and walk you through it."
)
_THANKS_LINE = "Thanks. Ryan will call you back soon."
_GOODBYE_LINE = "Perfect. I've got it, and Ryan will call you back soon."
_GOT_IT_LINE = "I've got it. Ryan will call you back soon."
_ASK_LINE = "What's your name, and what do you need done?"
_AREA_LINE = "What part of town is the job in, and when's a good time for Ryan to call you back?"
_REST_LINE = "No problem. Leave the rest after the beep, and Ryan will call you back."
# Voicemail mode (PHONE_MODE=voicemail, the default since Dec 1): no AI
# conversation. Call data showed 1 in 11 real callers would talk to an
# assistant; most hang up within ~8 s. So: short greeting, beep, record,
# instant text-back. PHONE_MODE=secretary turns the AI conversation back on.
_VM_GREETING = (
    "You've reached The Shirtless Handyman. Ryan's on a job. "
    "Leave your name and what you need after the beep, "
    "or just hang up and we'll text you right now."
)
_VM_CALLER_TEXT = (
    "Hey, it's The Shirtless Handyman. Sorry I missed you, I'm on a job. "
    "Text me what you need, plus photos if you can, and I'll get right back to you."
)
# Text-first mode (PHONE_MODE=text_first, the default since Dec 1): the
# greeting asks callers to hang up and answer a text, with voicemail as the
# backup. PHONE_MODE=voicemail or PHONE_MODE=secretary switch back.
_TF_GREETING = (
    "Hey, you've reached The Shirtless Handyman. Ryan's on a job right now. "
    "Hang up and I'll text you in a few seconds. Just send a photo of the project. "
    "Or leave a message after the beep."
)
_TF_CALLER_TEXT = (
    "Hey, it's The Shirtless Handyman. Sorry I missed you, Ryan's on a job. "
    "What's the project, and what neighborhood are you in? Send a photo or two "
    "and he'll get back to you fast. Reply STOP to opt out."
)
_TF_HELP_TEXT = (
    "The Shirtless Handyman, New Orleans. Text the project, neighborhood, and a photo "
    "and Ryan will get back to you. Reply STOP to opt out."
)
_FOLLOWUP_MARKER = "text-first follow-up"
_ZIP = re.compile(r"\b70[0-9]{3}\b")
_HELP_WORDS = {"help", "info"}
_EMPTY_SAY = {"", "unknown", "n/a", "none", "null"}

_VOICEMAIL = re.compile(
    r"\b(?:voicemail|voice\s*mail|leave (?:a |you a )?message|just (?:leave )?a message)\b",
    re.I,
)
_DETAIL = re.compile(
    r"\b(?:let me explain|long story|in detail|i'll explain|i will explain)\b",
    re.I,
)
_MONEY = re.compile(
    r"\$\s?\d|\b\d+\s*(?:dollars|bucks)\b|\bprice is\b|\bestimate is\b|"
    r"\b(?:it(?:'ll| will)|that(?:'ll| will)) cost\b",
    re.I,
)
_LICENSE_LIE = re.compile(
    r"\bfully (?:licensed|insured)\b|\blicensed and insured\b|"
    r"\binsurance is (?:active|current|in place)\b|"
    r"\bcity license is (?:active|done|issued|in place)\b",
    re.I,
)
_CLAIMS_TO_BE_RYAN = re.compile(r"\b(?:i am|this is|i'm) ryan\b", re.I)
_NAME = re.compile(
    r"\b(?:my name is|this is|it's|it is|i am|i'm)\s+([A-Za-z][A-Za-z' .-]{0,40})",
    re.I,
)
_WHEN = re.compile(
    r"\b("
    r"tomorrow(?:\s+(?:morning|afternoon|evening|night))?|"
    r"today(?:\s+(?:morning|afternoon|evening|night))?|"
    r"tonight|this afternoon|this morning|this evening|"
    r"after \d{1,2}(?::\d{2})?\s*(?:am|pm)?|"
    r"around \d{1,2}(?::\d{2})?\s*(?:am|pm)?|"
    r"anytime|any time|next week|this week|"
    r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"(?:\s+(?:morning|afternoon|evening|night))?"
    r")\b",
    re.I,
)
_PROJECTS = (
    (re.compile(r"tub[\s-]*to[\s-]*shower", re.I), "tub-to-shower", "bathroom_remodel_tub_to_shower"),
    (re.compile(r"microcement|wet[\s-]*room", re.I), "microcement shower", "Shower"),
    (re.compile(r"venetian(?:\s+plaster)?|tadelakt", re.I), "Venetian plaster", "Decorative finish"),
    (re.compile(r"\bplaster\b", re.I), "Venetian plaster", "Decorative finish"),
    (re.compile(r"\bshower\b", re.I), "shower", "Shower"),
    (re.compile(r"\b(?:bathroom|\bbath\b)", re.I), "bathroom", "Bathroom"),
    (re.compile(r"\b(?:repair|leak|handyman)\b|\bfix\b", re.I), "general repair", ""),
)
_AREAS = (
    "lower garden district", "garden district", "french quarter", "irish channel",
    "warehouse district", "bayou st. john", "bayou st john", "new orleans east",
    "mid-city", "mid city", "seventh ward", "ninth ward", "old jefferson",
    "west bank", "hollygrove", "broadmoor", "carrollton", "riverbend",
    "lakeview", "gentilly", "algiers", "bywater", "marigny", "treme", "uptown",
    "metairie", "chalmette", "covington", "mandeville", "slidell", "kenner",
    "harahan", "gretna", "westbank", "new orleans",
)
_NOT_A_NAME = {
    "a", "the", "just", "calling", "looking", "wondering", "trying", "hoping",
    "shower", "bathroom", "plaster", "ryan", "assistant",
}
_SYSTEM_PROMPT = """You answer the phone for Ryan at The Shirtless Handyman in New Orleans. Ryan does microcement, tadelakt, and Venetian plaster, mostly showers and wet rooms. He is on a job. You take a message so he can call them back.

Sound like a warm person, not a menu. One or two short sentences. No speeches. No lists.

Collect only what is still missing: their name, the project (microcement shower or wet room, Venetian plaster, tub-to-shower, or general repair), the neighborhood, and a good time for Ryan to call. Ask one thing at a time.

Rules:
- You are Ryan's assistant at The Shirtless Handyman. Never say you are Ryan.
- Never quote a price or give an estimate. If they ask what it costs, say Ryan puts the quote together after he sees the space or photos, and he will call them right back.
- If they ask whether Ryan is licensed or insured, say he holds a Louisiana business license, and his city license and insurance are currently in progress. Never invent a date. Never say he is fully licensed and insured.
- If they want voicemail, go quiet, or start a long explanation, set next to "voicemail".
- When you have the name, project, area, and callback time, thank them and set next to "goodbye".
- On turn 4, wrap up.

Reply with JSON only:
{"say": "one or two spoken sentences", "name": "", "project": "", "area": "", "callback_time": "", "next": "ask"}
next is "ask", "voicemail", or "goodbye". Leave a slot empty if you do not know it.
"""

_sessions: Dict[str, "CallSession"] = {}
_confirmations: Dict[str, datetime] = {}
_opt_outs: set = set()
_followups: Dict[str, datetime] = {}
_phone_leads: Dict[str, str] = {}
_lock = threading.Lock()


class CallSession:
    def __init__(self, call_sid: str, caller: str, digits: Optional[str]) -> None:
        self.call_sid = call_sid
        self.caller = caller
        self.digits = digits
        self.turns: List[Dict[str, str]] = []
        self.user_turns = 0
        self.name = ""
        self.project = ""
        self.area = ""
        self.callback_time = ""
        self.project_choice = ""
        self.recording_url = ""
        self.transcription = ""
        self.spoke = False
        self.phase = "opening"
        self.finalized = False
        self.lead_id: Optional[str] = None
        self.duration = ""
        self.told_ryan_no_message = False
        self.forwarded_from = ""
        self.call_recording_url = ""
        self.texted = False
        self.ryan_alerted = False
        self.ryan_suppressed = False
        self.urgent_alerted = False

    def transcript(self) -> str:
        lines = []
        for turn in self.turns:
            who = "Caller" if turn["role"] == "user" else "Assistant"
            lines.append(f"{who}: {turn['text']}")
        if self.transcription:
            lines.append(f"Voicemail: {self.transcription}")
        return "\n".join(lines)[:4000]

    def summary_line(self) -> str:
        who = self.name or "A caller"
        if self.project:
            text = f"{who} called about {self.project}"
        else:
            text = f"{who} called"
        if self.area:
            text += f" in {self.area}"
        if self.callback_time:
            text += f" and can talk {self.callback_time}"
        if not text.endswith("."):
            text += "."
        return text + " Ryan should call them back."

    def left_details(self) -> bool:
        return bool(
            self.spoke or self.recording_url or self.transcription or self.phase == "recording"
        )


def reset_state() -> None:
    """Clear in-memory call and cooldown state. Tests use this."""
    with _lock:
        _sessions.clear()
        _confirmations.clear()
        _opt_outs.clear()
        _phone_leads.clear()
        _followups.clear()
    try:
        from services.outbound_sms_service import reset_inbound_alerts

        reset_inbound_alerts()
    except Exception:  # noqa: BLE001 - tests that never text still reset the calls
        pass


def remember_opt_out(digits: Optional[str]) -> None:
    if digits:
        with _lock:
            _opt_outs.add(digits)


def forget_opt_out(digits: Optional[str]) -> None:
    if digits:
        with _lock:
            _opt_outs.discard(digits)


def remember_call(params: Dict[str, str]) -> CallSession:
    sid = str(params.get("CallSid") or "")
    caller = str(params.get("From") or "")
    with _lock:
        existing = _sessions.get(sid) if sid else None
        if existing:
            if params.get("CallDuration"):
                existing.duration = str(params.get("CallDuration"))
            if params.get("ForwardedFrom") and not existing.forwarded_from:
                existing.forwarded_from = str(params.get("ForwardedFrom"))
            return existing
        session = CallSession(sid, caller, caller_digits(caller))
        session.forwarded_from = str(params.get("ForwardedFrom") or "")
        if params.get("CallDuration"):
            session.duration = str(params.get("CallDuration"))
        if sid:
            if len(_sessions) > 500:
                _sessions.clear()
            _sessions[sid] = session
        return session


def get_session(call_sid: str) -> Optional[CallSession]:
    with _lock:
        return _sessions.get(call_sid)


# ---------------------------------------------------------------- TwiML
def phone_mode() -> str:
    """"text_first" (default), "voicemail", or "secretary" (AI conversation)."""
    raw = (os.environ.get("PHONE_MODE") or "text_first").strip().lower().replace("-", "_")
    if raw in {"secretary", "voicemail"}:
        return raw
    return "text_first"


def record_calls() -> bool:
    """Record every forwarded call from answer. PHONE_RECORD_CALLS=off stops it."""
    return (os.environ.get("PHONE_RECORD_CALLS") or "on").strip().lower() not in {"off", "false", "0", "no"}


def fixed_lines() -> List[str]:
    """Every line the secretary can say word for word. Rendered at startup."""
    return [
        _TF_GREETING, _VM_GREETING, opening_greeting(), _RECORD_LINE, _THANKS_LINE, _GOODBYE_LINE, _GOT_IT_LINE,
        _ASK_LINE, _AREA_LINE, _REST_LINE, _PRICE_LINE, _LICENSE_LINE,
    ]


async def warm_audio() -> int:
    """Startup task: cache the fixed lines so the first caller hears <Play>."""
    try:
        return await voice_audio.prerender(fixed_lines())
    except Exception as exc:  # noqa: BLE001 - never block startup
        log.warning("Phone audio warmup failed: %s", type(exc).__name__)
        return 0


def _attr(value: str) -> str:
    return escape(value, _XML_ATTR)


def _say(text: str) -> str:
    """Cached human-sounding audio when it is ready, else Twilio <Say>."""
    url = voice_audio.audio_url(text)
    if url:
        return f"<Play>{escape(url)}</Play>"
    voice = _attr(say_voice())
    language = _attr(say_language())
    return f'<Say language="{language}" voice="{voice}">{escape(text)}</Say>'


def _response(inner: str) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response>' + inner + "</Response>"


def _seconds_setting(name: str, default: str) -> str:
    raw = (os.environ.get(name) or default).strip()
    if raw == "auto" or (raw.isdigit() and 1 <= int(raw) <= 10):
        return raw
    return default


def _gather(text: str, action: str) -> str:
    speech_timeout = _seconds_setting("PHONE_SPEECH_TIMEOUT", DEFAULT_SPEECH_TIMEOUT)
    wait = _seconds_setting("PHONE_GATHER_TIMEOUT", DEFAULT_GATHER_TIMEOUT)
    if wait == "auto":
        wait = DEFAULT_GATHER_TIMEOUT
    return (
        "<Gather "
        f'input="speech" speechTimeout="{speech_timeout}" speechModel="phone_call" '
        'language="en-US" bargeIn="true" actionOnEmptyResult="true" '
        f'timeout="{wait}" method="POST" '
        f'action="{_attr(action)}" hints="{_attr(_HINTS)}">'
        f"{_say(text)}</Gather>"
    )


def _record(action: str) -> str:
    transcribe = secretary_url("transcription")
    return (
        f'<Record action="{_attr(action)}" method="POST" maxLength="120" '
        'playBeep="true" timeout="5" finishOnKey="#" '
        f'transcribe="true" transcribeCallback="{_attr(transcribe)}" />'
    )


def voicemail_twiml(greeting: str = "") -> str:
    """Voicemail and text-first modes: greeting, beep, record. No Gather, no AI."""
    inner = _say(greeting or _VM_GREETING) + _record(secretary_url("recording"))
    inner += _say(_THANKS_LINE) + "<Hangup/>"
    return _response(inner)


def opening_twiml() -> str:
    """First thing the caller hears. They can talk over it. Silence still records."""
    mode = phone_mode()
    if mode == "text_first":
        return voicemail_twiml(_TF_GREETING)
    if mode == "voicemail":
        return voicemail_twiml()
    inner = _gather(opening_greeting(), secretary_url("turn"))
    inner += _say(_RECORD_LINE)
    inner += _record(secretary_url("recording"))
    inner += _say(_THANKS_LINE)
    inner += "<Hangup/>"
    return _response(inner)


def gather_twiml(text: str) -> str:
    inner = _gather(text, secretary_url("turn"))
    inner += _say(_RECORD_LINE)
    inner += _record(secretary_url("recording"))
    inner += "<Hangup/>"
    return _response(inner)


def record_twiml(preface: str = "") -> str:
    line = _clamp_say(preface) or _RECORD_LINE
    inner = _say(line) + _record(secretary_url("recording"))
    inner += _say(_THANKS_LINE)
    inner += "<Hangup/>"
    return _response(inner)


def goodbye_twiml(text: str) -> str:
    line = _clamp_say(text) or _GOODBYE_LINE
    return _response(_say(line) + "<Hangup/>")


def thanks_twiml() -> str:
    return _response(_say(_THANKS_LINE) + "<Hangup/>")


# ---------------------------------------------------------------- listening
def _slot(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if text.lower() in _EMPTY_SAY:
        return ""
    return text[:80]


def _first_name(name: str) -> str:
    word = (name or "").split()
    if not word:
        return ""
    token = word[0].strip(".,")
    if token.lower() in _NOT_A_NAME or not token.isalpha():
        return ""
    return token[:40]


def absorb(session: CallSession, speech: str) -> None:
    text = " ".join((speech or "").split())
    if not text:
        return
    session.spoke = True
    session.user_turns += 1
    session.turns.append({"role": "user", "text": text[:500]})
    name = _extract_name(text)
    if name and not session.name:
        session.name = name
    project, choice = _extract_project(text)
    if project and not session.project:
        session.project = project
        session.project_choice = choice
    area = _extract_area(text)
    if area and not session.area:
        session.area = area
    when = _extract_when(text)
    if when and not session.callback_time:
        session.callback_time = when


def _extract_name(text: str) -> str:
    match = _NAME.search(text)
    if not match:
        return ""
    raw = match.group(1)
    raw = re.split(r"\b(?:and|but|from|in|calling|about|looking|need|with)\b", raw, maxsplit=1, flags=re.I)[0]
    words = []
    for word in raw.replace(".", " ").split():
        token = word.strip(",").strip()
        if not token or token.lower() in _NOT_A_NAME:
            break
        if not re.fullmatch(r"[A-Za-z][A-Za-z'-]*", token):
            break
        words.append(token)
        if len(words) == 3:
            break
    if not words:
        return ""
    return " ".join(words)[:80]


def _extract_project(text: str) -> Tuple[str, str]:
    for pattern, label, choice in _PROJECTS:
        if pattern.search(text):
            return label, choice
    return "", ""


def _extract_area(text: str) -> str:
    lowered = text.lower()
    for area in _AREAS:
        if area in lowered:
            return area.title() if area != "mid-city" else "Mid-City"
    return ""


def _extract_when(text: str) -> str:
    match = _WHEN.search(text)
    if not match:
        return ""
    return " ".join(match.group(1).split())[:80]


def _clamp_say(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", text or "")
    cleaned = " ".join(cleaned.split())
    parts = re.split(r"(?<=[.!?])\s+", cleaned)
    cleaned = " ".join(part for part in parts[:2] if part).strip()
    if len(cleaned) > 280:
        cleaned = cleaned[:277].rstrip() + "..."
    return cleaned


def enforce_rules(say: str, caller_text: str) -> str:
    """The model does not get the last word on price or licensing."""
    text = _clamp_say(say)
    if not text or _CLAIMS_TO_BE_RYAN.search(text):
        return ""
    if _MONEY.search(text):
        return _PRICE_LINE
    if _LICENSE_LIE.search(text):
        return _LICENSE_LINE
    asked_price = re.search(r"\b(how much|price|cost|estimate|quote)\b", caller_text or "", re.I)
    asked_license = re.search(r"\b(licen[sc]e|insured|insurance)\b", caller_text or "", re.I)
    if asked_price and _MONEY.search(text):
        return _PRICE_LINE
    if asked_license and _LICENSE_LIE.search(text):
        return _LICENSE_LINE
    return text


def scripted_next(session: CallSession) -> Tuple[str, str]:
    """Guided question when the model is off, slow, or unusable."""
    if session.user_turns >= MAX_USER_TURNS:
        if session.name or session.project:
            return _GOT_IT_LINE, "goodbye"
        return _RECORD_LINE, "voicemail"
    if not session.name and not session.project:
        return _ASK_LINE, "ask"
    if not session.project:
        who = _first_name(session.name)
        prefix = f"Thanks, {who}. " if who else "Thanks. "
        return prefix + "What kind of work is it, a shower, plaster, or something else?", "ask"
    if not session.area or not session.callback_time:
        return _AREA_LINE, "ask"
    return _GOODBYE_LINE, "goodbye"


def _apply_model_slots(session: CallSession, decision: Dict[str, Any]) -> None:
    name = _slot(decision.get("name"))
    project = _slot(decision.get("project"))
    area = _slot(decision.get("area"))
    when = _slot(decision.get("callback_time"))
    if name and not session.name:
        session.name = _extract_name("my name is " + name) or name
    if project and not session.project:
        session.project = project
        _, choice = _extract_project(project)
        session.project_choice = choice
    if area and not session.area:
        session.area = area
    if when and not session.callback_time:
        session.callback_time = when


def interpret(session: CallSession, speech: str, decision: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    if decision:
        _apply_model_slots(session, decision)
        say = enforce_rules(str(decision.get("say") or ""), speech)
        nxt = str(decision.get("next") or "ask").strip().lower()
        if nxt not in {"ask", "voicemail", "goodbye"}:
            nxt = "ask"
        if not say:
            say, nxt = scripted_next(session)
        elif nxt == "goodbye" and "?" in say and session.user_turns < MAX_USER_TURNS:
            nxt = "ask"
    else:
        say, nxt = scripted_next(session)
    if session.user_turns >= MAX_USER_TURNS and nxt == "ask":
        if session.name or session.project:
            return _GOT_IT_LINE, "goodbye"
        return _RECORD_LINE, "voicemail"
    return say, nxt


async def ask_model(session: CallSession) -> Optional[Dict[str, Any]]:
    """One short completion. None means use the guided fallback."""
    api_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        return await asyncio.wait_for(_complete(session, api_key), MODEL_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - one try, then the scripted path
        log.warning("Secretary model failed, using the guided fallback: %s", type(exc).__name__)
        return None


_CLIENTS: Dict[Tuple[str, int], Any] = {}


def _chat_client(api_key: str, factory: Any) -> Any:
    """Reuse one client so each turn skips a fresh TLS handshake."""
    key = (api_key, id(factory))
    client = _CLIENTS.get(key)
    if client is None:
        client = factory(api_key=api_key, max_retries=0, timeout=3.0)
        _CLIENTS.clear()
        _CLIENTS[key] = client
    return client


async def _complete(session: CallSession, api_key: str) -> Optional[Dict[str, Any]]:
    import json

    from openai import AsyncOpenAI

    history = "\n".join(
        f"{'Caller' if turn['role'] == 'user' else 'Assistant'}: {turn['text']}"
        for turn in session.turns[-8:]
    )
    known = (
        f"name={session.name or '?'}; project={session.project or '?'}; "
        f"area={session.area or '?'}; callback={session.callback_time or '?'}; "
        f"turn={session.user_turns}"
    )
    client = _chat_client(api_key, AsyncOpenAI)
    model = (os.environ.get("PHONE_SECRETARY_MODEL") or MODEL).strip() or MODEL
    resp = await client.chat.completions.create(
        model=model,
        response_format={"type": "json_object"},
        max_tokens=150,
        temperature=0.4,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"Known so far: {known}\n\n{history}"},
        ],
    )
    raw = (resp.choices[0].message.content or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        return None
    return parsed


async def handle_turn(
    params: Dict[str, str],
    ask: Optional[Callable[["CallSession"], Awaitable[Optional[Dict[str, Any]]]]] = None,
) -> Tuple[str, Optional[str]]:
    """Return TwiML and, when the conversation is finished, the finalize reason."""
    session = remember_call(params)
    speech = " ".join(str(params.get("SpeechResult") or "").split())
    if not speech:
        session.phase = "recording"
        return record_twiml(), None
    if _VOICEMAIL.search(speech) or _DETAIL.search(speech):
        absorb(session, speech)
        session.phase = "recording"
        return record_twiml(_REST_LINE), None
    absorb(session, speech)
    decision = None
    try:
        decision = await (ask or ask_model)(session)
    except Exception as exc:  # noqa: BLE001
        log.warning("Secretary model failed, using the guided fallback: %s", type(exc).__name__)
        decision = None
    say, nxt = interpret(session, speech, decision)
    session.turns.append({"role": "assistant", "text": say[:280]})
    # Same voice as the greeting when TTS answers inside the budget; else <Say>.
    spoken = _clamp_say(say) if nxt != "ask" else say
    await voice_audio.render_within(spoken or say)
    if nxt == "voicemail":
        session.phase = "recording"
        return record_twiml(say), None
    if nxt == "goodbye":
        session.phase = "goodbye"
        return goodbye_twiml(say), "goodbye"
    session.phase = "talking"
    return gather_twiml(say), None


def take_recording(params: Dict[str, str]) -> CallSession:
    session = remember_call(params)
    url = str(params.get("RecordingUrl") or "").strip()
    if url.startswith("http://") or url.startswith("https://"):
        session.recording_url = url[:500]
    if params.get("RecordingDuration"):
        session.duration = session.duration or str(params.get("RecordingDuration"))
    text = str(params.get("TranscriptionText") or "").strip()
    if text and text.lower() not in _EMPTY_SAY:
        session.transcription = text[:2000]
        session.spoke = True
    session.phase = "recording"
    return session


# ---------------------------------------------------------------- who we text
def owner_digits() -> set:
    found = set(_OWNER_DEFAULTS)
    for name in ("OWNER_PHONE", "LEAD_NOTIFICATION_PHONE", "MISSED_CALL_NOTIFY_NUMBER"):
        digits = caller_digits(os.environ.get(name))
        if digits:
            found.add(digits)
    return found


def non_lead_digits() -> set:
    from services.missed_call_queue import blocklist_digits

    found = set(_NON_LEAD_DEFAULTS) | blocklist_digits()
    extra = os.environ.get("MISSED_CALL_SKIP_CONFIRMATION") or ""
    for part in extra.split(","):
        digits = caller_digits(part)
        if digits:
            found.add(digits)
    return found


def _skip_lead(digits: Optional[str]) -> bool:
    if not digits:
        return False
    return digits in owner_digits() or digits in non_lead_digits()


def caller_sms_block_reason(
    digits: Optional[str],
    leads: List[Dict[str, Any]],
    now: datetime,
) -> Optional[str]:
    """None when a confirmation text is allowed."""
    if not digits:
        return "hidden number"
    shop = caller_digits(os.environ.get("MISSED_CALL_FROM_NUMBER") or os.environ.get("TWILIO_FROM_NUMBER"))
    if digits == shop:
        return "shop number"
    if digits in owner_digits():
        return "owner"
    if digits in non_lead_digits():
        return "non-lead"
    with _lock:
        if digits in _opt_outs:
            return "opted out"
        sent_at = _confirmations.get(digits)
    if sent_at and now - sent_at < CONFIRM_COOLDOWN:
        return "cooldown"
    from services.outbound_contact import opt_out_message

    matched = match_leads(digits, leads)
    for lead in matched:
        if opt_out_message(lead):
            return "opted out"
        if _confirmation_on_lead(lead, now):
            return "cooldown"
    if not matched:
        # No lead to carry the history, so ask the Outreach Log. Keeps STOP
        # and the 24-hour cooldown working across a redeploy.
        from services import missed_call_queue as queue

        if queue.opted_out(digits):
            return "opted out"
        if queue.auto_text_sent_within(digits, CONFIRM_COOLDOWN, now):
            return "cooldown"
    return None


def _confirmation_on_lead(lead: Dict[str, Any], now: datetime) -> bool:
    blob = "\n".join([
        str(lead.get("activity_log_raw") or ""),
        str(lead.get("notes") or ""),
    ])
    if "caller confirmation SMS" not in blob:
        return False
    for line in blob.splitlines():
        if "caller confirmation SMS" not in line:
            continue
        match = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z)?", line)
        if not match:
            return True
        stamp = match.group(0).replace("Z", "+00:00")
        try:
            sent_at = datetime.fromisoformat(stamp)
        except ValueError:
            return True
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=NEW_ORLEANS)
        if now.astimezone(sent_at.tzinfo) - sent_at < CONFIRM_COOLDOWN:
            return True
    return False


def caller_body(session: CallSession) -> str:
    if phone_mode() == "text_first":
        return _TF_CALLER_TEXT
    if phone_mode() == "voicemail":
        return _VM_CALLER_TEXT
    if session.left_details():
        project = f" about the {session.project}" if session.project else ""
        return (
            "Hey, this is Ryan's assistant at The Shirtless Handyman. "
            f"I got your note{project}. Ryan will call you back soon. "
            "Text me photos of the space if you have them."
        )
    return (
        "Hey, this is Ryan's assistant at The Shirtless Handyman. "
        "Sorry we missed you. Text me what you need done, or a good time for Ryan to call."
    )


def ryan_detail(session: CallSession) -> str:
    if not session.left_details():
        session.told_ryan_no_message = True
        line = "Hung up before speaking"
        if session.duration:
            line += f" ({session.duration}s)"
        if session.call_recording_url:
            line += "\nCall rec: " + session.call_recording_url
        return line
    parts: List[str] = []
    bits = [bit for bit in (session.name, session.project, session.area) if bit]
    if bits:
        parts.append(" | ".join(bits))
    if session.callback_time:
        parts.append("Callback: " + session.callback_time)
    transcript = session.transcript().replace("\n", " / ")
    if transcript:
        parts.append(transcript[:180])
    if session.recording_url:
        parts.append("Rec: " + session.recording_url)
    elif session.call_recording_url:
        parts.append("Call rec: " + session.call_recording_url)
    if session.duration:
        parts.append(session.duration + "s")
    return "\n".join(parts)


def send_caller_sms(to_e164: str, body: str, *, lead_id: str = "", label: str = "Auto-text") -> Optional[str]:
    """One confirmation text, sent right now from the shop number.

    A Twilio Messaging Service can hold a message for its quiet-hours window
    (one batch sat 10.8 hours and went out at 9:00 AM CT). A missed-call text
    has to leave within seconds, so it goes straight from the shop number.
    Set MISSED_CALL_SMS_USE_MESSAGING_SERVICE=true to route it through
    TWILIO_MESSAGING_SERVICE_SID again (accepting quiet-hours holds).
    """
    from services.outbound_contact import ensure_stop_line, from_number, twilio_client

    text = plain_text(ensure_stop_line(body), 320)
    kwargs: Dict[str, str] = {"to": to_e164, "body": text}
    service_sid = (os.environ.get("TWILIO_MESSAGING_SERVICE_SID") or "").strip()
    use_service = (os.environ.get("MISSED_CALL_SMS_USE_MESSAGING_SERVICE") or "").strip().lower() in {"1", "true", "yes"}
    shop = from_number()
    if service_sid and (use_service or not shop):
        kwargs["messaging_service_sid"] = service_sid
    else:
        if not shop:
            log.warning("Caller confirmation skipped: no from-number")
            return None
        kwargs["from_"] = shop
    try:
        msg = twilio_client().messages.create(**kwargs)
    except Exception as exc:  # noqa: BLE001 - log and stop, never retry
        log.warning("Caller confirmation SMS failed: %s", type(exc).__name__)
        return None
    sid = getattr(msg, "sid", None) or None
    if sid:
        from services.send_log import log_send

        log_send(channel="sms", to=to_e164, label=f"{label}: {text[:140]}", lead_id=lead_id or "", sid=sid)
    return sid


def arm_status_callback(call_sid: str) -> None:
    """Point this live call at our status URL. Failure leaves the call up."""
    sid = re.sub(r"[^A-Za-z0-9]", "", call_sid or "")[:40]
    url = secretary_url("status")
    if not sid or not url.startswith("http"):
        return
    try:
        from services.outbound_contact import twilio_client

        twilio_client().calls(sid).update(
            status_callback=url,
            status_callback_method="POST",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not set call status callback: %s", type(exc).__name__)
    if record_calls():
        start_call_recording(sid)


def start_call_recording(call_sid: str, attempts: int = 4, pause: float = 0.6) -> str:
    """Record the whole call from answer so even a 3-second hangup is kept.

    Runs in the background right after the opening TwiML goes back, when the
    call may still be ringing, so it retries a few times. Never raises.
    """
    import time

    sid = re.sub(r"[^A-Za-z0-9]", "", call_sid or "")[:40]
    if not sid:
        return ""
    try:
        from services.outbound_contact import twilio_client
        client = twilio_client()
    except Exception as exc:  # noqa: BLE001
        log.warning("Call recording skipped: %s", type(exc).__name__)
        return ""
    for attempt in range(attempts):
        try:
            rec = client.calls(sid).recordings.create(recording_channels="mono")
        except Exception as exc:  # noqa: BLE001 - usually "not in progress yet"
            if attempt + 1 < attempts:
                time.sleep(pause)
                continue
            log.warning("Could not start call recording: %s", type(exc).__name__)
            return ""
        account = getattr(rec, "account_sid", "") or os.environ.get("TWILIO_ACCOUNT_SID", "")
        rec_sid = getattr(rec, "sid", "") or ""
        url = f"https://api.twilio.com/2010-04-01/Accounts/{account}/Recordings/{rec_sid}" if rec_sid else ""
        session = get_session(call_sid) or get_session(sid)
        if session is not None and url:
            session.call_recording_url = url
        return url
    return ""


# ---------------------------------------------------------------- the lead
def _note(session: CallSession, when: datetime) -> str:
    stamp = when.astimezone(NEW_ORLEANS).strftime("%-I:%M %p")
    shown = format_phone(session.digits) if session.digits else (session.caller or "a hidden number")
    lines = [f"Inbound call {stamp} CT from {shown}."]
    if session.name:
        lines.append(f"Name: {session.name}")
    if session.project:
        lines.append(f"Project: {session.project}")
    if session.area:
        lines.append(f"Area: {session.area}")
    if session.callback_time:
        lines.append(f"Callback: {session.callback_time}")
    lines.append(session.summary_line())
    if session.duration:
        lines.append(f"Duration: {session.duration}s")
    if session.recording_url:
        lines.append(f"Recording: {session.recording_url}")
    if session.call_recording_url:
        lines.append(f"Call recording: {session.call_recording_url}")
    transcript = session.transcript()
    if transcript:
        lines.append("Transcript:")
        lines.append(transcript)
    return "\n".join(lines)[:8000]


def _looks_like_city(area: str) -> bool:
    text = (area or "").strip()
    return bool(text) and len(text) <= 40 and not any(ch.isdigit() for ch in text)


SHORT_CALL_SECONDS = 20


def _seconds(value: str) -> int:
    try:
        return int(float(str(value or "0").strip() or 0))
    except ValueError:
        return 0


def lead_priority(session: CallSession, *, human: bool = False) -> Tuple[str, int]:
    """(Priority, Lead score). Hot needs a stated project. A short call with no
    text and no human behind it never scores above Warm; no project never Hot."""
    if not session.project:
        return ("Warm", 60) if human else ("Cold", 20)
    if (
        not human
        and not session.texted
        and 0 < _seconds(session.duration) < SHORT_CALL_SECONDS
    ):
        return "Warm", 65
    return PRIORITY_HOT, LEAD_SCORE


def lead_fields(session: CallSession, when: datetime, *, human: bool = False) -> Dict[str, Any]:
    """Airtable field names that already exist. No new select options."""
    priority, score = lead_priority(session, human=human)
    who = session.name or (format_phone(session.digits) if session.digits else "Inbound call")
    title = who if not session.project else f"{who} - {session.project}"
    fields: Dict[str, Any] = {
        "Leads Name": title[:200],
        "Status": STATUS_NEW,
        "Priority": priority,
        "Source": SOURCE_INBOUND,
        "Source category": SOURCE_CATEGORY,
        "Hunt status": HUNT_HUMAN,
        "Lead score": score,
        "Mission Override": MISSION_CALL,
        "Notes": _note(session, when),
        "Why lead matters": session.summary_line()[:1000],
        "Signal found": (session.project or "Inbound phone call")[:1000],
        "Recent activity ": True,
        "Activity Log": (
            f"{when.astimezone(NEW_ORLEANS).isoformat()} | inbound_call | {session.summary_line()}"
        ),
    }
    if session.digits:
        fields["Contact phone"] = "+1" + session.digits
    if session.name:
        fields["Contact name"] = session.name[:80]
    if _looks_like_city(session.area):
        fields["City"] = session.area
    if session.project_choice:
        fields["Opportunity type"] = session.project_choice
    if session.recording_url.startswith("http"):
        fields["Source URL"] = session.recording_url
    local = (session.area or "").lower()
    if (session.digits or "").startswith("504") or local in {a for a in _AREAS}:
        fields["Local service area"] = True
    if session.project_choice in {"Shower", "Bathroom", "bathroom_remodel_tub_to_shower", "Decorative finish"}:
        fields["Bathroom or renovation signal"] = True
    return fields


def create_inbound_lead(fields: Dict[str, Any]) -> Optional[str]:
    """Create one Leads row. typecast stays off so no select option is added."""
    if os.environ.get("AIRTABLE_ENABLED", "").lower() != "true":
        return None
    api_key = (os.environ.get("AIRTABLE_API_KEY") or "").strip()
    base_id = (os.environ.get("AIRTABLE_BASE_ID") or "").strip()
    table = (os.environ.get("AIRTABLE_OPPORTUNITIES_TABLE") or "Leads").strip()
    if not api_key or not base_id:
        return None
    from services.airtable_client import make_api

    try:
        record = make_api(api_key).table(base_id, table).create(fields, typecast=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("Inbound lead create failed: %s", type(exc).__name__)
        return None
    return record.get("id") if isinstance(record, dict) else None


def _remember_phone(digits: Optional[str], lead_id: Optional[str]) -> None:
    if digits and lead_id:
        with _lock:
            _phone_leads[digits] = lead_id


def _known_phone(digits: Optional[str]) -> Optional[str]:
    if not digits:
        return None
    with _lock:
        return _phone_leads.get(digits)


def persist_call(
    session: CallSession,
    leads: List[Dict[str, Any]],
    svc: Any,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Update the lead with this phone, or create one. Owners and non-leads are skipped."""
    if _skip_lead(session.digits):
        return None
    when = now or datetime.now(NEW_ORLEANS)
    note = _note(session, when)
    matches = match_leads(session.digits, leads) if session.digits else []
    lead_id = matches[0].get("id") if matches else _known_phone(session.digits)
    if lead_id and svc is not None:
        prior = ""
        if matches:
            prior = str(matches[0].get("notes") or "")
        elif hasattr(svc, "get"):
            try:
                current = svc.get(lead_id) or {}
                prior = str(current.get("notes") or "")
            except Exception:  # noqa: BLE001
                prior = ""
        updates: Dict[str, Any] = {"notes": f"{prior}\n\n{note}".strip() if prior else note}
        existing_name = ""
        if matches:
            existing_name = str(matches[0].get("decision_maker") or matches[0].get("contact_name") or "")
        if session.name and not existing_name.strip():
            updates["decision_maker"] = session.name[:80]
        mission = str((matches[0].get("mission_override") if matches else "") or "").strip()
        if not mission:
            updates["mission_override"] = MISSION_CALL
        if session.recording_url.startswith("http"):
            updates["source_url"] = session.recording_url
        _write_fields(svc, lead_id, updates)
        _write_activity(svc, lead_id, "inbound_call", session.summary_line())
        _remember_phone(session.digits, str(lead_id))
        return str(lead_id)
    if not session.project:
        # A missed call with no project stated is not a lead. Park it; it
        # becomes one if the caller texts a project or a person qualifies it.
        _park_call(session, when)
        return None
    fields = lead_fields(session, when)
    new_id = create_inbound_lead(fields)
    if new_id:
        _remember_phone(session.digits, new_id)
    return new_id


def _park_call(session: CallSession, when: datetime) -> None:
    from services import missed_call_queue as queue

    bits = []
    if session.duration:
        bits.append(f"{_seconds(session.duration)}s")
    bits.append("left a message" if session.left_details() else "hung up before speaking")
    for label, url in (("rec", session.recording_url), ("call rec", session.call_recording_url)):
        if url.startswith("http"):
            bits.append(f"{label} {url}")
    queue.park(queue.PARKED_CALL, session.digits, ", ".join(bits), when=when)


def _write_fields(svc: Any, lead_id: str, updates: Dict[str, Any]) -> None:
    try:
        svc.update_fields(lead_id, updates)
    except Exception:  # noqa: BLE001
        updates.pop("source_url", None)
        try:
            svc.update_fields(lead_id, updates)
        except Exception as exc:  # noqa: BLE001
            log.warning("Inbound lead update failed: %s", type(exc).__name__)


def _write_activity(svc: Any, lead_id: str, kind: str, note: str) -> None:
    if not hasattr(svc, "add_activity"):
        return
    try:
        svc.add_activity(lead_id, kind, note[:500])
    except Exception as exc:  # noqa: BLE001
        log.warning("Inbound activity log failed: %s", type(exc).__name__)


def persist_text(
    *,
    digits: Optional[str],
    body: str,
    media: List[str],
    leads: List[Dict[str, Any]],
    svc: Any,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Attach a text-back (and any photo URLs) to the caller's lead."""
    if not digits or _skip_lead(digits):
        return None
    when = now or datetime.now(NEW_ORLEANS)
    stamp = when.astimezone(NEW_ORLEANS).strftime("%-I:%M %p")
    shown = format_phone(digits)
    lines = [f"Text from {shown} at {stamp} CT."]
    if body:
        lines.append(body[:1000])
    for url in media:
        lines.append(f"Photo: {url}")
    note = "\n".join(lines)
    matches = match_leads(digits, leads)
    lead_id = matches[0].get("id") if matches else _known_phone(digits)
    if lead_id and svc is not None:
        prior = str(matches[0].get("notes") or "") if matches else ""
        updates = {"notes": f"{prior}\n\n{note}".strip() if prior else note}
        _write_fields(svc, str(lead_id), updates)
        summary = body[:160] or f"{len(media)} photo(s)"
        _write_activity(svc, str(lead_id), "inbound_sms", summary)
        return str(lead_id)
    from services import missed_call_queue as queue

    label, choice = _extract_project(body or "")
    if not queue.describes_project(body, label):
        # No project yet. Park the text; the follow-up text asks for one.
        summary = (body or "photo")[:200]
        for url in media:
            summary += f" | Photo: {url}"
        queue.park(queue.PARKED_TEXT, digits, summary, when=when)
        return None
    if queue.opted_out(digits):
        return None
    return _lead_from_text(digits, body, media, label, choice, when, note)


def _lead_from_text(
    digits: str,
    body: str,
    media: List[str],
    label: str,
    choice: str,
    when: datetime,
    note: str,
    *,
    human: bool = False,
) -> Optional[str]:
    """Create the Lead for a caller who texted a project (or was qualified)."""
    from services import missed_call_queue as queue

    shown = format_phone(digits)
    session = CallSession("", "+1" + digits, digits)
    session.spoke = True
    session.texted = True
    session.project = label or ("" if human and not body else "texted a project")
    session.project_choice = choice
    session.area = _area_in(body or "")
    session.turns.append({"role": "user", "text": (body or "photo")[:500]})
    fields = lead_fields(session, when, human=human)
    earlier = queue.history(digits)
    if earlier:
        note = f"{note}\n\nEarlier, before this became a lead:\n" + "\n".join(earlier[-12:])
    fields["Notes"] = note[:8000]
    if human:
        fields["Signal found"] = (body or "Marked qualified by hand")[:1000]
        fields["Why lead matters"] = f"{shown} was marked qualified by hand. Ryan should call them back."
    else:
        fields["Signal found"] = (body or "Inbound text")[:1000]
        fields["Why lead matters"] = f"{shown} texted a project. Ryan should call them back."
    new_id = create_inbound_lead(fields)
    if new_id:
        _remember_phone(digits, new_id)
    return new_id


def qualify_number(
    digits: Optional[str],
    leads: List[Dict[str, Any]],
    *,
    name: str = "",
    project: str = "",
    note: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """A human marks a parked number qualified. Returns what happened."""
    if not digits or len(digits) != 10:
        return {"ok": False, "error": "need a 10-digit phone number"}
    if _skip_lead(digits):
        return {"ok": False, "error": "blocklisted number"}
    from services import missed_call_queue as queue
    from services.outbound_contact import opt_out_message

    matches = match_leads(digits, leads)
    if any(opt_out_message(lead) for lead in matches) or queue.opted_out(digits) or digits in _opt_outs:
        return {"ok": False, "error": "opted out"}
    if matches or _known_phone(digits):
        return {"ok": True, "created": False, "lead_id": str((matches[0].get("id") if matches else _known_phone(digits)) or "")}
    when = now or datetime.now(NEW_ORLEANS)
    label, choice = _extract_project(project or "")
    stamp = when.astimezone(NEW_ORLEANS).strftime("%-I:%M %p")
    lines = [f"Marked qualified by hand at {stamp} CT for {format_phone(digits)}."]
    if name:
        lines.append(f"Name: {name[:80]}")
    if project:
        lines.append(f"Project: {project[:200]}")
    if note:
        lines.append(note[:500])
    lead_id = _lead_from_text(
        digits, project, [], label or (project[:60] if project else ""), choice, when,
        "\n".join(lines), human=True,
    )
    return {"ok": bool(lead_id), "created": bool(lead_id), "lead_id": lead_id}


# ---------------------------------------------------------------- finish the call
async def finalize(
    session: CallSession,
    params: Dict[str, str],
    reason: str,
    *,
    load_leads: Callable[[], Awaitable[List[Dict[str, Any]]]],
    research: Optional[Callable[..., Awaitable[Dict[str, Any]]]],
    svc: Any = None,
    now: Optional[datetime] = None,
    send: Optional[Callable[[str], Optional[str]]] = None,
    send_caller: Optional[Callable[[str, str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """One Ryan text, one caller text, one lead write. Safe to call twice."""
    when = now or datetime.now(NEW_ORLEANS)
    with _lock:
        if session.finalized and reason == "transcription":
            already = "transcription"
        elif session.finalized:
            already = "late"
        else:
            session.finalized = True
            already = ""
    sender = send or send_sms
    if already == "transcription":
        return _add_transcription(session, svc, when, sender)
    if already == "late":
        return _attach_late_recording(session, svc, sender)

    try:
        leads = await load_leads()
    except Exception as exc:  # noqa: BLE001
        log.warning("Secretary lead lookup failed: %s", type(exc).__name__)
        leads = []
    if not isinstance(leads, list):
        leads = []
    session.lead_id = persist_call(session, leads, svc, when)
    detail = ryan_detail(session)
    if not text_is_urgent(detail):
        excerpt = urgent_excerpt(session.transcript())
        if excerpt:
            detail = f"{detail}\n{excerpt}".strip() if detail else excerpt

    # Text the caller first (they were told "I'll text you in a few seconds"),
    # then tell Ryan whether the text went out.
    block = caller_sms_block_reason(session.digits, leads, when)
    body = caller_body(session) if not block and session.digits else ""
    if body:
        from services import intake_delivery, intake_store
        from services.outbound_contact import ContactRefused

        if intake_store.configured():
            matched = match_leads(session.digits, leads)
            try:
                body = await asyncio.to_thread(
                    intake_delivery.missed_call_body, body, session.digits, session.lead_id,
                    session.name, matched[0] if matched else {}, when,
                )
            except ContactRefused as exc:
                block = exc.code
            except Exception as exc:
                log.warning("Missed-call intake link unavailable: %s", type(exc).__name__)
                block = "intake link unavailable"
    caller_sms: str
    if block or not session.digits:
        caller_sms = block or "hidden number"
        text_line = f"No text sent ({caller_sms})"
    else:
        lead_ref = session.lead_id or ""
        caller_sender = send_caller or (
            lambda to, text: send_caller_sms(to, text, lead_id=lead_ref, label="Missed-call auto-text")
        )
        sid = caller_sender("+1" + session.digits, body)
        caller_sms = sid or "failed"
        text_line = "Text sent" if sid else "Text FAILED"
        if sid:
            with _lock:
                _confirmations[session.digits] = when
            if svc is not None and session.lead_id:
                _write_activity(
                    svc,
                    session.lead_id,
                    "sms",
                    f"caller confirmation SMS {when.isoformat()}",
                )
    detail = f"{detail}\n{text_line}" if detail else text_line

    async def _reuse_leads() -> List[Dict[str, Any]]:
        return leads

    result = await handle_missed_call(
        params,
        load_leads=_reuse_leads,
        research=research,
        send=send,
        now=when,
        detail=detail,
    )
    result["lead_id"] = session.lead_id
    result["reason"] = reason
    result["caller_sms"] = caller_sms
    session.ryan_alerted = result.get("outcome") in {"matched", "urgent"}
    session.ryan_suppressed = result.get("outcome") == "opted out"
    session.urgent_alerted = result.get("outcome") == "urgent" or (
        session.ryan_alerted and text_is_urgent(detail)
    )
    return result


def _attach_late_recording(session: CallSession, svc: Any, send: Callable[[str], Optional[str]]) -> Dict[str, Any]:
    """A recording that arrives after the hangup text still gets saved."""
    if session.lead_id and svc is not None and session.recording_url:
        line = f"Recording: {session.recording_url}"
        prior = ""
        if hasattr(svc, "get"):
            try:
                current = svc.get(session.lead_id) or {}
                prior = str(current.get("notes") or "")
            except Exception:  # noqa: BLE001
                prior = ""
        if line not in prior:
            _write_fields(svc, session.lead_id, {"notes": f"{prior}\n\n{line}".strip()})
            _write_activity(svc, session.lead_id, "voicemail", session.recording_url)
    follow = _notify_ryan_late(session, send, "")
    return {"outcome": "recording added" if session.recording_url else "already finalized",
            "sms_sid": follow, "lead_id": session.lead_id}


def _add_transcription(
    session: CallSession,
    svc: Any,
    when: datetime,
    send: Callable[[str], Optional[str]],
) -> Dict[str, Any]:
    """A late voicemail transcript updates the lead and, if needed, Ryan."""
    if session.lead_id and svc is not None and session.transcription:
        line = f"Voicemail transcript: {session.transcription[:1000]}"
        prior = ""
        if hasattr(svc, "get"):
            try:
                current = svc.get(session.lead_id) or {}
                prior = str(current.get("notes") or "")
            except Exception:  # noqa: BLE001
                prior = ""
        _write_fields(svc, session.lead_id, {"notes": f"{prior}\n\n{line}".strip()})
        _write_activity(svc, session.lead_id, "voicemail", session.transcription[:240])
    if not session.lead_id and session.transcription:
        from services import missed_call_queue as queue

        extra = f" | rec {session.recording_url}" if session.recording_url.startswith("http") else ""
        queue.park(queue.PARKED_VOICEMAIL, session.digits, session.transcription[:500] + extra, when=when)
    follow = _notify_ryan_late(session, send, session.transcription)
    return {"outcome": "transcription added", "sms_sid": follow, "lead_id": session.lead_id}


def _notify_ryan_late(session: CallSession, send: Callable[[str], Optional[str]], text: str) -> Optional[str]:
    """A recording or transcript that arrives after the hangup.

    Unknown callers get this only when the new words are urgent. A real
    lead who was already alerted still gets a late recording. STOP and
    Do Not Contact never do.
    """
    from services.missed_call_service import alerts_suppressed

    if session.ryan_suppressed or alerts_suppressed(session.digits, []):
        return None
    urgent = (not session.urgent_alerted) and (
        text_is_urgent(text) or text_is_urgent(session.transcript())
    )
    if urgent:
        shown = format_phone(session.digits) if session.digits else "a hidden number"
        bits = [f"URGENT voicemail from {shown}"]
        if text:
            bits.append(text[:180])
        if session.recording_url:
            bits.append(session.recording_url)
        elif session.call_recording_url:
            bits.append(session.call_recording_url)
        session.urgent_alerted = True
        session.told_ryan_no_message = False
        return send(plain_text("\n".join(bits), 450))
    if session.ryan_alerted and session.told_ryan_no_message and (
        text or session.recording_url or session.call_recording_url
    ):
        shown = format_phone(session.digits) if session.digits else "a caller"
        bits = [f"Voicemail from {shown}"]
        if text:
            bits.append(text[:180])
        if session.recording_url:
            bits.append(session.recording_url)
        elif session.call_recording_url:
            bits.append(session.call_recording_url)
        session.told_ryan_no_message = False
        return send(plain_text("\n".join(bits), 450))
    return None


_TERMINAL = {"completed", "busy", "failed", "no-answer", "canceled", "cancelled"}


async def handle_status(params: Dict[str, str], **kwargs: Any) -> Dict[str, Any]:
    status = str(params.get("CallStatus") or "").strip().lower()
    session = remember_call(params)
    if status not in _TERMINAL:
        return {"outcome": "ignored", "status": status}
    if session.finalized:
        return {"outcome": "already finalized", "call_sid": session.call_sid}
    return await finalize(session, params, "hangup", **kwargs)


def inbound_alert(digits: Optional[str], body: str, media: List[str], lead: Optional[Dict[str, Any]]) -> str:
    shown = format_phone(digits) if digits else "a hidden number"
    lines = [f"Text from {shown}"]
    if lead:
        who = str(lead.get("decision_maker") or lead.get("name") or "").strip()
        if who:
            lines.append(who)
    job, _ = _extract_project(body or "")
    area = _area_in(body or "")
    if job:
        lines.append(f"Job: {job}")
    if area:
        lines.append(f"Area: {area}")
    if body:
        lines.append(body[:180])
    if media:
        lines.append(f"{len(media)} photo(s)")
        lines.append(media[0][:160])
    return plain_text("\n".join(lines), 450)


# ---------------------------------------------------------------- text-first replies
def _area_in(text: str) -> str:
    area = _extract_area(text or "")
    if area:
        return area
    match = _ZIP.search(text or "")
    return match.group(0) if match else ""


def is_help(body: str) -> bool:
    return re.sub(r"[^a-z]", "", (body or "").lower()) in _HELP_WORDS


def _texted_recently(digits: str, leads: List[Dict[str, Any]], now: datetime) -> bool:
    """True when we sent this number the call text-back in the last 7 days."""
    with _lock:
        sent_at = _confirmations.get(digits)
    if sent_at and now - sent_at < timedelta(days=7):
        return True
    for lead in match_leads(digits, leads):
        blob = str(lead.get("activity_log_raw") or "") + "\n" + str(lead.get("notes") or "")
        if "caller confirmation SMS" in blob:
            return True
    # A parked caller has no lead; the Outreach Log holds the text we sent.
    from services import missed_call_queue as queue

    return queue.auto_text_sent_within(digits, timedelta(days=7), now)


def _followed_up(digits: str, leads: List[Dict[str, Any]]) -> bool:
    with _lock:
        if digits in _followups:
            return True
    for lead in match_leads(digits, leads):
        blob = str(lead.get("activity_log_raw") or "") + "\n" + str(lead.get("notes") or "")
        if _FOLLOWUP_MARKER in blob:
            return True
    from services import missed_call_queue as queue

    return queue.auto_text_sent_within(
        digits, timedelta(days=3650), label="Text-first follow-up"
    )


def missing_pieces(digits: str, body: str, media: List[str], leads: List[Dict[str, Any]]) -> List[str]:
    """What a text-first reply still lacks: project, area, photo. Looks at
    this text plus earlier texts on the lead, so a second reply that fills
    the gap is not asked again."""
    earlier = " ".join(
        str(lead.get("notes") or "") for lead in match_leads(digits, leads)
    )
    text = f"{earlier} {body or ''}"
    words = [w for w in re.findall(r"[A-Za-z']+", body or "") if len(w) > 2]
    has_project = bool(_extract_project(text)[0]) or len(words) >= 4
    has_area = bool(_area_in(text))
    has_photo = bool(media) or "Photo: http" in earlier
    missing = []
    if not has_project:
        missing.append("project")
    if not has_area:
        missing.append("area")
    if not has_photo:
        missing.append("photo")
    return missing


def followup_text(missing: List[str]) -> str:
    asks = []
    if "project" in missing:
        asks.append("what's the project")
    if "area" in missing:
        asks.append("what neighborhood are you in")
    if asks:
        line = "Thanks! Quick one: " + " and ".join(asks) + "?"
        if "photo" in missing:
            line += " A photo helps too."
        return line
    return "Thanks! Can you send a photo or two of the space?"


def text_first_followup(
    digits: Optional[str],
    body: str,
    media: List[str],
    leads: List[Dict[str, Any]],
    svc: Any,
    lead_id: Optional[str],
    now: Optional[datetime] = None,
    send_caller: Optional[Callable[[str, str], Optional[str]]] = None,
) -> Optional[str]:
    """At most ONE short follow-up per number, only to callers we texted
    back, only when their reply is missing something. Never chit-chat."""
    when = now or datetime.now(NEW_ORLEANS)
    if not digits or phone_mode() != "text_first":
        return None
    if caller_sms_block_reason(digits, [], when) in {"shop number", "owner", "non-lead", "opted out"}:
        return None
    if not _texted_recently(digits, leads, when) or _followed_up(digits, leads):
        return None
    missing = missing_pieces(digits, body, media, leads)
    if not missing:
        return None
    with _lock:
        _followups[digits] = when
    sender = send_caller or (
        lambda to, text: send_caller_sms(to, text, lead_id=str(lead_id or ""), label="Text-first follow-up")
    )
    sid = sender("+1" + digits, followup_text(missing))
    if svc is not None and lead_id:
        _write_activity(svc, str(lead_id), "sms", f"{_FOLLOWUP_MARKER} {when.isoformat()} asked: {','.join(missing)}")
    return sid


def media_urls(params: Dict[str, str]) -> List[str]:
    try:
        count = int(params.get("NumMedia") or 0)
    except (TypeError, ValueError):
        count = 0
    urls = []
    for index in range(min(max(count, 0), 5)):
        url = str(params.get(f"MediaUrl{index}") or "").strip()
        if url.startswith("http://") or url.startswith("https://"):
            urls.append(url[:500])
    return urls
