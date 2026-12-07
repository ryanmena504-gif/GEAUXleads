from datetime import timedelta
from functools import lru_cache
import logging
import os

from services import intake_schedule, intake_store as store, outbound_contact as contact
from services.airtable_client import make_api
from services.field_norm import normalize_email, resolved_email
from services.missed_call_queue import opted_out
from services.outreach_policy import do_not_contact_message

log = logging.getLogger(__name__)
BASE = "appuyAHSSzJrPWlec"
LEADS = "tbliTlH5mmdOjc280"
JOBS = "tblye2vOwAli05sEw"
LINK_COPY = "Tell Ryan about your project, add photos, and book a free walkthrough:"


@lru_cache(maxsize=1)
def _base(key):
    return make_api(key).base(BASE)


def _key():
    return contact.env("AIRTABLE_API_KEY")


def suppressed(phone, email=""):
    """Check the shared list by exact normalized channel identity; fail closed."""
    if not _key():
        raise store.Unavailable("Suppression List is not configured.")
    table = _base(_key()).table("Suppression List")
    phone_names = {"phone", "phone number", "contact phone", "sms", "e164", "phone e164"}
    email_names = {"email", "email address", "contact email"}
    identity_names = {"contact", "destination", "recipient", "value", "suppression key", "identifier"}
    kind = {}
    for field in table.schema().fields:
        name = field.name.strip().lower()
        if name in phone_names | email_names | identity_names:
            kind[field.name] = (name not in email_names, name not in phone_names)
    if (phone and not any(flags[0] for flags in kind.values())) or (email and not any(flags[1] for flags in kind.values())):
        raise store.Unavailable("Suppression List contact columns could not be resolved.")
    for row in table.iterate(fields=list(kind)):
        for record in row:
            for name, value in (record.get("fields") or {}).items():
                is_phone, is_email = kind[name]
                for item in value if isinstance(value, list) else [value]:
                    if phone and is_phone and contact.to_e164(item) == phone:
                        return True
                    if email and is_email and normalize_email(item) == email:
                        return True
    return False


def _refuse(message="This contact is opted out or suppressed."):
    return contact.ContactRefused("opted_out", message)


def assert_delivery_allowed(record, *, now=None, caller_block=None, email_only=False):
    phone = contact.lead_e164(record)
    email = normalize_email(resolved_email(record) or record.get("email") or "")
    if contact.opt_out_message(record) or do_not_contact_message(record):
        raise _refuse()
    if phone and opted_out(phone[-10:]):
        raise _refuse()
    if caller_block in {"shop number", "owner", "non-lead", "opted out"}:
        raise _refuse()
    if email_only:
        if not email:
            raise contact.ContactRefused("no_email", "No usable email address.")
        if not contact.within_window(contact.local_now(record, now), contact.TEXT_OPEN, contact.TEXT_CLOSE):
            raise contact.ContactRefused("outside_texting_window", "Try again during contact hours.")
    else:
        contact.assert_text_allowed(record, now)
    try:
        if suppressed(phone, email):
            raise _refuse()
    except (contact.ContactRefused, store.Unavailable):
        raise
    except Exception as exc:
        log.warning("Intake suppression check failed: %s", type(exc).__name__)
        raise store.Unavailable("Could not check the Suppression List.") from exc


def lead_record(lead):
    record = {"id": lead.get("airtable_id", ""), "phone": lead.get("phone"), "email": lead.get("email")}
    if record["id"]:
        from services.opportunity_service import get_opportunity_service

        svc = get_opportunity_service()
        if hasattr(svc, "_refresh_one"):
            svc._refresh_one(record["id"])
        if not hasattr(svc, "get") or not (live := svc.get(record["id"])):
            raise store.Unavailable("Could not verify the lead's contact policy.")
        record = {**record, **live, "id": record["id"]}
        record["phone"] = contact.lead_e164(live) or lead.get("phone")
        record["email"] = resolved_email(live) or lead.get("email")
    return record


def send_text(to, body, label, lead_id="", *, full=False):
    if full:
        from services.outbound_sms_service import send_text as outbound

        return outbound({"id": lead_id, "phone": to}, body)["sid"]
    from services.phone_secretary_service import send_caller_sms

    return send_caller_sms(to, body, lead_id=lead_id, label=label)


def send_link(record):
    number = contact.lead_e164(record)
    assert_delivery_allowed(record, caller_block=_caller_block(number, record, store.now_utc()))
    store.app_url()
    lead = store.issue_lead(
        identity=f"airtable:{record['id']}", airtable_id=record["id"], source="lead",
        name=record.get("decision_maker") or record.get("contact_name") or "",
        phone=number, email=normalize_email(resolved_email(record) or "") or "",
    )
    if not send_text(number, f"The Shirtless Handyman: {LINK_COPY} {store.start_url(lead['token'])}",
                     "Intake link", record["id"], full=True):
        raise contact.ProviderError()


