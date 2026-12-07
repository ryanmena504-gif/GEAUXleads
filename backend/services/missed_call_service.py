"""Missed-call text: Ryan's cell forwards unanswered calls to a Twilio
number, Twilio asks this API what to do, and Ryan gets one text about who
called.

Flow (one call texts Ryan only for a real lead or an urgent call):

1. Ryan's carrier forwards a no-answer / busy / unreachable call to the
   Twilio number (free conditional call forwarding on his cell plan).
2. Twilio POSTs the call to /api/twilio/voice/missed-call. The route checks
   the X-Twilio-Signature header (HMAC with TWILIO_AUTH_TOKEN) instead of
   the app password, answers right away with TwiML, and queues the work.
3. The work matches the caller's number against Contact phone / Phone
   number on the cached lead list (the same single-download reader every
   other screen uses; no extra Airtable pages).
4. Ryan's SMS goes out only when that number is a real lead, or the call
   itself is urgent (a leak, a flood, "ASAP", and the same words on a
   voicemail or the intake timeline). Unknown callers, hidden caller ID,
   and the old auto-created missed-call rows do not text him. Perplexity
   is not called: it only existed to fill that unknown-caller text.
5. When a text is sent, it is one SMS through the Twilio REST API. Never
   retried; a failure is logged and the call is dropped. STOP and Do Not
   Contact never get an alert, even when the words are urgent.

A missed call no longer creates a Lead: it is parked in the Outreach Log and
becomes a Lead only when the caller texts a project or a person qualifies it
(services/missed_call_queue.py).

handle_missed_call still texts only MISSED_CALL_NOTIFY_NUMBER (Ryan).
The phone secretary (services/phone_secretary_service.py) is what talks
to the caller, writes the inbound lead, and sends the caller's
confirmation text. Make still creates permit rows; this path creates
only the inbound-call lead, using fields that already exist.

Settings (Render > API service > Environment):
    TWILIO_ACCOUNT_SID          shared with Twilio Lookup
    TWILIO_AUTH_TOKEN           shared with Twilio Lookup; also signs webhooks
    MISSED_CALL_FROM_NUMBER     the Twilio number, +1504XXXXXXX
    MISSED_CALL_NOTIFY_NUMBER   Ryan's cell, +1504XXXXXXX
    MISSED_CALL_RESEARCH_DAILY_CAP   Perplexity lookups a day for unknown
                                callers (default 5, 0 turns research off)
    MISSED_CALL_TWIML_MODE      "say" (default: short question, then listen)
                                or "reject" (busy signal, Twilio bills $0)
    MISSED_CALL_GREETING        words for the opening <Say> (first 400 characters)
    MISSED_CALL_VOICE           fallback <Say> voice when cached audio is not
                                ready. Default Google.en-US-Chirp3-HD-Aoede.
                                Cached OpenAI TTS (PHONE_TTS_*) plays first.
                                Quotes or other characters that would break
                                the TwiML fall back to that default.
    MISSED_CALL_VOICE_LANGUAGE  <Say> language. Default en-US. A value that
                                is not a language tag falls back to en-US.
    MISSED_CALL_WEBHOOK_URL     exact public URL Twilio calls; set it so the
                                signature check matches behind Render's proxy
    MISSED_CALL_APP_URL         frontend base for the lookup link
    MISSED_CALL_BLOCKLIST       comma list of numbers that never create a record
                                or get a text (defaults live in
                                services/missed_call_queue.py)
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import unicodedata
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from services.field_norm import format_phone, phone_digits

log = logging.getLogger("bloodhound.missed_call")

WEBHOOK_PATH = "/api/twilio/voice/missed-call"
NEW_ORLEANS = ZoneInfo("America/Chicago")
DEFAULT_APP_URL = "https://geauxleads-1.onrender.com"
DEFAULT_GREETING = (
    "Hey, this is Ryan's assistant with The Shirtless Handyman. "
    "He's on a job right now. What can I help you with?"
)
# Paths Twilio calls after the opening. The number's VoiceUrl stays the
# missed-call route. These are the action URLs we put in the TwiML.
SECRETARY_PATHS = {
    "turn": "/api/twilio/voice/missed-call/turn",
    "recording": "/api/twilio/voice/missed-call/recording",
    "transcription": "/api/twilio/voice/missed-call/transcription",
    "status": "/api/twilio/voice/missed-call/status",
}
# Twilio <Say> voice is "{Provider}.{Voice}". This is only the fallback:
# the secretary plays cached OpenAI TTS audio (services/voice_audio.py) when
# it is ready. Google Chirp3-HD Aoede sounds less robotic than Polly
# Joanna-Generative and is billed at the same Twilio generative TTS rate
# (https://www.twilio.com/docs/voice/twiml/say/text-speech).
DEFAULT_VOICE = "Google.en-US-Chirp3-HD-Aoede"
DEFAULT_VOICE_LANGUAGE = "en-US"
SMS_MAX_CHARS = 306  # two GSM-7 segments (153 each); keeps each text at <= 2 billed segments

_PHONE_KEYS = ("contact_phone", "phone", "phone_number", "phone_alt")
_QUEUE_RANK = {"Ready to Contact": 0, "Contacted": 1}
_CALLER_LINE = re.compile(r"^\s*CALLER:\s*(.+?)\s*$", re.I | re.M)
_UNKNOWN_CALLER = {"unknown", "none", "n/a", "not found", "none found"}
_ASCII_SWAP = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
                             "\u2013": "-", "\u2014": "-", "\u00b7": "|", "\u2026": "..."})
_WITHHELD = ("anonymous", "unknown", "restricted", "private", "unavailable")
# man/woman, or Provider.Voice (Polly.Joanna-Generative,
# Google.en-US-Chirp3-HD-Aoede). No quotes, brackets, or whitespace.
_SAY_VOICE_RE = re.compile(
    r"^(?:man|woman|[A-Za-z][A-Za-z0-9]{0,32}\.[A-Za-z0-9][A-Za-z0-9._-]{0,80})$"
)
_SAY_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){1,3}$")
_XML_ATTR = {'"': "&quot;", "'": "&apos;"}


# ---------------------------------------------------------------- settings
def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def research_daily_cap() -> int:
    raw = _env("MISSED_CALL_RESEARCH_DAILY_CAP", "5")
    try:
        value = int(raw)
    except ValueError:
        return 5
    return max(0, min(value, 50))


def twiml_mode() -> str:
    return "reject" if _env("MISSED_CALL_TWIML_MODE").lower() == "reject" else "say"


def _say_setting(name: str, default: str, pattern: re.Pattern) -> str:
    """Env value when it is safe to put in a TwiML attribute, else default."""
    raw = _env(name, default)
    if pattern.fullmatch(raw):
        return raw
    log.warning("Missed-call %s=%r is not a usable Twilio value; using %s",
                name, raw[:60], default)
    return default


def config_error() -> Optional[str]:
    """None when everything needed to text Ryan is set. Never echoes values."""
    missing = [
        name
        for name in (
            "TWILIO_ACCOUNT_SID",
            "TWILIO_AUTH_TOKEN",
            "MISSED_CALL_FROM_NUMBER",
            "MISSED_CALL_NOTIFY_NUMBER",
        )
        if not _env(name)
    ]
    if missing:
        return "Missing on the API service: " + ", ".join(missing)
    return None


def credentials_check() -> Dict[str, Any]:
    """Free, read-only Twilio check that the SID/token pair works and owns the
    from-number. Sends nothing and never echoes a value.

    Webhook signatures only prove TWILIO_AUTH_TOKEN; the SMS also needs
    TWILIO_ACCOUNT_SID to belong to that same token. A mismatch lets calls in
    (200) but every text fails with Twilio 401 / 20003.
    """
    names = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
             "MISSED_CALL_FROM_NUMBER", "MISSED_CALL_NOTIFY_NUMBER", "MISSED_CALL_WEBHOOK_URL")
    out: Dict[str, Any] = {
        "env_present": {n: bool(_env(n)) for n in names},
        "credentials_ok": None, "from_number_on_account": None, "error": None,
    }
    if config_error():
        out["error"] = config_error()
        return out
    try:
        from twilio.http.http_client import TwilioHttpClient  # type: ignore
        from twilio.rest import Client  # type: ignore

        client = Client(_env("TWILIO_ACCOUNT_SID"), _env("TWILIO_AUTH_TOKEN"),
                        http_client=TwilioHttpClient(timeout=15, max_retries=0))
        client.api.v2010.accounts(_env("TWILIO_ACCOUNT_SID")).fetch()
        out["credentials_ok"] = True
        numbers = client.incoming_phone_numbers.list(
            phone_number=_env("MISSED_CALL_FROM_NUMBER"), limit=1)
        out["from_number_on_account"] = bool(numbers)
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        status = getattr(e, "status", None)
        if out["credentials_ok"] is None:
            out["credentials_ok"] = False
        out["error"] = f"{type(e).__name__} status={status} code={code}"
        if status == 401 or code == 20003:
            out["error"] += (": TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN are not a pair. "
                             "Copy both from the same Twilio Console account page "
                             "(the account that owns the missed-call number).")
    return out


# ---------------------------------------------------------------- signature
def public_origin() -> str:
    """Scheme and host Twilio used, without a path.

    PUBLIC_BACKEND_URL wins. Otherwise the origin of MISSED_CALL_WEBHOOK_URL
    is used, so a Gather action is the same host the signature check uses.
    """
    configured = _env("PUBLIC_BACKEND_URL").rstrip("/")
    if configured.startswith("http://") or configured.startswith("https://"):
        return configured
    webhook = _env("MISSED_CALL_WEBHOOK_URL")
    if not webhook:
        return ""
    parts = urlsplit(webhook)
    if parts.scheme in ("http", "https") and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return ""


def secretary_url(kind: str) -> str:
    """Absolute URL for a secretary webhook, or the path when no host is set."""
    path = SECRETARY_PATHS[kind]
    origin = public_origin()
    return f"{origin}{path}" if origin else path


def public_webhook_url(path: str, query: str, request_url: str, headers: Any) -> str:
    """URL to check a Twilio signature against for routes other than the opening.

    The opening route keeps MISSED_CALL_WEBHOOK_URL verbatim. Gather, Record,
    and status callbacks are signed against the URL we put in the TwiML.
    """
    origin = public_origin()
    if origin:
        url = origin + path
        if query:
            url += "?" + query
        return url
    return webhook_url(request_url, headers)


def webhook_url(request_url: str, headers: Any) -> str:
    """The URL Twilio signed.

    Render terminates TLS, so the app may see http:// while Twilio signed
    https://. MISSED_CALL_WEBHOOK_URL removes the guesswork; without it the
    forwarded proto header is used.
    """
    configured = _env("MISSED_CALL_WEBHOOK_URL")
    if configured:
        return configured
    proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    if proto and request_url.startswith("http://") and proto == "https":
        return "https://" + request_url[len("http://"):]
    return request_url


def signature_valid(url: str, params: Dict[str, str], signature: str) -> bool:
    token = _env("TWILIO_AUTH_TOKEN")
    if not token or not signature:
        return False
    try:
        from twilio.request_validator import RequestValidator  # type: ignore
    except ImportError:  # pragma: no cover
        log.error("twilio package missing; refusing missed-call webhook")
        return False
    return bool(RequestValidator(token).validate(url, params, signature))


# ---------------------------------------------------------------- TwiML
def say_voice() -> str:
    """<Say> voice for the greeting and for outbound calls. Same env, same fallback."""
    return _say_setting("MISSED_CALL_VOICE", DEFAULT_VOICE, _SAY_VOICE_RE)


def say_language() -> str:
    """<Say> language. Joanna Generative is en-US; a bad tag falls back to en-US."""
    return _say_setting("MISSED_CALL_VOICE_LANGUAGE", DEFAULT_VOICE_LANGUAGE, _SAY_LANGUAGE_RE)


def opening_greeting() -> str:
    """Words for the first <Say>. Capped so a custom env value stays short."""
    return _env("MISSED_CALL_GREETING", DEFAULT_GREETING)[:400]


def twiml_response() -> str:
    if twiml_mode() == "reject":
        # Twilio does not answer or bill a call whose first verb is Reject.
        return '<?xml version="1.0" encoding="UTF-8"?><Response><Reject reason="busy"/></Response>'
    # Imported here so this module can load without the secretary loaded,
    # and the secretary can import the helpers above.
    from services.phone_secretary_service import opening_twiml
    return opening_twiml()


# ---------------------------------------------------------------- matching
def caller_digits(value: Any) -> Optional[str]:
    """10-digit NANP number, or None for a withheld / foreign / odd caller ID."""
    text = str(value or "").strip().lower()
    if not text or any(word in text for word in _WITHHELD):
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else None


def match_leads(digits: Optional[str], leads: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Leads whose phone fields end in the same 10 digits, most actionable first."""
    if not digits:
        return []
    found = []
    for lead in leads:
        for key in _PHONE_KEYS:
            raw = re.sub(r"\D", "", str(lead.get(key) or ""))
            candidate = phone_digits(lead.get(key)) or ""
            # A cell holding two numbers ("504-... / 985-...") still matches.
            if (candidate and candidate[-10:] == digits) or (len(raw) > 11 and digits in raw):
                found.append(lead)
                break
    found.sort(key=lambda o: (
        _QUEUE_RANK.get(str(o.get("current_queue") or "").strip(), 9),
        -(o.get("governed_priority_score") or 0),
    ))
    return found


