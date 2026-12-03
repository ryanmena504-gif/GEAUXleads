"""AI follow-up calls: call back people who reached out first, answer
questions, agree a price inside Ryan's private range, and book the walkthrough.

OFF by default. AI_CALLS:
    off   (default) nothing dials; /simulate still works (no Twilio)
    test  only POST /api/ai-calls/test, which calls Ryan's own phone
    on    POST /api/ai-calls/lead/{id} may call a lead that passed every check

Guardrails, all enforced in code (the model cannot override them):
  * Only leads that contacted us first: an inbound call or text on the lead's
    Activity Log / Notes, or a reply / consent flag. Never a cold public-record
    lead. Opt-outs, Do Not Contact, 9am-6pm lead-local window, and at most one
    AI call per lead per 24 hours (two total) are checked before dialing.
  * Prices come only from the private price book (ai_call_pricing.py, read
    from the environment). The model never sees a number: it says what it
    wants to do ("quote", "counter", "accept") and the code picks the price,
    stepping from open down to the floor, never below. Any dollar figure the
    model writes on its own is thrown away.
  * Says it is Ryan's assistant, and admits it is an AI assistant if asked.
    Never claims to be Ryan. Never claims licensed or insured beyond the truth.
  * On outbound calls the assistant stays quiet until the callee answers
    (any first words). After that utterance ends it gives a short intro.
    If nobody speaks for about 7 seconds it offers a soft "Hi, is this {name}?"
    A machine or voicemail is hung up on; we do not leave a message.
  * Spoken lines never include an exact dollar amount or a per-square-foot
    rate: only a vague ballpark, then a free walkthrough where Ryan prices it.
  * One try per paid call (Twilio, OpenAI, Square). Nothing is retried.

After the call: Leads gets the outcome and transcript, a Jobs row is added
when a price was agreed or a walkthrough booked, the customer gets one
summary text (with a Square deposit link when configured), and Ryan gets one
summary text.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from services import ai_call_pricing as pricing
from services import voice_audio
from services.field_norm import format_phone

log = logging.getLogger("bloodhound.ai_call")

CHICAGO = ZoneInfo("America/Chicago")
MODEL = "gpt-4o-mini"
MAX_TURNS = 14
CALL_OPEN, CALL_CLOSE = 9, 18
JOBS_TABLE = "tblye2vOwAli05sEw"
# Jobs table field IDs (field IDs survive renames).
F_JOB_NAME = "fldzRX4kyFAbbqHL3"
F_JOB_LEAD = "fldmkjJOQyvKflJrf"
F_JOB_SOURCE = "fldJjx6jHrHKrscMK"
F_JOB_TYPE = "fldgceCZ0lWzykUSw"
F_JOB_SQFT = "fldxUBSqcEKmJHUQV"
F_JOB_STATUS = "fldmor27k5gYCLDBn"
F_JOB_VISIT_DATE = "fldrH81kC8y809LT8"
JOB_TYPE_CHOICE = {
    "tub_to_shower": "tub-to-shower",
    "full_bath": "full bath",
    "microcement_shower": "microcement shower",
    "venetian_plaster": "Venetian plaster",
    "venetian_plaster_custom": "Venetian plaster",
}
ACTIVITY_KIND = "ai_call"

_XML_ATTR = {'"': "&quot;", "'": "&apos;"}
_HINTS = "shower, microcement, plaster, Venetian, tub to shower, bathroom, walkthrough, deposit, Uptown, Metairie"
_INBOUND_MARKERS = (
    "inbound_call", "inbound_sms", "inbound call", "text from ", "texted the shop",
    "explee", "replied", "reply received", "web form", "public_intake", "intake form",
)
_LICENSE_LINE = (
    "Ryan holds a Louisiana business license, and his city license and insurance "
    "are in progress right now."
)
_AI_LINE = "I'm Ryan's AI assistant. I help him follow up so nobody waits on a callback."
_FALLBACK_LINE = "Sorry, I'm having a little trouble on my end. I'll have Ryan give you a call himself. Thanks so much!"
# One slow or garbled model turn is not an outage: ask them to repeat and keep the call going.
_REPEAT_LINE = "Sorry, I missed part of that. Could you say that one more time?"
_SILENT_LINE = "Sounds like now's not a good time. I'll send you a quick text instead. Bye now!"
_VOICEMAIL_LINE = (
    "Hi, this is Ryan's assistant at The Shirtless Handyman, following up on your project. "
    "I'll send you a quick text, and you can reply there anytime. Thanks!"
)
_GOODBYE_LINE = "Thanks so much. Have a great day!"

_MONEY = re.compile(
    r"\$\s?\d|\b\d[\d,.]*\s*(?:k\b|grand\b|dollars?\b|bucks\b)|"
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty)\s+"
    r"(?:thousand|hundred)\b|"
    r"\b\d[\d,.]*\s*(?:per|a|an)\s*(?:sq\.?|square)\s*f|"
    r"\bper[- ]square[- ]foot\b",
    re.I,
)
_LICENSE_LIE = re.compile(
    r"\bfully (?:licensed|insured)\b|\blicensed and insured\b|\bbonded\b|"
    r"\b(?:he|ryan|we) (?:is|are|'s|'re) (?:licensed|insured)\b|"
    r"\binsurance is (?:active|current|in place)\b",
    re.I,
)
_CLAIMS_RYAN = re.compile(r"\b(?:i am|this is|i'm) ryan\b(?!'s)", re.I)
_DENIES_AI = re.compile(
    r"\b(?:i'm|i am) (?:not (?:a |an )?(?:robot|ai|bot|machine|computer)|a real person|human)\b",
    re.I,
)
_AI_ASK = re.compile(
    r"\b(?:"
    r"are you (?:a |an )?(?:robot|ai|bot|machine|computer|real person|human)|"
    r"is this (?:a |an )?(?:robot|ai|bot|machine|computer)|"
    r"are you (?:even )?real|are you (?:even )?a (?:real )?person|"
    r"is this (?:even )?a (?:real )?person|"
    r"am i talking to (?:a |an )?(?:robot|ai|bot|person|human)"
    r")\b",
    re.I,
)
_ADMITS_AI = re.compile(
    r"\b(?:ai assistant|i(?:'m| am) (?:an? )?(?:ai|robot|bot)|artificial intelligence)\b",
    re.I,
)
_PUSHBACK = re.compile(
    r"\b(?:"
    r"too (?:high|much|expensive)|way too|out of (?:my )?budget|can'?t afford|"
    r"pricey|steep|cheaper|come down|lowest|best (?:price|you can do)|"
    r"all i(?:'?ve| have) got|final offer|can you do|is that the best|"
    r"any (?:lower|better)|won'?t go (?:that )?high"
    r")\b",
    re.I,
)
_CANT_SIZE = re.compile(
    r"\b(?:"
    r"don'?t know the size|haven'?t measured|can'?t measure|"
    r"no (?:photos?|pictures?)|don'?t have (?:a )?(?:photos?|pictures?)|"
    r"just give me a (?:ballpark |rough )?number|give me a (?:ballpark |rough )?number|"
    r"what do people usually pay|how much do (?:people|you usually)|"
    r"i really can'?t|have no idea (?:how big|the size)"
    r")\b",
    re.I,
)
_RYAN_WILL_CALL = re.compile(
    r"\b(?:ryan will call|have ryan call|ryan(?:'s)? going to call)\b",
    re.I,
)
_LOWEST = re.compile(
    r"\b(?:lowest|best you can do|bottom (?:dollar|price)|as low as (?:you|it) can)\b",
    re.I,
)
_ACCEPT = re.compile(
    r"\b(?:"
    r"let'?s do it|let us do it|"
    r"sounds good|sounds great|sounds perfect|"
    r"that works|"
    r"i(?:'ll| will) take (?:it|that)|"
    r"we(?:'ll| will) take (?:it|that)|"
    r"(?:it'?s a )?deal\b|"
    r"i(?:'m| am) in|"
    r"in the ballpark|"
    r"go for it|let'?s go with (?:that|it)|"
    r"book it"
    r")\b",
    re.I,
)
_ONES = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

_SYSTEM_PROMPT = """You are on a phone call for Ryan at The Shirtless Handyman in New Orleans (microcement showers and floors, tub-to-shower conversions, full bathrooms, Venetian plaster). This person contacted us first; you are calling them back.

You are Ryan's assistant. If asked whether you are a robot, AI, or a real person, say plainly that you are Ryan's AI assistant. Never imply you are human and never say you are Ryan.

Voice: warm, relaxed, New Orleans. ONE short sentence, two at most, under 25 words. One question at a time. If they interrupt, joke, say it's a test, or are unclear, answer naturally in a few words or ask one short clarifying question, then steer back. Always give a "say".