def missed_call_body(body, digits, lead_id, name, record, now):
    from services.missed_call_service import plain_text

    phone = "+1" + digits
    contact_record = {**(record or {}), "phone": phone, "contact_phone": phone}
    deferred = False
    try:
        assert_delivery_allowed(contact_record, now=now)
    except contact.ContactRefused as exc:
        if exc.code != "outside_texting_window":
            raise
        deferred = True
    store.app_url()
    lead = store.issue_lead(
        identity=f"airtable:{lead_id}" if lead_id else f"missed:{phone}",
        airtable_id=lead_id or "", source="missed_call",
        name=(record or {}).get("decision_maker") or name or "", phone=phone,
    )
    if deferred:
        queue_invite(lead)
        raise contact.ContactRefused("deferred", "Intake link queued for texting hours.")
    line = f"\nBook a free walkthrough: {store.start_url(lead['token'])}"
    existing = body.replace(contact.STOP_LINE + ".", "").strip()
    text = plain_text(existing, max(1, 320 - len(line) - len(contact.STOP_LINE) - 2))
    return f"{text}{line}\n\n{contact.STOP_LINE}"


def queue_invite(lead):
    store.ready().intake_delivery.update_one(
        {"_id": f"{lead['_id']}:invite"},
        {"$setOnInsert": {"lead_id": lead["_id"], "kind": "invite", "state": "pending", "due": store.now_utc()}},
        upsert=True,
    )


def _fields(table, proposed):
    writable = {}
    for field in table.schema().fields:
        value = proposed.get(field.id, proposed.get(field.name))
        if value is None:
            continue
        if isinstance(value, list) and field.type not in {"multipleRecordLinks", "multipleAttachments"}:
            continue
        if field.type == "singleSelect":
            if value not in {choice.name for choice in field.options.choices}:
                continue
        elif field.type not in {
            "singleLineText", "multilineText", "phoneNumber", "email", "number", "date",
            "dateTime", "multipleRecordLinks", "multipleAttachments",
        }:
            continue
        writable[field.id] = value
    return writable


def photo_urls(lead, job):
    return [store.api_url(lead["token"], f"photo/{image}") for image in job["photos"]]


def _note(lead, job):
    a = job["answers"]
    slot = intake_schedule.slot_view(job.get("slot"))
    return "\n".join([
        f"Intake {lead['token'][:10]}: {job['status']}",
        f"Project: {a['project_type']} — {a['description']}",
        f"Size: {a['size']} | Location: {a['location']} | Timeline: {a['timeline']}",
        f"Walkthrough: {slot['label'] if slot else 'Not booked'}",
        *photo_urls(lead, job),
    ])


def _merge_note(existing, lead, job):
    marker = f"Intake {lead['token'][:10]}:"
    blocks = [block for block in (existing or "").split("\n\n") if not block.startswith(marker)]
    return "\n\n".join(filter(None, [*blocks, _note(lead, job)]))


def sync_airtable(lead, job):
    if not _key():
        return
    base = _base(_key())
    leads, jobs = base.table(LEADS), base.table(JOBS)
    db = store.ready()
    answers = job["answers"]
    airtable_id = lead.get("airtable_id")
    current = (leads.get(airtable_id).get("fields") or {}) if airtable_id else {}
    # Preserve existing DNC/STOP information and contact fields.
    is_opted_out = contact.opt_out_message({
        "status": current.get("Status"), "sms_permission": current.get("SMS Permission"),
        "notes": current.get("Notes"), "activity_log_raw": current.get("Activity Log"),
    })
    attachments = [{"url": url} for url in photo_urls(lead, job)] or None
    lead_fields = _fields(leads, {
        "Leads Name": None if airtable_id else answers["name"],
        "Contact name": None if current.get("Contact name") else answers["name"],
        "Contact phone": None if current.get("Contact phone") else answers["phone"],
        "Contact email": None if current.get("Contact email") else (lead.get("email") or None),
        "Address": None if current.get("Address") else answers["location"],
        "Status": None if is_opted_out else job["status"],
        "Notes": _merge_note(current.get("Notes"), lead, job),
        "Photos": None if current.get("Photos") else attachments,
        "Project Photos": None if current.get("Project Photos") else attachments,
    })
    if lead_fields:
        if airtable_id:
            leads.update(airtable_id, lead_fields, typecast=False)
        else:
            airtable_id = leads.create(lead_fields, typecast=False)["id"]
            db.intake_leads.update_one({"_id": lead["_id"]}, {"$set": {"airtable_id": airtable_id}})
    job_id = job.get("airtable_job_id")
    local_date = job["slot"].astimezone(intake_schedule.CHICAGO).date().isoformat() if job["slot"] else None
    status_field = "fldmor27k5gYCLDBn"
    job_status = None
    if not job_id:
        job_status = "scheduled" if local_date else "intake received"
    elif local_date:
        existing = jobs.get(job_id, use_field_ids=True).get("fields") or {}
        if existing.get(status_field) in {None, "intake received"}:
            job_status = "scheduled"
    type_choices = {
        "Bathroom/tub-to-shower": "tub-to-shower", "Microcement": "microcement shower",
        "Venetian plaster": "Venetian plaster",
    }
    fields = _fields(jobs, {
        "fldzRX4kyFAbbqHL3": f"{answers['name']} — {answers['project_type']} ({job['status']})"[:250],
        "fldmkjJOQyvKflJrf": [airtable_id] if airtable_id else None,
        "fldJjx6jHrHKrscMK": "phone/text" if lead["source"] == "missed_call" else "other",
        "fldgceCZ0lWzykUSw": type_choices.get(answers["project_type"], "other"),
        status_field: job_status,
        "fldrH81kC8y809LT8": local_date,
        "fldxUBSqcEKmJHUQV": None if job_id else answers.get("sqft"),
        "Notes": _note(lead, job),
        "Photos": None if job_id else attachments,
        "Project Photos": None if job_id else attachments,
    })
    if fields:
        if job_id:
            jobs.update(job_id, fields, typecast=False)
        else:
            job_id = jobs.create(fields, typecast=False)["id"]
            db.intake_jobs.update_one({"_id": job["_id"]}, {"$set": {"airtable_job_id": job_id}})


