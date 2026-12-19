"""Missed-call queue and blocklist.

A missed call is not a lead. Callers that hang up, dial a wrong number,
sell something, or prank the line used to get a Leads row at 90 / Hot that
never left New. Now:

* A missed call (and a text that does not describe a project) is PARKED:
  one row in the Airtable "Outreach Log" (the same table the send log uses,
  Subject starting "Parked call", "Parked text" or "Parked voicemail") plus a
  short in-memory copy for the current process. No Leads row is made.
* The caller still gets the confirmation text. Ryan gets a text only when
  the number is already a real lead, or the call or text is urgent.
* The parked caller becomes a Lead only when they text back describing a
  project, or when a human marks the number qualified
  (POST /api/missed-calls/qualify). The new Lead carries the parked history.
* Numbers on the blocklist never create any record and never get a text.
  Defaults live in BLOCKLIST_DEFAULTS; MISSED_CALL_BLOCKLIST (comma list of
  numbers) adds more on Render without a deploy.

Never raises: Airtable trouble is a warning, never a failed call.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from services.field_norm import format_phone, phone_digits

log = logging.getLogger("bloodhound.missed_call_queue")

# Known non-leads. 218-9482 and 264-4409 (a prank) were named by Ryan's team on
# Dec 3-4. The rest were identified from their own voicemails and texts:
# Yelp sales reps, a pharmacy, and two crude-text prank numbers.
BLOCKLIST_DEFAULTS = {
    "5042189482",
    "5042644409",
    "5046200670",  # Crescent Care / Aveda Pharmacy, not a customer
    "3124295366",  # Yelp sales
    "4156353262",  # Yelp sales
    "7029941229",  # crude texts
    "5043444262",  # crude texts
}

PARKED_CALL = "Parked call"
PARKED_TEXT = "Parked text"
PARKED_VOICEMAIL = "Parked voicemail"
PARKED_PREFIXES = (PARKED_CALL, PARKED_TEXT, PARKED_VOICEMAIL)
AUTO_TEXT_LABEL = "Missed-call auto-text"

NEXT_STEP = "Not a Lead yet. Becomes one if they text a project or a person marks it qualified."

_PARKED: Dict[str, List[Dict[str, Any]]] = {}
_lock = threading.Lock()
MAX_REMEMBERED = 300

# Words that mean the text describes work, beyond the shop's own project list.
_WORK = re.compile(
    r"\b(?:tile|tiles|floor|floors|flooring|wall|walls|ceiling|paint|painting|kitchen|"
    r"remodel|remodeling|renovat\w*|install\w*|quote|estimate|walkthrough|walk-through|"
    r"counter\w*|backsplash|grout|drywall|stucco|cabinet\w*|deck|bid|"
    r"concrete|plaster\w*|microcement|tadelakt|shower|bath\w*|tub|vanity|leak\w*|repair\w*)\b",
    re.I,
)


def reset_state() -> None:
    with _lock:
        _PARKED.clear()


# Numbers on the Airtable Suppression List (Active rows). Ryan's friends and
# family go there, so a personal contact who calls the shop line never gets
# the missed-call text, the intake invite, an AI call or a follow-up. The
# list is read at most every few minutes; if Airtable can't be read, the last
# good copy stays in force.
SUPPRESSION_TTL = timedelta(minutes=10)
_SUPPRESSION_FIELDS = ("Suppression Key", "Active")
_suppression_cache: Dict[str, Any] = {"digits": set(), "at": None}
_suppression_lock = threading.Lock()


def _load_suppression_rows() -> List[Dict[str, Any]]:
    from services.airtable_client import make_api

    key = os.environ.get("AIRTABLE_API_KEY") or ""
    if not key:
        return []
    table = make_api(key).base("appuyAHSSzJrPWlec").table("Suppression List")
    return list(table.all(fields=list(_SUPPRESSION_FIELDS)))


def suppression_digits_from_rows(rows: List[Dict[str, Any]]) -> set:
    """10-digit numbers from Active Suppression List rows."""
    found = set()
    for row in rows or []:
        fields = row.get("fields") or {}
        if not fields.get("Active"):
            continue
        digits = phone_digits(str(fields.get("Suppression Key") or ""))
        if digits and len(digits) >= 10:
            found.add(digits[-10:])
    return found


def suppression_list_digits(now: Optional[datetime] = None, loader=None) -> set:
    if os.environ.get("AIRTABLE_ENABLED", "").lower() != "true" and loader is None:
        return set()
    now = now or datetime.now(timezone.utc)
    with _suppression_lock:
        at = _suppression_cache["at"]
        if at is not None and now - at < SUPPRESSION_TTL:
            return set(_suppression_cache["digits"])
    try:
        digits = suppression_digits_from_rows((loader or _load_suppression_rows)())
    except Exception as e:  # noqa: BLE001 - keep the last good copy
        log.warning("Suppression List read failed: %s", type(e).__name__)
        with _suppression_lock:
            _suppression_cache["at"] = now
            return set(_suppression_cache["digits"])
    with _suppression_lock:
        _suppression_cache["digits"] = digits
        _suppression_cache["at"] = now
    return set(digits)


def blocklist_digits() -> set:
    found = set(BLOCKLIST_DEFAULTS)
    for part in (os.environ.get("MISSED_CALL_BLOCKLIST") or "").split(","):
        digits = phone_digits(part)
        if digits:
            found.add(digits[-10:])
    found |= suppression_list_digits()
    return found


def is_blocked(digits: Optional[str]) -> bool:
    return bool(digits) and str(digits)[-10:] in blocklist_digits()


def describes_project(body: str, project_label: str = "") -> bool:
    """True when a text names work the shop could do or asks for a quote."""
    if project_label:
        return True
    return bool(_WORK.search(body or ""))


def _remember(digits: str, entry: Dict[str, Any]) -> None:
    with _lock:
        if len(_PARKED) > MAX_REMEMBERED:
            _PARKED.clear()
        _PARKED.setdefault(digits, []).append(entry)


def park(
    kind: str,
    digits: Optional[str],
    summary: str,
    *,
    when: Optional[datetime] = None,
    name: str = "",
    log_row: bool = True,
) -> bool:
    """Park one event for a number that has no lead. Returns True if kept.

    A blocked or hidden number is dropped: no row, no memory."""
    if not digits or is_blocked(digits):
        return False
    stamp = (when or datetime.now(timezone.utc)).astimezone(timezone.utc)
    entry = {"kind": kind, "summary": summary, "at": stamp.isoformat()}
    _remember(digits, entry)
    if log_row:
        try:
            from services.send_log import TYPE_INBOUND, log_send

            log_send(
                channel="call" if kind != PARKED_TEXT else "sms",
                to="+1" + digits,
                label=f"{kind}: {summary}"[:400],
                name=name,
                kind=TYPE_INBOUND,
                next_step=NEXT_STEP,
                sent_at=stamp,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Parking a missed call failed: %s", type(exc).__name__)
    return True


def _table() -> Any:
    from services import send_log
    from services.airtable_client import make_api

    table = (os.environ.get("AIRTABLE_OUTREACH_LOG_TABLE") or send_log.DEFAULT_TABLE).strip()
    return make_api(os.environ["AIRTABLE_API_KEY"].strip()).table(
        os.environ["AIRTABLE_BASE_ID"].strip(), table
    )


def _logged_rows(digits: str, subject_prefix: str, limit: int = 25) -> List[Dict[str, Any]]:
    """Outreach Log rows for this number whose Subject starts with the prefix."""
    from services import send_log

    if not send_log.enabled():
        return []
    shown = format_phone(digits)
    formula = (
        f'AND(FIND("{shown}",{{{send_log.F_COMPANY}}}),'
        f'LEFT({{{send_log.F_SUBJECT}}},{len(subject_prefix)})="{subject_prefix}")'
    )
    try:
        rows = _table().all(formula=formula, max_records=limit)
    except Exception as exc:  # noqa: BLE001
        log.warning("Outreach Log lookup failed: %s", type(exc).__name__)
        return []
    return [row.get("fields") or {} for row in rows if isinstance(row, dict)]


def history(digits: Optional[str]) -> List[str]:
    """Plain lines describing what was parked for this number, oldest first."""
    if not digits:
        return []
    with _lock:
        memory = list(_PARKED.get(digits, []))
    lines = [f"{item['at'][:16].replace('T', ' ')} {item['kind']}: {item['summary']}" for item in memory]
    seen = {item["summary"] for item in memory}
    for prefix in PARKED_PREFIXES:
        for fields in _logged_rows(digits, prefix):
            subject = str(fields.get("Subject") or "")
            body = subject.split(": ", 1)[-1] if ": " in subject else subject
            if body in seen:
                continue
            seen.add(body)
            lines.append(f"{str(fields.get('Sent (CT)') or '')[:16].replace('T', ' ')} {subject}")
    return lines


def is_parked(digits: Optional[str]) -> bool:
    if not digits:
        return False
    with _lock:
        if _PARKED.get(digits):
            return True
    return any(_logged_rows(digits, prefix, 1) for prefix in (PARKED_CALL, PARKED_VOICEMAIL))


def auto_text_sent_within(
    digits: Optional[str],
    window: timedelta,
    now: Optional[datetime] = None,
    label: str = AUTO_TEXT_LABEL,
) -> bool:
    """True when the Outreach Log shows our missed-call text to this number
    inside the window. Keeps the 24-hour cooldown across a redeploy."""
    if not digits:
        return False
    when = now or datetime.now(timezone.utc)
    for fields in _logged_rows(digits, label, 10):
        raw = str(fields.get("Sent (CT)") or "")
        try:
            sent = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        if when - sent < window:
            return True
    return False


STOP_NOTE = "STOP - opted out"
START_NOTE = "START - opted back in"


def opted_out(digits: Optional[str]) -> bool:
    """True when the newest parked STOP/START for this number is a STOP.
    Covers a caller who texted STOP before they had a lead."""
    if not digits:
        return False
    with _lock:
        memory = [(item["at"], item["summary"]) for item in _PARKED.get(digits, [])]
    rows = [(str(f.get("Sent (CT)") or ""), str(f.get("Subject") or "")) for f in _logged_rows(digits, PARKED_TEXT)]
    events = [(at, text) for at, text in memory + rows if STOP_NOTE in text or START_NOTE in text]
    if not events:
        return False
    events.sort(key=lambda item: item[0].replace("Z", "").replace("+00:00", "")[:19])
    return STOP_NOTE in events[-1][1]