Flow:
1. Learn the job type and rough size (square feet or dimensions). A standard tub or shower alcove is fine for package jobs.
2. Once the job type is known, action "quote" (the system gives a vague ballpark and offers a free walkthrough; Ryan gives the exact number there).
3. They push back or name a number: "counter", with their number in customer_offer (only a number they actually said).
4. They agree ("let's do it", "that works"): "accept".
5. Can't be sized, unusual, they want Ryan to see it first, or the price doesn't work after a counter: "visit".
6. They pick a walkthrough time: "book_visit", slot 0 or 1.
7. Wants Ryan himself: "human" (say Ryan will call, don't schedule). Not interested: "decline". Stop calling: "optout". Call later: "callback". Done: "goodbye".

Rules:
- NEVER say a dollar amount, a per-square-foot rate, or any exact price. The system only gives a vague ballpark and steers to a free walkthrough.
- Licensing or insurance: say exactly "Ryan holds a Louisiana business license, and his city license and insurance are in progress right now." Never say licensed and insured.
- Not included: plumbing by a licensed plumber, glass, fixtures, haul-off. Ryan does a quick walkthrough first; hidden damage is quoted separately.
- A deposit only starts the job and buys materials; the rest is due when the work is done. Never say it holds a spot or a walkthrough, and never ask for one just to book a walkthrough.
- Use "counter" only on pushback or a lower number. A plain "what does it cost?" after a quote is not a counter.
- If they can't or won't give a size or photos after you asked, choose "visit".

Job types (job_type): {job_types}

Reply with JSON only, keys in this order, and leave out job_type, sqft, customer_offer and slot when unknown:
{{"action": "ask", "job_type": "", "sqft": null, "customer_offer": null, "slot": null, "say": "one short spoken sentence"}}
action is one of: ask, quote, counter, accept, visit, book_visit, callback, human, decline, optout, goodbye.
"""

_sessions: Dict[str, "AICall"] = {}
_by_sid: Dict[str, str] = {}
_recent: Dict[str, datetime] = {}
_placed: List[datetime] = []  # every real outbound AI call this process placed (pacing)
_lock = threading.Lock()

# Pacing: automatic AI calls go one at a time with real spacing. There is no wave mode.
DEFAULT_MIN_GAP_MIN = 15
DEFAULT_DAILY_CAP = 5


# ---------------------------------------------------------------- settings
def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def mode() -> str:
    raw = _env("AI_CALLS", "off").lower()
    return raw if raw in {"test", "on"} else "off"


def status() -> Dict[str, Any]:
    """Safe to show: no prices, no secrets."""
    from services.outbound_contact import config_error

    book = pricing.load()
    return {
        "mode": mode(),
        "pricing_loaded": bool(book),
        "pricing_version": (book or {}).get("version"),
        "job_types": pricing.job_types(book),
        "deposit_pct_set": bool(book and pricing.deposit_amount(book, 1000)),
        "square": "api" if _square_api_ready() else ("static_link" if _env("SQUARE_DEPOSIT_URL") else "off"),
        "cashapp": bool(cashapp_url()),
        "venmo": bool(venmo_url()),
        "calendar": "ics" if _env("RYAN_CALENDAR_ICS_URL") else "off",
        "openai": bool(_env("OPENAI_API_KEY")),
        "twilio_config_error": config_error(need_owner=True),
    }


# ---------------------------------------------------------------- who we may call
def _blob(lead: Dict[str, Any]) -> str:
    return "\n".join(
        str(lead.get(key) or "") for key in ("activity_log_raw", "notes", "source", "source_category")
    ).lower()


def contacted_us_first(lead: Dict[str, Any]) -> bool:
    from services.outbound_contact import has_consent

    if has_consent(lead):
        return True
    blob = _blob(lead)
    return any(marker in blob for marker in _INBOUND_MARKERS)


def _ai_calls_on_lead(lead: Dict[str, Any]) -> List[datetime]:
    stamps = []
    for line in str(lead.get("activity_log_raw") or "").splitlines():
        if ACTIVITY_KIND not in line:
            continue
        match = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?", line)
        if not match:
            stamps.append(datetime.min.replace(tzinfo=CHICAGO))
            continue
        try:
            stamp = datetime.fromisoformat(match.group(0).replace("Z", "+00:00"))
        except ValueError:
            continue
        stamps.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=CHICAGO))
    return stamps


_PROJECT_WORDS = (
    "shower", "bath", "tub", "tile", "plaster", "microcement", "tadelakt", "floor", "wall", "remodel",
    "renovat", "kitchen", "counter", "vanity", "walkthrough", "estimate", "quote", "repair", "refinish",
    "waterproof", "leak",
)
_CALLBACK_WORDS = (
    "call me back", "call back", "callback:", "asked for a call", "wants a call", "call me", "give me a call",
)
_DNC_WORDS = ("do not contact", "do not call", "don't call", "dont call", "sms_opt_out", "do_not_contact")


def _text_bodies(lead: Dict[str, Any]) -> List[str]:
    """What the person themselves texted: the line(s) after 'Text from ... CT.' in the notes."""
    out: List[str] = []
    lines = str(lead.get("notes") or "").splitlines()
    for i, line in enumerate(lines):
        if line.lower().startswith("text from "):
            for body in lines[i + 1:i + 4]:
                body = body.strip()
                if not body or body.lower().startswith(("photo:", "text from ", "inbound call", "ai follow-up")):
                    break
                out.append(body.lower())
    return out


def stated_project(lead: Dict[str, Any]) -> bool:
    """True when the person told us what they want, or asked for a call back.

    Someone who only rang and hung up, or only sent a bare photo, has not stated a
    project: they get a text asking, not a call.
    """
    notes = str(lead.get("notes") or "")
    if re.search(r"(?mi)^\s*project:\s*(?!texted the shop|inbound|none|unknown)\S", notes):
        return True
    if re.search(r"(?mi)^\s*callback:\s*\S", notes):
        return True
    opp = str(lead.get("opportunity_type") or "").strip().lower()
    if opp and opp not in {"unknown", "other", "none", "inbound call", "inbound phone call"}:
        return True
    blob = _blob(lead)
    if any(word in blob for word in _CALLBACK_WORDS):
        return True
    if re.search(r"(?:called|texted|asked|wrote|emailed) (?:us |ryan |the shop )?(?:about|for|re:)\s+\S", blob):
        return True
    for body in _text_bodies(lead):
        if any(word in body for word in _PROJECT_WORDS) or any(word in body for word in _CALLBACK_WORDS):
            return True
    return False


def _pacing_reason(now: datetime) -> Optional[str]:
    """One call at a time, spaced out, small daily cap. Per process; resets on deploy."""
    try:
        gap = max(1, int(_env("AI_CALL_MIN_GAP_MIN", str(DEFAULT_MIN_GAP_MIN))))
    except ValueError:
        gap = DEFAULT_MIN_GAP_MIN
    try:
        cap = max(1, int(_env("AI_CALL_DAILY_CAP", str(DEFAULT_DAILY_CAP))))
    except ValueError:
        cap = DEFAULT_DAILY_CAP
    with _lock:
        placed = list(_placed)
    today = [t for t in placed if t.astimezone(CHICAGO).date() == now.astimezone(CHICAGO).date()]
    if len(today) >= cap:
        return f"daily AI call limit reached ({cap})"
    if placed:
        last = max(placed)
        wait = timedelta(minutes=gap) - (now - last)
        if wait > timedelta(0):
            mins = int(wait.total_seconds() // 60) + 1
            return f"another AI call went out recently; one at a time, next one allowed in about {mins} min"
    return None


def refusal(lead: Dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
    """Why we must not AI-call this lead, or None."""
    from services.outbound_contact import (
        has_consent, is_public_record_lead, lead_e164, lead_zone, local_now, opt_out_message, within_window,
    )

    if not lead:
        return "lead not found"
    if not lead_e164(lead):
        return "no usable phone number"
    refused = opt_out_message(lead)
    if refused:
        return refused
    if any(word in _blob(lead) for word in _DNC_WORDS):
        return "this lead is marked do not contact / do not call"
    from services.phone_secretary_service import non_lead_digits, owner_digits, caller_digits
    digits = caller_digits(lead_e164(lead))
    if digits and (digits in non_lead_digits() or digits in owner_digits()):
        return "this number is on the non-lead / owner list"
    if not contacted_us_first(lead):
        return "this lead never contacted us first (no inbound call, text, or reply on file)"
    if not stated_project(lead):
        return "no stated project or call-back request on file; send a text asking what they need instead of calling"
    if is_public_record_lead(lead) and not has_consent(lead) and not any(
        marker in _blob(lead) for marker in ("inbound_call", "inbound_sms", "text from ")
    ):
        return "public-record lead without consent"
    when = now or datetime.now(CHICAGO)
    if not within_window(local_now(lead, when), CALL_OPEN, CALL_CLOSE):
        return f"outside the {CALL_OPEN}am-{CALL_CLOSE - 12}pm calling window ({lead_zone(lead).key})"
    calls = _ai_calls_on_lead(lead)
    with _lock:
        last_mem = _recent.get(str(lead.get("id") or ""))
    if last_mem:
        calls.append(last_mem)
    if len(calls) >= 2:
        return "already AI-called twice"
    if any(when - stamp < timedelta(hours=24) for stamp in calls):
        return "already AI-called in the last 24 hours"
    return _pacing_reason(when)


# ---------------------------------------------------------------- session
class AICall:
    def __init__(self, lead: Dict[str, Any], to: str, *, test: bool = False) -> None:
        self.token = secrets.token_urlsafe(16)
        self.lead = dict(lead or {})
        self.lead_id = str(self.lead.get("id") or "")
        self.to = to
        self.test = test
        self.sid = ""
        self.book = pricing.load()
        self.turns: List[Dict[str, str]] = []
        self.user_turns = 0
        self.job_type = ""
        self.sqft: Optional[float] = None
        self.concessions = 0
        self.last_offer: Optional[int] = None
        self.agreed_price: Optional[int] = None
        self.offered_slots: List[str] = []
        self.visit_slot = ""
        self.visit_at: Optional[datetime] = None
        self.slots: List[datetime] = []
        self.calendar_checked = False
        self.outcome = "in progress"
        self.last_model_ms = 0
        self.pending: Optional["asyncio.Future"] = None  # model reply running behind a filler
        self.filler = ""
        self.speech_wait = "auto"
        self.engine = "classic"  # "relay" = ConversationRelay, set when the call is placed
        self.relay_connected = False
        self.greeted = False  # outbound: wait until they answer (or ~7s) before speaking
        self.model_failures = 0  # consecutive turns where the model gave nothing usable
        self.answered_by = ""
        self.finalized = False
        self.started = datetime.now(CHICAGO)
        self.duration = ""

    @property
    def name(self) -> str:
        raw = str(self.lead.get("decision_maker") or self.lead.get("contact_name") or "").strip()
        first = raw.split()[0].strip(".,") if raw else ""
        return first if first.isalpha() else ""

    @property
    def project(self) -> str:
        for key in ("opportunity_type", "signal_found", "project_type"):
            text = " ".join(str(self.lead.get(key) or "").split())
            if text and len(text) <= 60 and text.lower() not in {"inbound phone call", "inbound text"}:
                return text.replace("_", " ")
        return ""

    @property
    def has_photos(self) -> bool:
        return "photo: http" in _blob(self.lead)

    def range(self) -> Optional[Dict[str, Any]]:
        return pricing.price_range(self.book, self.job_type, self.sqft) if self.job_type else None

    def transcript(self) -> str:
        return "\n".join(
            f"{'Customer' if t['role'] == 'user' else 'Assistant'}: {t['text']}" for t in self.turns
        )[:6000]


def reset_state() -> None:
    with _lock:
        _sessions.clear()
        _by_sid.clear()
        _recent.clear()
        _placed.clear()


def get_session(token: str) -> Optional[AICall]:
    with _lock:
        return _sessions.get(token or "")


def _keep(session: AICall) -> None:
    with _lock:
        if len(_sessions) > 200:
            _sessions.clear()
            _by_sid.clear()
        _sessions[session.token] = session


# ---------------------------------------------------------------- calendar
def _parse_ics_time(value: str, params: str) -> Optional[datetime]:
    value = value.strip()
    try:
        if re.fullmatch(r"\d{8}", value):
            return datetime.strptime(value, "%Y%m%d").replace(tzinfo=CHICAGO)
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
        stamp = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
        match = re.search(r"TZID=([^;:]+)", params or "")
        zone = CHICAGO
        if match:
            try:
                zone = ZoneInfo(match.group(1))
            except Exception:  # noqa: BLE001
                zone = CHICAGO
        return stamp.replace(tzinfo=zone)
    except ValueError:
        return None


def busy_blocks(ics_text: str) -> List[Tuple[datetime, datetime]]:
    """Single (non-recurring) events from an iCal feed. Recurring rules are not expanded."""
    text = re.sub(r"\r?\n[ \t]", "", ics_text or "")
    blocks = []
    for event in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, flags=re.S):
        start = end = None
        all_day = False
        transparent = False
        for line in event.splitlines():
            head, _, value = line.partition(":")
            name, _, params = head.partition(";")
            if name == "DTSTART":
                start = _parse_ics_time(value, params)
                all_day = "VALUE=DATE" in params or bool(re.fullmatch(r"\d{8}", value.strip()))
            elif name == "DTEND":
                end = _parse_ics_time(value, params)
            elif name == "TRANSP" and value.strip().upper() == "TRANSPARENT":
                transparent = True
        if not start or transparent:
            continue
        if not end:
            end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
        blocks.append((start, end))
    return blocks


def fetch_busy() -> Optional[List[Tuple[datetime, datetime]]]:
    """Ryan's busy times from RYAN_CALENDAR_ICS_URL. None = not checked."""
    url = _env("RYAN_CALENDAR_ICS_URL")
    if not url.startswith("https://"):
        return None
    try:
        import httpx

        resp = httpx.get(url, timeout=6.0, follow_redirects=True)
        resp.raise_for_status()
        return busy_blocks(resp.text)
    except Exception as exc:  # noqa: BLE001 - one try; slots stay "pending Ryan"
        log.warning("Calendar fetch failed: %s", type(exc).__name__)
        return None


def candidate_slots(
    now: datetime,
    busy: Optional[List[Tuple[datetime, datetime]]],
    count: int = 4,
) -> List[datetime]:
    hours = []
    for part in _env("AI_CALL_VISIT_HOURS", "9,13,16").split(","):
        if part.strip().isdigit() and 7 <= int(part) <= 19:
            hours.append(int(part))
    hours = sorted(set(hours)) or [9, 13, 16]
    days = {int(d) for d in _env("AI_CALL_VISIT_DAYS", "0,1,2,3,4,5").split(",") if d.strip().isdigit()}
    length = timedelta(minutes=int(_env("AI_CALL_VISIT_MINUTES", "60") or 60))
    local = now.astimezone(CHICAGO)
    found: List[datetime] = []
    for offset in range(1, 15):
        day = (local + timedelta(days=offset)).date()
        if day.weekday() not in days:
            continue
        for hour in hours:
            start = datetime(day.year, day.month, day.day, hour, tzinfo=CHICAGO)
            end = start + length
            if busy and any(b_start < end + timedelta(minutes=30) and start - timedelta(minutes=30) < b_end
                            for b_start, b_end in busy):
                continue
            found.append(start)
            break  # one slot per day reads more naturally
        if len(found) >= count:
            break
    return found


def spoken_slot(when: datetime, now: datetime) -> str:
    local = when.astimezone(CHICAGO)
    hour = local.strftime("%-I %p").replace("AM", "a.m.").replace("PM", "p.m.")
    if local.date() == (now.astimezone(CHICAGO) + timedelta(days=1)).date():
        return f"tomorrow at {hour}"
    return f"{local.strftime('%A')} at {hour}"


# ---------------------------------------------------------------- words
def money(value: int) -> str:
    return f"${int(value):,}"


def opening_line(session: AICall, *, soft: bool = False) -> str:
    """Short outbound intro. `soft` is the 7-second no-answer fallback: just the name check."""
    if session.name and soft:
        return f"Hi, is this {session.name}?"
    if session.name:
        return f"Hi, is this {session.name}? This is Ryan's assistant with The Shirtless Handyman."
    return "Hi, this is Ryan's assistant with The Shirtless Handyman."


def mark_greeted(session: AICall, *, soft: bool = False) -> str:
    """Record the opening once and return it. Safe to call again (returns "" if already greeted)."""
    if session.greeted:
        return ""
    session.greeted = True
    line = opening_line(session, soft=soft)
    session.turns.append({"role": "assistant", "text": line})
    return line


def ballpark_phrase(price: int) -> str:
    """Vague spoken range. Never an exact figure or a per-square-foot rate."""
    if int(price) < 1000:
        return "usually in the hundreds"
    if int(price) < 5000:
        return "usually in the few-thousand range"
    return "usually in the several-thousand range"


def fixed_lines() -> List[str]:
    return [_LICENSE_LINE, _AI_LINE, _FALLBACK_LINE, _REPEAT_LINE, _SILENT_LINE, _VOICEMAIL_LINE, _GOODBYE_LINE]


def _excl(session: AICall) -> str:
    items = pricing.exclusions(session.book)
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + ", or " + items[-1]


def _quote_line(session: AICall, price: int, rng: Dict[str, Any], first: bool) -> str:
    label = rng["label"]
    perk = ""
    if pricing.heating_perk(session.book, session.job_type, session.sqft):
        perk = " He can usually include underfloor heating at no extra charge, and he'll confirm that at the walkthrough."
    ballpark = ballpark_phrase(price)
    if first:
        return (
            f"For a {label} like that, it's {ballpark}, labor and materials. "
            f"Ryan gives the exact number after a free walkthrough. That doesn't include {_excl(session)}.{perk} "
            "Want to set up a time for him to come see it?"
        )
    return (
        f"I hear you. It still {ballpark}; Ryan gives the exact number after a free walkthrough. "
        "Want me to set that up?"
    )


def _floor_line(session: AICall, price: int) -> str:
    return (
        "Ryan would rather come see it than lock in a number over the phone. "
        "Want me to set up a free walkthrough?"
    )


def _slot_offer(session: AICall, now: datetime) -> str:
    if not session.slots:
        session.offered_slots = []
        return "Ryan will text you to pick a walkthrough time that works. Anything else I can help with?"
    picks = session.slots[:2]
    session.offered_slots = [spoken_slot(when, now) for when in picks]
    if len(picks) == 1:
        return f"Ryan can come by {session.offered_slots[0]} for a quick walkthrough. Does that work?"
    return (
        f"Ryan can come by {session.offered_slots[0]} or {session.offered_slots[1]} "
        "for a quick walkthrough. Which is better for you?"
    )


def _close_line(session: AICall, price: int, now: datetime) -> str:
    rng = session.range() or {"label": session.job_type}
    return (
        f"Perfect. Ryan will confirm the exact number for the {rng['label']} at a free walkthrough. "
        "I'll text you the details right after this call. "
        + _slot_offer(session, now)
    )


def _last_user(session: "AICall") -> str:
    for turn in reversed(session.turns):
        if turn.get("role") == "user":
            return turn.get("text") or ""
    return ""


def clean_say(say: str) -> str:
    """Spoken text the model wrote. Money, license, and identity slips are replaced."""
    text = " ".join(str(say or "").split())[:320]
    if not text:
        return ""
    if _LICENSE_LIE.search(text):
        return _LICENSE_LINE
    if _CLAIMS_RYAN.search(text) or _DENIES_AI.search(text):
        return _AI_LINE
    if _MONEY.search(text):
        return ""
    return text


def _with_ai_admission(session: "AICall", say: str) -> str:
    """If they asked whether this is a robot, the spoken line must admit it."""
    if not _AI_ASK.search(_last_user(session)):
        return say
    if _ADMITS_AI.search(say or ""):
        return say
    return (_AI_LINE + " " + say).strip() if say else _AI_LINE


# ---------------------------------------------------------------- the brain
async def ask_model(session: AICall) -> Optional[Dict[str, Any]]:
    """One model decision. A slow or malformed answer gets one more try inside the turn.

    Twilio waits ~15s for the turn webhook, so the two tries together stay near 6.5s.
    """
    key = _env("OPENAI_API_KEY")
    if not key:
        return None
    try:
        timeout = float(_env("AI_CALL_MODEL_TIMEOUT", "3.5"))
    except ValueError:
        timeout = 3.5
    first = max(1.0, min(timeout, 6.0))
    for attempt, budget in enumerate((first, min(first, 3.0))):
        try:
            decision = await asyncio.wait_for(_complete(session, key), budget)
        except Exception as exc:  # noqa: BLE001 - timeout, API error, or bad JSON
            log.warning("AI call model failed (try %s): %s", attempt + 1, type(exc).__name__)
            continue
        if isinstance(decision, dict) and decision:
            return decision
        log.warning("AI call model gave no usable decision (try %s)", attempt + 1)
    return None


def _context(session: AICall) -> str:
    rng = session.range()
    notes = " ".join(str(session.lead.get("notes") or "").split())[-400:]
    state = [
        f"customer first name: {session.name or 'unknown'}",
        f"project on file: {session.project or 'unknown'}",
        f"photos on file: {'yes' if session.has_photos else 'no'}",
        f"job_type so far: {session.job_type or 'unknown'}",
        f"sqft so far: {session.sqft or 'unknown'}",
        f"price quoted yet: {'yes' if session.last_offer else 'no'}",
        f"at lowest price: {'yes' if rng and session.last_offer == rng['floor'] else 'no'}",
        f"price agreed: {'yes' if session.agreed_price else 'no'}",
        f"walkthrough times offered: {session.offered_slots or 'none'}",
        f"walkthrough booked: {session.visit_slot or 'no'}",
        f"turn: {session.user_turns} of {MAX_TURNS}",
    ]
    history = "\n".join(
        f"{'Customer' if t['role'] == 'user' else 'Assistant'}: {t['text']}" for t in session.turns[-6:]
    )
    return "State:\n" + "\n".join(state) + f"\n\nLead notes: {notes or 'none'}\n\nCall so far:\n{history}"


_clients: Dict[Tuple[int, str], Any] = {}


def _client_for(key: str):
    """One OpenAI client per event loop, reused across turns so each turn skips the
    TLS handshake (a fresh client per turn cost roughly 0.2-0.4 s)."""
    from openai import AsyncOpenAI

    ident = (id(asyncio.get_running_loop()), key)
    client = _clients.get(ident)
    if client is None:
        if len(_clients) > 4:
            _clients.clear()
        client = _clients[ident] = AsyncOpenAI(api_key=key, max_retries=0, timeout=6.0)
    return client


# For these actions the code speaks its own line and throws the model's "say" away, so the
# stream is cut as soon as the fields before "say" are in.
_NO_SAY_ACTIONS = frozenset({"quote", "counter", "accept", "book_visit", "optout"})
_ACTION_RE = re.compile(r'"action"\s*:\s*"([a-z_]+)"')
_SAY_KEY_RE = re.compile(r'"say"\s*:')


def _early_decision(buf: str) -> Optional[Dict[str, Any]]:
    """The decision so far, only when the action ignores the model's own words."""
    say_at = _SAY_KEY_RE.search(buf)
    if not say_at:
        return None
    head = buf[: say_at.start()]
    action = _ACTION_RE.search(head)
    if not action or action.group(1) not in _NO_SAY_ACTIONS:
        return None
    try:
        parsed = json.loads(head.rstrip().rstrip(",") + "}")
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_decision(raw: str) -> Optional[Dict[str, Any]]:
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else None


def _model_types(session: AICall) -> str:
    return ", ".join(
        f"{k} ({(session.book or {}).get('jobs', {}).get(k, {}).get('label', k)})"
        for k in pricing.job_types(session.book)
    ) or "none (no price book: always choose visit instead of quote)"


async def _model_deltas(session: AICall, key: str):
    """Raw JSON text from the model as it streams. The caller closes it when done."""
    client = _client_for(key)
    stream = await client.chat.completions.create(
        model=_env("AI_CALL_MODEL", MODEL) or MODEL,
        response_format={"type": "json_object"},
        max_tokens=90,
        temperature=0.4,
        stream=True,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT.format(job_types=_model_types(session))},
            {"role": "user", "content": _context(session)},
        ],
    )
    try:
        async for chunk in stream:
            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            text = getattr(choices[0].delta, "content", None) or ""
            if text:
                yield text
    finally:
        closer = getattr(stream, "close", None)
        if closer is not None:
            try:
                await closer()
            except Exception:  # noqa: BLE001 - nothing left to read
                pass


