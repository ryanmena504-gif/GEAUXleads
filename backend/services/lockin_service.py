"""Same-day lock-in. A booking that is not locked in the same day cools off.

When a lead books a visit (the /book page, a text, or the AI closer), the app:

1. texts a confirmation that asks for the job address and 2-3 photos of the space,
2. logs the visit to the Jobs table (status "scheduled", Visit Date = the day of the visit;
   the job name still includes the time for humans),
3. writes a `lockin_booked` line on the lead's Activity Log. All later state
   (what was sent, whether they said YES) is Activity Log markers too, so a
   restart or a second instance loses nothing,
4. the day before (4 PM CT, or 3 hours after booking if that is later) texts
   "Reply YES to confirm",
5. 2 hours before the visit (not before 8 AM CT) texts a short reminder,
6. at 7 PM CT the evening before, no YES yet => alerts Ryan on the existing
   alert path (a text to his cell) and marks the visit flagged.

After a quote is sent there is a deposit-request text template: 50% via Venmo or
Cash App to lock the start date. It carries NO dollar amount. Money Man supplies
the amount; the template has a placeholder and refuses to send while it is there.
Automated messages never give exact prices.

Nothing here retries a send. Opted-out / Do Not Contact / non-lead numbers get no text.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

log = logging.getLogger("bloodhound.lockin")

CHICAGO = ZoneInfo("America/Chicago")
K_BOOKED = "lockin_booked"
K_CONFIRM = "lockin_confirm_sent"
K_DAYBEFORE = "lockin_daybefore_sent"
K_REMINDER = "lockin_2h_sent"
K_YES = "lockin_yes"
K_FLAG = "lockin_flagged"
K_CANCEL = "lockin_cancelled"
K_DEPOSIT = "lockin_deposit_text_sent"

DAYBEFORE_HOUR = 16     # 4 PM CT the day before
FLAG_HOUR = 19          # 7 PM CT the evening before
EARLIEST_TEXT_HOUR = 8  # no texts before 8 AM CT
LATEST_TEXT_HOUR = 21   # none after 9 PM CT
DEPOSIT_PLACEHOLDER = "[DEPOSIT AMOUNT - Money Man fills this in]"

_YES = re.compile(r"^\s*(yes|y|yep|yeah|yup|confirm|confirmed|ok|okay|sure|si)\b[\s.!]*", re.I)
_MONEY = re.compile(r"\$\s?\d|\b\d[\d,.]*\s*(?:k\b|dollars?\b|bucks\b)", re.I)


# ---------------------------------------------------------------- words
def when_label(slot: datetime) -> str:
    local = slot.astimezone(CHICAGO)
    return f"{local.strftime('%A, %B %-d')} at {local.strftime('%-I:%M %p').lstrip('0')}"


def short_label(slot: datetime) -> str:
    local = slot.astimezone(CHICAGO)
    return local.strftime("%a %b %-d %-I:%M %p") + " CT"


def first_name(lead: Dict[str, Any]) -> str:
    for key in ("contact_name", "decision_maker"):
        name = str(lead.get(key) or "").strip().split(" ")[0]
        if name and name.isalpha() and len(name) <= 20:
            return name.capitalize()
    return ""


def confirmation_text(lead: Dict[str, Any], slot: datetime) -> str:
    hi = f"Hi {first_name(lead)}, " if first_name(lead) else "Hi, "
    return (
        f"{hi}this is Ryan's assistant at The Shirtless Handyman. You're booked for a free walkthrough "
        f"{when_label(slot)}. To get ready, please reply with the job address and 2-3 photos of the space. "
        "Text here if you need to change the time."
    )


def day_before_text(lead: Dict[str, Any], slot: datetime) -> str:
    hi = f"Hi {first_name(lead)}, " if first_name(lead) else "Hi, "
    return (
        f"{hi}Ryan's assistant at The Shirtless Handyman. Your walkthrough is {when_label(slot)}. "
        "Reply YES to confirm."
    )


def reminder_text(lead: Dict[str, Any], slot: datetime) -> str:
    local = slot.astimezone(CHICAGO)
    return (
        "Reminder from The Shirtless Handyman: Ryan is coming by for your walkthrough at "
        f"{local.strftime('%-I:%M %p')} today. See you soon!"
    )


def yes_reply_text(slot: datetime) -> str:
    return f"Locked in. Ryan will see you {when_label(slot)}. Thank you!"


def _pay_line() -> str:
    from services.ai_call_service import other_pay_options

    return other_pay_options().strip()


def deposit_request_template(lead: Dict[str, Any], start: Optional[datetime] = None,
                             amount_text: Optional[str] = None) -> str:
    """The text Ryan or Money Man sends after a quote. No dollar amount is baked in."""
    hi = f"Hi {first_name(lead)}, " if first_name(lead) else "Hi, "
    when = f" for {when_label(start)}" if start else ""
    amount = (amount_text or "").strip() or DEPOSIT_PLACEHOLDER
    pay = _pay_line() or "Venmo or Cash App (Ryan will send you the details)."
    text = (
        f"{hi}thanks for choosing The Shirtless Handyman! To lock in your start date{when}, "
        f"a 50% deposit of {amount} is due via Venmo or Cash App. {pay}"
    )
    if "name and address" not in text.lower():
        text += " Please put your name and address in the note."
    return (text + " The rest is due when the work is done.").replace("  ", " ")


def deposit_text_ready(text: str) -> Optional[str]:
    """None when it is safe to send, else why not."""
    if DEPOSIT_PLACEHOLDER in text or "[" in text:
        return "the deposit amount is still a placeholder; Money Man has to fill it in"
    return None


# ---------------------------------------------------------------- activity-log state
def _lines(lead: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    out = []
    for raw in str(lead.get("activity_log_raw") or "").splitlines():
        parts = [p.strip() for p in raw.split("|", 2)]
        if len(parts) == 3:
            out.append((parts[0], parts[1], parts[2]))
    return out


def _slot_key(slot: datetime) -> str:
    return slot.astimezone(CHICAGO).strftime("%Y-%m-%dT%H:%M")


def _parse_slot(note: str) -> Optional[datetime]:
    match = re.search(r"slot=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})", note)
    if not match:
        return None
    return datetime.fromisoformat(match.group(1)).replace(tzinfo=CHICAGO)


def _parse_stamp(stamp: str) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=CHICAGO)


def bookings(lead: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every visit on this lead with what has already happened to it."""
    found: Dict[str, Dict[str, Any]] = {}
    for stamp, kind, note in _lines(lead):
        if not kind.startswith("lockin_"):
            continue
        slot = _parse_slot(note)
        if slot is None:
            continue
        key = _slot_key(slot)
        entry = found.setdefault(key, {"slot": slot, "booked_at": None, "done": set()})
        if kind == K_BOOKED:
            entry["booked_at"] = _parse_stamp(stamp)
        entry["done"].add(kind)
    return sorted(found.values(), key=lambda e: e["slot"])


