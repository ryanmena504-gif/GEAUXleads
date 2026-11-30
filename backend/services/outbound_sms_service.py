"""Send one text to a lead from the shop Twilio number.

The body always ends with 'Reply STOP to opt out' when that line is missing.
An inbound STOP (or START) is handled on /api/twilio/sms/inbound. STOP is
stored on the Activity Log and Notes, which the send guard reads.

Any other inbound text, including photos, is logged on the caller's lead
and forwarded to Ryan. The number's SmsUrl has to point at this route or
Twilio keeps the message and the app never sees it.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

from services import outbound_contact as contact
from services.draft_safety import looks_like_ai_prompt
from services.missed_call_service import caller_digits, match_leads, send_sms

log = logging.getLogger("bloodhound.outbound.sms")

EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'


def prepare_body(body: str) -> str:
    text = (body or "").strip()
    if not text:
        raise contact.ContactRefused("empty_body", "Write a message first.")
    trip, reason = looks_like_ai_prompt(text)
    if trip and reason in ("prompt_opener", "structural_marker"):
        raise contact.ContactRefused(
            "unsafe_body",
            "That message looks like instructions, not a text to send.",
        )
    return contact.ensure_stop_line(text)


def send_text(lead: Dict[str, Any], body: str) -> Dict[str, str]:
    text = prepare_body(body)
    shop = contact.from_number()
    destination = contact.lead_e164(lead)
    if not shop or not destination:
        raise contact.ProviderError("Twilio did not send the text.")
    query = urlencode({"lead_id": contact.safe_id(lead.get("id"))})
    try:
        message = contact.twilio_client().messages.create(
            to=destination,
            from_=shop,
            body=text,
            status_callback=contact.public_url("/api/twilio/sms/status", query),
        )
    except Exception as exc:  # noqa: BLE001
        contact.log_provider("Outbound SMS", exc)
        raise contact.ProviderError("Twilio did not send the text.") from exc
    sid = contact.safe_sid(getattr(message, "sid", "") or "")
    status = str(getattr(message, "status", "") or "queued")
    if not sid:
        raise contact.ProviderError("Twilio did not send the text.")
    log.info("Outbound SMS placed lead=%s sid=%s", lead.get("id"), sid)
    return {"sid": sid, "status": status, "body": text}


def handle_inbound(
    params: Dict[str, str],
    leads: List[Dict[str, Any]],
    svc: Any,
    alert: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """STOP and START update the lead. Any other text is logged and sent to Ryan.

    alert defaults to the missed-call SMS (Ryan's cell). Tests pass their own.
    A STOP does not text Ryan and does not text the caller back.
    """
    from services.phone_secretary_service import (
        forget_opt_out,
        inbound_alert,
        media_urls,
        persist_text,
        remember_opt_out,
    )

    action = contact.inbound_keyword(params.get("Body") or "")
    digits = caller_digits(params.get("From"))
    sid = contact.safe_sid(params.get("MessageSid") or "")
    if action == "stop":
        remember_opt_out(digits)
    elif action == "start":
        forget_opt_out(digits)
    matches = match_leads(digits, leads) if digits and action else []
    for lead in matches:
        lead_id = lead.get("id")
        if not lead_id:
            continue
        if action == "stop":
            contact.mark_sms_opt_out(svc, lead_id, sid)
        elif action == "start":
            contact.mark_sms_opt_in(svc, lead_id, sid)
    if action:
        log.info("Inbound SMS action=%s matches=%s", action, len(matches))
        return {"action": action, "matched": len(matches)}

    body = " ".join(str(params.get("Body") or "").split())
    media = media_urls(params)
    if not body and not media:
        log.info("Inbound SMS action=ignored matches=0")
        return {"action": "ignored", "matched": 0}
    lead_id = persist_text(digits=digits, body=body, media=media, leads=leads, svc=svc)
    matches = match_leads(digits, leads) if digits else []
    notify = alert or send_sms
    try:
        sent = notify(inbound_alert(digits, body, media, matches[0] if matches else None))
    except Exception as exc:  # noqa: BLE001
        log.warning("Inbound SMS alert failed: %s", type(exc).__name__)
        sent = None
    log.info("Inbound SMS action=reply matches=%s", len(matches))
    return {"action": "reply", "matched": len(matches), "lead_id": lead_id, "alerted": bool(sent)}