async def _complete(session: AICall, key: str) -> Optional[Dict[str, Any]]:
    buf = ""
    deltas = _model_deltas(session, key)
    try:
        async for text in deltas:
            buf += text
            early = _early_decision(buf)
            if early is not None:
                return early
    finally:
        await deltas.aclose()
    return _parse_decision(buf)


def _as_float(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _word_value(words: list) -> Optional[int]:
    total = 0
    for word in words:
        if word not in _ONES:
            return None
        total += _ONES[word]
    return total or None


def spoken_amounts(text: str) -> list:
    """Dollar amounts the customer actually said. Sizes like 250 sq ft are ignored."""
    raw = text or ""
    cleaned = re.sub(r"\b\d[\d,.]*\s*(?:square\s*feet|sq\.?\s*ft|sqft)\b", " ", raw, flags=re.I)
    cleaned = re.sub(r"\b(?:five|5)[\s-]*foot\b", " ", cleaned, flags=re.I)
    found: list = []
    for match in re.finditer(r"\$?\s*(\d+(?:\.\d+)?)\s*k\b", cleaned, flags=re.I):
        found.append(float(match.group(1)) * 1000)
    for match in re.finditer(r"\$\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", cleaned):
        found.append(float(match.group(1).replace(",", "")))
    for match in re.finditer(r"\b(\d{1,3}(?:,\d{3})+)(?:\.\d+)?\b", cleaned):
        found.append(float(match.group(1).replace(",", "")))
    tokens = re.sub(r"[^a-z\s]", " ", cleaned.lower().replace("-", " ")).split()
    index = 0
    while index < len(tokens):
        parts = []
        cursor = index
        while cursor < len(tokens) and tokens[cursor] in _ONES:
            parts.append(tokens[cursor])
            cursor += 1
        if parts and cursor < len(tokens) and tokens[cursor] == "thousand":
            value = (_word_value(parts) or 0) * 1000
            cursor += 1
            more = []
            tail = cursor
            while tail < len(tokens) and tokens[tail] in _ONES:
                more.append(tokens[tail])
                tail += 1
            if more and tail < len(tokens) and tokens[tail] == "hundred":
                value += (_word_value(more) or 0) * 100
                cursor = tail + 1
            found.append(float(value))
            index = cursor
            continue
        if parts and cursor < len(tokens) and tokens[cursor] == "hundred":
            found.append(float((_word_value(parts) or 0) * 100))
            index = cursor + 1
            continue
        index += 1
    return found


def spoken_offer(text: str, claimed: Optional[float]) -> Optional[float]:
    """The model's customer_offer, but only if the customer actually said that number."""
    if not claimed:
        return None
    claim = int(round(claimed / 50.0) * 50)
    for amount in spoken_amounts(text):
        if amount >= 500 and (abs(amount - claimed) < 1 or int(round(amount / 50.0) * 50) == claim):
            return float(claim)
    return None


def first_acceptable_spoken(text: str, rng: Optional[dict]) -> Optional[int]:
    if not rng:
        return None
    for amount in spoken_amounts(text):
        price = int(round(amount / 50.0) * 50)
        if amount >= 500 and pricing.acceptable(rng, price):
            return price
    return None


def decide(session: AICall, decision: Optional[Dict[str, Any]], now: datetime) -> Tuple[str, str]:
    """(what to say, next) where next is "ask" or "end". All prices are set here."""
    if not decision:
        # ask_model already retried inside the turn. The first empty turn is most likely a
        # slow reply or an interruption, so ask them to repeat. Two in a row is a real outage.
        session.model_failures += 1
        if session.model_failures < 2:
            return _REPEAT_LINE, "ask"
        session.outcome = "needs Ryan (assistant error)"
        return _FALLBACK_LINE, "end"
    session.model_failures = 0
    action = str(decision.get("action") or "ask").strip().lower()
    job_type = str(decision.get("job_type") or "").strip()
    if job_type in pricing.job_types(session.book):
        if job_type != session.job_type:
            session.concessions = 0
            session.last_offer = None
        session.job_type = job_type
    sqft = _as_float(decision.get("sqft"))
    if sqft and 5 <= sqft <= 5000:
        if session.sqft != sqft and session.agreed_price is None:
            session.last_offer = None
            session.concessions = 0
        session.sqft = sqft
    say = clean_say(decision.get("say"))
    last = _last_user(session)
    max_steps = int((session.book or {}).get("max_concessions") or 2)

    # Unsized jobs go to a walkthrough once the customer can't or won't give a size,
    # or after a few turns with nothing to price. Don't keep asking.
    if (
        not session.range()
        and session.agreed_price is None
        and action not in {"optout", "decline", "human", "callback", "goodbye", "book_visit"}
        and (_CANT_SIZE.search(last) or session.user_turns >= 4)
    ):
        action = "visit"

    # "Let's do it" after a quote is a close, even if the model asked for a walkthrough instead.
    if (
        session.last_offer
        and session.agreed_price is None
        and session.range()
        and pricing.acceptable(session.range(), session.last_offer)
        and _ACCEPT.search(last)
        and not any(amount >= 500 and amount < session.last_offer - 1 for amount in spoken_amounts(last))
        and action not in {"optout", "decline", "human", "callback"}
    ):
        action = "accept"

    if action in {"quote", "counter", "accept"} and session.agreed_price is None:
        rng = session.range()
        if not rng:
            if session.job_type and not session.sqft and session.book and \
                    session.book["jobs"][session.job_type]["kind"] == pricing.SQFT and not _CANT_SIZE.search(last):
                return _with_ai_admission(session, "Roughly how big is the area? Even something like 8 by 10 helps."), "ask"
            action = "visit"
        elif action == "accept" and session.last_offer and pricing.acceptable(rng, session.last_offer):
            session.agreed_price = session.last_offer
            session.outcome = "closed"
            return _with_ai_admission(session, _close_line(session, session.agreed_price, now)), "ask"
        elif action == "counter" and session.last_offer:
            offered = spoken_offer(last, _as_float(decision.get("customer_offer")))
            if offered is None:
                spoken = first_acceptable_spoken(last, rng)
                offered = float(spoken) if spoken else None
            # Never close on a number the customer did not say. "What's the lowest?"
            # goes to the floor, not to a number the model invented.
            if offered and pricing.acceptable(rng, offered):
                session.agreed_price = int(offered)
                session.last_offer = session.agreed_price
                session.outcome = "closed"
                return _with_ai_admission(session, _close_line(session, session.agreed_price, now)), "ask"
            # A plain "how much is it?" after a quote is not pushback. Restate, don't discount.
            if not offered and not _PUSHBACK.search(last):
                return _with_ai_admission(
                    session,
                    f"For the {rng['label']}, it's {ballpark_phrase(session.last_offer)}, labor and materials. "
                    "Ryan gives the exact number after a free walkthrough. Want to set that up?",
                ), "ask"
            if session.last_offer <= rng["floor"] or _LOWEST.search(last):
                session.last_offer = rng["floor"]
                session.concessions = max(session.concessions, max_steps)
                return _with_ai_admission(session, _floor_line(session, rng["floor"])), "ask"
            session.concessions = min(session.concessions + 1, max_steps)
            session.last_offer = pricing.offer(rng, session.concessions, max_steps)
            return _with_ai_admission(session, _quote_line(session, session.last_offer, rng, first=False)), "ask"
        else:
            session.concessions = 0
            session.last_offer = pricing.offer(rng, 0, max_steps)
            return _with_ai_admission(session, _quote_line(session, session.last_offer, rng, first=True)), "ask"

    if action == "visit":
        if session.outcome != "closed":
            session.outcome = "walkthrough offered"
        if session.offered_slots:
            times = " or ".join(session.offered_slots)
            if session.last_offer and session.range() and session.last_offer <= session.range()["floor"]:
                line = (
                    "Ryan would rather see it in person than go any further over the phone. "
                    f"{times} still work if you want a walkthrough."
                )
            else:
                line = f"Those same times still work: {times}. Which is better for you?"
            return _with_ai_admission(session, line), "ask"
        lead_in = say if say and "?" not in say else "No problem, Ryan would want to see it in person."
        return _with_ai_admission(session, f"{lead_in} {_slot_offer(session, now)}".strip()), "ask"
    if action == "book_visit" and session.offered_slots:
        try:
            index = int(decision.get("slot") or 0)
        except (TypeError, ValueError):
            index = 0
        index = max(0, min(index, len(session.offered_slots) - 1))
        session.visit_slot = session.offered_slots[index]
        session.visit_at = session.slots[index]
        if session.outcome != "closed":
            session.outcome = "walkthrough booked"
        return _with_ai_admission(
            session,
            f"You're all set for {session.visit_slot}. I'll text you a confirmation right after this call. "
            "Anything else I can help with?",
        ), "ask"
    if action == "optout":
        session.outcome = "opted out"
        return _with_ai_admission(session, "Understood, we won't call again. Sorry to bother you, and have a good day."), "end"
    if action == "decline":
        if session.outcome not in {"closed", "walkthrough booked"}:
            session.outcome = "not interested"
        return _with_ai_admission(session, say or "No problem at all. If anything changes, just text us. Have a great day!"), "end"
    if action == "human":
        if session.outcome not in {"closed", "walkthrough booked"}:
            session.outcome = "wants Ryan"
        if not _RYAN_WILL_CALL.search(say or ""):
            say = "Of course. I'll have Ryan call you himself. Thanks!"
        return _with_ai_admission(session, say), "end"
    if action == "callback":
        if session.outcome not in {"closed", "walkthrough booked"}:
            session.outcome = "call back later"
        return _with_ai_admission(session, say or "No problem, we'll catch you later. Thanks!"), "end"
    if action == "goodbye":
        if session.outcome == "in progress":
            session.outcome = "talked, no decision"
        return _with_ai_admission(session, say or _GOODBYE_LINE), "end"
    if session.user_turns >= MAX_TURNS:
        if session.outcome == "in progress":
            session.outcome = "talked, no decision"
        return _with_ai_admission(session, "I'll have Ryan follow up with you on the rest. Thanks so much!"), "end"
    return _with_ai_admission(session, say or "Got it. Tell me a little more about the space?"), "ask"


# ---------------------------------------------------------------- TwiML
def _url(kind: str, session: AICall) -> str:
    from services.outbound_contact import public_url

    return public_url(f"/api/twilio/voice/ai-call/{kind}", urlencode({"t": session.token}))


def _attr(value: str) -> str:
    return escape(value, _XML_ATTR)


def _say(text: str) -> str:
    from services.missed_call_service import say_language, say_voice

    url = voice_audio.audio_url(text)
    if url:
        return f"<Play>{escape(url)}</Play>"
    return f'<Say language="{_attr(say_language())}" voice="{_attr(say_voice())}">{escape(text)}</Say>'


def _say_live(text: str) -> str:
    """Always Twilio <Say>, the same voice the dynamic replies use, so a filler and the
    answer after it sound like one speaker."""
    from services.missed_call_service import say_language, say_voice

    return f'<Say language="{_attr(say_language())}" voice="{_attr(say_voice())}">{escape(text)}</Say>'


def _response(inner: str) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response>' + inner + "</Response>"


def _gather(text: str, session: AICall, *, timeout: str = "5") -> str:
    return (
        f'<Gather input="speech" speechTimeout="{_attr(session.speech_wait)}" speechModel="phone_call" language="en-US" '
        f'bargeIn="true" actionOnEmptyResult="true" timeout="{_attr(timeout)}" method="POST" '
        f'action="{_attr(_url("turn", session))}" hints="{_attr(_HINTS)}">{_say(text) if text else ""}</Gather>'
    )


def answer_twiml(session: Optional[AICall]) -> str:
    if session is None:
        return _response("<Hangup/>")
    if getattr(session, "engine", "classic") == "relay":
        from services import relay_call

        return relay_call.answer_twiml(session)
    # Stay quiet and listen. The intro plays after they answer, or after ~7s of silence.
    return _response(_gather("", session, timeout="7") + "<Hangup/>")


def end_twiml(text: str) -> str:
    return _response(_say(text) + "<Hangup/>")


_FILLERS = ("Mm-hm.", "Okay.", "Got it.", "Okay, yeah.")
_QUESTION_FILLER = "Good question."
_QUESTION_START = re.compile(
    r"^(how|what|what's|when|why|where|do|does|did|can|could|are|is|will|would|which|who)\b", re.I
)
# A filler would sit badly in front of these: the reply has to lead with the real answer.
_NO_FILLER = re.compile(
    r"\b(stop|don'?t call|do not call|remove me|not interested|no thanks|robot|a\.?i\.?|bot|"
    r"real person|human|licen[sc]\w*|insur\w*|ryan himself|speak to ryan|talk to ryan)\b",
    re.I,
)


def filler_enabled() -> bool:
    return _env("AI_CALL_FILLER", "on").lower() not in {"off", "0", "false", "no"}


def pick_filler(session: AICall, text: str) -> str:
    """A short spoken beat to play while the model thinks, or "" when none fits."""
    if not filler_enabled() or len(text.split()) < 2 or _NO_FILLER.search(text):
        return ""
    if session.user_turns >= MAX_TURNS - 1:
        return ""
    if _QUESTION_START.search(text):
        return _QUESTION_FILLER
    return _FILLERS[session.user_turns % len(_FILLERS)]


async def _answer(
    session: AICall,
    ask: Optional[Callable[[AICall], Awaitable[Optional[Dict[str, Any]]]]],
    when: datetime,
) -> Tuple[str, str]:
    """The model turn: (what to say, next). Runs inline, or behind a filler."""
    began = time.monotonic()
    say, nxt = await reply(session, ask=ask, now=when)
    model_ms = session.last_model_ms
    mark = time.monotonic()
    await voice_audio.render_within(say)
    render_ms = int((time.monotonic() - mark) * 1000)
    # Server-side share of the pause. The rest is Twilio finishing speech-to-text after the
    # caller stops (speech_wait) and Twilio fetching or speaking the reply.
    log.info(
        "AI call turn timing: turn=%s wait=%s filler=%s model_ms=%s tts_ms=%s server_ms=%s ok=%s",
        session.user_turns, session.speech_wait, "yes" if session.filler else "no", model_ms, render_ms,
        int((time.monotonic() - began) * 1000), session.model_failures == 0,
    )
    return say, nxt


def _turn_twiml(session: AICall, say: str, nxt: str) -> str:
    if nxt == "end":
        return end_twiml(say)
    return _response(_gather(say, session) + _say(_SILENT_LINE) + "<Hangup/>")


def _hear(session: AICall, speech: str) -> str:
    text = " ".join(str(speech or "").split())
    if text:
        session.user_turns += 1
        session.turns.append({"role": "user", "text": text[:500]})
    return text


async def handle_turn(
    session: Optional[AICall],
    speech: str,
    ask: Optional[Callable[[AICall], Awaitable[Optional[Dict[str, Any]]]]] = None,
    now: Optional[datetime] = None,
) -> str:
    """One whole turn inline: hear, think, answer."""
    if session is None:
        return _response("<Hangup/>")
    when = now or datetime.now(CHICAGO)
    text = " ".join(str(speech or "").split())
    if not session.greeted:
        # Any first words mean they answered; only after that utterance ended do we intro.
        # Empty (the 7s Gather timeout) gets a soft name-check at most.
        if text:
            _hear(session, text)
        line = mark_greeted(session, soft=not bool(text))
        return _response(_gather(line, session) + _say(_SILENT_LINE) + "<Hangup/>")
    if not _hear(session, speech):
        if session.outcome == "in progress":
            session.outcome = "no response"
        return end_twiml(_SILENT_LINE)
    session.filler = ""
    return _turn_twiml(session, *await _answer(session, ask, when))


async def start_turn(
    session: Optional[AICall],
    speech: str,
    ask: Optional[Callable[[AICall], Awaitable[Optional[Dict[str, Any]]]]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Hear the caller and answer at once with a short filler, then redirect to /reply.

    The model starts thinking now, in the background, so by the time the filler has
    played (and Twilio has followed the redirect) the answer is usually ready. When no
    filler fits, this is just handle_turn.
    """
    if session is None:
        return _response("<Hangup/>")
    text = " ".join(str(speech or "").split())
    if not session.greeted:
        # First utterance: play the short greeting (and maybe the answer) in handle_turn.
        return await handle_turn(session, speech, ask=ask, now=now)
    filler = pick_filler(session, text) if text else ""
    if not filler:
        return await handle_turn(session, speech, ask=ask, now=now)
    when = now or datetime.now(CHICAGO)
    _hear(session, text)
    session.filler = filler
    session.pending = asyncio.ensure_future(_answer(session, ask, when))
    return _response(_say_live(filler) + f'<Redirect method="POST">{escape(_url("reply", session))}</Redirect>')


async def finish_turn(session: Optional[AICall]) -> str:
    """The redirect after a filler: the answer the model was already working on."""
    if session is None:
        return _response("<Hangup/>")
    task, session.pending = session.pending, None
    if task is None:
        # Twilio asked twice, or the server restarted mid-call. Never leave dead air.
        return _turn_twiml(session, _REPEAT_LINE, "ask")
    began = time.monotonic()
    try:
        say, nxt = await asyncio.wait_for(asyncio.shield(task), 10.0)
    except Exception as exc:  # noqa: BLE001 - a real stall: the same polite exit as an outage
        log.warning("AI call reply not ready: %s", type(exc).__name__)
        session.outcome = "needs Ryan (assistant error)" if session.outcome == "in progress" else session.outcome
        return end_twiml(_FALLBACK_LINE)
    log.info("AI call reply handoff: waited_ms=%s", int((time.monotonic() - began) * 1000))
    return _turn_twiml(session, say, nxt)


async def reply(session: AICall, ask=None, now: Optional[datetime] = None) -> Tuple[str, str]:
    """One assistant turn after the customer's latest line (already in turns)."""
    when = now or datetime.now(CHICAGO)
    began = time.monotonic()
    try:
        decision = await (ask or ask_model)(session)
    except Exception as exc:  # noqa: BLE001
        log.warning("AI call decision failed: %s", type(exc).__name__)
        decision = None
    session.last_model_ms = int((time.monotonic() - began) * 1000)
    say, nxt = decide(session, decision, when)
    session.turns.append({"role": "assistant", "text": say[:500]})
    return say, nxt


# ---------------------------------------------------------------- placing the call
async def current_call_settings() -> Tuple[str, str]:
    """(speech wait, voice engine) from Settings, read once when a call is placed so a
    change applies to the next call and no turn waits on Airtable."""
    from services.relay_call import ENGINE_CLASSIC, normalize_engine, relay_allowed
    from services.user_settings_service import get_user_settings_service, normalize_speech_wait

    settings: Dict[str, Any] = {}
    try:
        svc = get_user_settings_service()
        if svc is not None:
            settings = await asyncio.wait_for(svc.get(), 2.0) or {}
    except Exception as exc:  # noqa: BLE001 - a slow settings store never blocks a call
        log.warning("AI call settings not read: %s", type(exc).__name__)
        settings = {}
    wait = normalize_speech_wait(settings.get("ai_call_speech_wait"))
    engine = normalize_engine(settings.get("ai_call_voice_engine"))
    if not relay_allowed():
        engine = ENGINE_CLASSIC
    return wait, engine


async def current_speech_wait() -> str:
    return (await current_call_settings())[0]


async def start_call(lead: Dict[str, Any], *, test: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    """One Twilio call. Raises ValueError with a plain reason when refused."""
    from services.outbound_contact import config_error, from_number, lead_e164, owner_number, twilio_client

    current = mode()
    if current == "off":
        raise ValueError("AI calls are off (AI_CALLS=off).")
    if test:
        to = owner_number()
        if not to:
            raise ValueError("No owner phone is set (OWNER_PHONE).")
    else:
        if current != "on":
            raise ValueError("AI_CALLS=test only allows the test call to Ryan's phone.")
        reason = refusal(lead, now)
        if reason:
            raise ValueError(f"Not calling: {reason}.")
        to = lead_e164(lead)
    err = config_error(need_owner=True)
    if err:
        raise ValueError(err)
    if not _env("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY is missing, so the assistant can't talk.")
    session = AICall(lead, to, test=test)
    session.speech_wait, session.engine = await current_call_settings()
    busy = await asyncio.to_thread(fetch_busy)
    session.calendar_checked = busy is not None
    session.slots = candidate_slots(now or datetime.now(CHICAGO), busy)
    if session.engine != "relay":
        # Classic path: prerender the intro and fixed lines. The intro itself waits until
        # they answer (or ~7s). ConversationRelay uses Twilio's ElevenLabs voice instead.
        await voice_audio.prerender([opening_line(session), opening_line(session, soft=True), *fixed_lines()])
    _keep(session)
    kwargs = {
        "to": to,
        "from_": from_number(),
        "url": _url("answer", session),
        "method": "POST",
        "status_callback": _url("status", session),
        "status_callback_method": "POST",
        "status_callback_event": ["completed"],
        "machine_detection": "DetectMessageEnd",
        "async_amd": "true",
        "async_amd_status_callback": _url("amd", session),
        "async_amd_status_callback_method": "POST",
        "time_limit": 900,
    }
    try:
        call = await asyncio.to_thread(lambda: twilio_client().calls.create(**kwargs))
    except Exception as exc:  # noqa: BLE001 - never retried
        log.warning("AI call not placed: %s", type(exc).__name__)
        with _lock:
            _sessions.pop(session.token, None)
        raise ValueError("Twilio did not place the call.") from exc
    session.sid = str(getattr(call, "sid", "") or "")
    with _lock:
        if session.sid:
            _by_sid[session.sid] = session.token
        if session.lead_id and not test:
            _recent[session.lead_id] = now or datetime.now(CHICAGO)
        if not test:
            _placed.append(now or datetime.now(CHICAGO))
    log.info("AI call placed lead=%s test=%s sid=%s", session.lead_id or "-", test, session.sid)
    return {"ok": True, "call_sid": session.sid, "test": test, "calendar_checked": session.calendar_checked,
            "engine": session.engine}


def handle_amd(session: Optional[AICall], params: Dict[str, str]) -> None:
    """A machine or voicemail answered: hang up quietly. Do not leave a robotic message."""
    if session is None:
        return
    answered = str(params.get("AnsweredBy") or "").lower()
    session.answered_by = answered
    if not (answered.startswith("machine") or answered == "fax"):
        return
    session.outcome = "voicemail"
    sid = session.sid or str(params.get("CallSid") or "")
    if not sid:
        return
    try:
        from services.outbound_contact import twilio_client

        twilio_client().calls(sid).update(twiml=_response("<Hangup/>"))
        log.info("AI call hung up on machine sid=%s answered_by=%s (no voicemail left)", sid, answered)
    except Exception as exc:  # noqa: BLE001
        log.warning("AI call machine hangup failed: %s", type(exc).__name__)


# ---------------------------------------------------------------- deposit link
def _square_api_ready() -> bool:
    return bool(_env("SQUARE_ACCESS_TOKEN") and _env("SQUARE_LOCATION_ID"))


def deposit_link(session: AICall, amount: int) -> Optional[str]:
    """A Square payment link for the deposit. One try. Static link as fallback."""
    if _square_api_ready():
        try:
            import httpx

            base = "https://connect.squareupsandbox.com" if _env("SQUARE_ENV").lower() == "sandbox" \
                else "https://connect.squareup.com"
            rng = session.range() or {"label": "project"}
            who = session.name or "customer"
            resp = httpx.post(
                base + "/v2/online-checkout/payment-links",
                headers={
                    "Authorization": "Bearer " + _env("SQUARE_ACCESS_TOKEN"),
                    "Square-Version": _env("SQUARE_VERSION", "2025-01-23"),
                    "Content-Type": "application/json",
                },
                json={
                    "idempotency_key": session.token,
                    "quick_pay": {
                        "name": f"Start-of-job deposit - {rng['label']} - {who}"[:255],
                        "price_money": {"amount": int(amount) * 100, "currency": "USD"},
                        "location_id": _env("SQUARE_LOCATION_ID"),
                    },
                },
                timeout=10.0,
            )
            resp.raise_for_status()
            url = ((resp.json() or {}).get("payment_link") or {}).get("url")
            if url:
                return str(url)
        except Exception as exc:  # noqa: BLE001 - never retried; Ryan is told
            log.warning("Square deposit link failed: %s", type(exc).__name__)
    static = _env("SQUARE_DEPOSIT_URL")
    return _real_deposit_link(static)


def _real_deposit_link(url: Optional[str]) -> Optional[str]:
    """Only a real https payment link. Placeholders like square.link/u/EXAMPLE are dropped."""
    text = " ".join(str(url or "").split())
    if not text.startswith("https://"):
        return None
    low = text.lower()
    if any(token in low for token in ("/example", "example.com", "$example", "placeholder", "yourlink", "todo")):
        return None
    if "square.link" in low and "/u/example" in low:
        return None
    return text


_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{2,30}$")
_CASHAPP_URL_RE = re.compile(r"^https://cash\.app/\$[A-Za-z0-9._-]+$", re.I)
_VENMO_URL_RE = re.compile(r"^https://venmo\.com/(?:u/)?[A-Za-z0-9._-]+$", re.I)


def _clean_handle(value: str) -> str:
    text = (value or "").strip().lstrip("$@")
    return text if _HANDLE_RE.fullmatch(text) else ""


def cashapp_url() -> Optional[str]:
    """Public Cash App pay link from CASHAPP_URL, or built from CASHAPP_HANDLE."""
    url = _real_deposit_link(_env("CASHAPP_URL"))
    if url and _CASHAPP_URL_RE.fullmatch(url):
        return url
    handle = _clean_handle(_env("CASHAPP_HANDLE"))
    if handle:
        built = f"https://cash.app/${handle}"
        return built if _CASHAPP_URL_RE.fullmatch(built) else None
    return None


def venmo_url() -> Optional[str]:
    """Public Venmo link, only if VENMO_URL is a real venmo.com page (no invented URLs)."""
    url = _real_deposit_link(_env("VENMO_URL"))
    if url and _VENMO_URL_RE.fullmatch(url):
        return url
    return None


def other_pay_options() -> str:
    """How to pay the start-of-job deposit when Square is not configured. Empty if none."""
    options = []
    cash = cashapp_url()
    if cash:
        handle = _clean_handle(_env("CASHAPP_HANDLE"))
        shown = f"${handle} " if handle else ""
        options.append(f"Cash App {shown}at {cash}".replace("  ", " "))
    venmo = venmo_url()
    if venmo:
        handle = _clean_handle(_env("VENMO_HANDLE"))
        shown = f"@{handle} " if handle else ""
        options.append(f"Venmo {shown}at {venmo}".replace("  ", " "))
    if not options:
        return ""
    offer = options[0] if len(options) == 1 else f"{options[0]} or {options[1]}"
    return f" You can also send it on {offer}. Please note your name and address with the payment."


# ---------------------------------------------------------------- after the call
def customer_text(session: AICall, link: Optional[str], deposit: Optional[int]) -> Optional[str]:
    rng = session.range() or {"label": "project"}
    if session.outcome == "closed" and session.agreed_price:
        lines = [
            f"Thanks for talking with me! The Shirtless Handyman: {rng['label']}, {money(session.agreed_price)} "
            f"(not incl. {', '.join(pricing.exclusions(session.book))}). Final after Ryan's quick walkthrough."
        ]
        if session.visit_slot:
            lines.append(f"Walkthrough: {session.visit_slot}.")
        terms = pricing.deposit_sentence(session.book, session.agreed_price)
        real_link = _real_deposit_link(link)
        if terms:
            line = terms[0].upper() + terms[1:] + "."
            if real_link:
                line += f" Start-of-job deposit: {real_link}"
            else:
                # No Square (or a placeholder was dropped): invoice + any verified pay apps.
                line += " Ryan will send the deposit invoice." + other_pay_options()
            lines.append(line)
        else:
            line = "Ryan will send the deposit invoice."
            if not real_link:
                line += other_pay_options()
            lines.append(line)
        return " ".join(lines)
    if session.visit_slot:
        # Walkthrough-only: never ask for a deposit.
        return f"Thanks! Ryan from The Shirtless Handyman will come by {session.visit_slot} for a quick walkthrough. Text here if you need to change it."
    if session.outcome in {"voicemail", "no answer", "no response"}:
        return ("Hey, it's Ryan's assistant at The Shirtless Handyman following up on your project. "
                "Want to set up a time for Ryan to take a look? Just reply here.")
    return None


def ryan_text(session: AICall, link_line: str, wrote: str) -> str:
    who = session.name or "Lead"
    phone = format_phone(re.sub(r"\D", "", session.to)[-10:]) if session.to else "?"
    rng = session.range()
    head = f"{'TEST ' if session.test else ''}AI call: {who} {phone} - {session.outcome.upper()}"
    lines = [head]
    if session.job_type:
        size = f", {int(session.sqft)} sqft" if session.sqft else ""
        lines.append(f"{rng['label'] if rng else session.job_type}{size}")
    if session.agreed_price:
        lines.append(f"Agreed {money(session.agreed_price)} (floor {money(rng['floor'])})" if rng
                     else f"Agreed {money(session.agreed_price)}")
    elif session.last_offer:
        lines.append(f"Last offer {money(session.last_offer)}")
    if session.visit_slot:
        cal = "calendar checked" if session.calendar_checked else "calendar NOT checked - confirm & add"
        lines.append(f"Walkthrough {session.visit_slot} ({cal})")
    if link_line:
        lines.append(link_line)
    if wrote:
        lines.append(wrote)
    last = next((t["text"] for t in reversed(session.turns) if t["role"] == "user"), "")
    if last:
        lines.append(f'Last said: "{last[:90]}"')
    return "\n".join(lines)


def _create_job(session: AICall, when: datetime) -> Optional[str]:
    if os.environ.get("AIRTABLE_ENABLED", "").lower() != "true":
        return None
    key, base = _env("AIRTABLE_API_KEY"), _env("AIRTABLE_BASE_ID")
    if not key or not base:
        return None
    rng = session.range()
    label = rng["label"] if rng else (session.job_type or "project")
    price = f" - {money(session.agreed_price)} agreed" if session.agreed_price else ""
    visit = f" - walkthrough {session.visit_slot}" if session.visit_slot else ""
    who = session.name or format_phone(re.sub(r"\D", "", session.to)[-10:])
    fields: Dict[str, Any] = {
        F_JOB_NAME: f"{who} - {label}{price}{visit} (AI call {when.strftime('%-m/%-d')})"[:250],
        F_JOB_SOURCE: "phone/text",
        F_JOB_STATUS: "quoted",
        F_JOB_TYPE: JOB_TYPE_CHOICE.get(session.job_type, "other"),
    }
    if session.lead_id.startswith("rec"):
        fields[F_JOB_LEAD] = [session.lead_id]
    if session.visit_at:
        fields[F_JOB_VISIT_DATE] = session.visit_at.astimezone(CHICAGO).date().isoformat()
    if session.sqft:
        fields[F_JOB_SQFT] = round(float(session.sqft), 1)
    price_field = _env("AI_CALL_JOBS_PRICE_FIELD")
    if price_field.startswith("fld") and session.agreed_price:
        fields[price_field] = float(session.agreed_price)
    from services.airtable_client import make_api

    try:
        record = make_api(key).table(base, JOBS_TABLE).create(fields, typecast=False)
    except Exception as exc:  # noqa: BLE001 - not retried; Ryan's text says so
        log.warning("Jobs row create failed: %s", type(exc).__name__)
        return None
    return record.get("id") if isinstance(record, dict) else None


def _log_lead(session: AICall, svc: Any, when: datetime) -> bool:
    if session.test or not session.lead_id or svc is None:
        return False
    summary = f"{ACTIVITY_KIND} {when.isoformat()} outcome={session.outcome}"
    if session.agreed_price:
        summary += f" agreed={money(session.agreed_price)}"
    if session.visit_slot:
        summary += f" walkthrough={session.visit_slot}"
    ok = False
    try:
        if hasattr(svc, "add_activity"):
            svc.add_activity(session.lead_id, ACTIVITY_KIND, summary[:500])
            ok = True
    except Exception as exc:  # noqa: BLE001
        log.warning("AI call activity log failed: %s", type(exc).__name__)
    try:
        current = svc.get(session.lead_id) if hasattr(svc, "get") else None
        prior = str((current or {}).get("notes") or session.lead.get("notes") or "")
        stamp = when.astimezone(CHICAGO).strftime("%b %-d %-I:%M %p CT")
        note = f"AI follow-up call {stamp}: {session.outcome}.\n{session.transcript()[:3000]}"
        updates: Dict[str, Any] = {"notes": f"{prior}\n\n{note}".strip()}
        if session.outcome == "opted out":
            from services.outbound_contact import OPT_OUT_MARKER

            updates["notes"] += f"\nDo not call. {OPT_OUT_MARKER} (asked on AI call)"
        svc.update_fields(session.lead_id, updates)
    except Exception as exc:  # noqa: BLE001
        log.warning("AI call notes update failed: %s", type(exc).__name__)
    return ok


async def finalize(
    session: Optional[AICall],
    params: Dict[str, str],
    *,
    svc: Any = None,
    now: Optional[datetime] = None,
    send_ryan: Optional[Callable[[str], Optional[str]]] = None,
    send_customer: Optional[Callable[[str, str], Optional[str]]] = None,
    make_link: Optional[Callable[[AICall, int], Optional[str]]] = None,
    create_job: Optional[Callable[[AICall, datetime], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Runs once per call, on Twilio's completed status."""
    if session is None:
        return {"outcome": "unknown call"}
    with _lock:
        if session.finalized:
            return {"outcome": "already finalized"}
        session.finalized = True
    when = now or datetime.now(CHICAGO)
    call_status = str(params.get("CallStatus") or "").lower()
    session.duration = str(params.get("CallDuration") or "")
    if session.outcome == "in progress":
        session.outcome = {"no-answer": "no answer", "busy": "no answer", "failed": "call failed",
                           "canceled": "call failed"}.get(call_status, "hung up")
    if session.outcome == "hung up" and session.user_turns == 0:
        session.outcome = "no response"

    deposit = pricing.deposit_amount(session.book, session.agreed_price) if session.agreed_price else None
    link = None
    link_line = ""
    if session.outcome == "closed" and session.agreed_price:
        if deposit:
            terms = pricing.deposit_sentence(session.book, session.agreed_price)
            link = (make_link or deposit_link)(session, deposit)
            link = _real_deposit_link(link)
            if link:
                link_line = (terms + "; link sent") if terms else f"Start-of-job deposit {money(deposit)} link sent"
            elif _square_api_ready() or _env("SQUARE_DEPOSIT_URL"):
                link_line = "Start-of-job deposit link FAILED - send the deposit invoice"
            else:
                extra = other_pay_options().strip()
                link_line = "No Square link set - Ryan will send the deposit invoice"
                if extra:
                    link_line += ". " + extra
        else:
            link_line = "Deposit % not set - Ryan will send the deposit invoice"

    wrote = []
    if session.outcome in {"closed", "walkthrough booked"} and not session.test:
        job_id = (create_job or _create_job)(session, when)
        wrote.append("Jobs row added" if job_id else "Jobs row NOT added")
    if _log_lead(session, svc, when):
        wrote.append("lead updated")

    from services.outbound_contact import opt_out_message

    lockin = None
    if session.outcome in {"closed", "walkthrough booked"} and session.visit_at and not session.test and session.lead_id:
        # Same-day lock-in: confirmation (address + photos), day-before YES, 2-hour reminder.
        from services import lockin_service

        try:
            lockin = lockin_service.register_booking(
                dict(session.lead, id=session.lead_id), session.visit_at, source="ai call", svc=svc, now=when,
                create_job=lambda *_a: None,  # the Jobs row for this call is written above
                confirm=session.outcome == "walkthrough booked",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Lock-in registration failed: %s", type(exc).__name__)
        if lockin and lockin.get("sms"):
            wrote.append("lock-in confirmation texted")

    texted = None
    body = customer_text(session, link, deposit)
    if lockin and lockin.get("sms"):
        body = None  # the lock-in confirmation already carries the time
    if body and session.outcome != "opted out" and not opt_out_message(session.lead) and session.to:
        from services.phone_secretary_service import send_caller_sms

        lead_ref = session.lead_id or ""
        sender = send_customer or (
            lambda to, text: send_caller_sms(to, text, lead_id=lead_ref, label=f"AI call follow-up text ({session.outcome})")
        )
        texted = sender(session.to, body)
        wrote.append("customer texted" if texted else "customer text FAILED")

    if not session.test:
        from services.send_log import log_send

        log_send(
            channel="call", to=session.to, name=session.name or "", lead_id=session.lead_id or "",
            label=f"AI call: {session.outcome}" + (f" ({session.duration}s)" if session.duration else ""),
            kind="lead follow-up", sent_at=when,
            next_step={"closed": "Deposit request and start date", "walkthrough booked": "Confirm address and photos",
                       "voicemail": "Text sent; wait for a reply"}.get(session.outcome, "Wait for a reply."),
        )

    from services.missed_call_service import plain_text, send_sms

    summary = plain_text(ryan_text(session, link_line, ", ".join(wrote)), 600)
    ryan_sid = None
    if session.outcome not in {"no answer"} or session.test:
        ryan_sid = (send_ryan or send_sms)(summary)
    return {
        "outcome": session.outcome,
        "agreed_price": session.agreed_price,
        "walkthrough": session.visit_slot,
        "customer_sms": texted,
        "ryan_sms": ryan_sid,
        "summary": summary,
    }


# ---------------------------------------------------------------- dry run
async def simulate(
    lead: Dict[str, Any],
    lines: List[str],
    *,
    ask: Optional[Callable[[AICall], Awaitable[Optional[Dict[str, Any]]]]] = None,
    now: Optional[datetime] = None,
    busy: Optional[List[Tuple[datetime, datetime]]] = None,
) -> Dict[str, Any]:
    """Run a whole conversation with no Twilio, no texts, no writes."""
    when = now or datetime.now(CHICAGO)
    session = AICall(lead or {}, "+15045550100", test=True)
    session.calendar_checked = busy is not None
    session.slots = candidate_slots(when, busy)
    session.turns.append({"role": "assistant", "text": opening_line(session)})
    for line in lines[:MAX_TURNS]:
        session.user_turns += 1
        session.turns.append({"role": "user", "text": str(line)[:500]})
        _, nxt = await reply(session, ask=ask, now=when)
        if nxt == "end":
            break
    if session.outcome == "in progress":
        session.outcome = "talked, no decision"
    rng = session.range()
    return {
        "refusal_if_real": refusal(lead, when) if lead else "no lead",
        "outcome": session.outcome,
        "job_type": session.job_type,
        "sqft": session.sqft,
        "agreed_price": session.agreed_price,
        "floor": rng["floor"] if rng else None,
        "walkthrough": session.visit_slot,
        "transcript": session.transcript(),
        "customer_text": customer_text(session, deposit_link(session, session.agreed_price) if session.agreed_price else None, pricing.deposit_amount(session.book, session.agreed_price or 0)),
    }