# ---------------------------------------------------------------- research budget
class ResearchBudget:
    """Per-day cap, one lookup per number per day, stop after a failure.

    In memory: a Render restart resets the count, which can only lower
    spend that day by at most one cap's worth. Good enough at 5 a day.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._day = ""
        self._used = 0
        self._numbers: Dict[str, Optional[str]] = {}
        self._tripped = False

    def _roll(self, day: str) -> None:
        if day != self._day:
            self._day, self._used, self._numbers, self._tripped = day, 0, {}, False

    def claim(self, digits: str, day: str, cap: int) -> str:
        """'ok' to spend one call, otherwise the reason it is skipped."""
        with self._lock:
            self._roll(day)
            if cap <= 0:
                return "research off"
            if self._tripped:
                return "paused after a failed lookup today"
            if digits in self._numbers:
                return "already looked up today"
            if self._used >= cap:
                return f"daily cap of {cap} reached"
            self._used += 1
            self._numbers[digits] = None
            return "ok"

    def remember(self, digits: str, day: str, caller: Optional[str]) -> None:
        with self._lock:
            self._roll(day)
            self._numbers[digits] = caller

    def cached(self, digits: str, day: str) -> Optional[str]:
        with self._lock:
            self._roll(day)
            return self._numbers.get(digits)

    def trip(self, day: str) -> None:
        with self._lock:
            self._roll(day)
            self._tripped = True


_budget = ResearchBudget()
_seen_calls: Dict[str, bool] = {}
_seen_lock = threading.Lock()


def first_time_seen(call_sid: str) -> bool:
    """Twilio can re-send a webhook; only the first one does any work."""
    if not call_sid:
        return True
    with _seen_lock:
        if call_sid in _seen_calls:
            return False
        if len(_seen_calls) > 2000:
            _seen_calls.clear()
        _seen_calls[call_sid] = True
        return True


def parse_caller(answer: str) -> Optional[str]:
    m = _CALLER_LINE.search(answer or "")
    if not m:
        return None
    name = m.group(1).strip().strip(".").strip()
    if not name or name.lower() in _UNKNOWN_CALLER:
        return None
    return name[:80]


# ---------------------------------------------------------------- SMS text
def _first(lead: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = lead.get(key)
        if isinstance(value, (list, tuple)):
            value = next((v for v in value if v), None)
        if value not in (None, "", 0):
            return str(value).strip()
    return ""


def _clip(text: str, limit: int = SMS_MAX_CHARS) -> str:
    # Plain ASCII keeps the text in GSM-7 (153 chars a segment). One curly
    # quote or emoji flips it to UCS-2 (67 a segment) and triples the bill.
    text = unicodedata.normalize("NFKD", text.translate(_ASCII_SWAP))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def plain_text(text: str, limit: int = 450) -> str:
    """ASCII SMS body, clipped. Shared with the secretary and inbound texts."""
    return _clip(text, limit)


def build_sms(
    *,
    caller: str,
    digits: Optional[str],
    when: datetime,
    lead: Optional[Dict[str, Any]] = None,
    extra_matches: int = 0,
    carrier_name: str = "",
    research_name: Optional[str] = None,
    research_note: str = "",
    app_url: str = "",
    detail: str = "",
) -> str:
    stamp = when.astimezone(NEW_ORLEANS).strftime("%-I:%M %p")
    shown = format_phone(digits) if digits else (caller or "a hidden number")
    lines = [f"Missed call {stamp} CT from {shown}"]
    if lead:
        who = _first(lead, "decision_maker", "owner", "name") or "a lead"
        lines.append(f"GEAUXleads: {who}")
        place = _first(lead, "project_address", "address")
        if place:
            lines.append(place)
        bits = [b for b in (
            _first(lead, "project_type"),
            _first(lead, "status", "current_queue"),
        ) if b]
        if bits:
            lines.append(" | ".join(bits))
        if extra_matches:
            lines.append(f"+{extra_matches} more lead(s) with this number")
    else:
        lines.append("Not in GEAUXleads")
        if carrier_name:
            lines.append(f"Caller ID name: {carrier_name}")
        if research_name:
            lines.append(f"Web: {research_name}")
        elif research_note:
            lines.append(research_note)
    if detail:
        lines.append(detail)
    if digits and app_url:
        lines.append(f"{app_url.rstrip('/')}/lookup?phone=%2B1{digits}")
    # A transcript needs a third segment. The plain missed-call text stays
    # inside two so the existing alerts do not get more expensive.
    limit = 450 if detail else SMS_MAX_CHARS
    return _clip("\n".join(lines), limit)


# ---------------------------------------------------------------- send
def send_sms(body: str) -> Optional[str]:
    """One REST call. Returns the message SID, or None after logging a failure."""
    try:
        from twilio.http.http_client import TwilioHttpClient  # type: ignore
        from twilio.rest import Client  # type: ignore

        client = Client(
            _env("TWILIO_ACCOUNT_SID"),
            _env("TWILIO_AUTH_TOKEN"),
            # max_retries=0 pinned so the HTTP layer never re-sends a paid
            # text, whatever a future SDK default becomes.
            http_client=TwilioHttpClient(timeout=15, max_retries=0),
        )
        msg = client.messages.create(
            to=_env("MISSED_CALL_NOTIFY_NUMBER"),
            from_=_env("MISSED_CALL_FROM_NUMBER"),
            body=body,
        )
        return getattr(msg, "sid", None)
    except Exception as e:  # noqa: BLE001 - log and stop, never retry
        log.warning("Missed-call SMS failed, not retrying: %s %s",
                    type(e).__name__, str(e)[:200])
        return None


# ---------------------------------------------------------------- who is worth an alert
# There is no "Urgent" column. Priority is Hot / Warm / Cold (fit, not
# urgency — the Dec 3 missed-call rows were created Hot). The intake form's
# Timeline choice "ASAP" is stored in the lead's notes. A call, voicemail,
# or text is urgent when it says so in plain words.
_URGENT_RE = re.compile(
    r"\b(?:urgent|emergenc(?:y|ies)|asap|leak\w*|flood(?:ing|ed|s)?|water\s+damage)\b",
    re.I,
)
# The public intake form stores this in the lead notes. There is no
# separate urgency column.
_TIMELINE_ASAP = re.compile(r"timeline\s*[:|]\s*asap\b", re.I)
_DNC_NOTE = re.compile(r"\b(?:do not contact|do not call|don'?t call|dnc)\b", re.I)
_JUNK_SIGNAL = {"inbound phone call", "inbound call"}
_INBOUND_SOURCES = {"", "other", "inbound call", "phone/text", "missed call"}


def text_is_urgent(text: str) -> bool:
    """True when the words themselves ask for a fast call-back."""
    return bool(_URGENT_RE.search(text or ""))


def urgent_excerpt(text: str, window: int = 80) -> str:
    """A short slice around the urgency words, or "" when there are none."""
    match = _URGENT_RE.search(text or "")
    if not match:
        return ""
    start = max(0, match.start() - 40)
    return (text or "")[start:match.end() + window].strip()


def lead_is_urgent(lead: Dict[str, Any]) -> bool:
    """True when this lead is already marked urgent.

    Priority Hot / Warm / Cold is a fit score, not urgency. An explicit
    priority value that says "urgent", or the intake form's Timeline ASAP,
    is. Old call notes are not: a quoted "emergency" on a junk row would
    page Ryan on every later hang-up. The current call, voicemail, or text
    is judged on its own words.
    """
    priority = str(lead.get("priority_raw") or lead.get("priority") or "")
    if text_is_urgent(priority):
        return True
    return bool(_TIMELINE_ASAP.search(_why(lead)))


def _signal(lead: Dict[str, Any]) -> str:
    return str(lead.get("signal_type") or lead.get("signal_found") or "").strip().lower()


def _why(lead: Dict[str, Any]) -> str:
    return "\n".join(
        str(lead.get(key) or "")
        for key in ("recommendation_reason", "why_lead_matters", "notes")
    )


def is_junk_missed_call_lead(lead: Dict[str, Any]) -> bool:
    """True for an auto-created missed-call stub, not a real lead.

    Before Dec 4 the phone path (and the Make scenario beside it) wrote a
    Leads row for every missed call: Source "Other ", Signal found
    "Inbound phone call", often Priority Hot / score 90, name equal to the
    phone number, no project. The Dec 4 cleanup rewrote those to Cold and
    put "missed-call cleanup" / "Not a lead unless they text a project" in
    Why lead matters. A later stated project, or a hand qualification,
    makes the row real.
    """
    blob = _why(lead).lower()
    if "qualified by hand" in blob:
        return False
    try:
        from services.ai_call_service import stated_project

        if stated_project(lead):
            return False
    except Exception:  # noqa: BLE001 - a stub with no readable project stays a stub
        pass
    cleanup = "missed-call cleanup" in blob or "not a lead unless" in blob
    stub = _signal(lead) in _JUNK_SIGNAL
    if not cleanup and not stub:
        return False
    source = str(lead.get("source") or "").strip().lower()
    return cleanup or source in _INBOUND_SOURCES


def real_lead_matches(matches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Lead matches that should text Ryan. Junk missed-call stubs drop out."""
    return [lead for lead in matches if not is_junk_missed_call_lead(lead)]