def _note(slot: datetime, extra: str = "") -> str:
    return f"slot={_slot_key(slot)} {extra}".strip()


# ---------------------------------------------------------------- schedule math
def day_before_time(slot: datetime, booked_at: Optional[datetime]) -> datetime:
    local = slot.astimezone(CHICAGO)
    day = (local - timedelta(days=1)).date()
    if day.weekday() >= 5:            # the day before a Monday is Sunday: use Friday
        day -= timedelta(days=day.weekday() - 4)
    when = datetime(day.year, day.month, day.day, DAYBEFORE_HOUR, tzinfo=CHICAGO)
    if booked_at:
        when = max(when, booked_at.astimezone(CHICAGO) + timedelta(hours=3))
    return when


def flag_time(slot: datetime, sent_at: Optional[datetime]) -> datetime:
    local = slot.astimezone(CHICAGO)
    day = (local - timedelta(days=1)).date()
    if day.weekday() >= 5:
        day -= timedelta(days=day.weekday() - 4)
    when = datetime(day.year, day.month, day.day, FLAG_HOUR, tzinfo=CHICAGO)
    if sent_at:
        when = max(when, sent_at.astimezone(CHICAGO) + timedelta(hours=2))
    return min(when, slot.astimezone(CHICAGO) - timedelta(minutes=90))


def reminder_time(slot: datetime) -> datetime:
    local = slot.astimezone(CHICAGO)
    when = local - timedelta(hours=2)
    floor = local.replace(hour=EARLIEST_TEXT_HOUR, minute=0, second=0, microsecond=0)
    return max(when, floor)


def _texting_hours(now: datetime) -> bool:
    return EARLIEST_TEXT_HOUR <= now.astimezone(CHICAGO).hour < LATEST_TEXT_HOUR


