import re
from io import BytesIO
from types import SimpleNamespace

from bson import ObjectId
from gridfs.errors import NoFile
import httpx

from services.intake_routes import MAX_FILE, _image
from services.outbound_contact import env, lead_e164

MMS = re.compile(
    r"https://api\.twilio\.com/2010-04-01/Accounts/(AC[a-fA-F0-9]{32})"
    r"/Messages/(?:MM|SM)[a-fA-F0-9]{32}/Media/ME[a-fA-F0-9]{32}(?:\.json)?"
)


def references(db, lead):
    intake = db.intake_leads.find_one({"airtable_id": lead["id"]})
    if not intake and (phone := lead_e164(lead)):
        intake = db.intake_leads.find_one({
            "phone_key": phone, "source": "missed_call", "airtable_id": {"$exists": False},
        })
    submission = db.intake_jobs.find_one({"_id": intake["_id"]}) if intake else None
    photos = [{"kind": "intake", "id": str(oid)} for oid in (submission or {}).get("photos", [])]
    journal = str(lead.get("notes") or "") + "\n" + str(lead.get("activity_log_raw") or "")
    for url in dict.fromkeys(re.findall(r"\bPhoto:\s+(https://[^\s|]+)", journal)):
        if MMS.fullmatch(url) and not url.endswith(".json"):
            photos.append({"kind": "mms", "url": url})
    return photos[:16], (submission or {}).get("airtable_job_id")


def fetch(ref, db):
    if ref["kind"] == "intake" and ObjectId.is_valid(ref["id"]):
        from gridfs import GridFSBucket

        try:
            with GridFSBucket(db, bucket_name="intake_photos").open_download_stream(ObjectId(ref["id"])) as image:
                return image.read()
        except NoFile:
            return None
    url = ref.get("url", "")
    match = MMS.fullmatch(url)
    account = env("TWILIO_ACCOUNT_SID")
    secret = env("TWILIO_AUTH_TOKEN")
    if not match or not account or match[1] != account or not secret:
        return None
    try:
        with httpx.stream("GET", url, auth=(account, secret), timeout=5, follow_redirects=False) as response:
            if response.is_redirect:
                location = response.headers.get("location", "")
                target = httpx.URL(location)
                if target.scheme == "https" and target.host in {"media.twiliocdn.com", "mms.twiliocdn.com"}:
                    with httpx.stream("GET", location, timeout=5, follow_redirects=False) as cdn:
                        return _read(cdn)
                return None
            return _read(response)
    except (httpx.HTTPError, httpx.InvalidURL):
        return None


def _read(response):
    if response.status_code != 200:
        return None
    body = BytesIO()
    for chunk in response.iter_bytes(64 * 1024):
        if body.tell() + len(chunk) > MAX_FILE:
            return None
        body.write(chunk)
    body.seek(0)
    from fastapi import HTTPException

    try:
        return _image(SimpleNamespace(file=body))
    except HTTPException:
        return None