def alerts_suppressed(digits: Optional[str], leads: List[Dict[str, Any]]) -> bool:
    """STOP or Do Not Contact. Urgency does not override this."""
    if digits:
        from services.missed_call_queue import opted_out

        if opted_out(digits):
            return True
        try:
            from services.phone_secretary_service import _opt_outs

            if digits in _opt_outs:
                return True
        except Exception:  # noqa: BLE001 - the in-memory set is an extra, not the record
            pass
    from services.outbound_contact import opt_out_message

    for lead in leads or []:
        try:
            if opt_out_message(lead):
                return True
        except Exception:  # noqa: BLE001 - a sparse row still counts if the notes say DNC
            pass
        if _DNC_NOTE.search(_why(lead)):
            return True
    return False


# ---------------------------------------------------------------- the job
ResearchFn = Callable[[str, str], Awaitable[Dict[str, Any]]]
LeadsFn = Callable[[], Awaitable[List[Dict[str, Any]]]]
SendFn = Callable[[str], Optional[str]]


async def handle_missed_call(
    params: Dict[str, str],
    *,
    load_leads: LeadsFn,
    research: Optional[ResearchFn],
    send: Optional[SendFn] = None,
    now: Optional[datetime] = None,
    budget: Optional[ResearchBudget] = None,
    detail: str = "",
) -> Dict[str, Any]:
    """Text Ryan only for a real lead or an urgent call. Never researches.

    `research` and `budget` stay in the signature so existing callers keep
    working. Unknown numbers used to spend one Perplexity lookup to fill
    the "who is this" text. That text is no longer sent, so the lookup is
    not made.
    """
    del research, budget  # kept for callers; no longer spent
    send = send or send_sms
    now = now or datetime.now(NEW_ORLEANS)
    caller = str(params.get("From") or "")
    digits = caller_digits(caller)
    result: Dict[str, Any] = {
        "call_sid": params.get("CallSid"),
        "matched": 0,
        "researched": False,
        "sms_sid": None,
        "outcome": "no alert",
    }

    notify = caller_digits(_env("MISSED_CALL_NOTIFY_NUMBER"))
    forwarded_hidden = bool(digits and notify and digits == notify)
    hidden = forwarded_hidden or digits is None
    if forwarded_hidden:
        # Carrier sent Ryan's own number. The real caller is unknown, so
        # don't look his lead up and don't text him unless the call is urgent.
        digits = None

    leads: List[Dict[str, Any]] = []
    if digits:
        try:
            leads = await load_leads()
        except Exception as e:  # noqa: BLE001
            log.warning("Missed-call lead lookup failed: %s", str(e)[:200])
    matches = match_leads(digits, leads)
    real = real_lead_matches(matches)
    result["matched"] = len(real)

    if digits and alerts_suppressed(digits, matches):
        result["outcome"] = "opted out"
        return result

    urgent = text_is_urgent(detail) or text_is_urgent(str(params.get("TranscriptionText") or ""))
    if not urgent:
        urgent = any(lead_is_urgent(lead) for lead in matches)
        if urgent and not text_is_urgent(detail):
            for lead in matches:
                if not lead_is_urgent(lead):
                    continue
                priority = str(lead.get("priority_raw") or lead.get("priority") or "")
                mark = _TIMELINE_ASAP.search(_why(lead))
                line = mark.group(0) if mark else f"Priority: {priority}"
                detail = f"{detail}\n{line}".strip() if detail else line
                break
    if not real and not urgent:
        if hidden:
            result["outcome"] = (
                "caller id hidden by forwarding" if forwarded_hidden else "hidden caller"
            )
        elif matches:
            result["outcome"] = "junk lead"
        else:
            result["outcome"] = "unknown caller"
        return result

    shown_caller = "" if hidden else caller
    body = build_sms(
        caller=shown_caller,
        digits=None if hidden else digits,
        when=now,
        lead=real[0] if real else None,
        extra_matches=max(0, len(real) - 1),
        carrier_name="" if hidden else str(params.get("CallerName") or "").strip(),
        app_url="" if hidden else _env("MISSED_CALL_APP_URL", DEFAULT_APP_URL),
        detail=detail,
    )
    if urgent:
        body = _clip("URGENT " + body, 450 if detail else SMS_MAX_CHARS)
    if forwarded_hidden and urgent:
        body = _clip(
            "URGENT missed call. Caller ID was hidden by forwarding.\n" + (detail or body),
            450,
        )
    result["sms_sid"] = send(body)
    result["outcome"] = "matched" if real else "urgent"
    return result
