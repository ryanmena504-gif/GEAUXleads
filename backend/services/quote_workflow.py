from datetime import datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
import json
import logging
import secrets
from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

from services import intake_delivery, intake_store, outbound_contact as contact, outbound_sms_service
from services.airtable_service import AirtableOpportunityService
from services.audit import get_audit_log
from services.field_norm import resolved_email
from services.intake_schedule import CHICAGO
from services.opportunity_service import get_opportunity_service
from services import quote_airtable, quote_photos, quote_pricing as pricing

log = logging.getLogger(__name__)
TERMS = [
    "This quote is valid through the date shown.",
    "The price covers the described scope at the listed address, based on conditions known at the walkthrough.",
    "Hidden damage, unstable substrate, or added work will be quoted before that work is done.",
    "Your deposit starts the job and buys materials. The balance is due when the work is done.",
]


class QuoteError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class SendQuote(BaseModel):
    version_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    override: bool = False
    reason: str = Field(default="", max_length=500)


class Signature(BaseModel):
    model_config = {"str_strip_whitespace": True}
    name: str = Field(min_length=1, max_length=150)
    agree: Literal[True]
    version_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Payment(BaseModel):
    model_config = {"str_strip_whitespace": True}
    amount: pricing.PriceInput
    method: Literal["Venmo", "Cash App", "other"]
    reference: str = Field(min_length=1, max_length=150)


def now():
    return datetime.now(timezone.utc)


@lru_cache(maxsize=1)
def _database(uri, name):
    database = intake_store._connect(uri, name)
    database.quotes.create_index("number", unique=True)
    database.quotes.create_index("token_hash", unique=True, sparse=True)
    database.quotes.create_index("updated_at")
    return database


def db():
    url, name = contact.env("MONGO_URL"), contact.env("DB_NAME")
    if not url or not name:
        raise QuoteError("MongoDB is not configured for quotes.", 503)
    return _database(url, name)


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def token_hash(token):
    return sha256(token.encode()).hexdigest()


def get_lead(lead_id, *, fresh=False):
    service = get_opportunity_service()
    if fresh and isinstance(service, AirtableOpportunityService):
        try:
            return service._record_to_opportunity(service._table.get(lead_id))
        except Exception:
            raise QuoteError("Could not verify the lead's current contact details and opt-out status.", 503) from None
    if not (lead := service.get(lead_id)):
        raise QuoteError("Lead not found.", 404)
    return lead


def photo_link(path):
    origin = contact.public_base()
    if not origin:
        raise QuoteError("Configure PUBLIC_BACKEND_URL for quote photos.", 503)
    return f"{origin}/api/quotes/{path}"


def lead_preview(lead_id):
    lead = get_lead(lead_id)
    photos, _ = quote_photos.references(db(), lead)
    return {
        "id": lead["id"], "name": lead.get("decision_maker") or lead.get("contact_name") or lead.get("name") or "Customer",
        "phone": contact.lead_e164(lead), "address": lead.get("project_address") or "",
        "photos": [photo_link(f"lead/{lead_id}/photo/{i}") for i in range(len(photos))],
    }


def draft(data, quote_id=None):
    database = db()
    lead = get_lead(data.lead_id)
    calc = pricing.estimate(pricing.load_card(), data)
    when = now()
    photos, job_id = quote_photos.references(database, lead)
    customer = {
        "name": lead.get("decision_maker") or lead.get("contact_name") or lead.get("name") or "Customer",
        "phone": contact.lead_e164(lead), "email": resolved_email(lead),
    }
    snapshot = {
        "inputs": data.model_dump(mode="json"), "estimate": calc, "customer": customer,
        "photos": photos, "terms": TERMS, "estimated_at": when.isoformat(),
        "valid_through": (when.astimezone(CHICAGO).date() + timedelta(days=calc["valid_days"])).isoformat(),
    }
    snapshot["hash"] = digest(snapshot)
    if quote_id:
        previous = by_id(quote_id)
        if previous["status"] != "draft" or previous["lead_id"] != lead["id"]:
            raise QuoteError("Only drafts can be edited; the lead cannot be changed.")
        if len(previous["versions"]) >= 100:
            raise QuoteError("This draft has reached its revision limit.")
        result = database.quotes.find_one_and_update(
            {"_id": previous["_id"], "status": "draft", "versions.hash": previous["versions"][-1]["hash"],
             "updated_at": previous["updated_at"]},
            {"$push": {"versions": snapshot}, "$set": {"updated_at": when}},
            return_document=ReturnDocument.AFTER,
        )
        if not result:
            raise QuoteError("This draft changed. Refresh and try again.")
        return result
    record = {
        "_id": ObjectId(), "number": f"TSH-{when.astimezone(CHICAGO):%y%m%d}-{secrets.token_hex(5).upper()}",
        "lead_id": lead["id"], "lead_source": quote_airtable.lead_source(lead), "airtable_job_id": job_id,
        "status": "draft", "versions": [snapshot], "created_at": when, "updated_at": when, "audit": [],
    }
    database.quotes.insert_one(record)
    return record


