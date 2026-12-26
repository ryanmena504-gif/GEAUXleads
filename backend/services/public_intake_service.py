"""Weekday public-record intake for Orleans Parish.

Pulls the free NOLA permit feed and City Planning cases, keeps high-fit
interior and hospitality work, and writes them with the same Leads fields
the permit promotion safety net already uses. No new Airtable fields, no
paid API, no retry of a failed call.

Contractor-of-record leads are B2B: the company goes on Contact company and
the next step is an email. Owner-builders are mail or door-card leads.
Nothing here sends, texts, or dials.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Protocol

from services.nola_open_data import fetch_recent, normalize_cpc, normalize_permit
from services.permit_fit import (
    PARTY_CONTRACTOR,
    PARTY_LABEL,
    PARTY_OWNER,
    PARTY_PLANNING,
    Fit,
    recommended_action,
    score_candidate,
    within_lookback,
)
from services.promotion_service import L, PROMOTED, R, RAW_SIGNALS_TABLE

log = logging.getLogger("bloodhound.public_intake")

# Extra Leads / Raw Signals fields that already exist. Not created here.
LEAD_EXTRA = {
    "contractor": "fld3HvvNPrqDwhiYf",
    "applicant": "fldwvk2VoCb2Mi6Dn",
    "owner": "fldUp1J8iZcSoQLoC",
    "notes": "fldVwBWedkpH5YeiB",
    "recommended_action": "fldTKMRRh8LpvVdMC",
    "filing_date": "fldnzyBe9gFO2cxrv",
    "bathroom": "fldiNMwt6TH2SRVe8",
    "partnership": "fldwIMy39wpdgqnwd",
    "latitude": "fldU9BbwXjs1UccN7",
    "longitude": "fldDb7sRITYYcdHOz",
    "geocode_status": "fldPoK4HFo36eXK1n",
}
SIGNAL_EXTRA = {
    "source_id": "fldUp6DoZbjqGnKBY",
    "dedupe_key": "fldeyxjbdUg8Q2cPd",
    "signal_type": "fldYWG3hU2Il4Luwq",
    "retrieved_at": "fld9cjXfbzNKopPBX",
    "raw_payload": "fldbooCTY18W6ZRRq",
    "ai_review_status": "fldjxsM4yX1GtTAdQ",
    "ai_customer_type": "fldAnhZVGK0gZfaVQ",
    "lead_link": "fldDWoDFWL7jLrQsW",
}

SOURCE_PERMIT = "Permit"
SOURCE_OTHER = "Other "  # live select option, including the trailing space
CATEGORY_PERMIT = "Permit"
CATEGORY_OTHER = "Other"
STATUS_NEW = "New"
HUNT_VALIDATED = "Validated"
ENRICH_NEEDS = "Needs research"

RISK_BASE = (
    "Public permit evidence is project intelligence only. A permit alone never "
    "authorizes a cold text. Outbound email requires an approved campaign."
)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(low, min(high, value))


def intake_enabled() -> bool:
    raw = (os.environ.get("PUBLIC_INTAKE_ENABLED") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def daily_cap() -> int:
    return _env_int("PUBLIC_INTAKE_DAILY_CAP", 12, 0, 40)


def lookback_days() -> int:
    return _env_int("PUBLIC_INTAKE_LOOKBACK_DAYS", 21, 1, 90)


def _clean(fields: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in fields.items() if value not in (None, "", [])}


def _priority(score: int) -> str:
    if score >= 70:
        return "Hot"
    if score >= 50:
        return "Warm"
    return "Nurture"


def _party_line(party: str) -> str:
    return {
        PARTY_CONTRACTOR: "Party: contractor-of-record",
        PARTY_OWNER: "Party: owner-builder",
        PARTY_PLANNING: "Party: city-planning",
    }.get(party, "Party: unknown")


def _short_owner(owner: str) -> str:
    text = (owner or "").strip()
    if not text:
        return ""
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if len(parts) <= 3 and len(text) <= 180:
        return text
    extra = max(0, len(parts) - 1)
    return f"{parts[0]} and {extra} others listed on the permit" if parts else text[:180]


def _customer_type(party: str) -> str:
    if party == PARTY_CONTRACTOR:
        return "contractor"
    if party == PARTY_OWNER:
        return "homeowner"
    return "unknown"


def preview_row(candidate: Dict[str, Any], fit: Fit) -> Dict[str, Any]:
    return {
        "record_id": fit.record_id,
        "dedupe_key": fit.dedupe_key,
        "address": candidate.get("address"),
        "score": fit.score,
        "party": fit.party,
        "party_label": PARTY_LABEL.get(fit.party),
        "contractor": candidate.get("contractor") or None,
        "opportunity_type": fit.opportunity_type,
        "service_fit": fit.service_fit,
        "value": candidate.get("value"),
        "issued_on": candidate.get("issued_on") or candidate.get("filed_on"),
        "why": " ".join(fit.reasons),
        "next_action": recommended_action(
            fit.party, candidate.get("contractor"), fit.opportunity_type
        ),
    }


def lead_fields(candidate: Dict[str, Any], fit: Fit, *, signal_id: Optional[str] = None) -> Dict[str, Any]:
    """Existing Leads columns only. No phone. No invented dollar estimate."""
    party = fit.party
    action = recommended_action(party, candidate.get("contractor"), fit.opportunity_type)
    official = (candidate.get("description") or "").strip()
    owner = _short_owner(candidate.get("owner") or "")
    contractor = (candidate.get("contractor") or "").strip()
    evidence = " ".join([
        _party_line(party),
        f"Official record {fit.record_id}.",
        f"Contractor of record: {contractor or 'none'}.",
        f"Owner listed: {owner or 'none'}.",
        " ".join(fit.reasons),
    ]).strip()
    risk = RISK_BASE
    if party == PARTY_OWNER:
        risk += " Owner-builder: mail or a door card only. No cold text."
    elif party == PARTY_CONTRACTOR:
        risk += " B2B: email the contractor of record. Do not cold-text the homeowner."
    else:
        risk += " City Planning case: research first. Do not cold-text."
    source = SOURCE_PERMIT if candidate.get("source_kind") == "permit" else SOURCE_OTHER
    category = CATEGORY_PERMIT if candidate.get("source_kind") == "permit" else CATEGORY_OTHER
    strong = fit.opportunity_type in {
        "Bathroom", "Shower", "bathroom_remodel_tub_to_shower", "Decorative finish",
        "kitchen and bathroom renovation",
    }
    fields = {
        L["name"]: candidate.get("address") or fit.record_id,
        L["address"]: candidate.get("address"),
        L["city"]: "New Orleans",
        L["confidence"]: fit.score,
        L["evidence"]: evidence,
        L["risk_flags"]: risk,
        L["opportunity_type"]: fit.opportunity_type,
        L["permit_value"]: candidate.get("value"),
        L["permit_status"]: candidate.get("status"),
        L["source_url"]: candidate.get("source_url"),
        L["source_category"]: category,
        L["hunt_status"]: HUNT_VALIDATED,
        L["external_id"]: fit.dedupe_key,
        L["recent_activity"]: True,
        L["contact_company"]: contractor if party == PARTY_CONTRACTOR else None,
        L["enrichment_status"]: ENRICH_NEEDS,
        L["why_matters"]: " ".join(fit.reasons),
        L["permit_event_date"]: candidate.get("issued_on") or candidate.get("filed_on"),
        L["priority"]: _priority(fit.score),
        L["lead_score"]: fit.score,
        L["qualified"]: True,
        L["permit_description"]: official,
        L["permit_number"]: fit.record_id,
        L["parcel_id"]: candidate.get("parcel_id"),
        L["local_service_area"]: True,
        L["status"]: STATUS_NEW,
        L["signal_found"]: official,
        L["source"]: source,
        L["needs_classification"]: False,
        LEAD_EXTRA["contractor"]: contractor or None,
        LEAD_EXTRA["applicant"]: (candidate.get("applicant") or "").strip() or None,
        LEAD_EXTRA["owner"]: owner or None,
        LEAD_EXTRA["notes"]: _party_line(party),
        LEAD_EXTRA["recommended_action"]: action,
        LEAD_EXTRA["filing_date"]: candidate.get("filed_on"),
        LEAD_EXTRA["bathroom"]: True if strong else None,
        LEAD_EXTRA["partnership"]: True if party == PARTY_CONTRACTOR else None,
        LEAD_EXTRA["latitude"]: candidate.get("latitude"),
        LEAD_EXTRA["longitude"]: candidate.get("longitude"),
        LEAD_EXTRA["geocode_status"]: "City of New Orleans open data" if candidate.get("latitude") else None,
    }
    if signal_id:
        fields[L["raw_signals"]] = [signal_id]
    return _clean(fields)


def signal_fields(candidate: Dict[str, Any], fit: Fit, *, lead_id: Optional[str] = None) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    payload = {
        "record_id": fit.record_id,
        "code": candidate.get("code"),
        "type": candidate.get("type_name"),
        "description": candidate.get("description"),
        "address": candidate.get("address"),
        "contractor": candidate.get("contractor"),
        "owner": _short_owner(candidate.get("owner") or ""),
        "value": candidate.get("value"),
        "issued_on": candidate.get("issued_on"),
        "filed_on": candidate.get("filed_on"),
    }
    kind = "permit" if candidate.get("source_kind") == "permit" else "city-planning"
    fields = {
        R["signal_id"]: fit.dedupe_key,
        R["source_record_id"]: fit.record_id,
        R["jurisdiction"]: "New Orleans",
        R["status_raw"]: candidate.get("status"),
        R["work_class"]: " ".join(part for part in (candidate.get("code"), candidate.get("type_name")) if part),
        R["description"]: candidate.get("description"),
        R["address"]: candidate.get("address"),
        R["parcel_id"]: candidate.get("parcel_id"),
        R["contractor"]: candidate.get("contractor") or candidate.get("applicant"),
        R["estimated_value"]: candidate.get("value"),
        R["event_date"]: candidate.get("issued_on") or candidate.get("filed_on"),
        R["source_url"]: candidate.get("source_url"),
        R["promotion_status"]: PROMOTED,
        R["ai_confidence"]: fit.score,
        R["ai_reasons"]: " ".join(fit.reasons),
        R["ai_decision"]: "ready_for_campaign_review",
        R["ai_project_type"]: fit.opportunity_type,
        R["ai_next_action"]: recommended_action(fit.party, candidate.get("contractor"), fit.opportunity_type),
        R["ai_service_fit"]: fit.service_fit,
        SIGNAL_EXTRA["source_id"]: "nola-permits" if kind == "permit" else "nola-cpc",
        SIGNAL_EXTRA["dedupe_key"]: fit.dedupe_key,
        SIGNAL_EXTRA["signal_type"]: kind,
        SIGNAL_EXTRA["retrieved_at"]: now,
        SIGNAL_EXTRA["raw_payload"]: json.dumps(payload, default=str)[:8000],
        SIGNAL_EXTRA["ai_review_status"]: "decided",
        SIGNAL_EXTRA["ai_customer_type"]: _customer_type(fit.party),
    }
    if lead_id:
        fields[SIGNAL_EXTRA["lead_link"]] = [lead_id]
    return _clean(fields)


def select_candidates(
    candidates: Iterable[Dict[str, Any]],
    known: Iterable[str],
    *,
    today: date,
    lookback: int,
    cap: int,
) -> List[Dict[str, Any]]:
    """Highest-fit new records inside the lookback, up to the daily cap."""
    known_keys = {str(key).strip().upper() for key in known if key}
    seen = set()
    ranked: List[Dict[str, Any]] = []
    for candidate in candidates:
        if not candidate or not within_lookback(candidate, today=today, days=lookback):
            continue
        if candidate.get("source_kind") == "cpc" and candidate.get("open_closed") == "closed":
            continue
        fit = score_candidate(candidate, today=today)
        if not fit.keep or not fit.dedupe_key:
            continue
        key = fit.dedupe_key.upper()
        record = fit.record_id.upper()
        if key in known_keys or record in known_keys or key in seen:
            continue
        seen.add(key)
        ranked.append({"candidate": candidate, "fit": fit})
    ranked.sort(key=lambda item: (-item["fit"].score, item["fit"].record_id))
    if cap <= 0:
        return []
    return ranked[:cap]


def signal_unjudged(promotion_status: Any) -> bool:
    """True for a Raw Signals row nobody has looked at yet.

    A Make scenario copies the newest city permits into Raw Signals before this
    intake runs. Those copies wait for an AI review. While that review is down
    they stay "Raw" forever, so counting them as already seen hid the permit
    from this scorer too. Only a judged, promoted, or passed signal is known.
    """
    return str(promotion_status or "").strip().lower() in {"", "raw"}


class IntakeStore(Protocol):
    def known_keys(self) -> List[str]:
        ...

    def create_lead(self, fields: Dict[str, Any]) -> str:
        ...

    def create_signal(self, fields: Dict[str, Any]) -> str:
        ...

    def link_lead(self, lead_id: str, signal_id: str) -> None:
        ...


class MemoryIntakeStore:
    """Test double. Records writes and treats them as known on the next read."""

    def __init__(self, known: Optional[List[str]] = None):
        self.known = list(known or [])
        self.leads: List[Dict[str, Any]] = []
        self.signals: List[Dict[str, Any]] = []
        self.links: List[Dict[str, str]] = []
        self._n = 0

    def known_keys(self) -> List[str]:
        return list(self.known)

    def create_lead(self, fields: Dict[str, Any]) -> str:
        self._n += 1
        lead_id = f"recLEAD{self._n}"
        self.leads.append({"id": lead_id, "fields": fields})
        external = fields.get(L["external_id"])
        permit = fields.get(L["permit_number"])
        if external:
            self.known.append(str(external))
        if permit:
            self.known.append(str(permit))
        return lead_id

    def create_signal(self, fields: Dict[str, Any]) -> str:
        self._n += 1
        signal_id = f"recSIG{self._n}"
        self.signals.append({"id": signal_id, "fields": fields})
        return signal_id

    def link_lead(self, lead_id: str, signal_id: str) -> None:
        self.links.append({"lead_id": lead_id, "signal_id": signal_id})


class AirtableIntakeStore:
    def __init__(self, api_key: str, base_id: str, leads_table: str):
        from services.airtable_client import make_api
        api = make_api(api_key)
        self._raw = api.table(base_id, RAW_SIGNALS_TABLE)
        self._leads = api.table(base_id, leads_table)

    def known_keys(self) -> List[str]:
        keys: List[str] = []
        for record in self._leads.all(fields=["Permit number", "ID"]):
            fields = record.get("fields") or {}
            for name in ("Permit number", "ID"):
                value = fields.get(name)
                if value:
                    keys.append(str(value))
        for record in self._raw.all(
            fields=["Source Record ID", "Dedupe Key", "Signal ID", "Promotion Status"]
        ):
            fields = record.get("fields") or {}
            if signal_unjudged(fields.get("Promotion Status")):
                continue
            for name in ("Source Record ID", "Dedupe Key", "Signal ID"):
                value = fields.get(name)
                if value:
                    keys.append(str(value))
        return keys

    def create_lead(self, fields: Dict[str, Any]) -> str:
        created = self._leads.create(fields, typecast=False, use_field_ids=True)
        return created.get("id")

    def create_signal(self, fields: Dict[str, Any]) -> str:
        created = self._raw.create(fields, typecast=False, use_field_ids=True)
        return created.get("id")

    def link_lead(self, lead_id: str, signal_id: str) -> None:
        self._leads.update(lead_id, {L["raw_signals"]: [signal_id]}, typecast=False, use_field_ids=True)


def _candidates_from_feed(feed: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for row in feed.get("permits") or []:
        item = normalize_permit(row)
        if item:
            rows.append(item)
    for row in feed.get("cpc") or []:
        item = normalize_cpc(row)
        if item:
            rows.append(item)
    return rows


def run_public_intake(
    *,
    dry_run: bool = False,
    store: Optional[IntakeStore] = None,
    fetcher=None,
    today: Optional[date] = None,
    cap: Optional[int] = None,
    lookback: Optional[int] = None,
) -> Dict[str, Any]:
    """Pull, rank, and (unless dry_run) write up to the daily cap.

    `fetcher` defaults to the live Socrata pull. One attempt. A feed error
    with no rows returns ok False and writes nothing.
    """
    if not intake_enabled():
        return {"ok": True, "paused": True, "created": 0, "leads": [], "dry_run": dry_run}
    today = today or datetime.now(timezone.utc).date()
    cap = daily_cap() if cap is None else cap
    window = lookback_days() if lookback is None else lookback
    since = (today - timedelta(days=window)).isoformat()
    fetch = fetcher or (lambda start: fetch_recent(start))
    try:
        feed = fetch(since)
    except Exception as exc:  # noqa: BLE001 — one attempt, then stop
        log.warning("public intake fetch failed: %s", exc)
        return {"ok": False, "error": str(exc), "created": 0, "leads": []}
    errors = list(feed.get("errors") or [])
    candidates = _candidates_from_feed(feed)
    if errors and not candidates:
        return {"ok": False, "error": "; ".join(errors), "created": 0, "leads": []}
    known = store.known_keys() if store is not None else []
    selected = select_candidates(candidates, known, today=today, lookback=window, cap=cap)
    previews = [preview_row(item["candidate"], item["fit"]) for item in selected]
    summary: Dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "paused": False,
        "since": since,
        "cap": cap,
        "lookback_days": window,
        "fetched_permits": len(feed.get("permits") or []),
        "fetched_cpc": len(feed.get("cpc") or []),
        "truncated": bool(feed.get("truncated")),
        "feed_errors": errors,
        "candidates": len(selected),
        "created": 0,
        "failed": 0,
        "leads": previews,
    }
    if dry_run or store is None:
        summary["wrote"] = False
        return summary
    created = 0
    failed = 0
    written: List[Dict[str, Any]] = []
    for item in selected:
        if created >= cap:
            break
        candidate, fit = item["candidate"], item["fit"]
        row = preview_row(candidate, fit)
        try:
            lead_id = store.create_lead(lead_fields(candidate, fit))
            signal_id = store.create_signal(signal_fields(candidate, fit, lead_id=lead_id))
            try:
                store.link_lead(lead_id, signal_id)
            except Exception:  # noqa: BLE001 — the lead and signal already exist
                log.warning("public intake link failed for %s", fit.record_id)
            row["lead_id"] = lead_id
            row["signal_id"] = signal_id
            written.append(row)
            created += 1
        except Exception as exc:  # noqa: BLE001 — do not retry this write
            log.warning("public intake write failed for %s: %s", fit.record_id, exc)
            failed += 1
            row["error"] = str(exc)
            written.append(row)
    summary["created"] = created
    summary["failed"] = failed
    summary["wrote"] = True
    summary["leads"] = written
    return summary


def airtable_store_from_env() -> Optional[AirtableIntakeStore]:
    if os.environ.get("AIRTABLE_ENABLED", "").lower() != "true":
        return None
    api_key = os.environ.get("AIRTABLE_API_KEY")
    base_id = os.environ.get("AIRTABLE_BASE_ID")
    leads_table = os.environ.get("AIRTABLE_OPPORTUNITIES_TABLE") or "Leads"
    if not (api_key and base_id):
        return None
    return AirtableIntakeStore(api_key, base_id, leads_table)