# ---------------------------------------------------------------- who may be texted
def text_block_reason(lead: Dict[str, Any], digits: Optional[str]) -> Optional[str]:
    from services.outbound_contact import opt_out_message
    from services.phone_secretary_service import non_lead_digits, owner_digits

    if not digits:
        return "no usable phone number"
    if digits in owner_digits() or digits in non_lead_digits():
        return "owner or non-lead number"
    return opt_out_message(lead) or None


def _digits(lead: Dict[str, Any]) -> Optional[str]:
    from services.outbound_contact import lead_e164

    e164 = lead_e164(lead)
    return e164[-10:] if e164 else None


# ---------------------------------------------------------------- actions
def _send(lead: Dict[str, Any], body: str, label: str, send: Optional[Callable[[str, str], Optional[str]]]) -> Optional[str]:
    from services.phone_secretary_service import send_caller_sms

    digits = _digits(lead)
    to = "+1" + digits if digits else ""
    if send:
        return send(to, body)
    return send_caller_sms(to, body, lead_id=str(lead.get("id") or ""), label=label)


def _mark(svc: Any, lead_id: str, kind: str, slot: datetime, extra: str = "") -> None:
    if svc is not None and lead_id:
        try:
            svc.add_activity(lead_id, kind, _note(slot, extra))
        except Exception as exc:  # noqa: BLE001
            log.warning("Lock-in marker %s not written: %s", kind, type(exc).__name__)


def job_fields(lead: Dict[str, Any], slot: datetime, source: str) -> Dict[str, Any]:
    """Jobs fields for a booked visit. Name is unchanged; Visit Date holds the day."""
    from services import ai_call_service as ai

    who = first_name(lead) or str(lead.get("decision_maker") or lead.get("contact_name") or "Lead")[:40]
    fields: Dict[str, Any] = {
        ai.F_JOB_NAME: f"{who} - walkthrough {short_label(slot)} (booked {source})"[:250],
        ai.F_JOB_SOURCE: "other" if source == "book" else "phone/text",
        ai.F_JOB_STATUS: "scheduled",
        ai.F_JOB_TYPE: "other",
        ai.F_JOB_VISIT_DATE: slot.astimezone(CHICAGO).date().isoformat(),
    }
    if str(lead.get("id") or "").startswith("rec"):
        fields[ai.F_JOB_LEAD] = [lead["id"]]
    return fields


