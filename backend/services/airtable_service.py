"""
Live Airtable-backed opportunity service.

Design principles:
- Schema is fetched from Airtable at init using `schema.bases:read` — no field is
  guessed. The `KNOWN_FIELD_MAP` (Airtable field name -> internal snake_case key)
  is filtered against the base's real schema and only surviving mappings are used.
- Writes are strictly whitelisted (`EDITABLE_FIELDS`). Formula/rollup/lookup
  fields are automatically excluded even if listed.
- Activity timeline is synthesised from the record's real timestamps
  (`created_time`, `permit_filing_date`, and current `status`). No fabricated
  history. A dedicated interactions table can be plugged in later without
  changing the read contract.
- A tiny TTL cache keeps the dashboard fast and stays under Airtable's ~5 rps
  per-base rate limit.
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

from services import aggregations, dedupe, ingestion_diagnostics
from services.field_norm import publish_opportunity_contacts, resolved_email, resolved_phone

log = logging.getLogger("bloodhound.airtable")


class AirtableWriteError(Exception):
    """Raised when Airtable rejects a write. Carries the HTTP status code from
    the upstream response so the API layer can pass it through unchanged."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


# =============================================================================
# CENTRAL FIELD MAP — projects the LIVE `Leads` Airtable table into the
# dashboard's Opportunity DTO. The dashboard was originally built for an
# "Opportunities" table which no longer exists in this base (Perplexity's
# Make.com scenario rebuild dropped it). Instead of asking Ryan to recreate a
# duplicate table, we adapt the read layer to the source of truth: Leads.
#
# Rule: never rename, delete, or recreate Airtable fields; only map.
# Airtable field name (exact, case-sensitive) -> internal snake_case key.
# =============================================================================
LIVE_FIELDS: Dict[str, str] = {
    # Identity + timestamps
    "ID": "opportunity_id",
    "Leads Name": "name",
    "Created time": "created_time",
    "Contact data updated": "last_reviewed",
    "Action trigger time": "action_trigger_time",
    "Validated at": "validated_at",
    "Message generated at": "message_generated_at",

    # Signal / property
    "Source": "source",
    "Source URL": "source_url",
    "Source category": "source_category",
    "Signal found": "signal_type",
    "Address": "project_address",
    "City": "city",
    "Opportunity type": "project_type",
    "Permit number": "permit_number",
    "Permit description": "permit_description",
    # Keep the two money concepts separate. A permit amount is the published
    # total project value, while the AI estimate is only the possible portion
    # of that project that could become Shirtless Handyman work.
    "Permit project value": "construction_value",
    "Estimated job value": "estimated_value",
    # Formula money fields — kept as-is (string). The frontend prefers
    # `estimated_value` (number) when populated, else falls back to these so
    # the app renders whatever Airtable actually shows Ryan on a given record.
    "Official project value": "official_project_value",
    "Estimated opportunity value": "opportunity_value_display",

    # Contact block
    "Contact name": "decision_maker",
    # Assessor / tax-roll mailing address for a homeowner. Written by the
    # in-app homeowner lookup. Distinct from the property Address.
    "Owner Mailing Address": "owner_mailing_address",
    "Contact phone": "phone",
    "Contact email": "email",
    "Contact company": "company",
    "Contact website": "website",
    "Contact instagram": "instagram",
    "Contact facebook": "facebook",
    "Phone number": "phone_alt",
    "Email": "email_alt",
    "Website": "website_alt",
    "Instagram": "instagram_alt",
    "contact confidence": "contact_confidence_raw",
    "Best contact method": "best_contact_method",
    "Preferred contact method": "preferred_contact_method",
    "First message": "first_message",
    "First contact message": "first_contact_message",
    "First contact channel": "first_contact_channel",
    "Open approved message iPhone": "open_approved_message_iphone",
    "Open approved message": "open_approved_message",
    "SMS Permission": "sms_permission",

    # AI intelligence
    "Ai status": "ai_status",
    "Ai summary": "evidence_summary",
    "Why lead matters": "recommendation_reason",
    "Missing information": "missing_information",
    "Risk flags": "risk_flags",
    # `next_best_action` used to mirror Airtable's "Next action" field, but
    # Ryan stopped the duplicate write on 2026-02-19 — "Next action" is now
    # frozen at whatever value it last had. We no longer read that field.
    # `next_best_action` is derived from `recommended_action` in the DTO
    # post-processing step below so every downstream consumer keeps working
    # against fresh data.
    # Ryan-owned overrides — real writable fields (never auto-created).
    # Mission Override lets Ryan pin a daily mission per lead; Activity Log
    # is an append-only journal rendered into the activity timeline.
    "Mission Override": "mission_override",
    "Activity Log": "activity_log_raw",
    "recommended action": "recommended_action",
    "Recommended offer": "recommended_offer",
    "Outreach angle": "outreach_angle",
    "Confidence score": "confidence_score",
    "Lead score": "lead_score",
    "Priority": "priority_raw",
    "Revenue potential": "revenue_potential",

    # Workflow state
    "Status": "status_raw",
    "Approval status": "approval_status",
    "Outreach status": "outreach_status",
    "Outreach attempt": "outreach_attempt",
    "Hunt status": "hunt_status",
    "Enrichment status": "enrichment_status",
    "Reply summary": "reply_summary",
    "Reply classification": "reply_classification",
    "Rejection reason": "outcome",
    "Notes": "notes",
    "Outreach channel": "outreach_channel",

    # Dates
    "Next followup": "next_follow_up",
    # Warm follow-up clock. Separate from Next followup / Outreach attempt,
    # which the cold sequence still owns.
    "Next Touch": "next_touch",
    "Touch Count": "touch_count",
    "High Value": "high_value",
    "Clock Stage": "clock_stage",
    "Date contacted": "date_contacted",
    "Date replied": "date_replied",
    "Message sent date": "message_sent_date",

    # Signal / property flags (checkboxes from the automation)
    "Local service area": "flag_local_service",
    "Bathroom or renovation signal": "flag_bathroom_signal",
    "Premium property or client ": "flag_premium",
    "Recent activity ": "flag_recent_activity",
    "Partnership potential ": "flag_partnership",
    "Landlord signal": "flag_landlord",

    # Landlord-specific fields — Make classifies portfolio size and turnover
    # cadence when a lead is flagged as a landlord. Absent on non-landlord
    # records and rendered as blank — never invented.
    "Turnover Cadence": "turnover_cadence",
    "Portfolio Size": "portfolio_size",
    "Last Turnover Check": "last_turnover_check",

    # Daily review agent — flags leads where the reviewer found new info
    # since the last enhancement. Written by the Make daily-review scenario,
    # read by GET /api/digest/fresh-intel, cleared when the user re-runs
    # the portfolio check.
    "New info flag": "flag_new_info",
    "New info summary": "new_info_summary",
    "New info date": "new_info_date",

    # Funnel checkboxes (drive derived Status)
    "Verified opportunity": "flag_verified",
    "Qualified opportunity": "flag_qualified",
    "Outreach sent": "flag_outreach_sent",
    "Reply received": "flag_reply_received",
    "Positive conversation": "flag_positive_conversation",
    "Estimate opportunity": "flag_estimate",
    "Job won": "flag_won",

    # Money
    "Closed revenue": "closed_revenue",
    "Estimated gross profit": "estimated_gross_profit",

    # === Governed current-state layer (owned by Airtable + Make) =============
    # These are the AUTHORITATIVE decision fields. Never written from the
    # frontend and never recalculated locally — the classifier in Make sets
    # them and Bloodhound reads them straight through.
    "Current Queue": "current_queue",
    "Contact Readiness": "contact_readiness",
    "Contact State": "contact_state",
    "Money Signal": "money_signal",
    "Operator Activity": "operator_activity",
    "Premium Fit": "premium_fit",
    "Evidence Status": "evidence_status",
    "Freshness": "freshness",
    "Governed Priority Score": "governed_priority_score",
    "Score Basis": "score_basis",
    "Priority Explanation": "priority_explanation",
    "Current Recommendation": "current_recommendation",
    "Public Contact Evidence": "public_contact_evidence",
    "Contact Verified Date": "contact_verified_date",
    "Project Fit Reason": "project_fit_reason",
    "Last Classified At": "last_classified_at",
    "Classification Version": "classification_version",

    # === Completed Project Proof — Round 1 Slice 1 (2026-02-19) =============
    # Written by Claude/Make via the "Portfolio Check" enrichment webhook.
    # Read-only from Bloodhound; no PATCH endpoint may touch these. See
    # `/app/memory/airtable_schema_round1.md` for the full contract.
    "Portfolio Found": "portfolio_found",
    "Portfolio Best Project Title": "portfolio_best_project_title",
    "Portfolio Best Project URL": "portfolio_best_project_url",
    "Portfolio Project Type": "portfolio_project_type",
    "Portfolio Project Status": "portfolio_project_status",
    "Portfolio Business Role": "portfolio_business_role",
    "Portfolio Evidence Summary": "portfolio_evidence_summary",
    "Portfolio Safe Observation": "portfolio_safe_observation",
    "Portfolio Compliment Line": "portfolio_compliment_line",
    "Portfolio Partnership Angle": "portfolio_partnership_angle",
    "Portfolio Check Confidence": "portfolio_check_confidence",
    "Portfolio Outreach Recommendation": "portfolio_outreach_recommendation",
    # Added 2026-02-19 after Ryan's Slice 1 fix pass — restores the
    # "last checked" timestamp, explainability line, and lifecycle
    # status. Failed runs surface `portfolio_error_reason` in the card.
    "Portfolio Check Status": "portfolio_check_status",
    "Portfolio Checked At": "portfolio_checked_at",
    "Portfolio Evidence Basis": "portfolio_evidence_basis",
    "Portfolio Why This Was Chosen": "portfolio_why_this_was_chosen",
    "Portfolio Error Reason": "portfolio_error_reason",

    # Written by Claude/Make's "Write Outreach Draft" agent. Read-only here;
    # a draft is never sent — Ryan reviews it and sends it himself.
    "Draft Outreach Subject": "draft_outreach_subject",
    "Draft Outreach Body": "draft_outreach_body",
    "Draft Outreach Generated At": "draft_outreach_generated_at",
}

