from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
import re
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field, ValidationError, field_validator
from pymongo.errors import PyMongoError

from services import intake_delivery as delivery, intake_schedule as schedule, intake_store as store
from services import outbound_contact as contact
from services.access_control import secret_equal
from services.field_norm import normalize_email
from services.opportunity_service import get_opportunity_service

_PUBLIC = re.compile(
    rf"/api/intake/public/{store.TOKEN_PATTERN}(?:/(?:slots|calendar\.ics|reschedule|photo/[0-9a-f]{{24}}))?"
)
_LOG_TOKEN = re.compile(rf"(/api/intake/public/){store.TOKEN_PATTERN}(?=/|\?|$)")
APP_PASSWORD_EXEMPT = {"/api/intake/recent", "/api/intake/sources"}
PRIVATE_HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
}
MAX_FILE = 10 * 1024 * 1024
MAX_PHOTOS = 8
MAX_BODY = MAX_PHOTOS * MAX_FILE + 64 * 1024
log = logging.getLogger(__name__)


class RedactIntakeToken(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
            address, method, path, protocol, status = record.args
            record.args = address, method, _LOG_TOKEN.sub(r"\1[redacted]", path), protocol, status
        return True


class IntakeRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def checked(request):
            try:
                if self.path.endswith("/public/{token}") and request.method == "POST":
                    length = request.headers.get("content-length")
                    if length and (not length.isdigit() or int(length) > MAX_BODY):
                        return error_response(413, "This upload is too large.")
                    request.state.intake_lead = await run_in_threadpool(_lead, request.path_params["token"])
                    received = 0

                    async def limited_receive():
                        nonlocal received
                        message = await request.receive()
                        received += len(message.get("body", b""))
                        if received > MAX_BODY:
                            raise HTTPException(413, "This upload is too large.")
                        return message

                    return await handler(Request(request.scope, receive=limited_receive))
                return await handler(request)
            except store.Unavailable as exc:
                return error_response(503, str(exc))
            except PyMongoError:
                return error_response(503, "Intake storage is temporarily unavailable.")
            except store.SlotTaken:
                return error_response(409, "That time is no longer available. Pick another time.")
            except store.AlreadySubmitted:
                return error_response(409, "This request does not match the current intake status.")
            except RequestValidationError:
                return error_response(422, "Check the required intake fields.")
            except HTTPException as exc:
                return error_response(exc.status_code, exc.detail)

        return checked


router = APIRouter(prefix="/intake", route_class=IntakeRoute)


def password_exempt(path):
    return path in APP_PASSWORD_EXEMPT or bool(_PUBLIC.fullmatch(path))


class Answers(BaseModel):
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=1, max_length=30)
    project_type: Literal["Bathroom/tub-to-shower", "Microcement", "Venetian plaster", "Kitchen", "Repairs/handyman", "Other"]
    description: str = Field(min_length=1, max_length=1500)
    size: Literal["Small", "Medium", "Large", "Square feet"]
    sqft: float | None = Field(default=None, gt=0, le=100_000)
    location: str = Field(min_length=1, max_length=200)
    timeline: Literal["ASAP", "1-3 months", "Just pricing out"]
    slot: datetime | None = None

    @field_validator("phone")
    @classmethod
    def phone_number(cls, value):
        normalized = contact.to_e164(value)
        if not normalized:
            raise ValueError("Enter a usable US phone number")
        return normalized


class Reschedule(BaseModel):
    slot: datetime


class SourceLead(BaseModel):
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}
    source: Literal["web_form", "cold_email_reply"]
    source_id: str = Field(min_length=1, max_length=160)
    airtable_id: str | None = Field(default=None, pattern=r"^rec[A-Za-z0-9]{14}$")
    name: str = Field(default="", max_length=100)
    phone: str = Field(default="", max_length=30)
    email: str = Field(default="", max_length=254)


def _not_found():
    return HTTPException(404, "This intake link could not be found.", headers=PRIVATE_HEADERS)


def _lead(token):
    result = store.token_lead(token)
    if not result:
        raise _not_found()
    return result


def _slot(value):
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(422, "Choose a time with a timezone.")
    return value.astimezone(timezone.utc)