def create_job_row(lead: Dict[str, Any], slot: datetime, source: str) -> Optional[str]:
    """Jobs row, status scheduled, with Visit Date set."""
    if os.environ.get("AIRTABLE_ENABLED", "").lower() != "true":
        return None
    key = (os.environ.get("AIRTABLE_API_KEY") or "").strip()
    base = (os.environ.get("AIRTABLE_BASE_ID") or "").strip()
    if not key or not base:
        return None
    from services import ai_call_service as ai
    from services.airtable_client import make_api

    fields = job_fields(lead, slot, source)
    try:
        rec = make_api(key).table(base, ai.JOBS_TABLE).create(fields, typecast=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("Lock-in Jobs row failed: %s", type(exc).__name__)
        return None
    return rec.get("id") if isinstance(rec, dict) else None


def register_booking(
    lead: Dict[str, Any],
    slot: datetime,
    *,
    source: str,
    svc: Any = None,
    now: Optional[datetime] = None,
    send: Optional[Callable[[str, str], Optional[str]]] = None,
    create_job: Optional[Callable[[Dict[str, Any], datetime, str], Optional[str]]] = None,
    dry_run: bool = False,
    confirm: bool = True,
) -> Dict[str, Any]:
    """Call the moment a visit is booked. Safe to call twice for the same slot.

    confirm=False records the visit for the day-before / 2-hour texts but skips the
    confirmation text (another text already told them the time)."""
    when = now or datetime.now(CHICAGO)
    lead_id = str(lead.get("id") or "")
    body = confirmation_text(lead, slot)
    result: Dict[str, Any] = {"slot": _slot_key(slot), "text": body, "source": source, "dry_run": dry_run}
    if any(_slot_key(b["slot"]) == _slot_key(slot) for b in bookings(lead)):
        result["status"] = "already registered"
        return result
    block = text_block_reason(lead, _digits(lead))
    result["text_blocked"] = block
    if dry_run:
        result["status"] = "dry run: nothing sent or written"
        return result
    _mark(svc, lead_id, K_BOOKED, slot, f"source={source}")
    job_id = (create_job or create_job_row)(lead, slot, source)
    result["job_logged"] = bool(job_id)
    if block or not confirm:
        result["status"] = f"booked, no text ({block or 'confirmation sent another way'})"
        return result
    sid = _send(lead, body, "Booking confirmation (asks for address + photos)", send)
    result["sms"] = sid
    if sid:
        _mark(svc, lead_id, K_CONFIRM, slot)
    result["status"] = "booked, confirmation texted" if sid else "booked, confirmation text FAILED"
    return result


def tick(
    leads: List[Dict[str, Any]],
    *,
    svc: Any = None,
    now: Optional[datetime] = None,
    send: Optional[Callable[[str, str], Optional[str]]] = None,
    alert: Optional[Callable[[str], Optional[str]]] = None,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """One pass: day-before texts, 2-hour reminders, no-YES flags. Idempotent via markers."""
    when = now or datetime.now(CHICAGO)
    actions: List[Dict[str, Any]] = []
    for lead in leads:
        lead_id = str(lead.get("id") or "")
        for item in bookings(lead):
            slot, done = item["slot"], item["done"]
            if K_CANCEL in done or slot <= when:
                continue
            block = text_block_reason(lead, _digits(lead))
            sent_at = None
            for stamp, kind, note in _lines(lead):
                if kind == K_DAYBEFORE and _slot_key(slot) in note:
                    sent_at = _parse_stamp(stamp)

            # 1. day before: "Reply YES to confirm"
            if (K_DAYBEFORE not in done and not block and _texting_hours(when)
                    and day_before_time(slot, item["booked_at"]) <= when < slot - timedelta(hours=3)):
                body = day_before_text(lead, slot)
                act = {"lead": lead_id, "kind": "day_before", "slot": _slot_key(slot), "text": body}
                if not dry_run:
                    act["sms"] = _send(lead, body, "Day-before confirmation (Reply YES)", send)
                    if act["sms"]:
                        _mark(svc, lead_id, K_DAYBEFORE, slot)
                actions.append(act)

            # 2. two hours before
            if (K_REMINDER not in done and not block and K_CANCEL not in done
                    and reminder_time(slot) <= when < slot - timedelta(minutes=30)):
                body = reminder_text(lead, slot)
                act = {"lead": lead_id, "kind": "two_hour", "slot": _slot_key(slot), "text": body}
                if not dry_run:
                    act["sms"] = _send(lead, body, "2-hour reminder", send)
                    if act["sms"]:
                        _mark(svc, lead_id, K_REMINDER, slot)
                actions.append(act)

            # 3. evening before with no YES: tell Ryan
            if K_DAYBEFORE in done and K_YES not in done and K_FLAG not in done:
                if flag_time(slot, sent_at) <= when:
                    who = first_name(lead) or str(lead.get("decision_maker") or "A lead")
                    msg = (f"UNCONFIRMED visit: {who} has not replied YES for {short_label(slot)}. "
                           "Call or text them tonight; same-day yeses that go quiet are the ones that cancel.")
                    act = {"lead": lead_id, "kind": "no_yes_flag", "slot": _slot_key(slot), "text": msg}
                    if not dry_run:
                        from services.missed_call_service import send_sms

                        act["alerted"] = bool((alert or send_sms)(msg))
                        _mark(svc, lead_id, K_FLAG, slot)
                    actions.append(act)
    return actions


def handle_inbound_text(
    lead: Optional[Dict[str, Any]],
    body: str,
    *,
    svc: Any = None,
    now: Optional[datetime] = None,
    send: Optional[Callable[[str, str], Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """A YES to the day-before text confirms the next unconfirmed visit."""
    if not lead or not _YES.match(body or ""):
        return None
    when = now or datetime.now(CHICAGO)
    for item in bookings(lead):
        done, slot = item["done"], item["slot"]
        if slot > when and K_DAYBEFORE in done and K_YES not in done and K_CANCEL not in done:
            _mark(svc, str(lead.get("id") or ""), K_YES, slot)
            reply = yes_reply_text(slot)
            sid = None
            if not text_block_reason(lead, _digits(lead)):
                sid = _send(lead, reply, "YES confirmation reply", send)
            return {"confirmed": _slot_key(slot), "reply_sms": sid}
    return None