# Fields the app talks about but which are NOT on the Leads table.
# They render as "Not available yet" — we never invent values or create fields.
PENDING_FIELDS: Dict[str, str] = {
    "Applicant": "applicant",
    "Contractor": "contractor",
    "Owner": "owner",
    "Permit filing date": "permit_filing_date",
}

KNOWN_FIELD_MAP: Dict[str, str] = {**LIVE_FIELDS, **PENDING_FIELDS}

# Fields we will read but NEVER write. These are formulas, auto-numbers, or
# system-managed timestamps. Enforced in addition to the schema's own type check.
EXPLICIT_READONLY: set = {
    "ID",
    "Leads Name",
    "Created time",
    "Contact data updated",
    "Action trigger time",
    "Validated at",
    "Message generated at",
    "Ai status",
    "Ai summary",
    "Why lead matters",
    "Missing information",
    "Risk flags",
    "recommended action",
    "Recommended offer",
    "Outreach angle",
    "Confidence score",
    "Lead score",
    "Verified opportunity",
    "Qualified opportunity",
    "Closed revenue",
    "Estimated gross profit",
    "SMS Permission",
    # Governed current-state layer — owned by Airtable + Make. NEVER written
    # from the app.
    "Current Queue",
    "Contact State",
    "Money Signal",
    "Operator Activity",
    "Premium Fit",
    "Evidence Status",
    "Freshness",
    "Governed Priority Score",
    "Score Basis",
    "Priority Explanation",
    "Current Recommendation",
    # Contact Readiness, Public Contact Evidence, and Contact Verified Date
    # used to be frozen here. Contact research writes them: readiness when
    # a public phone or email is found, the evidence block (including
    # "Contact source: homeowner|business"), and the date of the check.
    # Current Queue, Contact State, and the score fields stay with Make.
    "Project Fit Reason",
    "Last Classified At",
    "Classification Version",
}

# Only these Airtable field names may ever be written from the app.
# Ryan-owned fields the backend writes. The app never creates, renames, or
# deletes Airtable fields: if one is missing the write paths raise a clear
# error instead of silently pretending to save.
CUSTOM_WRITABLE_FIELDS: Dict[str, str] = {
    "Mission Override": "singleLineText",
    "Activity Log": "multilineText",
}


# The dashboard's Decision Panel sends: status, ryans_decision,
# next_follow_up, outcome. We project those onto Leads columns:
#   status         -> Status
#   ryans_decision -> Hunt status
#   next_follow_up -> Next followup
#   outcome        -> Rejection reason
EDITABLE_FIELDS = {
    "Status",
    "Hunt status",
    "Next followup",
    "Next Touch",
    "Touch Count",
    "High Value",
    "Clock Stage",
    "Priority",
    "Rejection reason",
    "Notes",
    "Approval status",
    "Outreach status",
    "Outreach channel",
    "Outreach attempt",
    "Message sent date",
    "Date contacted",
    "Reply classification",
    "Reply summary",
    "Date replied",
    # Ryan-owned override/journal fields (see LIVE_FIELDS).
    "Mission Override",
    "Activity Log",
    # Contact fields. Find contact, the daily enrichment batch, and
    # "Who runs this?" write these. Drafts are stored; nothing is sent.
    "Contact phone",
    "Contact email",
    "Contact name",
    "Contact company",
    "Owner Mailing Address",
    "contact confidence",
    "Enrichment status",
    "Contact Readiness",
    "Contact Verified Date",
    "Source URL",
    "Public Contact Evidence",
    "First message",
    "First contact message",
    "First contact channel",
    # Contact Finder fields — written by the in-app Contact Finder agent
    # when Ryan taps "Find contact". Owner = the researched property owner;
    # Ai summary = the research evidence summary.
    "Owner",
    "Ai summary",
    # Outreach draft fields — written by the transparent draft generator.
    "Draft Outreach Body",
    "Draft Outreach Subject",
    "Draft Outreach Generated At",
    "Draft Recipe",
    # Daily reviewer fields — written by the backend reviewer.
    "New info flag",
    "New info summary",
    "New info date",
}