def _constraints():
    from services import lockin_service

    blocks = []
    if contact.env("RYAN_CALENDAR_ICS_URL"):
        from services.ai_call_service import fetch_busy

        blocks = fetch_busy()
        if blocks is None:
            raise store.Unavailable("The walkthrough calendar is temporarily unavailable.")
    service = get_opportunity_service()
    booked = [
        booking["slot"].astimezone(timezone.utc)
        for lead in service.all() for booking in lockin_service.bookings(lead)
        if lockin_service.K_BOOKED in booking["done"] and lockin_service.K_CANCEL not in booking["done"]
    ] if hasattr(service, "all") else []
    return blocks, booked


def _job_view(lead, job, *, details=False):
    token = lead["token"]
    result = {
        "status": job["status"], "booked_slot": schedule.slot_view(job.get("slot")),
        "photo_urls": delivery.photo_urls(lead, job),
        "calendar_url": store.api_url(token, "calendar.ics") if job.get("slot") else None,
        "reschedule_url": f"{store.start_url(token)}/reschedule",
    }
    if details:
        result.update({
            "lead_id": lead.get("airtable_id") or lead["_id"], "source": lead["source"], "answers": job["answers"],
            "submitted_at": job["created_at"], "updated_at": job["updated_at"],
        })
    return result


def _public_response(response):
    response.headers.update(PRIVATE_HEADERS)


@router.get("/public/{token}")
def view(token: str, response: Response):
    _public_response(response)
    lead = _lead(token)
    job = store.ready().intake_jobs.find_one({"_id": lead["_id"]})
    return {
        "name": lead["name"], "phone": lead["phone"],
        "submission": _job_view(lead, job) if job else None,
    }


@router.get("/public/{token}/slots")
def slots(token: str, response: Response):
    _public_response(response)
    lead = _lead(token)
    return {"slots": [schedule.slot_view(slot) for slot in store.open_slots(
        store.ready(), store.now_utc(), _constraints(), exclude=lead["_id"],
    )]}


def _image(file):
    raw = file.file.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise HTTPException(413, "Each photo must be 10 MB or smaller.")
    try:
        with Image.open(BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as original:
            if original.width * original.height > 40_000_000:
                raise HTTPException(413, "That photo is too large. Try a smaller copy.")
            image = ImageOps.exif_transpose(original)
            image.thumbnail((1600, 1600))
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                rgb = Image.new("RGB", image.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
            else:
                rgb = image.convert("RGB")
            output = BytesIO()
            rgb.save(output, format="JPEG", quality=85)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Upload a valid JPEG, PNG, or WebP photo.") from exc


@router.post("/public/{token}", status_code=201)
def submit(token: str, request: Request, response: Response, answers: str = Form(...),
           photos: list[UploadFile] = File(default=[])):
    _public_response(response)
    lead = request.state.intake_lead
    if store.ready().intake_jobs.find_one({"_id": lead["_id"]}, {"_id": 1}):
        raise HTTPException(409, "Your intake was already submitted.")
    if len(answers) > 16000 or len(photos) > MAX_PHOTOS:
        raise HTTPException(422, "Add up to eight photos and keep your answers short.")
    try:
        data = Answers.model_validate_json(answers)
    except ValidationError as exc:
        raise HTTPException(422, "Check your project details and phone number.") from exc
    if lead["phone"] and data.phone != lead["phone"]:
        raise HTTPException(422, "Use the phone number we have on file for this link.")
    if data.size == "Square feet" and not data.sqft:
        raise HTTPException(422, "Enter an approximate square footage.")
    slot = _slot(data.slot)
    constraints = _constraints() if slot else ([], [])
    images = [_image(photo) for photo in photos]
    bucket, ids = store.photos(), []
    try:
        for image in images:
            ids.append(bucket.upload_from_stream("intake.jpg", image))
        payload = data.model_dump(exclude={"slot"})
        if data.size != "Square feet":
            payload["sqft"] = None
        job = store.save_submission(lead, slot, constraints, answers=payload, photo_ids=ids)
    except Exception:
        for image_id in ids:
            try:
                bucket.delete(image_id)
            except PyMongoError as exc:
                log.warning("Intake photo cleanup failed: %s", type(exc).__name__)
        raise
    return _job_view(lead, job)


@router.post("/public/{token}/reschedule")
def reschedule(token: str, body: Reschedule, response: Response):
    _public_response(response)
    lead = _lead(token)
    current = store.ready().intake_jobs.find_one({"_id": lead["_id"]})
    if not current:
        raise _not_found()
    slot = _slot(body.slot)
    if current["slot"] == slot:
        return _job_view(lead, current)
    return _job_view(lead, store.save_submission(lead, slot, _constraints()))


@router.get("/public/{token}/photo/{image_id}")
def photo(token: str, image_id: str):
    lead = _lead(token)
    if not ObjectId.is_valid(image_id):
        raise _not_found()
    oid = ObjectId(image_id)
    if not store.ready().intake_jobs.find_one({"_id": lead["_id"], "photos": oid}, {"_id": 1}):
        raise _not_found()
    with store.photos().open_download_stream(oid) as image:
        return Response(image.read(), media_type="image/jpeg", headers=PRIVATE_HEADERS)


@router.get("/public/{token}/calendar.ics")
def calendar(token: str):
    lead = _lead(token)
    job = store.ready().intake_jobs.find_one({"_id": lead["_id"]}) or {}
    if not (slot := job.get("slot")):
        raise _not_found()

    def stamp(when):
        return when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    calendar_data = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//The Shirtless Handyman//Walkthroughs//EN",
        "BEGIN:VEVENT", f"UID:{sha256(token.encode()).hexdigest()[:32]}@geauxleads", f"SEQUENCE:{job['version'] - 1}",
        f"DTSTAMP:{stamp(job['updated_at'])}", f"DTSTART:{stamp(slot)}",
        f"DTEND:{stamp(slot + schedule.DURATION)}",
        "SUMMARY:Free walkthrough with The Shirtless Handyman", "END:VEVENT", "END:VCALENDAR", "",
    ])
    return Response(calendar_data, media_type="text/calendar", headers={
        **PRIVATE_HEADERS, "Content-Disposition": 'attachment; filename="walkthrough.ics"',
    })


