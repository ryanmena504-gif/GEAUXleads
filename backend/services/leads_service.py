"""Leads-table service for the Next Best Action panel.

Independent of the Opportunities service. Reads the `Leads` table on the same
Airtable base, uses a schema-driven field map (never renames Airtable fields),
and enforces a strict write allowlist for approve / hold / do-not-contact /
message-edit actions.

Safety model:
- Every approval is gated server-side by `services.outreach_policy`. The UI
  cannot approve a lead the policy rejects, because the UI is not what decides.
- Duplicate leads are grouped by `services.dedupe`; only the canonical record of
  a group is actionable, so the same homeowner cannot be messaged twice from two
  cards.
- Approvals are idempotent and audited via `services.audit`.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from services.airtable_client import make_api
from services.airtable_lists import fetch_all, invalidate_reader, key_for_reader

from services import dedupe
from services.audit import derive_idempotency_key, get_audit_log
from services.field_norm import (
    clean_text,
    coerce_number,
    is_valid_email,
    is_valid_phone,
    publish_leads_contacts,
    resolved_email,
    resolved_phone,
)
from services.outreach_policy import (
    EligibilityResult,
    PolicyThresholds,
    computed_readiness,
    evaluate,
)

log = logging.getLogger("bloodhound.leads")


# Exact Airtable field name (case-sensitive) -> internal snake_case key.
LEADS_FIELD_MAP: Dict[str, str] = {
    "Leads Name": "name",
    "Business name": "business_name",
    "Opportunity type": "opportunity_type",
    "Source": "source",
    "Source category": "source_category",
    "Source URL": "source_url",
    "Lead score": "lead_score",
    "Priority": "priority",
    "Status": "status",
    "Ai summary": "ai_summary",
    "Why lead matters": "why_lead_matters",
    # DTO key `next_action` used to map Airtable's "Next action" field, but
    # that field was deprecated 2026-02-19 — Ryan stopped its duplicate write
    # and it now goes stale. Reading from "recommended action" keeps every
    # downstream consumer (leads_service, NextBestAction.jsx) on fresh data.
    "recommended action": "next_action",
    "First message": "first_message",
    "Approval status": "approval_status",
    "Outreach status": "outreach_status",
    "Enrichment status": "enrichment_status",
    "Hunt status": "hunt_status",
    "Estimated job value": "estimated_job_value",
    # Warm follow-up clock. Not the cold sequence's Next followup / Outreach attempt.
    "Next Touch": "next_touch",
    "Touch Count": "touch_count",
    "High Value": "high_value",
    "Clock Stage": "clock_stage",
    "contact confidence": "contact_confidence",
    "Contact name": "contact_name",
    "Public Contact Evidence": "public_contact_evidence",
    "Owner Mailing Address": "owner_mailing_address",
    "Contact phone": "contact_phone",
    "Contact email": "contact_email",
    "Contact company": "contact_company",
    "Phone number": "phone_number",
    "Email": "email",
    "Address": "address",
    "City": "city",
    "Date discovered": "date_discovered",
    "Verified opportunity": "verified_opportunity",
    "Contact found": "contact_found",
    "Qualified opportunity": "qualified_opportunity",
    "Outreach sent": "outreach_sent",
    "Job won": "job_won",
    "Message sent date": "message_sent_date",
    "Best contact method": "best_contact_method",
    "Outreach channel": "outreach_channel",
    "SCORE band": "score_band",
    "Recommended offer": "recommended_offer",
    "Outreach angle": "outreach_angle",
    # Read by the eligibility policy and the dedupe fingerprint. Advisory AI
    # prose is namespaced at the API boundary, never treated as live state.
    "Risk flags": "risk_flags",
    "Missing information": "missing_information",
    "Permit number": "permit_number",
    "Permit description": "permit_description",
    # Read by the outreach gate: a pass or a teammate's not-my-trade flag blocks sends.
    "Rejection reason": "rejection_reason",
    "Notes": "notes",
    "Owner": "owner",
    "Applicant": "applicant",
    "Contractor": "contractor",
    "SMS Permission": "sms_permission",
    "Confidence score": "confidence_score",
}

# Only these Airtable fields may ever be written by this service.
EDITABLE_FIELDS = {
    "Approval status",
    "Outreach status",
    "Status",
    "First message",
    "Hunt status",
    "Next Touch",
    "Touch Count",
    "High Value",
    "Clock Stage",
    "Priority",
}

# Hunt statuses that mean "leave this lead alone" for the NBA queue.
# Includes Paused (hold) so a backend restart cannot resurrect held leads.
_EXCLUDE_HUNT = ("rejected", "closed", "disqualified", "paused")

# Whole-value Status / Outreach / Approval matches. "sent" is not a substring
# check — "Not sent", "Consent", and "Presentation" all contain those letters
# and stay eligible.
_EXCLUDE_STATUS_EXACT = {
    "sent",
    "sent by ryan",
    "closed",
    "complete",
    "duplicate",
    "replied",
    "no response",
    "not interested",
    "do not contact",
}
_EXCLUDE_STATUS_SUBSTRING = ("do not contact", "duplicate")


def _status_tokens(value: Any) -> List[str]:
    """Normalize a Status / Outreach / Hunt cell to whole lowercase values.

    Single-selects arrive as strings. Lookups and multi-selects arrive as
    lists. Compare each entry as a whole value — never as one stringified list.
    """
    if value is None or value is False:
        return []
    if isinstance(value, (list, tuple, set)):
        out: List[str] = []
        for item in value:
            out.extend(_status_tokens(item))
        return out
    if isinstance(value, dict):
        return []
    text = " ".join(str(value).lower().split())
    return [text] if text else []

# Written to Approval status on approve. Live options on that single-select:
# Needs draft, Ready for review, Approved, Rejected.
APPROVED_VALUE = "Approved"

# Tried in order when reverting an approval. Airtable rejects a single-select
# value that is not a configured option, so we degrade through the live
# vocabulary before clearing the cell outright.
REVERT_CANDIDATES = ("Ready for review", "Needs draft", None)


class OutreachBlocked(Exception):
    """Raised when a write is refused by the outreach policy.

    Carries the structured result so the API layer can return the blocking
    reasons rather than a bare 4xx.
    """

    def __init__(self, result: EligibilityResult):
        self.result = result
        blockers = "; ".join(f.message for f in result.blockers) or "not eligible"
        super().__init__(blockers)


_LANE_LABELS = {
    "market_capture": "Market Capture",
    "partner": "Partner Pipeline",
    "non_permit": "Non-Permit Signals",
}
_PARTNER_TYPE_TOKENS = ("contractor", "remodel", "designer", "architect",
                        "supplier", "vendor", "referral", "partner")
_PARTNER_SOURCE_TOKENS = ("partner", "referral", "network", "trade")


def _derive_lane_from_lead(dto: Dict[str, Any]) -> str:
    otype = (dto.get("opportunity_type") or "")
    otype_l = otype.lower() if isinstance(otype, str) else ""
    if any(tok in otype_l for tok in _PARTNER_TYPE_TOKENS):
        return "partner"
    src_cat = (dto.get("source_category") or "")
    src_cat_l = src_cat.lower() if isinstance(src_cat, str) else ""
    src = (dto.get("source") or "")
    src_l = src.lower() if isinstance(src, str) else ""
    if any(tok in src_cat_l for tok in _PARTNER_SOURCE_TOKENS) \
            or any(tok in src_l for tok in _PARTNER_SOURCE_TOKENS):
        return "partner"
    if src_l and "permit" not in src_l and "permit" not in src_cat_l:
        return "non_permit"
    return "market_capture"


class LeadsAirtableService:
    def __init__(self, api_key: str, base_id: str, table_name: str = "Leads",
                 cache_ttl: float = 45.0):
        self._api = make_api(api_key)
        self._base_id = base_id
        self._table_name = table_name
        self._table = self._api.table(base_id, table_name)
        self._table_id: Optional[str] = None
        self._cache_ttl = cache_ttl
        self._lock = threading.Lock()
        # One refresh of this reader's own cache at a time. The download
        # itself goes through the shared list guard, so the dashboard
        # reader cannot page the same table in parallel.
        self._refresh_gate = threading.Lock()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._duplicate_index: Dict[str, Any] = {"by_record": {}, "groups": {}}
        self._last_refresh: float = 0.0
        self._field_map: Dict[str, str] = {}
        self._schema_field_names: List[str] = []
        # Per-process session state — reset on backend restart.
        self._skipped: set = set()
        self._held: set = set()
        self._approvals: Dict[str, str] = {}
        self._audit = get_audit_log()
        self._load_schema()

    # ---------- schema ----------
    def _load_schema(self) -> None:
        base = self._api.base(self._base_id)
        schema = base.schema()
        table = next(
            (t for t in schema.tables if t.name == self._table_name),
            None,
        )
        if table is None:
            raise RuntimeError(
                f"Leads table '{self._table_name}' not found in base '{self._base_id}'"
            )
        self._table_id = table.id
        available = {f.name for f in table.fields}
        self._schema_field_names = sorted(available)
        self._field_map = {
            at: sn for at, sn in LEADS_FIELD_MAP.items() if at in available
        }
        missing = sorted(set(LEADS_FIELD_MAP) - set(self._field_map))
        log.info("Leads: schema loaded — %d fields mapped, %d missing (%s)",
                 len(self._field_map), len(missing), ", ".join(missing) or "none")

    # ---------- cache ----------
    def _refresh_cache(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_refresh) < self._cache_ttl and self._cache:
            return
        have_stale = bool(self._cache)
        gate = getattr(self, "_refresh_gate", None)
        if gate is None:
            gate = threading.Lock()
            self._refresh_gate = gate
        if not gate.acquire(blocking=force or not have_stale):
            return
        try:
            if not force and (time.time() - self._last_refresh) < self._cache_ttl and self._cache:
                return
            self._refresh_cache_locked(force)
        finally:
            gate.release()

    def _refresh_cache_locked(self, force: bool = False) -> None:
        try:
            records = fetch_all(
                key_for_reader(self, self._table),
                self._table.all,
                ttl=self._cache_ttl,
                force=force,
            )
        except Exception:
            log.exception("Leads: refresh failed")
            return
        new_cache: Dict[str, Dict[str, Any]] = {}
        for r in records:
            dto = self._record_to_dto(r)
            if dto.get("id"):
                new_cache[dto["id"]] = dto
        index = dedupe.annotate(list(new_cache.values()))
        with self._lock:
            self._cache = new_cache
            self._duplicate_index = index
            self._last_refresh = time.time()

    def _record_to_dto(self, record: Dict[str, Any]) -> Dict[str, Any]:
        fields = record.get("fields", {}) or {}
        dto: Dict[str, Any] = {
            "id": record.get("id"),
            "created_time": record.get("createdTime"),
        }
        for at_name, snake in self._field_map.items():
            dto[snake] = fields.get(at_name)
        # Guarantee every mapped key exists so the UI never reads undefined.
        for snake in LEADS_FIELD_MAP.values():
            dto.setdefault(snake, None)
        # `email` was the empty Email column and `contact_email` was the
        # real address. Readers that look at `email` (display, send, counts)
        # now see Contact email, and fall back to Email only when that is blank.
        publish_leads_contacts(dto)
        # Compose a stable Airtable URL for "Open Full Lead"
        if self._table_id and dto["id"]:
            dto["_airtable_url"] = f"https://airtable.com/{self._base_id}/{self._table_id}/{dto['id']}"
        # Lane classification — mirror airtable_service._derive_lane so the NBA
        # panel can label the lead consistently with the rest of the dashboard.
        dto["lane"] = _derive_lane_from_lead(dto)
        dto["lane_label"] = _LANE_LABELS.get(dto["lane"], dto["lane"])
        from services.contact_research import annotate_contact_flags
        annotate_contact_flags(dto)
        return dto

    def all(self) -> List[Dict[str, Any]]:
        self._refresh_cache()
        with self._lock:
            return [deepcopy(v) for v in self._cache.values()]

    def get(self, lead_id: str) -> Optional[Dict[str, Any]]:
        self._refresh_cache()
        with self._lock:
            cached = self._cache.get(lead_id)
            return deepcopy(cached) if cached else None

    def duplicates_report(self) -> Dict[str, Any]:
        self._refresh_cache()
        with self._lock:
            index = deepcopy(self._duplicate_index)
        return dedupe.duplicate_report(index)

    # ---------- eligibility ----------
    def eligibility(self, lead: Dict[str, Any]) -> EligibilityResult:
        """Evaluate the outreach policy against a lead DTO."""
        return evaluate(lead, thresholds=PolicyThresholds.from_env(),
                        duplicate_of=lead.get("duplicate_of"))

    def eligibility_for_id(self, lead_id: str) -> Optional[EligibilityResult]:
        lead = self.get(lead_id)
        return self.eligibility(lead) if lead else None

    def readiness(self, lead_id: str) -> Optional[Dict[str, Any]]:
        """Live-field readiness for the detail view (fix: no stale AI prose)."""
        lead = self.get(lead_id)
        if not lead:
            return None
        return computed_readiness(lead, duplicate_of=lead.get("duplicate_of"))

    # ---------- selection logic ----------
    @staticmethod
    def _workflow_field_excluded(value: Any) -> bool:
        """True when a Status / Outreach / Approval value means leave it alone.

        Outreach "Sent", "Sent by Ryan", and "Replied" are whole-value matches.
        "Not sent" stays eligible because it is not one of those values.
        """
        for low in _status_tokens(value):
            if low in _EXCLUDE_STATUS_EXACT:
                return True
            if any(tok in low for tok in _EXCLUDE_STATUS_SUBSTRING):
                return True
        return False

    def _has_public_source_url(self, lead: Dict[str, Any]) -> bool:
        url = clean_text(lead.get("source_url"))
        if not url:
            return False
        low = url.lower()
        return low.startswith("http://") or low.startswith("https://")

    def _is_contact_ready(self, lead: Dict[str, Any]) -> bool:
        """NBA gate: a public business phone or email, a source URL, and a next action."""
        if not clean_text(lead.get("name")) or not clean_text(lead.get("next_action")):
            return False
        if not self._has_usable_contact(lead):
            return False
        if not self._has_public_source_url(lead):
            return False
        return True

    def _is_excluded(self, lead: Dict[str, Any]) -> bool:
        if lead["id"] in self._held:
            return True
        if lead.get("job_won") is True:
            return True
        if lead.get("outreach_sent") is True:
            return True
        # Hunt status is the canonical hold / DNC signal. Without this check,
        # Rejected / Paused leads reappear in NBA after a process restart.
        hunt_tokens = _status_tokens(lead.get("hunt_status"))
        if any(tok in low for low in hunt_tokens for tok in _EXCLUDE_HUNT):
            return True
        # A lead is not actionable without a name AND a recommended next action.
        # Empty/skeleton rows in Airtable must never surface as the NBA.
        if not self._is_contact_ready(lead):
            return True
        for key in ("status", "outreach_status", "approval_status"):
            if self._workflow_field_excluded(lead.get(key)):
                return True
        return False

    def _has_usable_contact(self, lead: Dict[str, Any]) -> bool:
        """A contact is usable only if it is syntactically reachable.

        The `Verified opportunity` / `Contact found` checkboxes used to count
        here, which let a lead with no phone and no email look contactable.
        """
        return (
            is_valid_phone(resolved_phone(lead))
            or is_valid_email(resolved_email(lead))
        )

    def _explain(self, lead: Dict[str, Any], result: EligibilityResult) -> str:
        """Why this lead surfaced — stated from live field values, not from the
        AI's stored narrative."""
        parts: List[str] = [f"score {result.score:g} ({result.score_source.replace('_', ' ')})"]
        if result.recipient.channel:
            parts.append(f"reachable by {result.recipient.channel}")
        if result.recipient.counterparty:
            parts.append(f"contact {result.recipient.counterparty}")
        if lead.get("opportunity_type"):
            parts.append(str(lead["opportunity_type"]).lower())
        if lead.get("source"):
            parts.append(f"from {lead['source']}")
        if not result.eligible:
            parts.append(f"{len(result.blockers)} blocker(s)")
        return " · ".join(parts)

    def pick_next_best_action(self) -> Optional[Dict[str, Any]]:
        candidates = [
            l for l in self.all()
            if not self._is_excluded(l) and l["id"] not in self._skipped
        ]
        if not candidates:
            return None
        # Canonical: `Lead score` DESC first — the single primary priority.
        # Ties: freshness DESC, then id ASC. Unscored records land LAST.
        # Coerce keys so a lookup list, a text formula, or a bool cannot
        # raise TypeError during the sort.
        def _score(l):
            s = l.get("lead_score")
            if isinstance(s, bool):
                return None
            n = coerce_number(s)
            if n is None or n != n or n in (float("inf"), float("-inf")):
                return None
            return n
        def _date(l):
            raw = l.get("date_discovered") or l.get("created_time") or ""
            if isinstance(raw, (list, tuple)):
                raw = next((v for v in raw if v not in (None, "", [])), "")
            if isinstance(raw, dict):
                raw = ""
            return str(raw or "")
        def _id(l):
            return str(l.get("id") or "")
        scored   = [l for l in candidates if _score(l) is not None]
        unscored = [l for l in candidates if _score(l) is None]
        scored.sort(key=_id)
        scored.sort(key=_date, reverse=True)
        scored.sort(key=lambda l: -_score(l))
        unscored.sort(key=_id)
        ordered = scored + unscored
        pick = ordered[0]
        result = self.eligibility(pick)
        pick["_eligibility"] = result.to_dict()
        pick["_readiness"] = computed_readiness(pick, duplicate_of=pick.get("duplicate_of"))
        pick["_selection_reason"] = self._explain(pick, result)
        if pick["id"] in self._approvals:
            pick["_approved_at"] = self._approvals[pick["id"]]
        return pick

    def queue_stats(self) -> Dict[str, int]:
        leads = self.all()
        queued = [l for l in leads
                  if not self._is_excluded(l) and l["id"] not in self._skipped]
        approvable = sum(1 for l in queued if self.eligibility(l).eligible)
        return {
            "total": len(leads),
            "eligible": len(queued),
            "approvable": approvable,
            "blocked_by_policy": len(queued) - approvable,
            "duplicates_suppressed": sum(1 for l in leads if l.get("duplicate_of")),
            "skipped_this_session": len(self._skipped),
            "on_hold": len(self._held),
            "approved_this_session": len(self._approvals),
        }

    # ---------- writes (strict allowlist) ----------
    def _safe_update(self, lead_id: str, at_field: str, value: Any) -> bool:
        if at_field not in EDITABLE_FIELDS or at_field not in self._field_map:
            return False
        try:
            self._table.update(lead_id, {at_field: value})
            invalidate_reader(self, self._table)
            return True
        except Exception:
            log.exception("Leads: update %s=%s failed on %s", at_field, value, lead_id)
            return False

    def approve(self, lead_id: str,
                idempotency_key: Optional[str] = None,
                actor: Optional[str] = None,
                acknowledged_warnings: Optional[List[str]] = None) -> Dict[str, Any]:
        """Approve a lead for outreach.

        Refuses with `OutreachBlocked` unless the policy passes. Idempotent: a
        replay of the same key returns the original response instead of writing
        to Airtable again.
        """
        lead = self.get(lead_id)
        if lead is None:
            raise KeyError(lead_id)

        key = idempotency_key or derive_idempotency_key("approve", lead_id)
        replay = self._audit.idempotency.get(key)
        if replay is not None:
            self._audit.record(
                action="approve", entity_id=lead_id, outcome="replayed",
                actor=actor, idempotency_key=key,
                reason="Idempotency key already processed — no write performed.",
            )
            return {**replay, "replayed": True}

        result = self.eligibility(lead)
        if not result.eligible:
            self._audit.record(
                action="approve", entity_id=lead_id, outcome="rejected",
                actor=actor, idempotency_key=key,
                reason="Blocked by outreach policy.",
                eligibility=result.to_dict(),
            )
            raise OutreachBlocked(result)

        ts = datetime.now(timezone.utc).isoformat()
        # Only Approval status has an "Approved" option. Outreach status tracks
        # delivery (Not sent, Sent, Replied, ...) — writing "Approved" there
        # 422s, so the session store + Approval status carry the state.
        wrote_approval = self._safe_update(lead_id, "Approval status", APPROVED_VALUE)
        wrote_outreach = False
        self._approvals[lead_id] = ts
        self._refresh_cache(force=True)

        response = {
            "lead_id": lead_id,
            "state": "approved",
            "approved_at": ts,
            "idempotency_key": key,
            "persisted": {"Approval status": wrote_approval,
                          "Outreach status": wrote_outreach},
            "recipient": result.to_dict()["recipient"],
            "acknowledged_warnings": acknowledged_warnings or [],
            "revertible": wrote_approval or wrote_outreach,
            "note": ("Approved — no message has been sent. Dispatch is not yet "
                     "connected; see docs/INTEGRATIONS.md."),
        }
        self._audit.idempotency.put(key, response)
        self._audit.record(
            action="approve", entity_id=lead_id, outcome="accepted",
            actor=actor, idempotency_key=key,
            eligibility=result.to_dict(),
            changes={"Approval status": APPROVED_VALUE},
            metadata={"persisted": response["persisted"],
                      "acknowledged_warnings": acknowledged_warnings or []},
        )
        return response

    def revert_approval(self, lead_id: str,
                        actor: Optional[str] = None,
                        reason: Optional[str] = None) -> Dict[str, Any]:
        """Undo an approval.

        Safe because approval only sets the allowlisted Approval status column and never
        dispatches a message — there is nothing sent to recall. Clears the
        idempotency entry so the lead can be deliberately re-approved.
        """
        lead = self.get(lead_id)
        if lead is None:
            raise KeyError(lead_id)

        reverted_to: Optional[str] = None
        persisted: Dict[str, Any] = {}
        for candidate in REVERT_CANDIDATES:
            if self._safe_update(lead_id, "Approval status", candidate):
                reverted_to = candidate
                persisted["Approval status"] = candidate
                break

        self._approvals.pop(lead_id, None)
        self._audit.idempotency.invalidate(derive_idempotency_key("approve", lead_id))
        self._refresh_cache(force=True)

        response = {
            "lead_id": lead_id,
            "state": "approval_reverted",
            "reverted_to": reverted_to,
            "persisted": persisted,
            "note": ("Approval withdrawn. No message had been dispatched."
                     if persisted else
                     "Session approval cleared, but no Airtable status field was writable."),
        }
        self._audit.record(
            action="revert_approval", entity_id=lead_id,
            outcome="accepted" if persisted else "error",
            actor=actor, reason=reason, changes=persisted,
        )
        return response

    def hold(self, lead_id: str, actor: Optional[str] = None) -> Dict[str, Any]:
        self._held.add(lead_id)
        # Hunt status = Paused is the canonical hold signal on Airtable.
        wrote = self._safe_update(lead_id, "Hunt status", "Paused")
        self._refresh_cache(force=True)
        self._audit.record(action="hold", entity_id=lead_id, outcome="accepted",
                           actor=actor, changes={"Hunt status": "Paused"} if wrote else {})
        return {"lead_id": lead_id, "state": "hold", "persisted": wrote}

    def release_hold(self, lead_id: str, actor: Optional[str] = None) -> Dict[str, Any]:
        # Reverses hold(): only touches the Hunt status we set ourselves.
        self._held.discard(lead_id)
        wrote = self._safe_update(lead_id, "Hunt status", "Investigating")
        self._refresh_cache(force=True)
        self._audit.record(action="release_hold", entity_id=lead_id, outcome="accepted",
                           actor=actor, changes={"Hunt status": "Investigating"} if wrote else {})
        return {"lead_id": lead_id, "state": "released", "persisted": wrote}

    def skip(self, lead_id: str, actor: Optional[str] = None) -> Dict[str, Any]:
        self._skipped.add(lead_id)
        self._audit.record(action="skip", entity_id=lead_id, outcome="accepted",
                           actor=actor, reason="Session-only skip; nothing written.")
        return {"lead_id": lead_id, "state": "skipped"}

    def do_not_contact(self, lead_id: str, actor: Optional[str] = None) -> Dict[str, Any]:
        # Prefer Status; if unwritable/absent, try Outreach status; then Approval status.
        for field in ("Status", "Outreach status", "Approval status"):
            if self._safe_update(lead_id, field, "Do Not Contact"):
                self._refresh_cache(force=True)
                self._audit.record(action="do_not_contact", entity_id=lead_id,
                                   outcome="accepted", actor=actor,
                                   changes={field: "Do Not Contact"})
                return {"lead_id": lead_id, "state": "do_not_contact", "persisted_to": field}
        # Fallback: session-only exclude
        self._held.add(lead_id)
        self._audit.record(action="do_not_contact", entity_id=lead_id, outcome="error",
                           actor=actor,
                           reason="No writable status field; suppressed in session only.")
        return {"lead_id": lead_id, "state": "do_not_contact", "persisted_to": None,
                "note": "Session-only (no writable Status field found)"}

    def update_message(self, lead_id: str, message: str,
                       actor: Optional[str] = None) -> Optional[Dict[str, Any]]:
        previous = (self.get(lead_id) or {}).get("first_message")
        if not self._safe_update(lead_id, "First message", message):
            return None
        self._refresh_cache(force=True)
        self._audit.record(action="update_message", entity_id=lead_id,
                           outcome="accepted", actor=actor,
                           changes={"First message": {"from": previous, "to": message}})
        return self.get(lead_id)


# Must exist before the first read. A health-pass edit dropped this line and
# every /api/leads/* request raised NameError → HTTP 500 before any pick ran.
_singleton: Optional[LeadsAirtableService] = None


def get_leads_service() -> Optional[LeadsAirtableService]:
    global _singleton
    if _singleton is not None:
        return _singleton
    if os.environ.get("AIRTABLE_ENABLED", "").lower() != "true":
        return None
    api_key = os.environ.get("AIRTABLE_API_KEY")
    base_id = os.environ.get("AIRTABLE_BASE_ID")
    table = os.environ.get("AIRTABLE_LEADS_TABLE", "Leads")
    if not (api_key and base_id):
        return None
    try:
        _singleton = LeadsAirtableService(api_key, base_id, table)
        log.info("Leads service: initialized against '%s'", table)
        return _singleton
    except Exception:
        log.exception("Leads service init failed")
        return None


def reset_leads_service() -> None:
    global _singleton
    _singleton = None