# Snake_case aliases the frontend/API layer speaks -> Airtable field name.
# Overrides the reverse of KNOWN_FIELD_MAP where UI wording differs from the
# Airtable column name.
WRITE_ALIAS: Dict[str, str] = {
    "status": "Status",
    "ryans_decision": "Hunt status",
    "next_follow_up": "Next followup",
    "next_touch": "Next Touch",
    "touch_count": "Touch Count",
    "high_value": "High Value",
    "clock_stage": "Clock Stage",
    "priority_raw": "Priority",
    "outcome": "Rejection reason",
    "notes": "Notes",
    "approval_status": "Approval status",
    "outreach_status": "Outreach status",
    "outreach_channel": "Outreach channel",
    "message_sent_date": "Message sent date",
    "date_contacted": "Date contacted",
    "reply_classification": "Reply classification",
    "reply_summary": "Reply summary",
    "date_replied": "Date replied",
    "mission_override": "Mission Override",
    "activity_log": "Activity Log",
    "phone": "Contact phone",
    "email": "Contact email",
    "decision_maker": "Contact name",
    "company": "Contact company",
    "owner": "Owner",
    "owner_mailing_address": "Owner Mailing Address",
    "contact_confidence": "contact confidence",
    "enrichment_status": "Enrichment status",
    "contact_readiness": "Contact Readiness",
    "contact_verified_date": "Contact Verified Date",
    "source_url": "Source URL",
    "public_contact_evidence": "Public Contact Evidence",
    "first_message": "First message",
    "first_contact_message": "First contact message",
    "first_contact_channel": "First contact channel",
    "draft_outreach_body": "Draft Outreach Body",
    "draft_outreach_subject": "Draft Outreach Subject",
    "draft_outreach_generated_at": "Draft Outreach Generated At",
    "draft_recipe": "Draft Recipe",
    "new_info_flag": "New info flag",
    "new_info_summary": "New info summary",
    "new_info_date": "New info date",
}

# Airtable field types that are ALWAYS read-only regardless of allowlist.
READONLY_FIELD_TYPES = {
    "formula",
    "rollup",
    "count",
    "lookup",
    "createdTime",
    "createdBy",
    "lastModifiedTime",
    "lastModifiedBy",
    "autoNumber",
    "button",
    "externalSyncSource",
}

# Statuses considered "closed" for pipeline/summary calcs.
CLOSED_STATUSES = {"Won", "Lost", "Disqualified"}


def _days_on_table(created_time: Optional[str]) -> Optional[int]:
    """Whole days between record creation and now. Uses Airtable's
    `createdTime` metadata (already mapped to `created_time` on the DTO).
    Returns None if unparseable."""
    if not created_time:
        return None
    try:
        s = str(created_time).replace("Z", "+00:00")
        created = datetime.fromisoformat(s)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - created
        return max(0, delta.days)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Canonical sort — `Lead score` (Airtable) is the primary priority everywhere.
# Unscored records rank BELOW scored ones. Ties: freshness DESC, id ASC.
# ---------------------------------------------------------------------------
def _score_num(o: Dict[str, Any]) -> Optional[float]:
    s = o.get("priority_score")
    return s if isinstance(s, (int, float)) else None


def _date_str(o: Dict[str, Any]) -> str:
    return (o.get("last_reviewed") or o.get("created_time") or "")


def _conf_num(o: Dict[str, Any]) -> Optional[float]:
    c = o.get("confidence_score") or o.get("evidence_confidence")
    try:
        return float(c) if c not in (None, "") else None
    except (TypeError, ValueError):
        return None


def sort_opportunities(items: List[Dict[str, Any]], mode: str = "lead_score") -> List[Dict[str, Any]]:
    """Canonical dashboard sort. Never mutates the input list."""
    mode = (mode or "lead_score").lower()
    if mode == "freshness":
        with_d = [o for o in items if _date_str(o)]
        without = [o for o in items if not _date_str(o)]
        with_d.sort(key=lambda o: o.get("id") or "")
        with_d.sort(key=lambda o: _date_str(o), reverse=True)
        without.sort(key=lambda o: o.get("id") or "")
        return with_d + without
    if mode == "confidence":
        scored = [o for o in items if _conf_num(o) is not None]
        unscored = [o for o in items if _conf_num(o) is None]
        scored.sort(key=lambda o: o.get("id") or "")
        scored.sort(key=lambda o: _date_str(o), reverse=True)
        scored.sort(key=lambda o: -_conf_num(o))
        unscored.sort(key=lambda o: o.get("id") or "")
        return scored + unscored
    # Default: canonical Lead score
    scored = [o for o in items if _score_num(o) is not None]
    unscored = [o for o in items if _score_num(o) is None]
    scored.sort(key=lambda o: o.get("id") or "")
    scored.sort(key=lambda o: _date_str(o), reverse=True)
    scored.sort(key=lambda o: -_score_num(o))
    unscored.sort(key=lambda o: o.get("id") or "")
    return scored + unscored


# ---------------------------------------------------------------------------
# Saved-view chip filters — strict read of governed fields only. Each view
# maps to an exact predicate on values Claude/Make already emitted. Nothing
# is invented, no scoring is recomputed.
#   hot              → priority_band == "A"
#   fresh            → freshness == "Current"
#   stale            → freshness == "Stale"
#   needs-enrichment → not classified into Ready/Contacted, AND either the
#                      classifier explicitly says so OR there's no score and
#                      no reachable channel (mirrors frontend queue.js)
#   recently-added   → no filter (caller sorts by created_time desc)
# ---------------------------------------------------------------------------
_ENRICHMENT_HINTS = (
    "needs enrichment", "enrichment needed",
    "needs research", "awaiting enrichment",
)


def _says_needs_enrichment(v: Any) -> bool:
    if not isinstance(v, str):
        return False
    s = v.strip().lower()
    if not s:
        return False
    return any(h in s for h in _ENRICHMENT_HINTS)


def _has_channel(o: Dict[str, Any]) -> bool:
    """A reachable phone or email, preferring Contact phone / Contact email."""
    return bool(resolved_phone(o) or resolved_email(o))


def _apply_view(items: List[Dict[str, Any]], view: str) -> List[Dict[str, Any]]:
    v = (view or "").strip().lower()
    if v == "hot":
        return [o for o in items if o.get("priority_band") == "A"]
    if v == "fresh":
        return [o for o in items if o.get("freshness") == "Current"]
    if v == "stale":
        return [o for o in items if o.get("freshness") == "Stale"]
    if v == "needs-enrichment":
        out = []
        for o in items:
            queue = o.get("current_queue")
            if queue in ("Ready to Contact", "Contacted"):
                continue
            tagged = (
                _says_needs_enrichment(o.get("contact_readiness"))
                or _says_needs_enrichment(o.get("enrichment_status"))
                or _says_needs_enrichment(o.get("ai_status"))
            )
            no_score = not isinstance(o.get("governed_priority_score"), (int, float))
            if tagged or (no_score and not _has_channel(o)):
                out.append(o)
        return out
    if v == "recently-added":
        return list(items)
    return items


PIPELINE_STATUSES = [
    "New",
    "Needs research",
    "Ready",
    "Conversation started",
    "Estimate requested",
    "Estimate sent",
    "Won",
    "Lost",
    "Disqualified",
]

# Derive a dashboard-pipeline stage from the Leads workflow state.
# IMPORTANT: `outreach_status` is Ryan's manual source of truth — the
# ContactResults buttons write to it. If it's set to one of the terminal
# manual values we honor it BEFORE re-deriving from signal flags, otherwise
# the read path would silently override what the write path just stored.
# A lead Ryan has messaged ("Sent", "Sent by Ryan") or who wrote back
# ("Replied") is at least "Conversation started" (2026-11-16: 24 leads were
# marked Sent but still read as New). Later stages (Estimate requested /
# Estimate sent) and closed states are never pulled back.
# Won / Lost flags still win over outreach (a closed deal is closed).
# Rejection reason values that are placeholders, not a decision.
_NON_DECISION_OUTCOMES = {"pending"}


# Stages that "Conversation started" outranks. Anything else (Estimate
# requested, Estimate sent, Won, Lost, Disqualified) is left alone.
_PRE_CONVERSATION_STAGES = {"New", "Needs research", "Ready", ""}


def outreach_started(outreach_status: Any) -> bool:
    """True when Outreach status says Ryan sent a message or got a reply."""
    if not isinstance(outreach_status, str):
        return False
    ol = outreach_status.strip().lower()
    return ol.startswith("sent") or ol in ("replied", "reply received") or "reply received" in ol