@router.get("/recent")
def recent(since: datetime, response: Response, x_api_key: str = Header(default="")):
    _public_response(response)
    key = contact.env("INTAKE_API_KEY")
    if not key:
        raise HTTPException(503, "Intake API key is not configured.")
    if not secret_equal(x_api_key, key):
        raise HTTPException(401, "Invalid intake API key.")
    instant = _slot(since)
    records = store.ready()
    results = []
    for job in records.intake_jobs.find({"updated_at": {"$gte": instant}}).sort("updated_at", 1):
        lead = records.intake_leads.find_one({"_id": job["_id"]})
        if lead:
            results.append(_job_view(lead, job, details=True))
    return {"submissions": results}


@router.get("/admin/availability")
def availability():
    return store.get_schedule(store.ready())


@router.put("/admin/availability")
def edit_availability(value: schedule.Schedule):
    store.save_schedule(value)
    return value


@router.post("/lead/{lead_id}/send")
def send(lead_id: str):
    record = get_opportunity_service().get(lead_id)
    if not record:
        raise HTTPException(404, "Lead not found.")
    try:
        delivery.send_link(record)
    except contact.ContactRefused as exc:
        raise HTTPException(409, exc.message) from exc
    except contact.ProviderError as exc:
        raise HTTPException(502, exc.message) from exc
    return {"sent": True}


@router.post("/sources", status_code=202)
def register_source(body: SourceLead, x_intake_source_secret: str = Header(default="")):
    secret = contact.env("INTAKE_SOURCE_SECRET")
    if not secret:
        raise HTTPException(503, "Intake lead sources are not configured.")
    if not secret_equal(x_intake_source_secret, secret):
        raise HTTPException(401, "Invalid intake source secret.")
    record = get_opportunity_service().get(body.airtable_id) if body.airtable_id else {}
    if body.airtable_id and not record:
        raise HTTPException(404, "Lead not found.")
    phone = contact.lead_e164(record) or contact.to_e164(body.phone)
    email = normalize_email(record.get("email") or body.email)
    if not phone and not email:
        raise HTTPException(422, "Provide a usable phone or email.")
    store.app_url()
    lead = store.issue_lead(
        identity=f"airtable:{body.airtable_id}" if body.airtable_id else f"{body.source}:{body.source_id}",
        source=body.source, airtable_id=body.airtable_id or "", name=record.get("decision_maker") or body.name,
        phone=phone or "", email=email or "",
    )
    delivery.queue_invite(lead)
    return {"accepted": True}


def error_response(status, detail):
    return Response(json.dumps({"detail": detail}), status_code=status, media_type="application/json",
                    headers=PRIVATE_HEADERS)
