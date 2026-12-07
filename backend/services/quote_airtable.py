from datetime import datetime
import logging
import re

from services import airtable_client, intake_delivery
from services.airtable_lists import invalidate_reader
from services.airtable_service import AirtableOpportunityService
from services.followup_clock_service import STAGE_QUOTE, stage_of
from services.opportunity_service import get_opportunity_service
from services.outbound_contact import env, opt_out_message
from services.quote_pricing import CENT
from services.intake_schedule import CHICAGO

log = logging.getLogger(__name__)

JOB = {
    "name": "fldzRX4kyFAbbqHL3", "lead": "fldmkjJOQyvKflJrf", "source": "fldJjx6jHrHKrscMK",
    "quote": "fldPO9K3bwXuoNeWs", "deposit": "fldYfUEbJstE8jL6l", "date": "fld8th0w4gALLhTaY",
    "type": "fldgceCZ0lWzykUSw", "sqft": "fldxUBSqcEKmJHUQV", "materials": "fldWpaGjkXXmYyGyX",
    "status": "fldmor27k5gYCLDBn",
}
REC = re.compile(r"rec[A-Za-z0-9]{14}")


class SyncError(RuntimeError):
    pass


def _amount(cents):
    return float(cents * CENT)


def lead_source(lead):
    source = " ".join(str(lead.get(field) or "") for field in ("source", "source_category", "signal_type")).lower()
    for value, tokens in [
        ("phone/text", ("inbound call", "missed call", "inbound text", "twilio", "phone/text", "phone secretary")),
        ("permit intake", ("permit",)), ("cold email", ("cold email", "explee")),
        ("TikTok/social", ("tiktok", "instagram", "social")), ("referral", ("referral",)),
    ]:
        if any(token in source for token in tokens):
            return value
    return "other" if source.strip() else None


def sync(record, *, save_job):
    key = env("AIRTABLE_API_KEY")
    if env("AIRTABLE_ENABLED").lower() != "true" or not key:
        raise SyncError("Airtable is not enabled.")
    lead_id = record["lead_id"]
    if not REC.fullmatch(lead_id):
        raise SyncError("This quote is not linked to a live Airtable lead.")
    base = airtable_client.make_api(key).base(intake_delivery.BASE)
    leads, jobs = base.table(intake_delivery.LEADS), base.table(intake_delivery.JOBS)
    lead_schema = {f.name: f for f in leads.schema().fields}
    job_schema = {f.id: f for f in jobs.schema().fields}
    link = lead_schema.get("Jobs")
    won = lead_schema.get("Job won")
    activity = lead_schema.get("Activity Log")
    if (not link or link.type != "multipleRecordLinks" or link.options.linked_table_id != intake_delivery.JOBS
            or not won or won.type != "checkbox" or not activity or activity.type != "multilineText"):
        raise SyncError("Airtable Leads is missing an expected Jobs, Job won, or Activity Log field.")
    raw = leads.get(lead_id).get("fields") or {}
    revision = record["versions"][-1]
    estimate = revision["estimate"]
    payment = record["payment"]
    types = {
        "name": ("singleLineText",), "lead": ("multipleRecordLinks",),
        "source": ("singleSelect",), "quote": ("currency", "number"),
        "deposit": ("currency", "number"), "date": ("date", "dateTime"),
        "type": ("singleSelect",), "sqft": ("number",), "materials": ("currency", "number"),
        "status": ("singleSelect",),
    }
    when = datetime.fromisoformat(payment["at_chicago"])
    deposit_date = when.date().isoformat()
    if (date_field := job_schema.get(JOB["date"])) and date_field.type == "dateTime":
        deposit_date = payment["at_utc"]
    expected = {
        "name": f"{revision['customer']['name']} — {estimate['job_label']}"[:250],
        "lead": [lead_id], "source": record.get("lead_source"), "quote": _amount(estimate["total"]),
        "deposit": _amount(payment["amount"]), "date": deposit_date, "type": estimate["airtable_job_type"],
        "sqft": float(estimate["sqft"]), "status": "deposit received",
        "materials": float(revision["inputs"]["materials_cost"]) if revision["inputs"]["materials_cost"] else None,
    }
    fields = {}
    for name, value in expected.items():
        if value is None:
            continue
        field = job_schema.get(JOB[name])
        valid = field is not None and field.type in types[name]
        if valid and field.type == "singleSelect":
            valid = value in {choice.name for choice in field.options.choices}
        if valid and name == "lead":
            valid = field.options.linked_table_id == intake_delivery.LEADS
        if not valid:
            if name == "source":
                continue
            raise SyncError(f"Airtable Jobs cannot write {name} with the existing schema.")
        fields[field.id] = value

    linked = [job for job in raw.get("Jobs", []) if isinstance(job, str) and REC.fullmatch(job)]
    job_id = record.get("airtable_job_id")
    if job_id:
        # Never overwrite another lead's job, even if a stale intake pointer exists.
        current = jobs.get(job_id, use_field_ids=True).get("fields") or {}
        if ((lead_id not in current.get(JOB["lead"], []) and job_id not in linked)
                or current.get(JOB["status"]) not in {"scheduled", "quoted"}):
            job_id = None
    if not job_id:
        candidates = []
        for candidate in linked:
            existing = jobs.get(candidate, use_field_ids=True).get("fields") or {}
            if existing.get(JOB["status"]) in {"scheduled", "quoted"}:
                candidates.append(candidate)
        if len(candidates) > 1:
            raise SyncError("Multiple open jobs are linked to the lead; choose the correct row in Airtable.")
        job_id = candidates[0] if candidates else None
    if job_id:
        jobs.update(job_id, fields, typecast=False)
    else:
        job_id = jobs.create(fields, typecast=False)["id"]
    save_job(job_id)

    activity_line = f"{when.astimezone(CHICAGO).isoformat()} | deposit_confirmed | Quote {record['number']}; {payment['method']}"
    updates = {
        link.id: list(dict.fromkeys([*linked, job_id])),
        won.id: True, activity.id: "\n".join(filter(None, [raw.get("Activity Log"), activity_line])),
    }
    next_touch = lead_schema.get("Next Touch")
    if (next_touch and next_touch.type in {"date", "dateTime"}
            and stage_of({"clock_stage": raw.get("Clock Stage")}) == STAGE_QUOTE):
        updates[next_touch.id] = None
    status = lead_schema.get("Status")
    if (status and status.type == "singleSelect" and "Won" in {choice.name for choice in status.options.choices}
            and not opt_out_message({"status": raw.get("Status"), "sms_permission": raw.get("SMS Permission"),
                                     "notes": raw.get("Notes"), "activity_log_raw": raw.get("Activity Log")})):
        updates[status.id] = "Won"
    estimated = lead_schema.get("Estimated job value")
    if estimated and estimated.type in {"currency", "number"}:
        updates[estimated.id] = _amount(estimate["total"])
    leads.update(lead_id, updates, typecast=False)
    service = get_opportunity_service()
    if (isinstance(service, AirtableOpportunityService)
            and (service._base_id, service._table_id) == (intake_delivery.BASE, intake_delivery.LEADS)):
        invalidate_reader(service, service._table)
        service._refresh_one(lead_id)
    return job_id
