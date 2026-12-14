import logging
import re

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pymongo.errors import PyMongoError

from services import intake_store, outbound_contact as contact
from services import quote_photos, quote_pricing as pricing, quote_workflow as quotes

PREFIX = "/api/quotes/public/"
PUBLIC = re.compile(rf"{PREFIX}{intake_store.TOKEN_PATTERN}(?:/(?:sign|photo/[0-9]{{1,2}}))?")
LOG_PATH = re.compile(r"(/api/quotes/public/)[^/?]+")
HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow, noarchive", "X-Content-Type-Options": "nosniff",
}


class RedactQuoteToken(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
            address, method, path, protocol, status = record.args
            record.args = address, method, LOG_PATH.sub(r"\1[redacted]", path), protocol, status
        return True


def public_path(path, method):
    if not PUBLIC.fullmatch(path):
        return False
    return method == ("POST" if path.endswith("/sign") else "GET")


def error(status, detail):
    return JSONResponse({"detail": detail}, status_code=status, headers=HEADERS)


def not_found():
    return error(404, "Quote not found.")


class QuoteRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def checked(request):
            try:
                response = await handler(request)
                response.headers.update(HEADERS)
                return response
            except quotes.QuoteError as exc:
                return error(exc.status, str(exc))
            except pricing.PricingError as exc:
                return error(422, str(exc))
            except contact.ContactRefused as exc:
                return error(409, exc.message)
            except intake_store.Unavailable as exc:
                return error(503, str(exc))
            except PyMongoError:
                return error(503, "Quote storage is unavailable.")
            except RequestValidationError:
                return error(422, "Check the required quote fields and number formats.")

        return checked


router = APIRouter(prefix="/quotes", route_class=QuoteRoute)


def _summary(record):
    version = record["versions"][-1]
    status = record["status"]
    if status in {"sent", "viewed"} and record["expires_at"] <= quotes.now():
        status = "expired"
    return {
        "id": str(record["_id"]), "number": record["number"], "lead_id": record["lead_id"],
        "status": status, "customer": version["customer"]["name"], "total": version["estimate"]["total"],
        "deposit": version["estimate"]["deposit"],
        "valid_through": version["valid_through"], "sent_at": record.get("sent_at"),
        "viewed_at": record.get("viewed_at"), "updated_at": record["updated_at"],
    }


def _admin(record):
    version = record["versions"][-1]
    quote_id = str(record["_id"])
    return {
        **_summary(record), "inputs": version["inputs"], "estimate": version["estimate"], "version_hash": version["hash"],
        "versions": len(record["versions"]), "customer": version["customer"], "override": record.get("override"),
        "signature": record.get("signature"), "payment": record.get("payment"), "delivery": record.get("delivery", {}),
        "photos": [quotes.photo_link(f"{quote_id}/photo/{i}") for i in range(len(version["photos"]))],
    }


def _public(record, token):
    version = record["versions"][-1]
    inputs, estimate = version["inputs"], version["estimate"]
    paid = record["status"] == "deposit confirmed"
    return {
        "number": record["number"], "status": record["status"], "version_hash": version["hash"],
        "valid_through": version["valid_through"], "customer": version["customer"]["name"], "address": inputs["address"],
        "scope": {
            "job": estimate["job_label"], "notes": inputs["notes"], "finish": inputs["finish"], "areas": inputs["areas"],
            "complexity": estimate["complexity_label"], "stable": inputs["checked_stable"],
        },
        "lines": [{k: v for k, v in line.items() if k != "floor"} for line in estimate["lines"]],
        "total": estimate["total"], "deposit": estimate["deposit"], "balance": (
            estimate["total"] - record["payment"]["amount"] if paid else estimate["balance"]
        ),
        "terms": version["terms"], "exclusions": estimate["exclusions"],
        "photos": [quotes.photo_link(f"public/{token}/photo/{i}") for i in range(len(version["photos"]))],
        "payment_links": quotes.payment_links() if record["status"] == "signed" else [],
    }


def _photo(refs, index):
    if index < 0 or index >= len(refs) or not (image := quote_photos.fetch(refs[index], quotes.db())):
        return not_found()
    return Response(image, media_type="image/jpeg", headers=HEADERS)


@router.get("/options")
def options():
    card = pricing.load_card()
    return {
        "jobs": [{"id": key, "name": job.label, "walkthrough_only": job.walkthrough_only} for key, job in card.jobs.items()],
        "add_ons": [{"id": key, "name": add_on.label} for key, add_on in card.add_ons.items()],
        "complexity": [{"id": key, "name": complexity.label} for key, complexity in card.complexity.items()],
    }


@router.get("/lead/{lead_id}")
def lead(lead_id: str):
    return quotes.lead_preview(lead_id)


@router.get("/lead/{lead_id}/photo/{index}")
def lead_photo(lead_id: str, index: int):
    database = quotes.db()
    refs, _ = quote_photos.references(database, quotes.get_lead(lead_id))
    return _photo(refs, index)


@router.post("/estimate")
def estimate(body: pricing.Walkthrough):
    return pricing.estimate(pricing.load_card(), body)


@router.get("")
def list_quotes():
    return {"quotes": [_summary(row) for row in quotes.db().quotes.find().sort("updated_at", -1).limit(200)]}


@router.post("", status_code=201)
def create(body: pricing.Walkthrough):
    return _admin(quotes.draft(body))


@router.get("/public/{token}")
def view(token: str):
    return _public(quotes.viewed(token), token)


@router.get("/public/{token}/photo/{index}")
def view_photo(token: str, index: int):
    return _photo(quotes.public_record(token)["versions"][-1]["photos"], index)


@router.post("/public/{token}/sign")
def sign(token: str, body: quotes.Signature, request: Request):
    record = quotes.sign(token, body, request.client.host if request.client else "", request.headers.get("User-Agent", ""))
    return _public(record, token)


@router.get("/{quote_id}")
def get(quote_id: str):
    return _admin(quotes.by_id(quote_id))


@router.put("/{quote_id}")
def edit(quote_id: str, body: pricing.Walkthrough):
    return _admin(quotes.draft(body, quote_id))


@router.get("/{quote_id}/photo/{index}")
def quote_photo(quote_id: str, index: int):
    return _photo(quotes.by_id(quote_id)["versions"][-1]["photos"], index)


@router.post("/{quote_id}/send")
def send(quote_id: str, body: quotes.SendQuote):
    return _admin(quotes.send(quote_id, body))


@router.post("/{quote_id}/deposit")
def deposit(quote_id: str, body: quotes.Payment):
    return _admin(quotes.deposit(quote_id, body))
