"""Rank New Orleans permits and City Planning cases for this trade.

No network and no Airtable. The Shirtless Handyman's lane is interior wet
work and finishes: microcement showers, tub-to-shower conversions, Venetian
plaster, and the renovations those sit inside. A missing phone is not a
reason to drop a lead. A roof, a gas test, or a feed from the wrong city is.

Party is separate from fit. A named contractor of record is a B2B sub
pitch. An owner-builder is a mail or door-card lead. Neither one is a
cold text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, List, Optional

MIN_SCORE = 40
PARTY_CONTRACTOR = "contractor_of_record"
PARTY_OWNER = "owner_builder"
PARTY_PLANNING = "city_planning"
PARTY_UNKNOWN = "unknown"

PARTY_LABEL = {
    PARTY_CONTRACTOR: "Contractor of record",
    PARTY_OWNER: "Owner-builder",
    PARTY_PLANNING: "City Planning",
}
PARTY_NOTE = {
    PARTY_CONTRACTOR: "B2B. Email the contractor of record. Do not cold-text the homeowner.",
    PARTY_OWNER: "Owner-builder. Mail or a door card. Do not cold-text.",
    PARTY_PLANNING: "Early City Planning case. Research it before any outreach. Do not cold-text.",
}
_PARTY_MARKER = {
    "contractor-of-record": PARTY_CONTRACTOR,
    "owner-builder": PARTY_OWNER,
    "city-planning": PARTY_PLANNING,
}
_MARKER_RE = re.compile(
    r"party:\s*(contractor-of-record|owner-builder|city-planning)\b",
    re.IGNORECASE,
)

RENO_CODES = {"RENO", "RNVN", "RNVS"}
DEMO_CODES = {"DEMI"}
# Trade permits stay only when the description itself is our work.
TRADE_CODES = {
    "FGAS", "HVAC", "ELEC", "ELE", "ELEC1", "ROOF", "RERF", "SOLR", "SOLA",
    "FENC", "DEMO", "MECH", "PLMB", "CPLM", "GAS", "SIGN", "POOL", "SERV",
}

_BUSINESS = re.compile(
    r"\b(?:llc|l\.l\.c\.?|inc|incorporated|corp|corporation|company|ltd|limited|"
    r"holdings|enterprises|partners|partnership|properties|property|realty|"
    r"realtors|homes|construction|contracting|contractors|contractor|builders|"
    r"builder|restoration|investments|investment|capital|funding|ventures|"
    r"management|group|trust)\b",
    re.IGNORECASE,
)
_OWNER_BUILDER = re.compile(
    r"\b(?:owner[\s/-]*builders?|homeowners?|owner occupants?|self|myself)\b"
    r"|^(?:n/?a|na|none|null|unknown|tbd|owner)$",
    re.IGNORECASE,
)
_EXTERIOR = re.compile(
    r"\b(?:roof|roofing|roofs|siding|fence|fencing|gutter|gutters|driveway|awning|"
    r"solar|tuckpoint(?:ing)?|facade|parapet|flashing|tpo|modbit|shingles?)\b"
    r"|\bexterior\s+paint\b|\bwindow\s+replacement\b|\bnew\s+windows\b",
    re.IGNORECASE,
)
# Structure and outside work that is never a surface job, even on a RENO permit.
_STRUCTURE = re.compile(
    r"\b(?:foundation|shoring|leveling|levelling|elevat(?:e|ed|ing|ion)|underpinning|"
    r"shutters?|guard\s*rails?|hand\s*rails?|decks?|patios?|porch(?:es)?|galler(?:y|ies)|"
    r"masonry|site\s+wall|retaining\s+wall|sewer|planters?|antennas?|t-mobile|verizon|"
    r"cell\s+site|wireless\s+facility|change\s+of\s+address)\b",
    re.IGNORECASE,
)
# Commercial uses Ryan passes on. Bathroom words do not rescue these.
_COMMERCIAL = re.compile(
    r"\b(?:restaurants?|caf(?:e|\u00e9)s?|coffee\s+shops?|bar\s+(?:top|equipment|area)|"
    r"hotel|guest\s+rooms?|lobby|office\s+(?:space|use|building|suite)|business\s+center|"
    r"fedex|dental|medical|clinic|hospital|cath\s+lab|school|classrooms?|convention\s+center|"
    r"retail|tenant\s+(?:build[-\s]?out|space|improvements?)|white\s+box|warehouse|church|"
    r"elderly|assisted\s+living|nursing\s+home|locker\s+rooms?|health\s+club|gym)\b",
    re.IGNORECASE,
)
# Words that only count rooms or name a vent. "3 bed 2 bath" is not a bathroom job.
_ROOM_COUNT = re.compile(
    r"\b\d+(?:\.\d+)?\s*-?\s*bed(?:room)?s?\b(?:[^.;]{0,40}?\b\d+(?:\.\d+)?\s*-?\s*(?:full\s+)?bath(?:room)?s?\b)?"
    r"|\bbed\s*/\s*bath\b"
    r"|\b(?:bath(?:room)?|dryer)\s+(?:exhaust|vent|fan)s?\b",
    re.IGNORECASE,
)
# Storeys and outside decking are not floor work ("second floor renovation").
_NOT_FLOOR_WORK = re.compile(
    r"\b(?:first|1st|second|secon|2nd|third|3rd|fourth|4th|fifth|5th|ground|upper|lower|"
    r"top|main|each|every|all|guest\s+room)\s+floors?\b"
    r"|\bfloors?\s+\d+(?:\s*-\s*\d+)?\b"
    r"|\bnew\s+floor\s+must\b"
    r"|\b(?:balcony|deck|porch|gallery|exterior)\b[^.;]{0,30}\bflooring\b"
    r"|\bflooring\b[^.;]{0,20}\b(?:balcony|deck|porch|gallery)\b"
    r"|\bpressure[-\s]treated\b[^.;]{0,40}\bflooring\b",
    re.IGNORECASE,
)
_OUTDOOR = re.compile(r"\b(?:balcony|balconies|decks?|porch(?:es)?|galler(?:y|ies))\b", re.I)
_INDOOR = re.compile(r"\b(?:interior|drywall|sheetrock|kitchens?)\b", re.I)
# Big complexes keep their own maintenance crews. Not a lead.
_UNITS = re.compile(r"\b(\d{2,4})\s*-?\s*(?:units?|apartments)\b", re.IGNORECASE)
LARGE_COMPLEX_UNITS = 20
# Plaster that is being torn out or patched is not a plaster finish.
_PLASTER_OUT = re.compile(
    r"\b(?:remov\w*|demo\w*|dispos\w*|patch\w*|repair\w*|tear\w*|strip\w*)\b"
    r"(?:\W+\w+){0,4}?\W+plaster\b"
    r"|\bplaster\s*(?:/|and|or|&)\s*(?:sheetrock|drywall|lath)\b"
    r"|\b(?:sheetrock|drywall)\s*(?:/|and|or|&)\s*plaster\b",
    re.IGNORECASE,
)
# Floors and countertops: overlay work Ryan does inside a renovation.
_FLOORS = re.compile(
    r"\bflooring\b|\bfloors?\s+(?:refinish\w*|renovation|replacement|resurfac\w*)"
    r"|\brefinish\w*\b[^.;]{0,30}\bfloors?\b|\bcounter\s*tops?\b"
    # A bathroom is never required: a kitchen redo or a feature wall is a surface to coat.
    r"|\bkitchens?\b[^.;]{0,20}\b(?:remodel\w*|renovat\w*|upgrade\w*|redo\w*)"
    r"|\b(?:remodel\w*|renovat\w*|upgrade\w*)\b[^.;]{0,30}\bkitchens?\b"
    r"|\bback\s*splash(?:es)?\b|\bfireplace\s+surround\b|\baccent\s+walls?\b"
    r"|\b(?:install\w*|replac\w*|new|tile|wood|laminate|vinyl|lvp)\s+(?:and\s+\w+\s+)?floors\b"
    r"|(?:,|\band)\s*floors\s*(?:,|\band\b)|\bcounters\b",
    re.IGNORECASE,
)
# A trade permit (plumbing, electrical...) counts only when it is a remodel.
_REMODEL = re.compile(
    r"\b(?:remodel\w*|renovat\w*|conver(?:t|ts|ted|ting|sion)|updat\w*|redo\w*|gut(?:ted|ting)?|additions?)\b",
    re.IGNORECASE,
)
_WET = re.compile(
    r"\b(?:showers?|bathrooms?|baths?|tubs?|wet\s*rooms?|plaster|microcement|"
    r"tadelakt|venetian|marmorino)\b",
    re.IGNORECASE,
)
_SHOWER = re.compile(r"\b(?:showers?|wet\s*rooms?)\b", re.I)
_TUB = re.compile(r"\btubs?\b", re.I)
_PLASTER = re.compile(r"\b(?:plaster|microcement|tadelakt|venetian|marmorino)\b", re.I)
_WATERPROOF = re.compile(r"\b(?:waterproof(?:ing)?|backer\s*boards?)\b", re.I)
_NO_INTERIOR = re.compile(r"\bno\s+interior\b", re.I)
_HOTEL = re.compile(
    r"\b(?:permit a hotel|conversion to (?:a )?hotel|hotel renovation|boutique hotel)\b",
    re.IGNORECASE,
)
_REJECT = re.compile(
    r"\b(?:taco\s+bell|drive[-\s]?through|billboards?|cell\s+towers?|"
    r"telecommunications?|dollar\s+general|gas\s+station)\b",
    re.IGNORECASE,
)
_HISTORIC = re.compile(r"\b(?:historic|adaptive\s+reuse|hdlc)\b", re.I)
_RESIDENTIAL = re.compile(
    r"\b(?:residential|dwellings?|apartments?|multi[-\s]?family|townhomes?|"
    r"townhouses?|single[-\s]?family|addition)\b",
    re.IGNORECASE,
)
_PLACES = (
    "algiers point", "garden district", "lower garden district", "irish channel",
    "marigny", "bywater", "audubon", "freret", "lakeview", "lakewood",
    "mid-city", "mid city", "warehouse district", "french quarter", "treme",
    "tremé", "bayou st. john", "uptown", "carrollton", "esplanade",
)

OPPORTUNITY_TYPES = {
    "bathroom_remodel_tub_to_shower",
    "Decorative finish",
    "Shower",
    "Bathroom",
    "Commercial renovation - restrooms/interior",
    "historic interior renovation",
    "kitchen and bathroom renovation",
    "Whole-home Renovation",
    "interior renovation",
}


@dataclass
class Fit:
    keep: bool
    score: int
    reasons: List[str] = field(default_factory=list)
    party: str = PARTY_UNKNOWN
    opportunity_type: str = "interior renovation"
    service_fit: str = "none"
    out_of_lane: bool = False
    record_id: str = ""
    dedupe_key: str = ""


def _clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        value = ", ".join(str(item) for item in value if item)
    return re.sub(r"\s+", " ", str(value)).strip()


def _soften(value: str) -> str:
    return re.sub(r"[_-]+", " ", value or "")


def looks_like_business(value: Any) -> bool:
    text = _clean(value)
    return bool(text and _BUSINESS.search(text))


def person_first_name(value: Any) -> str:
    """A first name to greet someone by, or "" when there isn't a safe one.

    "Maumus Gunn LLC" is a company, so it gets no first name: "Hey Maumus"
    reads like a robot to a builder. Parenthetical notes are dropped first.
    """
    text = _clean(value)
    text = re.sub(r"\(.*?\)", " ", text)
    text = re.split(r"\s+[/\u2014\u2013-]\s+|\s*/\s*", text)[0].strip()
    if not text or looks_like_business(text):
        return ""
    first = text.split(" ")[0].strip(",.")
    if first.isalpha() and 1 < len(first) <= 20:
        return first.capitalize()
    return ""


def scope_verdict(description: Any) -> Optional[str]:
    """Why a permit description is not one of Ryan's jobs, or None when it is.

    The same lead rules the permit scorer uses (Dec 20, 2026), applied to a
    lead that is already in Airtable. Used by the outreach gate so no bot can
    email a new build, a deck or a structural job just because it was promoted.
    """
    text = _clean(description)
    if not text:
        return None
    fit = score_candidate({"record_id": "send-check", "description": text})
    if fit.out_of_lane:
        return fit.reasons[0] if fit.reasons else "Not one of Ryan's jobs."
    return None


def _same_name(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
    a, b = norm(left), norm(right)
    return bool(a and b and a == b)


def classify_party(contractor: Any, owner: Any = None, *, blank_is_owner: bool = False) -> str:
    """Contractor of record, owner-builder, or unknown.

    A blank contractor is an owner-builder only while scoring a permit that
    has an owner (`blank_is_owner`). Stored leads often have an owner from
    research and no contractor cell; that is not an owner-builder.
    """
    name = _clean(contractor)
    if not name or _OWNER_BUILDER.search(name):
        if name and _OWNER_BUILDER.search(name):
            return PARTY_OWNER
        if blank_is_owner and _clean(owner):
            return PARTY_OWNER
        return PARTY_UNKNOWN
    owner_name = _clean(owner)
    if owner_name and _same_name(name, owner_name) and not looks_like_business(owner_name):
        return PARTY_OWNER
    return PARTY_CONTRACTOR


def party_of(record: Dict[str, Any]) -> str:
    """Explicit Party line wins. Otherwise read the contractor field, not the company."""
    if not record:
        return PARTY_UNKNOWN
    marked = record.get("party_kind")
    if marked in (PARTY_CONTRACTOR, PARTY_OWNER, PARTY_PLANNING):
        return marked
    blob = " ".join(
        _clean(record.get(key))
        for key in ("notes", "evidence_summary", "public_contact_evidence", "why_matters")
    )
    found = _MARKER_RE.search(blob)
    if found:
        return _PARTY_MARKER[found.group(1).lower()]
    if record.get("source_kind") == "cpc":
        return PARTY_PLANNING
    return classify_party(record.get("contractor"), record.get("owner"), blank_is_owner=False)


def _parse_date(value: Any) -> Optional[date]:
    text = _clean(value)
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _as_of(today: Optional[date]) -> date:
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    return date.today()


def _scope(candidate: Dict[str, Any]) -> str:
    parts = [
        candidate.get("description"),
        candidate.get("type_name"),
        candidate.get("case_type"),
        candidate.get("land_use"),
        candidate.get("zoning"),
        candidate.get("subdivision"),
        candidate.get("address"),
    ]
    return _soften(" ".join(_clean(part) for part in parts if _clean(part)))


def trade_scope(text: str) -> str:
    """The scope with room counts, vents and plaster tear-out taken out.

    What is left is what the trade words are matched against.
    """
    text = _ROOM_COUNT.sub(" ", text or "")
    text = _NOT_FLOOR_WORK.sub(" ", text)
    return _PLASTER_OUT.sub(" ", text)


def large_complex(text: str) -> bool:
    return any(int(found) >= LARGE_COMPLEX_UNITS for found in _UNITS.findall(text or ""))


def _opportunity_type(scope: str, source_kind: str) -> str:
    low = scope.lower()
    if _TUB.search(scope) and _SHOWER.search(scope):
        return "bathroom_remodel_tub_to_shower"
    if _PLASTER.search(scope):
        return "Decorative finish"
    if _SHOWER.search(scope):
        return "Shower"
    if re.search(r"\bbath(?:room|s)?\b", low):
        return "Bathroom"
    if source_kind == "cpc" and _HOTEL.search(scope):
        return "Commercial renovation - restrooms/interior"
    if _HISTORIC.search(scope):
        return "historic interior renovation"
    if "kitchen" in low and "bath" in low:
        return "kitchen and bathroom renovation"
    if re.search(r"\b(?:whole|gut)\b", low):
        return "Whole-home Renovation"
    return "interior renovation"


def _drop(candidate: Dict[str, Any], reason: str) -> Fit:
    record_id = _clean(candidate.get("record_id"))
    kind = candidate.get("source_kind") or "permit"
    return Fit(
        keep=False,
        score=0,
        reasons=[reason],
        party=PARTY_PLANNING if kind == "cpc" else classify_party(
            candidate.get("contractor"), candidate.get("owner")
        ),
        service_fit="none",
        out_of_lane=True,
        record_id=record_id,
        dedupe_key=f"nola-{kind}:{record_id.upper()}" if record_id else "",
    )


def _service_fit(score: int, wet: bool, hotel: bool) -> str:
    if score >= 60 or wet or hotel:
        return "high"
    if score >= MIN_SCORE:
        return "medium"
    return "low"


def score_candidate(candidate: Dict[str, Any], *, today: Optional[date] = None) -> Fit:
    """Fit for one normalized permit or City Planning case. Does not write."""
    if not candidate:
        return _drop({}, "Empty record.")
    if candidate.get("rejected_feed"):
        return _drop(candidate, "This feed is not an Orleans Parish permit source.")
    record_id = _clean(candidate.get("record_id"))
    kind = candidate.get("source_kind") or "permit"
    if not record_id:
        return _drop(candidate, "No permit or case number.")

    scope = _scope(candidate)
    work = trade_scope(scope)
    code = _clean(candidate.get("code")).upper()
    type_name = _clean(candidate.get("type_name"))
    reasons: List[str] = []
    score = 0
    strong = bool(_WET.search(work))
    floors = bool(_FLOORS.search(work))
    if floors and _OUTDOOR.search(scope) and not _INDOOR.search(work):
        floors = False  # balcony or deck boards, not interior floors
    finish = bool(_PLASTER.search(work))
    hotel = bool(_HOTEL.search(scope))
    historic = bool(_HISTORIC.search(scope) or _clean(candidate.get("zoning")).upper().startswith("HU"))
    placed = any(place in scope.lower() for place in _PLACES)
    exterior = bool(scope and _EXTERIOR.search(scope) and not (strong or floors))
    # Street names ("Convention Center Blvd") must not decide the work type.
    described = _soften(" ".join(
        _clean(candidate.get(key)) for key in ("description", "type_name", "case_type", "land_use")
    ))
    structure = bool(described and _STRUCTURE.search(described) and not (strong or floors))
    no_interior = bool(_NO_INTERIOR.search(scope) and not strong)

    if _REJECT.search(scope):
        return _drop(candidate, "Fast food, sign, or utility filing. Outside the lane.")
    if no_interior:
        return _drop(candidate, "The permit says there is no interior work.")
    if exterior and not hotel:
        return _drop(candidate, "Exterior-only work. Outside the lane.")
    if kind != "cpc" and structure:
        return _drop(candidate, "Structure or outside work, not a surface job.")
    if kind != "cpc" and _COMMERCIAL.search(described) and not finish:
        return _drop(candidate, "Commercial space. Ryan passes on these.")
    if kind != "cpc" and large_complex(described):
        return _drop(candidate, "Large apartment complex with its own maintenance. Not a lead.")

    if kind == "cpc":
        residential = bool(_RESIDENTIAL.search(scope))
        if hotel:
            score += 40
            reasons.append("Hotel or hospitality case, filed before the building permit.")
        elif "adaptive reuse" in scope.lower() or (
            historic and residential and re.search(r"\b(?:renovat|addition|redevelop)", scope, re.I)
        ):
            score += 40
            reasons.append("Early historic residential project at City Planning.")
        elif residential and re.search(r"\b(?:addition|renovat)", scope, re.I):
            score += 40
            reasons.append("Early residential addition or renovation at City Planning.")
        else:
            return _drop(candidate, "City Planning case is not a hotel or a residential renovation.")
        party = PARTY_PLANNING
    else:
        renovation = code in RENO_CODES or "renovation" in type_name.lower()
        interior_demo = code in DEMO_CODES
        new_building = code in {"NEWC", "NEWN", "NEWB", "NEW"} or bool(
            re.search(r"\bnew construction of\b", scope, re.I)
        )
        if new_building and not re.search(r"\b(?:remodel|renovation|alteration)\b", scope, re.I):
            return _drop(candidate, "New building, not a remodel of an existing interior.")
        # Only the work itself qualifies a permit. A neighborhood, a contractor,
        # or an interior demo ranks a permit; it never makes one a lead.
        if code in TRADE_CODES:
            said = trade_scope(_clean(candidate.get("description")))
            qualified = (strong and bool(_REMODEL.search(said))) or bool(_SHOWER.search(said)) or finish
        else:
            qualified = strong or floors or finish
        if not qualified:
            return _drop(
                candidate,
                "No shower, bathroom, plaster finish, floor, kitchen, or countertop work named.",
            )
        if code in TRADE_CODES:
            score += 8
            reasons.append("Trade permit that names a bathroom or shower.")
        elif interior_demo:
            score += 22
            reasons.append("Interior demolition, the usual start of a gut renovation.")
        elif renovation or code in RENO_CODES:
            score += 18
            reasons.append(f"{code or 'Renovation'} permit.")
        else:
            score += 12
            reasons.append("Described interior wet work.")
        if _TUB.search(work) and _SHOWER.search(work):
            score += 28
            reasons.append("Tub-to-shower language.")
        elif strong and code not in TRADE_CODES:
            score += 24
            reasons.append("Bathroom, shower, plaster, or wet-room language.")
        elif strong:
            score += 8
            reasons.append("Bathroom remodel on a trade permit.")
        if floors and not strong:
            score += 14
            reasons.append("Floor, kitchen, or countertop surfaces in the renovation.")
        if finish:
            score += 18
            reasons.append("Plaster or microcement language.")
        if _WATERPROOF.search(work) and strong:
            score += 8
            reasons.append("Waterproofing or backer board with a wet-room scope.")
        party = classify_party(
            candidate.get("contractor"), candidate.get("owner"), blank_is_owner=True,
        )

    if historic:
        score += 8
        reasons.append("Historic district or historic scope.")
    if placed:
        score += 6
        reasons.append("Target neighborhood.")
    value = candidate.get("value")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 8000:
        score += 6
        if value >= 25000:
            score += 4
        reasons.append("Published project value is large enough to be a real remodel.")
    if party == PARTY_CONTRACTOR:
        score += 10
        reasons.append(f"Contractor of record: {_clean(candidate.get('contractor'))}.")
    elif party == PARTY_OWNER:
        reasons.append("No contractor of record. Treat as an owner-builder.")

    event = _parse_date(candidate.get("issued_on")) or _parse_date(candidate.get("filed_on"))
    if event and 0 <= (_as_of(today) - event).days <= 14:
        score += 6
        reasons.append("Issued or filed in the last two weeks.")

    score = max(0, min(100, score))
    opp_type = _opportunity_type(work if kind != "cpc" else scope, kind)
    keep = score >= MIN_SCORE
    if not keep:
        reasons.append("In lane, but below the daily high-fit cutoff.")
    return Fit(
        keep=keep,
        score=score,
        reasons=reasons,
        party=party,
        opportunity_type=opp_type if opp_type in OPPORTUNITY_TYPES else "interior renovation",
        service_fit=_service_fit(score, strong or finish, hotel),
        out_of_lane=False,
        record_id=record_id,
        dedupe_key=f"nola-{kind}:{record_id.upper()}",
    )


def recommended_action(party: str, contractor: Any, opportunity_type: str) -> str:
    """One line the mission parser can read. No 'text' or 'call' in the sentence."""
    if party == PARTY_OWNER:
        return "Visit with a door card. Owner-builder on a public permit. Do not message them."
    if party == PARTY_PLANNING:
        return "Research this City Planning case before the building permit. Do not message the property."
    name = _clean(contractor) or "the contractor of record"
    if opportunity_type in {"Shower", "bathroom_remodel_tub_to_shower"}:
        trade = "shower"
    elif opportunity_type == "Decorative finish":
        trade = "plaster finish"
    elif opportunity_type == "Commercial renovation - restrooms/interior":
        trade = "wet room"
    else:
        trade = "bathroom remodel"
    return (
        f"Email {name} as a specialist sub for this {trade}. "
        "Do not message the homeowner."
    )


def annotate_party(opp: Dict[str, Any]) -> Dict[str, Any]:
    """Derived labels for the dashboard. Does not write Airtable."""
    kind = party_of(opp)
    if kind in {PARTY_CONTRACTOR, PARTY_OWNER, PARTY_PLANNING}:
        opp["party_kind"] = kind
        opp["party_label"] = PARTY_LABEL[kind]
        opp["outreach_note"] = PARTY_NOTE[kind]
    else:
        opp["party_kind"] = None
        opp["party_label"] = None
        opp["outreach_note"] = None
    return opp


def within_lookback(candidate: Dict[str, Any], *, today: date, days: int) -> bool:
    dates = [
        parsed for parsed in (
            _parse_date(candidate.get("issued_on")),
            _parse_date(candidate.get("filed_on")),
        ) if parsed
    ]
    if not dates:
        return False
    newest = max(dates)
    age = (today - newest).days
    return 0 <= age <= days
