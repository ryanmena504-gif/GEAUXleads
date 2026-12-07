from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
import os
import re
import secrets
from urllib.parse import urlsplit

from gridfs import GridFSBucket
from pymongo import ASCENDING, MongoClient
from pymongo.errors import DuplicateKeyError

from services import intake_schedule as schedule
from services.outbound_contact import public_base

TOKEN_PATTERN = r"[A-Za-z0-9_-]{32}"
TOKEN_RE = re.compile(TOKEN_PATTERN)
SCHEDULE_KEY = "schedule"


class Unavailable(Exception):
    pass


class SlotTaken(Exception):
    pass


class AlreadySubmitted(Exception):
    pass


def now_utc():
    return datetime.now(timezone.utc)


def app_url():
    base = os.environ.get("PUBLIC_APP_URL", "").strip().rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("https", "http") or not parts.netloc or parts.path or parts.query or parts.fragment:
        raise Unavailable("Intake website URL is not configured.")
    return base


def start_url(token):
    return f"{app_url()}/start/{token}"


def api_url(token, suffix):
    base = public_base()
    if not base:
        raise Unavailable("Intake API URL is not configured.")
    return f"{base}/api/intake/public/{token}/{suffix}"


@lru_cache(maxsize=1)
def _connect(url, name):
    return MongoClient(url, tz_aware=True, serverSelectionTimeoutMS=3000)[name]


def configured():
    return bool(os.environ.get("MONGO_URL") and os.environ.get("DB_NAME") and os.environ.get("PUBLIC_APP_URL"))


def db():
    if not configured():
        raise Unavailable("Intake is not configured.")
    return _connect(os.environ["MONGO_URL"], os.environ["DB_NAME"])


@lru_cache(maxsize=1)
def _indexes(url, name):
    store = _connect(url, name)
    store.intake_leads.create_index("token", unique=True)
    store.intake_leads.create_index("phone_key")
    store.intake_leads.create_index("airtable_id", unique=True, sparse=True)
    store.intake_jobs.create_index("slot")
    store.intake_jobs.create_index("updated_at")
    store.intake_delivery.create_index([("state", ASCENDING), ("due", ASCENDING)])
    store.intake_settings.update_one({"_id": SCHEDULE_KEY}, {"$setOnInsert": {"revision": 0}}, upsert=True)


def ready():
    store = db()
    _indexes(os.environ["MONGO_URL"], os.environ["DB_NAME"])
    return store


def issue_lead(*, identity, name="", phone="", email="", airtable_id="", source):
    """Return one stable capability for a source record; bind parked calls on identification."""
    store = ready()
    data = {"name": name or "", "phone": phone or "", "email": email or "", "source": source}
    if phone:
        data["phone_key"] = phone
    if airtable_id:
        found = store.intake_leads.find_one({"airtable_id": airtable_id})
        if found:
            return found
        data["airtable_id"] = airtable_id
        if phone:
            try:
                bound = store.intake_leads.find_one_and_update(
                    {"phone_key": phone, "source": "missed_call", "airtable_id": {"$exists": False}},
                    {"$set": {"airtable_id": airtable_id}},
                    return_document=True,
                )
            except DuplicateKeyError:
                bound = store.intake_leads.find_one({"airtable_id": airtable_id})
            if bound:
                return bound
    elif source == "missed_call" and phone:
        found = store.intake_leads.find_one({"phone_key": phone}, sort=[("created_at", -1)])
        if found:
            return found
    try:
        return store.intake_leads.find_one_and_update(
            {"_id": identity},
            {"$setOnInsert": {**data, "token": secrets.token_urlsafe(24), "created_at": now_utc()}},
            upsert=True, return_document=True,
        )
    except DuplicateKeyError:
        found = store.intake_leads.find_one({"_id": identity})
        if found is None and airtable_id:
            found = store.intake_leads.find_one({"airtable_id": airtable_id})
        if found is None:
            raise
        return found


def token_lead(token):
    if not TOKEN_RE.fullmatch(token):
        return None
    return ready().intake_leads.find_one({"token": token})


def photos():
    return GridFSBucket(db(), bucket_name="intake_photos")


def get_schedule(store, session=None):
    record = store.intake_settings.find_one({"_id": SCHEDULE_KEY}, session=session) or {}
    return schedule.Schedule.model_validate(record["schedule"]) if "schedule" in record else schedule.DEFAULT


def save_schedule(value):
    ready().intake_settings.update_one(
        {"_id": SCHEDULE_KEY},
        {"$set": {"schedule": value.model_dump(mode="json")}, "$inc": {"revision": 1}},
    )


def open_slots(store, now, constraints, *, exclude=None, session=None):
    busy, external_bookings = constraints
    midnight = datetime.combine(now.astimezone(schedule.CHICAGO).date(), time.min, schedule.CHICAGO)
    earliest = midnight - schedule.DURATION - schedule.BUFFER
    query = {"slot": {"$gte": earliest, "$lte": now + timedelta(days=schedule.HORIZON + 1)}}
    if exclude is not None:
        query["_id"] = {"$ne": exclude}
    booked = {j["slot"] for j in store.intake_jobs.find(query, {"slot": 1}, session=session)}
    booked.update(external_bookings)
    return schedule.available_slots(get_schedule(store, session), now, booked, busy)


def save_submission(lead, slot, constraints, *, answers=None, photo_ids=()):
    store = ready()

    def commit(session):
        # Both config edits and bookings write this document. Mongo retries
        # a conflicting transaction with a fresh view of the schedule.
        store.intake_settings.update_one(
            {"_id": SCHEDULE_KEY}, {"$inc": {"revision": 1}}, session=session,
        )
        now = now_utc()
        job_id = lead["_id"]
        current = store.intake_jobs.find_one({"_id": job_id}, session=session)
        if answers is not None and current:
            raise AlreadySubmitted()
        if answers is None and not current:
            raise AlreadySubmitted()
        if slot is not None and slot not in open_slots(store, now, constraints, exclude=job_id, session=session):
            raise SlotTaken()
        status = "Walkthrough booked" if slot else "Intake received"
        job = {
            **(current or {"_id": job_id, "created_at": now, "answers": answers, "photos": list(photo_ids)}),
            "updated_at": now, "slot": slot, "status": status,
            "version": (current or {}).get("version", 0) + 1,
        }
        store.intake_jobs.replace_one({"_id": job_id}, job, upsert=True, session=session)
        store.intake_leads.update_one(
            {"_id": job_id}, {"$set": {"status": status, "job_id": job_id}}, session=session,
        )
        for kind in ("airtable", "owner", "confirmation"):
            store.intake_delivery.insert_one(
                {"_id": f"{job_id}:{job['version']}:{kind}", "lead_id": job_id,
                 "version": job["version"], "kind": kind, "state": "pending", "due": now},
                session=session,
            )
        return job

    with store.client.start_session() as session:
        return session.with_transaction(commit)