def status_after_contact(raw_status: Any) -> Optional[str]:
    """The Status to write when a message is logged as sent or replied.

    Returns "Conversation started" when the current Status is still a
    pre-conversation stage, else None (leave Status alone)."""
    raw = raw_status.strip() if isinstance(raw_status, str) else ""
    return "Conversation started" if raw in _PRE_CONVERSATION_STAGES else None


def _derive_status(opp: Dict[str, Any]) -> str:
    derived = _derive_status_base(opp)
    if derived in _PRE_CONVERSATION_STAGES and outreach_started(opp.get("outreach_status")):
        return "Conversation started"
    return derived


def _derive_status_base(opp: Dict[str, Any]) -> str:
    if opp.get("flag_won"):
        return "Won"
    raw_status = opp.get("status_raw") if isinstance(opp.get("status_raw"), str) else ""
    # A Rejection reason explains a close; it doesn't override how Ryan closed
    # it. A Disqualified lead with a reason stays Disqualified, and the
    # "Pending" placeholder never closes a live conversation.
    if raw_status in ("Won", "Lost", "Disqualified"):
        return raw_status
    outcome = opp.get("outcome")
    if isinstance(outcome, str) and outcome.strip().lower() not in _NON_DECISION_OUTCOMES and outcome.strip():
        return "Lost"
    if raw_status in ("Walkthrough booked", "Intake received"):
        return raw_status

    outreach = opp.get("outreach_status")
    if isinstance(outreach, str) and outreach.strip():
        ol = outreach.lower().strip()
        if "not interested" in ol or "do not contact" in ol:
            return "Disqualified"
        if "estimate requested" in ol:
            return "Estimate requested"
        if ol in ("replied", "reply received") or "reply received" in ol:
            return "Conversation started"
        # "sent" is lifted to Conversation started by _derive_status;
        # "no response", "not sent", "sms draft" fall through.

    reply = opp.get("reply_classification")
    if isinstance(reply, str) and reply.strip():
        rl = reply.lower().strip()
        if "not interested" in rl:
            return "Disqualified"

    if opp.get("flag_estimate"):
        return "Estimate sent"
    if opp.get("flag_reply_received") or opp.get("flag_positive_conversation"):
        return "Conversation started"
    if opp.get("flag_outreach_sent"):
        return "Estimate requested"
    appr = (opp.get("approval_status") or "").lower() if isinstance(opp.get("approval_status"), str) else ""
    if "approved" in appr:
        return "Ready"
    # Ryan's manual Status is source of truth for terminal states: a lead he
    # marked Won / Lost / Disqualified must stay closed even when a stale
    # enrichment flag still says "needs research". (2026-10-01: 63 records
    # manually disqualified were still deriving as "Needs research".)
    raw = (opp.get("status_raw") or "") if isinstance(opp.get("status_raw"), str) else ""
    if raw in ("Won", "Lost", "Disqualified"):
        return raw
    enrich = (opp.get("enrichment_status") or "").lower() if isinstance(opp.get("enrichment_status"), str) else ""
    if "needs research" in enrich or "research" in enrich:
        return "Needs research"
    if raw:
        return raw
    return "New"


# Priority score is the canonical Airtable `Lead score`. Do NOT synthesise —
# a missing value means "needs scoring", never zero, never a fake value.
def _derive_priority_score(opp: Dict[str, Any]) -> Optional[float]:
    raw = opp.get("lead_score")
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Lane classification — four parallel funnels the dashboard ranks across.
#   market_capture   — permit-driven qualified project leads (the default)
#   partner          — contractors/designers/architects/suppliers/referrers
#   landlord         — rental-portfolio owners (recurring turnover work)
#   non_permit       — public non-permit signals (website, social, referral…)
# ---------------------------------------------------------------------------
LANES = ("market_capture", "partner", "landlord", "non_permit")

LANE_LABELS = {
    "market_capture": "Market Capture",
    "partner": "Partner Pipeline",
    "landlord": "Landlord Pipeline",
    "non_permit": "Non-Permit Signals",
}

_PARTNER_TYPE_TOKENS = (
    "contractor", "remodel", "designer", "architect",
    "supplier", "vendor", "referral", "partner",
)
_PARTNER_SOURCE_TOKENS = ("partner", "referral", "network", "trade")
_LANDLORD_TYPE_TOKENS = (
    "landlord", "rental", "property owner", "portfolio",
    "multi-family", "multifamily", "duplex", "triplex", "fourplex",
)


def _derive_lane(opp: Dict[str, Any]) -> str:
    # Landlord takes precedence — it's the most specific classification.
    # Two ways to be tagged: the governed `Landlord signal` checkbox (set by
    # Make) OR `Opportunity type` contains a landlord token.
    if opp.get("flag_landlord") is True:
        return "landlord"
    otype = (opp.get("project_type") or "")
    otype_l = otype.lower() if isinstance(otype, str) else ""
    if any(tok in otype_l for tok in _LANDLORD_TYPE_TOKENS):
        return "landlord"
    if opp.get("flag_partnership") is True:
        return "partner"
    if any(tok in otype_l for tok in _PARTNER_TYPE_TOKENS):
        return "partner"
    src_cat = (opp.get("source_category") or "")
    src_cat_l = src_cat.lower() if isinstance(src_cat, str) else ""
    if any(tok in src_cat_l for tok in _PARTNER_SOURCE_TOKENS):
        return "partner"
    src = (opp.get("source") or "")
    src_l = src.lower() if isinstance(src, str) else ""
    if any(tok in src_l for tok in _PARTNER_SOURCE_TOKENS):
        return "partner"
    if src_l and "permit" not in src_l and "permit" not in src_cat_l:
        return "non_permit"
    return "market_capture"


def _derive_priority_band(opp: Dict[str, Any]) -> Optional[str]:
    # Honour explicit Airtable Priority if set.
    b = _normalize_priority_band(opp.get("priority_raw"))
    if b:
        return b
    s = opp.get("priority_score")
    if s is None:
        return None
    try:
        s = float(s)
    except (TypeError, ValueError):
        return None
    if s >= 70:
        return "A"
    if s >= 50:
        return "B"
    if s >= 30:
        return "C"
    return "D"


def _derive_daily_mission(opp: Dict[str, Any]) -> str:
    # Prefer the recommended action free text. `next_best_action` is kept
    # as a fallback for records populated before the 2026-02-19 field-write
    # switch — Airtable's "Next action" is now frozen and no longer read.
    for source in ("recommended_action", "next_best_action", "recommended_offer",
                   "outreach_angle"):
        v = opp.get(source)
        if v:
            m = _normalize_daily_mission(v)
            if m != "Wait":
                return m
    # Fall back to channel hints.
    for src in ("best_contact_method", "outreach_channel", "preferred_contact_method"):
        v = opp.get(src)
        if v:
            m = _normalize_daily_mission(v)
            if m != "Wait":
                return m
    # Enrichment-heavy leads without a message yet -> Research First.
    enrich = (opp.get("enrichment_status") or "").lower() if isinstance(opp.get("enrichment_status"), str) else ""
    if "needs research" in enrich or "research" in enrich:
        return "Research First"
    return "Wait"


# Contact confidence — pyairtable can return string or number for this select.
def _normalize_contact_confidence(v: Any) -> Optional[str]:
    if v is None or v == "":
        return None
    return str(v)

ACTIONABLE_MISSIONS = aggregations.ACTIONABLE_MISSIONS