def _caller_block(phone, record, now):
    from services.phone_secretary_service import caller_sms_block_reason

    return caller_sms_block_reason(phone[-10:], [record], now) if phone else None


def deliver(kind, lead, job, now):
    if kind == "airtable":
        sync_airtable(lead, job)
        return "done"
    token = lead["token"]
    link = store.start_url(token)
    if kind == "owner":
        owner = contact.to_e164(contact.env("OWNER_ALERT_PHONE")) or contact.owner_number()
        assert_delivery_allowed({"phone": owner}, now=now)
        answers = job["answers"]
        slot = intake_schedule.slot_view(job.get("slot"))
        label = slot["label"] if slot else "No slot booked"
        body = (f"Intake: {answers['name'][:50]} ({answers['phone']}) — {answers['project_type']}\n"
                f"{answers['location'][:80]} | {answers['size']} | {answers['timeline']} | {label}\n"
                f"{answers['description'][:180]}\nPhotos: {link}/photos")
        if not send_text(owner, body, "Intake owner alert", full=True):
            raise contact.ProviderError()
        return "done"
    record = lead_record(lead)
    phone = job["answers"]["phone"] if job else contact.lead_e164(record)
    if phone:
        record["phone"] = phone
        record["contact_phone"] = phone
    block = _caller_block(phone, record, now)
    by_email = kind == "invite" and (not phone or
                                   (lead["source"] == "cold_email_reply" and resolved_email(record)))
    assert_delivery_allowed(record, now=now, caller_block=block, email_only=by_email)
    if kind == "invite":
        body = f"The Shirtless Handyman: {LINK_COPY} {link}"
        if by_email:
            from services.gmail_send_service import send_email

            send_email(resolved_email(record), "Your free Shirtless Handyman walkthrough", body, include_photo=False)
            return "done"
    elif job.get("slot"):
        label = intake_schedule.slot_view(job["slot"])["label"]
        body = (f"The Shirtless Handyman: Your free walkthrough is booked for {label}.\n"
                f"Calendar: {store.api_url(token, 'calendar.ics')}\nReschedule: {link}/reschedule")
    else:
        body = f"The Shirtless Handyman: Ryan received your project details. Book a free walkthrough: {link}/reschedule"
    if not send_text(phone, body, "Intake customer text", record["id"], full=True):
        raise contact.ProviderError()
    return "done"


def process_delivery(limit=20):
    from pymongo import ReturnDocument

    db = store.ready()
    for _ in range(limit):
        now = store.now_utc()
        task = db.intake_delivery.find_one_and_update(
            {"state": "pending", "due": {"$lte": now}}, {"$set": {"state": "processing"}},
            sort=[("due", 1), ("kind", 1)], return_document=ReturnDocument.AFTER,
        )
        if not task:
            return
        lead = db.intake_leads.find_one({"_id": task["lead_id"]})
        job = db.intake_jobs.find_one({"_id": task["lead_id"]})
        change = {}
        try:
            if not lead or ("version" in task and (not job or task["version"] != job["version"])):
                state = "obsolete"
            else:
                state = deliver(task["kind"], lead, job, now)
        except contact.ContactRefused as exc:
            state = "skipped"
            if exc.code == "outside_texting_window":
                state, change = "pending", {"due": now + timedelta(minutes=5)}
        except Exception as exc:
            state = "failed"
            log.warning("Intake %s delivery failed: %s", task["kind"], type(exc).__name__)
        db.intake_delivery.update_one({"_id": task["_id"]}, {"$set": {"state": state, **change}})
