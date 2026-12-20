"""Weekday follow-up clock.

The stage lives on the lead (`Clock Stage`): missed call, yes before quote,
or quote sent. The same-day texts already exist elsewhere and this clock
does not send them:

- missed call: the phone secretary's confirmation a few minutes after the call
- yes before quote: the lock-in text the day they say yes
- quote sent: the deposit text, which stays blocked until Money Man fills the amount

What this clock sends, on the weekday 10 AM CT pass:

- missed call: one text 24h after the call if they have not replied, then one
  flag for Ryan to call on the morning of day 3. Then it parks and stops texting.
- yes before quote: a nudge at 24h, a flag for Ryan on the morning of day 3,
  a final check text on the morning of day 7. Then Priority stays Warm
  (not Cold, not Lost) and Next Touch moves 30 days out for a monthly check.
- quote sent: a nudge at 48h if there is no deposit, a flag for Ryan on the
  morning of day 5, a final text on the morning of day 10. The quote stays
  open. Same warm park and 30-day check.

A reply clears Next Touch and stops the clock. High value (the checkbox, or
an estimated job of $10,000 or more) gets no automatic text or email; Ryan
is flagged at the same flag points only. One step per morning, so a late
lead is not sent the whole sequence at once. If the last step is already
past and nothing has been sent, the lead is parked instead of starting late.

`Next followup` and `Outreach attempt` belong to the cold sequence and are
never read or written here. Live sends wait for FOLLOWUP_CLOCK_START_DATE
(default 2026-12-04). FOLLOWUP_CLOCK_TICKS=off disables the loop and live sends.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

log = logging.getLogger("bloodhound.followup_clock")

CHICAGO = ZoneInfo("America/Chicago")
SHOP_FROM = "+15042300550"
BOOK_URL = "https://www.theshirtlesshandyman.com/book"
DEFAULT_START = "2026-12-04"
DAVID_WARE_ID = "rec0j9cc6xbHaBh4U"
PRIORITY_WARM = "Warm"
MONTHLY_DAYS = 30

TICK_HOUR = 10
EARLIEST_TEXT_HOUR = 8
LATEST_TEXT_HOUR = 21
HIGH_VALUE_DOLLARS = 10000

K_STEP = "followup_clock_step"
K_ANCHOR = "followup_clock_anchor"
K_PARK = "followup_clock_parked"
K_REPLY = "followup_clock_reply"
K_MONTHLY = "followup_clock_monthly"

STAGE_MISSED = "missed call"
STAGE_YES = "yes before quote"
STAGE_QUOTE = "quote sent"
STAGES = (STAGE_MISSED, STAGE_YES, STAGE_QUOTE)

_MONEY = re.compile(r"\$\s?\d|\b\d[\d,.]*\s*(?:k\b|dollars?\b|bucks\b)", re.I)
_STAGE_ALIASES = {
    "missed call": STAGE_MISSED,
    "missed-call": STAGE_MISSED,
    "yes before quote": STAGE_YES,
    "yes-before-quote": STAGE_YES,
    "quote sent": STAGE_QUOTE,
    "quote-sent": STAGE_QUOTE,
}


def ticks_enabled() -> bool:
    return (os.environ.get("FOLLOWUP_CLOCK_TICKS") or "on").strip().lower() != "off"


def start_date() -> date:
    raw = (os.environ.get("FOLLOWUP_CLOCK_START_DATE") or DEFAULT_START).strip()
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return date.fromisoformat(DEFAULT_START)


def live_sends_allowed(now: datetime) -> bool:
    return now.astimezone(CHICAGO).date() >= start_date()


def in_daily_window(now: datetime) -> bool:
    """Weekday 10:00–10:59 AM CT, the intended first pass of the day."""
    local = now.astimezone(CHICAGO)
    return local.weekday() < 5 and local.hour == TICK_HOUR


def should_run_scheduled(now: datetime, *, already_ran: bool) -> bool:
    """True from 10 AM CT through the end of texting hours, once per process day."""
    if already_ran or not ticks_enabled() or not live_sends_allowed(now):
        return False
    local = now.astimezone(CHICAGO)
    return texting_hours(now) and local.hour >= TICK_HOUR


def texting_hours(now: datetime) -> bool:
    local = now.astimezone(CHICAGO)
    return local.weekday() < 5 and EARLIEST_TEXT_HOUR <= local.hour < LATEST_TEXT_HOUR


def seconds_until_next_window(now: datetime, *, already_ran: bool) -> float:
    local = now.astimezone(CHICAGO)
    candidate = local.replace(hour=TICK_HOUR, minute=0, second=5, microsecond=0)
    if local >= candidate or (already_ran and local.hour == TICK_HOUR):
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return max(30.0, (candidate - local).total_seconds())


def add_weekdays(day: date, count: int) -> date:
    cursor = day
    left = count
    while left > 0:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            left -= 1
    return cursor


def price_leak(text: str) -> bool:
    return bool(_MONEY.search(text or ""))


def morning_after(anchor: datetime, days: int) -> datetime:
    """10:00 AM CT on the calendar day `days` after the anchor."""
    local = anchor.astimezone(CHICAGO)
    day = local.date() + timedelta(days=days)
    return datetime(day.year, day.month, day.day, TICK_HOUR, tzinfo=CHICAGO)


def recipe(stage: str) -> List[Tuple[str, str, Callable[[datetime], datetime]]]:
    """name, kind (text or flag), due-time from the anchor."""
    if stage == STAGE_MISSED:
        return [
            ("nudge", "text", lambda anchor: anchor + timedelta(hours=24)),
            ("flag", "flag", lambda anchor: morning_after(anchor, 3)),
        ]
    if stage == STAGE_YES:
        return [
            ("nudge", "text", lambda anchor: anchor + timedelta(hours=24)),
            ("flag", "flag", lambda anchor: morning_after(anchor, 3)),
            ("final", "text", lambda anchor: morning_after(anchor, 7)),
        ]
    if stage == STAGE_QUOTE:
        return [
            ("nudge", "text", lambda anchor: anchor + timedelta(hours=48)),
            ("flag", "flag", lambda anchor: morning_after(anchor, 5)),
            ("final", "text", lambda anchor: morning_after(anchor, 10)),
        ]
    return []


def _lines(lead: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    out = []
    for raw in str(lead.get("activity_log_raw") or "").splitlines():
        parts = [p.strip() for p in raw.split("|", 2)]
        if len(parts) == 3:
            out.append((parts[0], parts[1], parts[2]))
    return out


def parse_day(value: Any) -> Optional[date]:
    if value is None or value is False or value == "":
        return None
    if isinstance(value, datetime):
        when = value if value.tzinfo else value.replace(tzinfo=CHICAGO)
        return when.astimezone(CHICAGO).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=CHICAGO)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, TICK_HOUR, tzinfo=CHICAGO)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        day = parse_day(text)
        if day is None:
            return None
        return datetime(day.year, day.month, day.day, TICK_HOUR, tzinfo=CHICAGO)
    return when if when.tzinfo else when.replace(tzinfo=CHICAGO)


def touch_count(lead: Dict[str, Any]) -> int:
    raw = lead.get("touch_count")
    if raw is None or raw is False or raw == "":
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        try:
            return int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return 0


def job_value(lead: Dict[str, Any]) -> Optional[float]:
    for key in ("estimated_job_value", "estimated_value"):
        raw = lead.get(key)
        if raw is None or raw is False or raw == "":
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        text = str(raw).replace("$", "").replace(",", "").strip()
        try:
            return float(text)
        except ValueError:
            continue
    return None


def is_high_value(lead: Dict[str, Any]) -> bool:
    if lead.get("high_value") is True:
        return True
    value = job_value(lead)
    return value is not None and value >= HIGH_VALUE_DOLLARS


def stage_of(lead: Dict[str, Any]) -> Optional[str]:
    raw = lead.get("clock_stage")
    if isinstance(raw, dict):
        raw = raw.get("name")
    key = str(raw or "").strip().lower()
    return _STAGE_ALIASES.get(key)


def done_steps(lead: Dict[str, Any]) -> set:
    found = set()
    for _stamp, kind, note in _lines(lead):
        if kind != K_STEP:
            continue
        match = re.search(r"step=([a-z]+)", note or "")
        if match:
            found.add(match.group(1))
    return found


def parked(lead: Dict[str, Any]) -> bool:
    return any(kind == K_PARK for _stamp, kind, _note in _lines(lead))


def display_name(lead: Dict[str, Any]) -> str:
    for key in ("decision_maker", "contact_name", "name", "owner"):
        name = str(lead.get(key) or "").strip()
        if name:
            return name
    return "This lead"


def first_name(lead: Dict[str, Any]) -> str:
    from services.permit_fit import person_first_name
    name = person_first_name(display_name(lead))
    if name and name.lower() not in {"this", "a"}:
        return name
    return ""


def customer_text(lead: Dict[str, Any], stage: str, step: str) -> str:
    hi = f"Hi {first_name(lead)}, " if first_name(lead) else "Hi, "
    who = f"{hi}this is Ryan's assistant at The Shirtless Handyman. "
    if stage == STAGE_MISSED:
        return (
            who
            + "Sorry we missed you. Text back what you need done, or pick a free walkthrough: "
            + BOOK_URL
        )
    if stage == STAGE_YES and step == "final":
        return (
            who
            + "Last check from me. The walkthrough is still free if you want Ryan to come by. "
            + f"Pick a time: {BOOK_URL}"
        )
    if stage == STAGE_YES:
        return (
            who
            + "You said you wanted to move ahead and a time never got locked. The walkthrough is free. "
            + f"Pick one here: {BOOK_URL}"
        )
    if step == "final":
        return (
            who
            + "Last note from me on the estimate. It stays open, and Ryan still works from a ballpark "
            + f"until he sees the final scope. Book a time if you want to keep going: {BOOK_URL}"
        )
    return (
        who
        + "Checking in after the estimate. No deposit has come in, and there is no exact price in this "
        + f"text, only the ballpark Ryan already shared. The walkthrough is free if you want him back: {BOOK_URL}"
    )


def flag_text(lead: Dict[str, Any], stage: str) -> str:
    name = display_name(lead)
    if stage == STAGE_MISSED:
        detail = "Missed call, no reply. Call once, then stop."
    elif stage == STAGE_YES:
        detail = "They said yes and have not booked. Call personally."
    else:
        detail = "Quote is out and no deposit has come in. Call personally."
    if is_high_value(lead):
        detail = "High value, so nothing was texted. " + detail
    return f"Call this one personally: {name}. {detail}"


def monthly_text(lead: Dict[str, Any], stage: str) -> str:
    name = display_name(lead)
    if stage == STAGE_QUOTE:
        return f"Monthly check: {name} is still warm. The quote stays open. No automatic text was sent."
    return f"Monthly check: {name} is still warm. No automatic text was sent."


def _digits(lead: Dict[str, Any]) -> Optional[str]:
    from services.outbound_contact import lead_e164

    number = lead_e164(lead)
    return number[-10:] if number else None


def text_block_reason(lead: Dict[str, Any], digits: Optional[str]) -> Optional[str]:
    from services.mail_door import phone_text_block_reason
    from services.outbound_contact import opt_out_message
    from services.phone_secretary_service import non_lead_digits, owner_digits

    if str(lead.get("id") or "") == DAVID_WARE_ID:
        return "david ware"
    if not digits:
        return "no usable phone number"
    if digits in owner_digits() or digits in non_lead_digits():
        return "owner or non-lead number"
    refused = opt_out_message(lead)
    if refused:
        return refused
    permission = str(lead.get("sms_permission") or "").strip().lower()
    if permission == "no":
        return "sms permission no"
    block = phone_text_block_reason(lead)
    if block and block != "no-phone":
        return block
    return None


def contact_block_reason(lead: Dict[str, Any]) -> Optional[str]:
    from services.outbound_contact import opt_out_message

    if str(lead.get("id") or "") == DAVID_WARE_ID:
        return "david ware"
    return opt_out_message(lead)


def _email_address(lead: Dict[str, Any]) -> Optional[str]:
    from services.field_norm import is_valid_email, resolved_email

    email = resolved_email(lead)
    if email and is_valid_email(email):
        return email
    return None


def _mark(svc: Any, lead_id: str, kind: str, note: str) -> None:
    if svc is not None and lead_id and hasattr(svc, "add_activity"):
        try:
            svc.add_activity(lead_id, kind, note[:500])
        except Exception as exc:  # noqa: BLE001
            log.warning("Follow-up marker %s not written: %s", kind, type(exc).__name__)


def _save(svc: Any, lead: Dict[str, Any], updates: Dict[str, Any]) -> None:
    lead.update(updates)
    lead_id = str(lead.get("id") or "")
    if svc is None or not lead_id or not hasattr(svc, "update_fields"):
        return
    try:
        svc.update_fields(lead_id, updates)
    except Exception as exc:  # noqa: BLE001
        log.warning("Follow-up field write failed: %s", type(exc).__name__)


def _log_outreach(
    log_send: Optional[Callable[..., Optional[str]]],
    *,
    channel: str,
    to: str,
    label: str,
    lead: Dict[str, Any],
    sid: str = "",
    next_step: str = "",
) -> None:
    from services.send_log import TYPE_LEAD, log_send as default_log

    fn = log_send or default_log
    try:
        fn(
            channel=channel,
            to=to,
            label=label,
            lead_id=str(lead.get("id") or ""),
            name=display_name(lead),
            sid=sid,
            kind=TYPE_LEAD,
            next_step=next_step,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Follow-up log failed: %s", type(exc).__name__)


def _send_text(lead: Dict[str, Any], body: str, *, send: Optional[Callable[[str, str], Optional[str]]]) -> Optional[str]:
    from services.outbound_contact import ensure_stop_line

    text = ensure_stop_line(body)
    if price_leak(text):
        log.warning("Follow-up text refused: wording contained a price")
        return None
    digits = _digits(lead)
    to = "+1" + digits if digits else ""
    if not to:
        return None
    if send:
        return send(to, text)
    try:
        from services.outbound_contact import twilio_client

        msg = twilio_client().messages.create(to=to, from_=SHOP_FROM, body=text[:1600])
    except Exception as exc:  # noqa: BLE001
        log.warning("Follow-up text failed: %s", type(exc).__name__)
        return None
    return getattr(msg, "sid", None) or None


def _send_email(
    lead: Dict[str, Any],
    subject: str,
    body: str,
    *,
    email: Optional[Callable[[str, str, str], Any]],
) -> Optional[str]:
    from services.canspam import ensure_canspam

    text = ensure_canspam(body)
    if price_leak(text):
        log.warning("Follow-up email refused: wording contained a price")
        return None
    to = _email_address(lead)
    if not to:
        return None
    if email:
        return "email" if email(to, subject, text) else None
    if not (os.environ.get("GMAIL_APP_PASSWORD") or "").strip():
        return None
    try:
        from services.gmail_send_service import send_email

        send_email(to, subject, text, include_photo=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("Follow-up email failed: %s", type(exc).__name__)
        return None
    return "email"


def replied_since(lead: Dict[str, Any], anchor: datetime) -> bool:
    for stamp, kind, _note in _lines(lead):
        if kind not in {K_REPLY, "inbound_sms", "sms_opt_out"}:
            continue
        when = parse_dt(stamp)
        if when and when >= anchor:
            return True
    return False


def resolve_anchor(lead: Dict[str, Any], stage: str, now: datetime) -> datetime:
    explicit = parse_dt(lead.get("clock_anchor"))
    if explicit:
        return explicit.astimezone(CHICAGO)
    for _stamp, kind, note in _lines(lead):
        if kind == K_ANCHOR:
            match = re.search(r"at=(\S+)", note or "")
            found = parse_dt(match.group(1) if match else _stamp)
            if found:
                return found.astimezone(CHICAGO)
    for stamp, kind, note in _lines(lead):
        interesting = (
            (stage == STAGE_MISSED and kind in {"inbound_call", "missed_call"})
            or (stage == STAGE_YES and kind in {"lockin_booked", "lockin_confirm_sent"})
            or (stage == STAGE_QUOTE and (kind == "lockin_deposit_text_sent" or "quote sent" in note.lower() or "estimate sent" in note.lower()))
        )
        if interesting:
            found = parse_dt(stamp)
            if found:
                return found.astimezone(CHICAGO)
    due = parse_day(lead.get("next_touch")) or now.astimezone(CHICAGO).date()
    first = recipe(stage)[0][2]
    morning = datetime(due.year, due.month, due.day, TICK_HOUR, tzinfo=CHICAGO)
    # The stored Next Touch is the first clock step, so the anchor sits one step before it.
    return morning - (first(morning) - morning)


def handle_reply(lead: Optional[Dict[str, Any]], *, svc: Any = None) -> Optional[Dict[str, Any]]:
    """Any reply takes the lead off the clock. Touch Count stays where it is."""
    if not lead or str(lead.get("id") or "") == DAVID_WARE_ID:
        return None
    if not parse_day(lead.get("next_touch")) and not parked(lead):
        return None
    if not parse_day(lead.get("next_touch")):
        return None
    lead_id = str(lead.get("id") or "")
    _save(svc, lead, {"next_touch": None})
    _mark(svc, lead_id, K_REPLY, "reply received; follow-up clock stopped")
    return {"lead": lead_id, "kind": "reply", "status": "clock stopped"}


def _skip(lead_id: str, reason: str, **extra: Any) -> Dict[str, Any]:
    action = {"lead": lead_id, "kind": "skip", "status": reason}
    action.update(extra)
    return action


def _schedule_day(today: date, due: datetime) -> date:
    due_day = due.astimezone(CHICAGO).date()
    if due_day > today:
        return due_day
    return add_weekdays(today, 1)


def _park_updates(stage: str, today: date) -> Dict[str, Any]:
    if stage == STAGE_MISSED:
        return {"next_touch": None}
    return {
        "next_touch": (today + timedelta(days=MONTHLY_DAYS)).isoformat(),
        "priority_raw": PRIORITY_WARM,
    }


def _remember_anchor(svc: Any, lead: Dict[str, Any], anchor: datetime) -> None:
    if any(kind == K_ANCHOR for _s, kind, _n in _lines(lead)):
        return
    if lead.get("clock_anchor"):
        return
    _mark(svc, str(lead.get("id") or ""), K_ANCHOR, f"at={anchor.isoformat()}")


def _consider(
    lead: Dict[str, Any],
    *,
    svc: Any,
    when: datetime,
    send: Optional[Callable[[str, str], Optional[str]]],
    email: Optional[Callable[[str, str, str], Any]],
    alert: Optional[Callable[[str], Optional[str]]],
    log_send: Optional[Callable[..., Optional[str]]],
    dry_run: bool,
) -> Optional[Dict[str, Any]]:
    lead_id = str(lead.get("id") or "")
    due_day = parse_day(lead.get("next_touch"))
    today = when.astimezone(CHICAGO).date()
    if due_day is None or due_day > today:
        return None
    if lead_id == DAVID_WARE_ID:
        return _skip(lead_id, "david ware")
    stage = stage_of(lead)
    if stage is None:
        return _skip(lead_id, "clock stage not set")
    hard = contact_block_reason(lead)
    if hard:
        return _skip(lead_id, hard, stage=stage)

    anchor = resolve_anchor(lead, stage, when)
    if replied_since(lead, anchor) or any(kind == K_REPLY for _s, kind, _n in _lines(lead)):
        action = {"lead": lead_id, "kind": "reply", "stage": stage, "status": "clock stopped"}
        if not dry_run:
            _save(svc, lead, {"next_touch": None})
            _mark(svc, lead_id, K_REPLY, "reply received; follow-up clock stopped")
        return action

    if parked(lead):
        return _monthly(lead, svc, when, alert, dry_run, stage)

    steps = recipe(stage)
    done = done_steps(lead)
    _last_name, _last_kind, last_due_fn = steps[-1]
    last_day = last_due_fn(anchor).astimezone(CHICAGO).date()
    # A weekend due date still goes out the next weekday. After that, a sequence
    # that never started is parked instead of texting weeks late.
    if not done and today > add_weekdays(last_day, 1):
        return _finish_park(lead, svc, when, dry_run, stage, "window closed; parked without a late sequence")

    pending = [
        (name, kind, due_fn)
        for name, kind, due_fn in steps
        if name not in done and not (is_high_value(lead) and kind == "text")
    ]
    if not pending:
        return _finish_park(lead, svc, when, dry_run, stage, "sequence finished")

    name, kind, due_fn = pending[0]
    due = due_fn(anchor)
    if when < due:
        action = {
            "lead": lead_id, "kind": "wait", "stage": stage, "step": name,
            "status": "not due yet", "due": due.isoformat(),
        }
        return action

    later = pending[1:]
    if later:
        next_day = _schedule_day(today, later[0][2](anchor))
        park_now = False
    else:
        next_day = None
        park_now = True

    if dry_run:
        preview = flag_text(lead, stage) if kind == "flag" else customer_text(lead, stage, name)
        if kind == "flag":
            channel = "alert"
        elif not text_block_reason(lead, _digits(lead)):
            channel = "text"
        elif _email_address(lead):
            channel = "email"
        else:
            channel = "none"
        return {
            "lead": lead_id,
            "kind": "flag" if kind == "flag" else "followup",
            "stage": stage,
            "step": name,
            "channel": channel,
            "text": preview,
            "status": "dry run",
            "due": due.isoformat(),
        }

    blocked = _calendar_block(when, lead_id, stage, name)
    if blocked:
        return blocked

    _remember_anchor(svc, lead, anchor)
    if kind == "flag":
        return _do_flag(lead, svc, when, alert, stage, name, next_day, park_now)
    return _do_text(
        lead, svc, when, send, email, log_send, stage, name, next_day, park_now,
    )


def _calendar_block(when: datetime, lead_id: str, stage: str, step: str) -> Optional[Dict[str, Any]]:
    if not live_sends_allowed(when):
        return _skip(lead_id, "before start date", stage=stage, step=step)
    if not texting_hours(when):
        return _skip(lead_id, "outside the weekday texting window", stage=stage, step=step)
    return None


def _finish_park(lead, svc, when, dry_run, stage, status):
    today = when.astimezone(CHICAGO).date()
    updates = _park_updates(stage, today)
    action = {
        "lead": str(lead.get("id") or ""),
        "kind": "park",
        "stage": stage,
        "status": status,
        "next_touch": updates.get("next_touch"),
        "priority": updates.get("priority_raw"),
    }
    if dry_run:
        action["status"] = "dry run: " + status
        return action
    blocked = _calendar_block(when, action["lead"], stage, "park")
    if blocked:
        return blocked
    _save(svc, lead, updates)
    _mark(svc, action["lead"], K_PARK, status)
    return action


def _do_flag(lead, svc, when, alert, stage, name, next_day, park_now):
    from services.missed_call_service import send_sms

    message = flag_text(lead, stage)
    lead_id = str(lead.get("id") or "")
    sid = (alert or send_sms)(message)
    action = {
        "lead": lead_id, "kind": "flag", "stage": stage, "step": name,
        "channel": "alert", "text": message, "alerted": bool(sid),
    }
    if not sid:
        action["status"] = "alert failed; next touch unchanged"
        return action
    _mark(svc, lead_id, K_STEP, f"step={name}")
    if park_now:
        updates = _park_updates(stage, when.astimezone(CHICAGO).date())
        _save(svc, lead, updates)
        _mark(svc, lead_id, K_PARK, "flag sent; sequence parked")
        action["status"] = "flagged Ryan; parked"
        action["next_touch"] = updates.get("next_touch")
        action["priority"] = updates.get("priority_raw")
    else:
        _save(svc, lead, {"next_touch": next_day.isoformat()})
        action["status"] = "flagged Ryan"
        action["next_touch"] = next_day.isoformat()
    return action


def _do_text(lead, svc, when, send, email, log_send, stage, name, next_day, park_now):
    lead_id = str(lead.get("id") or "")
    body = customer_text(lead, stage, name)
    phone_block = text_block_reason(lead, _digits(lead))
    label = f"Warm follow-up ({stage}, {name})"
    channel = None
    sid = None
    gmail_ready = bool(email) or bool((os.environ.get("GMAIL_APP_PASSWORD") or "").strip())
    if not phone_block:
        sid = _send_text(lead, body, send=send)
        channel = "text"
    elif _email_address(lead) and gmail_ready:
        sid = _send_email(lead, "Checking in on your project", body, email=email)
        channel = "email"
    else:
        if phone_block == "no usable phone number" and not _email_address(lead):
            reason = "no usable phone or email"
        elif _email_address(lead) and not gmail_ready:
            reason = "no usable phone and GMAIL_APP_PASSWORD is not set"
        else:
            reason = phone_block or "no usable phone or email"
        return _skip(lead_id, reason, stage=stage, step=name, text=body)

    action = {"lead": lead_id, "kind": "followup", "stage": stage, "step": name, "channel": channel, "text": body}
    if not sid:
        action["status"] = f"{channel} failed; next touch unchanged"
        return action
    _mark(svc, lead_id, K_STEP, f"step={name}")
    new_count = touch_count(lead) + 1
    if park_now:
        updates = _park_updates(stage, when.astimezone(CHICAGO).date())
        updates["touch_count"] = new_count
        _save(svc, lead, updates)
        _mark(svc, lead_id, K_PARK, f"{name} sent; sequence parked")
        action["status"] = "sent; parked warm" if stage != STAGE_MISSED else "sent; parked"
        action["next_touch"] = updates.get("next_touch")
        action["priority"] = updates.get("priority_raw")
        next_step = "Parked warm. Monthly check." if stage != STAGE_MISSED else "Parked. No more automatic texts."
    else:
        _save(svc, lead, {"touch_count": new_count, "next_touch": next_day.isoformat()})
        action["status"] = "sent"
        action["next_touch"] = next_day.isoformat()
        action["touch_count"] = new_count
        next_step = f"Next clock step {next_day.isoformat()} unless they reply."
    to = _email_address(lead) if channel == "email" else ("+1" + (_digits(lead) or ""))
    _log_outreach(
        log_send, channel="sms" if channel == "text" else "email", to=to or "",
        label=label, lead=lead, sid="" if channel == "email" else str(sid), next_step=next_step,
    )
    return action


def _monthly(lead, svc, when, alert, dry_run, stage):
    from services.missed_call_service import send_sms

    message = monthly_text(lead, stage)
    lead_id = str(lead.get("id") or "")
    today = when.astimezone(CHICAGO).date()
    nxt = (today + timedelta(days=MONTHLY_DAYS)).isoformat()
    action = {
        "lead": lead_id, "kind": "monthly", "stage": stage, "channel": "alert",
        "text": message, "next_touch": nxt,
    }
    if dry_run:
        action["status"] = "dry run"
        return action
    if not live_sends_allowed(when):
        return _skip(lead_id, "before start date", stage=stage, step="monthly")
    if not texting_hours(when):
        return _skip(lead_id, "outside the weekday texting window", stage=stage, step="monthly")
    sid = (alert or send_sms)(message)
    action["alerted"] = bool(sid)
    if not sid:
        action["status"] = "monthly alert failed; next touch unchanged"
        return action
    _save(svc, lead, {"next_touch": nxt, "priority_raw": PRIORITY_WARM})
    _mark(svc, lead_id, K_MONTHLY, f"next={nxt}")
    action["status"] = "monthly check flagged"
    return action


def tick(
    leads: List[Dict[str, Any]],
    *,
    svc: Any = None,
    now: Optional[datetime] = None,
    send: Optional[Callable[[str, str], Optional[str]]] = None,
    email: Optional[Callable[[str, str, str], Any]] = None,
    alert: Optional[Callable[[str], Optional[str]]] = None,
    log_send: Optional[Callable[..., Optional[str]]] = None,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """One weekday-morning pass. Due means Next Touch is today or earlier."""
    when = now or datetime.now(CHICAGO)
    if when.tzinfo is None:
        when = when.replace(tzinfo=CHICAGO)
    if not ticks_enabled() and not dry_run:
        return [{"kind": "off", "status": "follow-up clock off"}]
    actions: List[Dict[str, Any]] = []
    for lead in leads or []:
        try:
            action = _consider(
                lead, svc=svc, when=when, send=send, email=email, alert=alert,
                log_send=log_send, dry_run=dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Follow-up clock skipped a lead: %s", type(exc).__name__)
            action = _skip(str(lead.get("id") or ""), type(exc).__name__)
        if action and action.get("kind") != "wait":
            actions.append(action)
        elif action and dry_run:
            actions.append(action)
    return actions
