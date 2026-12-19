"""Send one text to a lead from the shop Twilio number.

The body always ends with 'Reply STOP to opt out' when that line is missing.
An inbound STOP (or START) is handled on /api/twilio/sms/inbound. STOP is
stored on the Activity Log and Notes, which the send guard reads.

Any other inbound text, including photos, is logged on the caller's lead
and forwarded to Ryan, once per number inside a short window. A second
text in that window does not text him again unless the new one is urgent.
STOP and Do Not Contact never text him. The number's SmsUrl has to point
at this route or Twilio keeps the message and the app never sees it.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

from services import outbound_contact as contact
from services.draft_safety import looks_like_ai_prompt
from services.missed_call_service import (
    alerts_suppressed,
    caller_digits,
    match_leads,
    plain_text,
    send_sms,
    text_is_urgent,
)

log = logging.getLogger("bloodhound.outbound.sms")

EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'
# One alert per number per conversation. A later "ok" or photo in this
# window does not text Ryan again. An urgent text still does.
INBOUND_ALERT_WINDOW = timedelta(hours=2)
_alerted: Dict[str, datetime] = {}
_alert_lock = threading.Lock()


def reset_inbound_alerts() -> None:
    """Clear the repeat-alert window. Tests use this."""
    with _alert_lock:
        _alerted.clear()


def claim_inbound_alert(
    digits: Optional[str],
    *,
    urgent: bool,
    now: Optional[datetime] = None,
) -> bool:
    """True when this inbound text should text Ryan."""
    key = digits or "hidden"
    when = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    with _alert_lock:
        previous = _alerted.get(key)
        if previous and previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        recent = bool(previous and when - previous < INBOUND_ALERT_WINDOW)
        if recent and not urgent:
            return False
        _alerted[key] = when
        return True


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


def send_text(lead: Dict[str, Any], body: str, *, track: bool = True) -> Dict[str, str]:
    """Send an SMS; tracking adds the outreach-log write and status callback."""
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
            **({"status_callback": contact.public_url("/api/twilio/sms/status", query)} if track else {}),
        )
    except Exception as exc:  # noqa: BLE001
        contact.log_provider("Outbound SMS", exc)
        raise contact.ProviderError("Twilio did not send the text.") from exc
    sid = contact.safe_sid(getattr(message, "sid", "") or "")
    status = str(getattr(message, "status", "") or "queued")
    if not sid:
        raise contact.ProviderError("Twilio did not send the text.")
    log.info("Outbound SMS placed lead=%s sid=%s", lead.get("id"), sid)
    if track:
        from services.send_log import log_send

        log_send(channel="sms", to=destination, label=f"Text sent from the app: {text[:140]}",
                 lead_id=str(lead.get("id") or ""), sid=sid, kind="lead follow-up")
    return {"sid": sid, "status": status, "body": text}


def _stop_followup_clock(matches: List[Dict[str, Any]], svc: Any) -> None:
    """A reply, including STOP, takes a warm lead off the follow-up clock."""
    if not matches:
        return
    try:
        from services import followup_clock_service as clock

        for lead in matches:
            clock.handle_reply(lead, svc=svc)
    except Exception as exc:  # noqa: BLE001 - the inbound text is already saved
        log.warning("Follow-up clock reply handling failed: %s", type(exc).__name__)


def handle_inbound(
    params: Dict[str, str],
    leads: List[Dict[str, Any]],
    svc: Any,
    alert: Optional[Callable[[str], Optional[str]]] = None,
    reply: Optional[Callable[[str, str], Optional[str]]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """STOP and START update the lead. HELP gets one info reply. Any other
    text is logged and sent to Ryan; a text-first caller whose reply is
    missing the project, neighborhood, or a photo gets ONE follow-up.

    alert defaults to the missed-call SMS (Ryan's cell). Tests pass their own.
    A STOP does not text Ryan and does not text the caller back.
    """
    from services.phone_secretary_service import (
        _TF_HELP_TEXT,
        forget_opt_out,
        inbound_alert,
        is_help,
        media_urls,
        persist_text,
        remember_opt_out,
        send_caller_sms,
        text_first_followup,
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
    if action and digits and not matches:
        # A STOP or START from a number with no lead: keep it in the Outreach
        # Log so the next missed call from them still respects it.
        try:
            from services import missed_call_queue as queue

            queue.park(
                queue.PARKED_TEXT, digits,
                queue.STOP_NOTE if action == "stop" else queue.START_NOTE,
                when=now,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Parking STOP/START failed: %s", type(exc).__name__)
    if action:
        _stop_followup_clock(matches, svc)
        log.info("Inbound SMS action=%s matches=%s", action, len(matches))
        return {"action": action, "matched": len(matches)}

    body = " ".join(str(params.get("Body") or "").split())
    media = media_urls(params)
    if digits and is_help(body) and not media:
        # HELP / INFO: who we are and how to stop. Not forwarded to Ryan.
        try:
            (reply or (lambda to, text: send_caller_sms(to, text, label="Auto-reply to HELP")))(
                "+1" + digits, _TF_HELP_TEXT
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("HELP reply failed: %s", type(exc).__name__)
        log.info("Inbound SMS action=help")
        return {"action": "help", "matched": 0}
    if not body and not media:
        log.info("Inbound SMS action=ignored matches=0")
        return {"action": "ignored", "matched": 0}
    lead_id = persist_text(digits=digits, body=body, media=media, leads=leads, svc=svc, now=now)
    matches = match_leads(digits, leads) if digits else []
    try:
        from services import lockin_service

        lockin_service.handle_inbound_text(matches[0] if matches else None, body, svc=svc, send=reply)
    except Exception as exc:  # noqa: BLE001 - the text is already saved and forwarded
        log.warning("Lock-in YES handling failed: %s", type(exc).__name__)
    _stop_followup_clock(matches, svc)
    notify = alert or send_sms
    sent = None
    urgent = text_is_urgent(body)
    if alerts_suppressed(digits, matches):
        log.info("Inbound SMS not forwarded: opted out")
    elif claim_inbound_alert(digits, urgent=urgent, now=now):
        try:
            alert_body = inbound_alert(digits, body, media, matches[0] if matches else None)
            if urgent:
                alert_body = plain_text("URGENT " + alert_body, 450)
            sent = notify(alert_body)
        except Exception as exc:  # noqa: BLE001
            log.warning("Inbound SMS alert failed: %s", type(exc).__name__)
            sent = None
    else:
        log.info("Inbound SMS alert skipped: same conversation")
    followup = None
    try:
        followup = text_first_followup(digits, body, media, leads, svc, lead_id,
                                       now=now, send_caller=reply)
    except Exception as exc:  # noqa: BLE001 - the reply is already saved and forwarded
        log.warning("Text-first follow-up failed: %s", type(exc).__name__)
    log.info("Inbound SMS action=reply matches=%s followup=%s", len(matches), bool(followup))
    return {"action": "reply", "matched": len(matches), "lead_id": lead_id,
            "alerted": bool(sent), "followup": bool(followup)}