def by_id(quote_id):
    if not ObjectId.is_valid(quote_id) or not (record := db().quotes.find_one({"_id": ObjectId(quote_id)})):
        raise QuoteError("Quote not found.", 404)
    return record


def public_record(token, when=None):
    instant = when or now()
    record = db().quotes.find_one({"token_hash": token_hash(token)})
    if not record or record["status"] not in {"sent", "viewed", "signed", "deposit confirmed"} or (
        record["expires_at"] <= instant
    ):
        raise QuoteError("Quote not found.", 404)
    return record


def viewed(token):
    instant = now()
    record = public_record(token, instant)
    if record["status"] == "sent":
        changed = db().quotes.find_one_and_update(
            {"_id": record["_id"], "token_hash": token_hash(token), "status": "sent", "expires_at": {"$gt": instant}},
            {"$set": {"status": "viewed", "viewed_at": instant, "updated_at": instant}},
            return_document=ReturnDocument.AFTER,
        )
        return changed or public_record(token)
    return record


def _stamp(when):
    return {"at_utc": when.isoformat(), "at_chicago": when.astimezone(CHICAGO).isoformat()}


def sign(token, data, ip, agent):
    when = now()
    record = public_record(token, when)
    version = record["versions"][-1]["hash"]
    if data.version_hash != version:
        raise QuoteError("This quote changed. Reopen your link before signing.")
    if record["status"] not in {"sent", "viewed"}:
        raise QuoteError("This quote is already signed.")
    signature = {
        "name": data.name, "agreed": True, "version_hash": version,
        **_stamp(when), "ip": (ip or "")[:80], "user_agent": (agent or "")[:500],
    }
    result = db().quotes.find_one_and_update(
        {"_id": record["_id"], "token_hash": token_hash(token), "status": {"$in": ["sent", "viewed"]},
         "expires_at": {"$gt": when}, "versions.hash": version},
        {"$set": {"status": "signed", "signature": signature, "updated_at": when}},
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        public_record(token)
        raise QuoteError("This quote has already been signed or changed.")
    return result


def payment_links():
    from services.ai_call_service import cashapp_url, venmo_url, _clean_handle

    cash = cashapp_url()
    venmo = venmo_url()
    if not venmo and not contact.env("VENMO_URL") and (handle := _clean_handle(contact.env("VENMO_HANDLE"))):
        venmo = f"https://venmo.com/u/{handle}"
    links = []
    if cash:
        links.append({"method": "Cash App", "label": "Cash App " + cash.rsplit("/", 1)[-1], "url": cash})
    if venmo:
        links.append({"method": "Venmo", "label": "Venmo @" + venmo.rsplit("/", 1)[-1], "url": venmo})
    return links


def _phone_policy(record, when):
    phone = contact.lead_e164(record)
    block = intake_delivery._caller_block(phone, record, when)
    intake_delivery.assert_delivery_allowed(record, now=when, caller_block=block)
    return phone


def _audit(action, record):
    get_audit_log().record(action=action, entity_id=str(record["_id"]), entity_type="quote",
                           actor="app_admin", outcome="accepted", metadata={"quote_number": record["number"]})


def send(quote_id, settings):
    record = by_id(quote_id)
    if record["status"] != "draft":
        raise QuoteError("Only a draft can be sent.")
    version = record["versions"][-1]
    if settings.version_hash != version["hash"]:
        raise QuoteError("This draft changed. Refresh before sending.")
    calc = pricing.estimate(pricing.load_card(), pricing.Walkthrough.model_validate(version["inputs"]))
    if calc != version["estimate"]:
        raise QuoteError("The rate card changed. Recompute and save the draft before sending.")
    if calc["deposit"] is None or calc["deposit"] <= 0:
        raise QuoteError("Set a valid deposit_pct in the private rate card before sending.")
    below = bool(calc["floor_issues"])
    reason = settings.reason.strip()
    if below and (not settings.override or not reason):
        raise QuoteError("This quote is below the floor. Check the override and enter a reason to send.")
    if not payment_links():
        raise QuoteError("Configure a Venmo or Cash App payment destination before sending.")
    when = now()
    # Expire at Chicago midnight after the stated valid-through date.
    expires = datetime.fromisoformat(version["valid_through"]).replace(tzinfo=CHICAGO) + timedelta(days=1)
    if expires <= when:
        raise QuoteError("This estimate expired. Save a new draft revision before sending.")
    lead = get_lead(record["lead_id"], fresh=True)
    phone = _phone_policy(lead, when)
    if phone != version["customer"]["phone"]:
        raise QuoteError("The customer's phone changed. Refresh and resave the draft before sending.")
    token = secrets.token_urlsafe(24)
    link = f"{intake_store.app_url()}/q/{token}"
    changes = {
        "status": "sent", "sent_at": when, "updated_at": when, "expires_at": expires,
        "token_hash": token_hash(token), "delivery.quote_sms": "sending",
        "override": {"used": below, "reason": reason if below else None},
    }
    update = {"$set": changes}
    if below:
        update["$push"] = {"audit": {
            "event": "floor_override", "reason": reason, "version_hash": version["hash"], **_stamp(when),
        }}
    quotes = db().quotes
    claim = quotes.find_one_and_update(
        {"_id": record["_id"], "status": "draft", "updated_at": record["updated_at"], "versions.hash": version["hash"]},
        update, return_document=ReturnDocument.AFTER,
    )
    if not claim:
        raise QuoteError("This quote changed. Refresh and try again.")
    if below:
        _audit("quote_floor_override", claim)
    try:
        outbound_sms_service.send_text(
            lead, f"The Shirtless Handyman: Review and sign quote {record['number']}: {link}", track=False,
        )
    except (contact.ProviderError, contact.ContactRefused) as exc:
        quotes.update_one(
            {"_id": record["_id"], "status": "sent", "token_hash": token_hash(token)},
            {"$set": {"status": "draft", "delivery.quote_sms": "failed", "updated_at": now()}, "$unset": {"token_hash": ""}},
        )
        if isinstance(exc, contact.ContactRefused):
            raise
        raise QuoteError("Twilio did not accept the quote text.", 502) from None
    quotes.update_one({"_id": record["_id"]}, {"$set": {"delivery.quote_sms": "sent"}})
    return by_id(quote_id)


def deposit(quote_id, data):
    record = by_id(quote_id)
    if record["status"] == "deposit confirmed":
        return record
    if record["status"] != "signed":
        raise QuoteError("The customer must sign before you confirm a deposit.")
    final = record["versions"][-1]
    calc = final["estimate"]
    if record["signature"]["version_hash"] != final["hash"]:
        raise QuoteError("The signature does not match the current quote.")
    amount = pricing.cents(data.amount)
    if amount < calc["deposit"] or amount > calc["total"]:
        raise QuoteError("Confirm an amount from the deposit due up to the quote total.")
    when = now()
    payment = {"amount": amount, "method": data.method, "reference": data.reference, **_stamp(when)}
    quotes = db().quotes
    query = {"_id": record["_id"]}
    claim = quotes.find_one_and_update(
        {**query, "status": "signed", "signature.version_hash": final["hash"]},
        {
            "$set": {"status": "deposit confirmed", "payment": payment, "updated_at": when,
                     "delivery.airtable": "pending", "delivery.deposit_sms": "pending"},
            "$push": {"audit": {"event": "deposit_confirmed", "version_hash": final["hash"], **payment}},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not claim:
        return by_id(quote_id)
    _audit("quote_deposit_confirmed", claim)
    try:
        quote_airtable.sync(claim, save_job=lambda job_id: quotes.update_one(query, {"$set": {"airtable_job_id": job_id}}))
        airtable_state = "updated"
    except quote_airtable.SyncError as exc:
        airtable_state = str(exc)
    except Exception as exc:
        log.warning("Quote Airtable sync failed: %s", type(exc).__name__)
        airtable_state = "Airtable update failed; reconcile manually."
    quotes.update_one(query, {"$set": {"delivery.airtable": airtable_state}})
    try:
        lead = get_lead(record["lead_id"], fresh=True)
        if _phone_policy(lead, now()) != final["customer"]["phone"]:
            raise QuoteError("The customer's phone changed; verify it before texting.")
        deposit_cash = amount * pricing.CENT
        balance = (calc["total"] - amount) * pricing.CENT
        outbound_sms_service.send_text(
            lead, f"The Shirtless Handyman: Your job {record['number']} is booked. "
            f"Deposit received: ${deposit_cash:,.2f}. Balance due when the work is done: ${balance:,.2f}.",
            track=False,
        )
        sms_state = "sent"
    except (contact.ContactRefused, QuoteError) as exc:
        sms_state = str(exc)
    except Exception as exc:
        log.warning("Deposit confirmation text failed: %s", type(exc).__name__)
        sms_state = "Confirmation text not sent; verify before retrying manually."
    quotes.update_one(query, {"$set": {"delivery.deposit_sms": sms_state}})
    return by_id(quote_id)