def _to_list(value: Any) -> List[Any]:
    """Coerce Airtable multi-select / string values to a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        # comma-separated fallback
        parts = [p.strip() for p in value.split(",") if p.strip()]
        return parts
    return [value]


def _first(value: Any) -> Optional[Any]:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _normalize_priority_band(v: Any) -> Optional[str]:
    """Map any Airtable formula output to A/B/C/D bands for UI coloring.
    Aligned to the Bloodhound base band vocabulary:
      🟢 High Priority     -> A
      🟡 Good Opportunity  -> B
      🟠 Research First    -> C
      🔴 Low Priority      -> D
      ⚪ Not Scored Yet    -> None (no band)
    """
    if v is None or v == "":
        return None
    s = str(v).lower()
    if "not scored" in s or "unscored" in s:
        return None
    # Order matters: check specific first.
    if "medium-high" in s or "medium high" in s:
        return "B"
    if "high" in s:
        return "A"
    if "good" in s:
        return "B"
    if "medium" in s:
        return "C"
    if "research" in s:
        return "C"
    if "low" in s:
        return "D"
    if s.strip() in {"a", "b", "c", "d"}:
        return s.strip().upper()
    return None


_MISSION_KEYWORDS = [
    ("Call Today", ("call today", "call now", "call the")),
    ("Send Text", ("text", "sms")),
    ("Send Email", ("email",)),
    ("Research First", ("research",)),
    ("Visit Property", ("visit", "site visit", "walk")),
    ("Prepare Estimate", ("estimate", "quote", "bid")),
    ("Ask for Referral", ("referral", "intro", "introduction")),
    ("Follow Up", ("follow up", "follow-up", "check in", "check-in")),
    ("Wait", ("wait", "not assigned", "unassigned", "hold", "monitor")),
]


def _normalize_daily_mission(v: Any) -> str:
    """Map any Airtable formula output to one of the 9 mission buckets."""
    if v is None or v == "":
        return "Wait"
    s = str(v).lower()
    for bucket, keywords in _MISSION_KEYWORDS:
        if any(k in s for k in keywords):
            return bucket
    return "Wait"


def _strip_emoji_prefix(v: Any) -> Any:
    """For display, strip a leading emoji+space if present."""
    if not isinstance(v, str):
        return v
    parts = v.split(" ", 1)
    if len(parts) == 2 and not parts[0].isascii():
        return parts[1].strip()
    return v


class AirtableOpportunityService:
    backend_name = "airtable"

    def __init__(self, api_key: str, base_id: str, table_name: str, cache_ttl: float = 45.0):
        self._api_key = api_key
        self._api = make_api(api_key)
        self._base_id = base_id
        self._table_name = table_name
        self._table = self._api.table(base_id, table_name)
        self._cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._refresh_gate = threading.Lock()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._last_refresh: float = 0.0
        self._refresh_started: float = 0.0
        self._refreshing: bool = False
        self._last_error: Optional[str] = None
        self._last_error_ts: float = 0.0
        self._consecutive_failures: int = 0
        self._readonly_field_names: set = set()
        self._field_map: Dict[str, str] = {}
        self._reverse_map: Dict[str, str] = {}
        self._schema_field_names: List[str] = []
        self._table_id: Optional[str] = None
        self._duplicate_index: Dict[str, Any] = {"by_record": {}, "groups": {}}
        self._ingestion = ingestion_diagnostics.IngestionRecorder()
        self._load_schema()

    # ---------- schema ----------
    def _load_schema(self) -> None:
        """Fetch base schema and build a mapping restricted to real fields."""
        try:
            base = self._api.base(self._base_id)
            schema = base.schema()
            table = next(
                (t for t in schema.tables if t.name == self._table_name or t.id == self._table_name),
                None,
            )
            if table is None:
                raise RuntimeError(
                    f"Airtable table '{self._table_name}' not found in base '{self._base_id}'"
                )
            self._table_id = table.id

            available = {}
            for f in table.fields:
                available[f.name] = f
                if getattr(f, "type", None) in READONLY_FIELD_TYPES:
                    self._readonly_field_names.add(f.name)
            self._schema_field_names = sorted(available)

            # The user has explicitly requested certain formula/system fields
            # be treated as read-only even if the schema type didn't flag them.
            for name in EXPLICIT_READONLY:
                if name in available:
                    self._readonly_field_names.add(name)

            self._field_map = {
                airtable_name: snake
                for airtable_name, snake in KNOWN_FIELD_MAP.items()
                if airtable_name in available
            }
            self._reverse_map = {v: k for k, v in self._field_map.items()}

            missing = sorted(set(KNOWN_FIELD_MAP) - set(self._field_map))
            if missing:
                log.info("Airtable: %d expected fields not present in schema (will render as 'Not available yet'): %s",
                         len(missing), ", ".join(missing))
            log.info("Airtable: schema loaded — %d fields mapped, %d read-only",
                     len(self._field_map), len(self._readonly_field_names))
        except Exception as e:
            log.exception("Airtable: failed to load schema")
            raise

    def schema_report(self) -> Dict[str, Any]:
        return {
            "base_id": self._base_id,
            "table_name": self._table_name,
            "mapped_fields": [
                {"airtable": at, "internal": sn, "readonly": at in self._readonly_field_names}
                for at, sn in sorted(self._field_map.items())
            ],
            "unmapped_expected": sorted(
                set(KNOWN_FIELD_MAP) - set(self._field_map)
            ),
            "editable_allowlist": sorted(
                f for f in EDITABLE_FIELDS
                if f in self._field_map and f not in self._readonly_field_names
            ),
        }

    # ---------- record transform ----------
    def _record_to_opportunity(self, record: Dict[str, Any]) -> Dict[str, Any]:
        fields = record.get("fields", {}) or {}
        opp: Dict[str, Any] = {"id": record.get("id")}
        for at_name, snake in self._field_map.items():
            opp[snake] = fields.get(at_name)

        # Contact phone / Contact email are the live columns. Phone number
        # and Email are the deprecated ones and are empty on the live base.
        # Publish one phone and one email so display, send, and counts do
        # not read the empty columns. The raw Contact cells stay on
        # contact_phone / contact_email for the research write check.
        publish_opportunity_contacts(opp)

        # created_time: prefer Airtable metadata (guaranteed present) over the
        # user-visible "Created time" field which may be re-typed.
        opp["created_time"] = opp.get("created_time") or record.get("createdTime")

        # opportunity_id fallback: Airtable record id.
        opp["opportunity_id"] = opp.get("opportunity_id") or opp["id"]

        # Coerce list-typed fields
        opp["missing_information"] = _to_list(opp.get("missing_information"))
        opp["risk_flags"] = _to_list(opp.get("risk_flags"))

        # Some fields may come back as arrays from linked-record / rollup formulas
        for k in ("source", "signal_type", "project_type", "status_raw",
                  "priority_raw", "revenue_potential", "outcome",
                  "approval_status", "outreach_status", "hunt_status",
                  "enrichment_status", "reply_classification",
                  "best_contact_method", "preferred_contact_method",
                  "outreach_channel", "source_category",
                  "contact_confidence_raw"):
            if isinstance(opp.get(k), list):
                opp[k] = _first(opp[k])

        # Ensure numeric types where sensible
        for k in ("lead_score", "confidence_score", "construction_value",
                  "estimated_value", "closed_revenue", "estimated_gross_profit"):
            v = opp.get(k)
            if isinstance(v, list):
                v = _first(v)
            try:
                opp[k] = float(v) if v not in (None, "", []) else None
                if opp[k] is not None and opp[k].is_integer():
                    opp[k] = int(opp[k])
            except (TypeError, ValueError):
                opp[k] = None

        # ---- derived fields the dashboard consumes ----
        # Contact confidence rendered as a string label the UI already handles.
        opp["contact_confidence"] = _normalize_contact_confidence(opp.get("contact_confidence_raw"))
        # Evidence confidence — reuse Confidence score when present, else lead score.
        opp["evidence_confidence"] = opp.get("confidence_score") or opp.get("lead_score")

        # Priority — synthesise until Airtable starts scoring.
        opp["priority_score"] = _derive_priority_score(opp)
        opp["priority_band_raw"] = opp.get("priority_raw")
        opp["priority_band"] = _derive_priority_band(opp)

        # Daily mission — Ryan's explicit override wins; otherwise synthesise
        # from the fresh recommended action + channel hints.
        opp["daily_mission_raw"] = opp.get("recommended_action")
        _override = (opp.get("mission_override") or "").strip()
        _mission = _normalize_daily_mission(_override) if _override else _derive_daily_mission(opp)
        # A pinned "Call Today" still cannot put an address-only lead, or a
        # permit/sale lead with no consent, into a phone or text queue.
        from services.mail_door import annotate_mail_door, guard_phone_text_mission
        opp["daily_mission"] = guard_phone_text_mission(_mission, opp)
        annotate_mail_door(opp)
        opp["daily_mission_code"] = None

        # `next_best_action` legacy DTO key — mirror fresh `recommended_action`
        # so downstream consumers (Slack blocks, Intelligence page, Relationships
        # page, morning-brief helpers) keep working against fresh data. The
        # underlying Airtable "Next action" field was deprecated 2026-02-19 —
        # Ryan stopped its duplicate write and we no longer read it.
        if not opp.get("next_best_action"):
            opp["next_best_action"] = opp.get("recommended_action")
        opp["recommended_action_code"] = None

        # Dashboard pipeline status — collapse Leads workflow onto the 9 stages.
        opp["status"] = _derive_status(opp)
        if isinstance(opp["status"], str):
            opp["status_raw_display"] = _strip_emoji_prefix(opp["status"])
            opp["status"] = _strip_emoji_prefix(opp["status"])

        # Referral prompt window — after a lead hits Won we wait 5 days
        # before nudging the operator to ask for a referral (long enough
        # for the customer to see the work; short enough that the memory
        # is fresh). "Won at" is inferred from the most recent timestamp
        # Claude / Make could plausibly have touched when flipping the
        # won flag: last_classified_at → date_replied → message_sent_date
        # → created_time. All are already governed fields on the DTO.
        if opp.get("status") == "Won":
            won_at = (
                opp.get("last_classified_at")
                or opp.get("date_replied")
                or opp.get("message_sent_date")
                or opp.get("created_time")
            )
            days = _days_on_table(won_at)  # reuses the whole-days helper
            opp["days_since_won"] = days
            opp["referral_prompt_ready"] = bool(days is not None and days >= 5)
            opp["referral_won_at"] = won_at
        else:
            opp["days_since_won"] = None
            opp["referral_prompt_ready"] = False
            opp["referral_won_at"] = None

        # Legacy "Ryans decision" field maps to Hunt status.
        opp["ryans_decision"] = opp.get("hunt_status")

        # Fit / momentum / reachability — derived qualitative labels the UI shows.
        rev = (opp.get("revenue_potential") or "").lower() if isinstance(opp.get("revenue_potential"), str) else ""
        if "high" in rev:
            opp["opportunity_fit"] = "Strong"
        elif "medium" in rev or "med" in rev:
            opp["opportunity_fit"] = "Moderate"
        elif "low" in rev:
            opp["opportunity_fit"] = "Weak"
        else:
            opp["opportunity_fit"] = None

        opp["momentum"] = "High" if opp.get("flag_recent_activity") else (
            "Stalled" if opp.get("flag_won") or opp.get("outcome") else "Normal"
        )

        # Lane classification (market_capture / partner / non_permit)
        opp["lane"] = _derive_lane(opp)
        opp["lane_label"] = LANE_LABELS.get(opp["lane"], opp["lane"])

        if resolved_phone(opp) or resolved_email(opp):
            opp["reachability"] = "Direct"
        elif opp.get("company") or opp.get("website"):
            opp["reachability"] = "Indirect"
        else:
            opp["reachability"] = "Unknown"

        # Ensure every downstream key exists so the frontend never crashes on
        # missing schema fields.
        for snake in set(KNOWN_FIELD_MAP.values()):
            opp.setdefault(snake, None)
        for extra in ("priority_score", "priority_band", "daily_mission",
                      "status", "ryans_decision", "opportunity_fit",
                      "momentum", "reachability", "contact_confidence",
                      "evidence_confidence", "recommended_action_code",
                      "daily_mission_code"):
            opp.setdefault(extra, None)

        # Synthetic activity timeline (real timestamps only, no invented events)
        opp["activity_timeline"] = self._synthesize_activity(opp)
        # Days on table — how long the record has lived in the queue.
        opp["days_on_table"] = _days_on_table(opp.get("created_time"))
        # Homeowner vs business, and the Do Not Call reminder. Derived
        # from the contact-source line research writes. Not a dialer.
        from services.contact_research import annotate_contact_flags
        from services.enrichment_attempts import annotate_enrichment_attempts
        annotate_contact_flags(opp)
        annotate_enrichment_attempts(opp)
        return opp

    def _synthesize_activity(self, opp: Dict[str, Any]) -> List[Dict[str, Any]]:
        timeline: List[Dict[str, Any]] = []
        if opp.get("created_time"):
            src = opp.get("source") or "signal"
            timeline.append({
                "type": "discovered",
                "note": f"Discovered via {src}",
                "timestamp": opp["created_time"],
            })
        if opp.get("validated_at"):
            timeline.append({
                "type": "analysis",
                "note": "Lead validated",
                "timestamp": opp["validated_at"],
            })
        if opp.get("message_generated_at"):
            timeline.append({
                "type": "message",
                "note": "AI drafted outbound message",
                "timestamp": opp["message_generated_at"],
            })
        if opp.get("message_sent_date"):
            timeline.append({
                "type": "outreach",
                "note": "Outreach sent",
                "timestamp": opp["message_sent_date"],
            })
        if opp.get("date_replied"):
            timeline.append({
                "type": "reply",
                "note": opp.get("reply_summary") or "Reply received",
                "timestamp": opp["date_replied"],
            })
        if opp.get("last_reviewed") and opp.get("status") and opp["status"] != "New":
            timeline.append({
                "type": "status_change",
                "note": f"Current status: {opp['status']}",
                "timestamp": opp["last_reviewed"],
            })
        # Ryan's journal — one "ISO_TIMESTAMP | type | note" entry per line.
        # Malformed lines are skipped, never fatal. Enrichment attempts are
        # stored as JSON on that line and shown as a sentence here.
        from services.enrichment_attempts import ATTEMPT_TYPE, describe_attempt_note
        for line in (opp.get("activity_log_raw") or "").splitlines():
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            ts, type_, note = (p.strip() for p in parts)
            if not ts:
                continue
            if type_ == ATTEMPT_TYPE:
                note = describe_attempt_note(note)
            timeline.append({"type": type_ or "note", "note": note, "timestamp": ts})
        # newest first
        timeline.sort(key=lambda x: x.get("timestamp") or "", reverse=True)
        return timeline

    # ---------- cache ----------
    RETRY_DELAYS = [0.0, 1.0, 2.5]  # up to 3 attempts, ~3.5s worst case

    def _refresh_cache(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_refresh) < self._cache_ttl and self._cache:
            return
        # This reader's gate: if a refresh is running, serve the stale cache
        # when there is one, else wait. The download itself is shared with
        # the leads reader so the two cannot page the table in parallel.
        have_stale = bool(self._cache)
        if not self._refresh_gate.acquire(blocking=force or not have_stale):
            return
        try:
            if not force and (time.time() - self._last_refresh) < self._cache_ttl and self._cache:
                return  # another thread refreshed while we waited
            self._refresh_cache_locked(now, force)
        finally:
            self._refresh_gate.release()

    def _refresh_cache_locked(self, now: float, force: bool = False) -> None:
        with self._lock:
            self._refreshing = True
            self._refresh_started = now

        last_exc: Optional[BaseException] = None
        for attempt, delay in enumerate(self.RETRY_DELAYS, start=1):
            if delay:
                time.sleep(delay)
            try:
                records = fetch_all(
                    key_for_reader(self, self._table),
                    self._table.all,
                    ttl=self._cache_ttl,
                    force=force,
                )
                new_cache: Dict[str, Dict[str, Any]] = {}
                self._ingestion.start()
                for r in records:
                    self._ingestion.record_seen()
                    # One malformed record must not take the whole refresh down,
                    # but the loss has to be visible — see /api/diagnostics/ingestion.
                    try:
                        dto = self._record_to_opportunity(r)
                    except Exception as exc:  # noqa: BLE001
                        self._ingestion.record_failure(r.get("id"), exc)
                        continue
                    rid = dto.get("id")
                    if rid:
                        new_cache[rid] = dto
                        self._ingestion.record_projected()
                self._ingestion.finish()
                index = dedupe.annotate(list(new_cache.values()))
                with self._lock:
                    self._cache = new_cache
                    self._duplicate_index = index
                    self._last_refresh = time.time()
                    self._refreshing = False
                    self._last_error = None
                    self._last_error_ts = 0.0
                    self._consecutive_failures = 0
                if attempt > 1:
                    log.info("Airtable: refresh recovered on attempt %d", attempt)
                return
            except Exception as e:  # noqa: BLE001
                last_exc = e
                log.warning("Airtable: refresh attempt %d/%d failed: %s",
                            attempt, len(self.RETRY_DELAYS), e)

        # All attempts failed — mark state and either serve stale or raise.
        with self._lock:
            self._refreshing = False
            self._consecutive_failures += 1
            self._last_error = (str(last_exc) or last_exc.__class__.__name__)[:240]
            self._last_error_ts = time.time()
            have_cache = bool(self._cache)
        log.error("Airtable: refresh failed after %d attempts (%d consecutive): %s",
                  len(self.RETRY_DELAYS), self._consecutive_failures, last_exc)
        if have_cache:
            # Serve stale data rather than break the UI.
            return
        if last_exc is not None:
            raise last_exc

    def _refresh_one(self, opp_id: str) -> None:
        """Re-fetch a single record and update just its cache entry.

        Used after writes: one cheap record fetch instead of a full table
        re-scan. Formulas are recomputed server-side on read, so a single
        GET still picks up formula changes from the write.
        """
        try:
            record = self._table.get(opp_id)
        except Exception as e:  # noqa: BLE001
            log.warning("Airtable: single-record refresh failed for %s: %s", opp_id, e)
            return
        try:
            dto = self._record_to_opportunity(record)
        except Exception as exc:  # noqa: BLE001
            log.warning("Airtable: single-record refresh could not project %s: %s", opp_id, exc)
            return
        rid = dto.get("id")
        if not rid:
            return
        with self._lock:
            self._cache[rid] = dto
            # Keep the duplicate index consistent with the updated record.
            try:
                self._duplicate_index = dedupe.annotate(list(self._cache.values()))
            except Exception:  # noqa: BLE001
                log.warning("Airtable: dedupe re-annotation failed after single refresh")

    def cache_status(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            last = self._last_refresh
            refreshing = self._refreshing
            count = len(self._cache)
            last_error = self._last_error
            last_error_ts = self._last_error_ts
            failures = self._consecutive_failures
        age = (now - last) if last else None
        stale = age is None or age > self._cache_ttl
        return {
            "backend": self.backend_name,
            "count": count,
            "last_refresh": datetime.fromtimestamp(last, tz=timezone.utc).isoformat() if last else None,
            "age_seconds": age,
            "ttl_seconds": self._cache_ttl,
            "next_refresh_in": max(0.0, self._cache_ttl - age) if age is not None else 0.0,
            "is_stale": stale,
            "is_refreshing": refreshing,
            "last_error": last_error,
            "last_error_at": datetime.fromtimestamp(last_error_ts, tz=timezone.utc).isoformat() if last_error_ts else None,
            "consecutive_failures": failures,
        }

    def force_refresh(self) -> Dict[str, Any]:
        try:
            self._refresh_cache(force=True)
        except Exception:
            # cache_status() will already reflect the error state.
            pass
        return self.cache_status()

    def _all_cached(self) -> List[Dict[str, Any]]:
        self._refresh_cache()
        with self._lock:
            return [deepcopy(v) for v in self._cache.values()]

    # ---------- reads ----------
    def count(self) -> int:
        return len(self._all_cached())

    def all(self) -> List[Dict[str, Any]]:
        return self._all_cached()

    def get(self, opp_id: str) -> Optional[Dict[str, Any]]:
        self._refresh_cache()
        with self._lock:
            cached = self._cache.get(opp_id)
            if cached:
                return deepcopy(cached)
        # not in cache, try single-record fetch
        try:
            rec = self._table.get(opp_id)
        except Exception:
            return None
        if not rec:
            return None
        dto = self._record_to_opportunity(rec)
        with self._lock:
            self._cache[dto["id"]] = dto
        return deepcopy(dto)

    def list(self, source=None, status=None, priority_band=None,
             daily_mission=None, project_type=None, min_score=None,
             q=None, lane=None, sort=None, view=None) -> List[Dict[str, Any]]:
        results = self._all_cached()
        if source:
            results = [o for o in results if o.get("source") == source]
        if status:
            results = [o for o in results if o.get("status") == status]
        if priority_band:
            results = [o for o in results if o.get("priority_band") == priority_band]
        if daily_mission:
            results = [o for o in results if o.get("daily_mission") == daily_mission]
        if project_type:
            results = [o for o in results if o.get("project_type") == project_type]
        if lane:
            results = [o for o in results if o.get("lane") == lane]
        if min_score is not None:
            # Only filter records that HAVE a score; unscored are dropped when
            # a min-score threshold is set (we can't compare "Needs scoring").
            results = [o for o in results
                       if isinstance(o.get("priority_score"), (int, float))
                       and o["priority_score"] >= float(min_score)]
        if q:
            ql = q.lower()
            def match(o):
                blob = " ".join([
                    str(o.get("name", "")),
                    str(o.get("opportunity_id", "")),
                    str(o.get("project_address", "")),
                    str(o.get("decision_maker", "")),
                    str(o.get("permit_number", "")),
                    str(o.get("project_type", "")),
                ]).lower()
                return ql in blob
            results = [o for o in results if match(o)]
        # Saved-view chip filters — strict read of governed fields only.
        # Each view maps to an exact governed-field predicate. Never invents
        # data; unclassified records are excluded from every view.
        if view:
            results = _apply_view(results, view)
        # `recently-added` implies a created-time sort regardless of `sort`.
        if view == "recently-added":
            results = sorted(results,
                             key=lambda o: o.get("created_time") or "",
                             reverse=True)
            return results
        return sort_opportunities(results, mode=sort or "lead_score")

    def top(self, limit: int = 10) -> List[Dict[str, Any]]:
        active = [o for o in self._all_cached() if o.get("status") not in CLOSED_STATUSES]
        return sort_opportunities(active, mode="lead_score")[:limit]

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        return aggregations.recent(self._all_cached(), limit=limit)

    def summary(self) -> Dict[str, Any]:
        return aggregations.summary(self._all_cached())

    def group_by_mission(self) -> Dict[str, List[Dict[str, Any]]]:
        groups: Dict[str, List[Dict[str, Any]]] = {m: [] for m in ACTIONABLE_MISSIONS}
        for o in self._all_cached():
            if o.get("status") in CLOSED_STATUSES:
                continue
            mission = o.get("daily_mission")
            if mission in groups:
                groups[mission].append(o)
        for m in groups:
            groups[m] = sort_opportunities(groups[m], mode="lead_score")
        return groups

    def pipeline_counts(self) -> List[Dict[str, Any]]:
        return aggregations.pipeline_counts(self._all_cached())

    # ---------- duplicates & diagnostics ----------
    def duplicates_report(self) -> Dict[str, Any]:
        self._refresh_cache()
        with self._lock:
            index = deepcopy(self._duplicate_index)
        return dedupe.duplicate_report(index)

    def ingestion_report(self) -> Dict[str, Any]:
        records = self._all_cached()
        with self._lock:
            index = deepcopy(self._duplicate_index)
        return ingestion_diagnostics.build_report(
            records=records,
            field_map=self._field_map,
            known_field_map=KNOWN_FIELD_MAP,
            schema_field_names=self._schema_field_names,
            pipeline_report=self._ingestion.report(),
            duplicates=dedupe.duplicate_report(index),
        )

    # ---------- writes (whitelist) ----------
    def _writable_airtable_fields(self, updates_by_snake: Dict[str, Any]) -> Dict[str, Any]:
        """Filter snake_case updates down to Airtable fields we're allowed to write."""
        allowed: Dict[str, Any] = {}
        rejected: List[str] = []
        for snake, val in updates_by_snake.items():
            at_name = WRITE_ALIAS.get(snake) or self._reverse_map.get(snake)
            if not at_name:
                rejected.append(snake)
                continue
            if at_name not in EDITABLE_FIELDS:
                rejected.append(snake)
                continue
            if at_name in self._readonly_field_names:
                rejected.append(snake)
                continue
            allowed[at_name] = val
        if rejected:
            log.info("Airtable: ignoring non-editable fields: %s", rejected)
        return allowed

    def update_fields(self, opp_id: str, updates_by_snake: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = self._writable_airtable_fields(updates_by_snake)
        if not allowed:
            return self.get(opp_id)
        # Coerce empty strings to None so the caller can CLEAR a date / select
        # field instead of Airtable rejecting the empty value.
        allowed = {k: (None if v == "" else v) for k, v in allowed.items()}
        try:
            # typecast=True lets Airtable auto-add new single-select options when
            # the PAT is base-editor. Falls back to normal 422 otherwise.
            self._table.update(opp_id, allowed, typecast=True)
            invalidate_reader(self, self._table)
        except Exception as e:
            log.exception("Airtable: update failed for %s", opp_id)
            status = 422
            detail = str(e)
            resp = getattr(e, "response", None)
            if resp is not None:
                status = getattr(resp, "status_code", status) or status
                try:
                    body = resp.json()
                    if isinstance(body, dict) and "error" in body:
                        err = body["error"]
                        if isinstance(err, dict):
                            detail = err.get("message") or err.get("type") or detail
                        else:
                            detail = str(err)
                except Exception:
                    pass
            raise AirtableWriteError(detail, status_code=status) from e
        # Refresh just this record so subsequent reads pick up formula
        # recomputation — one cheap fetch instead of a full table re-scan.
        self._refresh_one(opp_id)
        return self.get(opp_id)

    def update_status(self, opp_id: str, status: str) -> Optional[Dict[str, Any]]:
        return self.update_fields(opp_id, {"status": status})

    def _require_custom_field(self, snake: str, at_name: str, description: str) -> None:
        """Check a CUSTOM_WRITABLE_FIELDS column exists and is mapped.

        Raises AirtableWriteError with a human-actionable message when the
        field is missing — the app never creates it, and the caller must
        never silently pretend to save.
        """
        if snake not in self._reverse_map:
            raise AirtableWriteError(
                f"The '{at_name}' field ({description}) doesn't exist in the Airtable "
                f"Leads table. GEAUXleads never creates Airtable fields — add a field "
                f"named '{at_name}' in Airtable, then try again.",
                status_code=422,
            )

    def update_mission(self, opp_id: str, mission: str) -> Optional[Dict[str, Any]]:
        # Persisted to the "Mission Override" column — it wins over the
        # derived mission on read. An empty value clears the override.
        self._require_custom_field("mission_override", "Mission Override",
                                   "single-line text")
        return self.update_fields(opp_id, {"mission_override": mission})

    def add_activity(self, opp_id: str, type_: str, note: Optional[str]) -> Optional[Dict[str, Any]]:
        # Appended to the "Activity Log" long-text column as
        # "ISO_TIMESTAMP | type | note" and rendered into the timeline on read.
        self._require_custom_field("activity_log_raw", "Activity Log", "long text")
        try:
            record = self._table.get(opp_id)
            fields = record.get("fields", {}) if isinstance(record, dict) else {}
            current = (fields.get("Activity Log") or "").strip()
        except Exception as e:  # noqa: BLE001
            log.warning("Airtable: could not read Activity Log for %s: %s", opp_id, e)
            current = ""
        clean_type = (type_ or "note").replace("|", "/").replace("\r", " ").replace("\n", " ").strip() or "note"
        clean_note = " ".join((note or "").splitlines()).strip()
        entry = f"{datetime.now(timezone.utc).isoformat()} | {clean_type} | {clean_note}"
        new_log = f"{current}\n{entry}" if current else entry
        return self.update_fields(opp_id, {"activity_log": new_log})


_last_build_error: Optional[str] = None


def get_last_build_error() -> Optional[str]:
    """Return the last Airtable-init exception message so /api/config can
    surface it (e.g. '401 Unauthorized', 'table not found'). None until an
    init has been attempted or if the last init succeeded."""
    return _last_build_error


def build_airtable_service_from_env() -> Optional[AirtableOpportunityService]:
    global _last_build_error
    api_key = os.environ.get("AIRTABLE_API_KEY")
    base_id = os.environ.get("AIRTABLE_BASE_ID")
    table = os.environ.get("AIRTABLE_OPPORTUNITIES_TABLE")
    enabled = os.environ.get("AIRTABLE_ENABLED", "").lower() == "true"
    if not (enabled and api_key and base_id and table):
        _last_build_error = None
        return None
    try:
        svc = AirtableOpportunityService(api_key, base_id, table)
        _last_build_error = None
        return svc
    except Exception as e:  # noqa: BLE001
        log.exception("Airtable: initialization failed — falling back to sample data")
        msg = str(e)
        # Trim to the useful signal without leaking the PAT.
        if "401" in msg or "Unauthorized" in msg:
            _last_build_error = (
                "401 Unauthorized — Airtable PAT is invalid or revoked. "
                "Rotate the token in Airtable → Developer Hub → Personal "
                "access tokens, then update AIRTABLE_API_KEY."
            )
        elif "403" in msg:
            _last_build_error = (
                "403 Forbidden — PAT lacks required scopes. Needs "
                "data.records:read, data.records:write, schema.bases:read "
                "and access to the Bloodhound base."
            )
        elif "404" in msg or "NOT_FOUND" in msg:
            _last_build_error = (
                "404 Not Found — AIRTABLE_BASE_ID or AIRTABLE_OPPORTUNITIES_TABLE "
                "does not match a base/table this PAT can see."
            )
        else:
            _last_build_error = f"{type(e).__name__}: {msg[:220]}"
        return None
