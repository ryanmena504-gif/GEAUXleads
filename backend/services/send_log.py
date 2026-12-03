"""One shared send log: every AI call and automatic text lands in the Airtable
"Outreach Log" table, in the same shape as the existing rows.

Existing SMS rows: Company = the phone (and name when known), Lead = link to the
Leads row, Sent (CT) = when it went out, Inbox = "Twilio SMS", Subject = what it
was plus the Twilio SID, Type = "inbound follow-up", Reply status = "no reply",
Next step = what happens next. Recipient (an email field) stays empty for texts.

An AI call has no matching Inbox choice and we never add select options from the
app, so Inbox is left empty and Subject starts with "AI call".

Never raises and never blocks a send: a failed log write is only a warning.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from services.field_norm import format_phone, phone_digits

log = logging.getLogger("bloodhound.send_log")

DEFAULT_TABLE = "tblR5oiPvECpBJ3RH"

F_COMPANY = "Company"
F_LEAD = "Lead"
F_SENT = "Sent (CT)"
F_INBOX = "Inbox"
F_SUBJECT = "Subject"
F_TYPE = "Type"
F_REPLY_STATUS = "Reply status"
F_NEXT = "Next step"

TYPE_INBOUND = "inbound follow-up"
TYPE_LEAD = "lead follow-up"


def enabled() -> bool:
    return (
        os.environ.get("AIRTABLE_ENABLED", "").lower() == "true"
        and bool((os.environ.get("AIRTABLE_API_KEY") or "").strip())
        and bool((os.environ.get("AIRTABLE_BASE_ID") or "").strip())
    )


def build_fields(
    *,
    channel: str,
    to: str,
    label: str,
    lead_id: str = "",
    name: str = "",
    sid: str = "",
    kind: str = TYPE_INBOUND,
    next_step: str = "",
    sent_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """channel is 'sms' or 'call'."""
    when = sent_at or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    digits = phone_digits(to)
    shown = format_phone(digits[-10:]) if digits else (to or "unknown number")
    company = f"{name} {shown}".strip() if name and name != shown else shown
    subject = label.strip().replace("\n", " ")
    if sid:
        subject = f"{subject} SID {sid}"
    fields: Dict[str, Any] = {
        F_COMPANY: company[:200],
        F_SENT: when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        F_SUBJECT: subject[:900],
        F_TYPE: kind,
        F_REPLY_STATUS: "no reply",
    }
    if channel == "sms":
        fields[F_INBOX] = "Twilio SMS"
    if lead_id.startswith("rec"):
        fields[F_LEAD] = [lead_id]
    if next_step:
        fields[F_NEXT] = next_step[:250]
    return fields


def log_send(**kwargs: Any) -> Optional[str]:
    """Append one row. Returns the record id, or None when off or on failure."""
    if not enabled():
        return None
    try:
        fields = build_fields(**kwargs)
        from services.airtable_client import make_api

        table = (os.environ.get("AIRTABLE_OUTREACH_LOG_TABLE") or DEFAULT_TABLE).strip()
        record = make_api(os.environ["AIRTABLE_API_KEY"].strip()).table(
            os.environ["AIRTABLE_BASE_ID"].strip(), table
        ).create(fields, typecast=False)
        return record.get("id") if isinstance(record, dict) else None
    except Exception as exc:  # noqa: BLE001 - logging must never break a send
        log.warning("Outreach Log write failed: %s", type(exc).__name__)
        return None
