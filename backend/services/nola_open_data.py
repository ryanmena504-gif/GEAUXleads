"""Pull City of New Orleans open data. One attempt, no paid vendor, no retry loop.

Permits: https://data.nola.gov/resource/rcm3-fn58.json (dataset rcm3-fn58).
City Planning / NPP: https://data.nola.gov/resource/xxb5-5azv.json (dataset xxb5-5azv).

Jefferson Parish has no verified bulk feed. A layer that carries Miami21Zone
or FolioNumber is not Jefferson Parish and is rejected.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("bloodhound.nola_open_data")

PERMITS_URL = "https://data.nola.gov/resource/rcm3-fn58.json"
CPC_URL = "https://data.nola.gov/resource/xxb5-5azv.json"
PERMITS_PAGE = "https://data.nola.gov/Housing-Land-Use-and-Blight/Permits/rcm3-fn58"
CPC_PAGE = "https://data.nola.gov/Housing-Land-Use-and-Blight/CPC-Projects/xxb5-5azv"
USER_AGENT = "GEAUXleads-public-intake/1.0"
FETCH_LIMIT = 5000
TIMEOUT_SECONDS = 25

Opener = Callable[[str], Any]


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        value = ", ".join(str(item) for item in value if item)
    return " ".join(str(value).split())


def _number(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _day(value: Any) -> Optional[str]:
    text = _text(value)
    if len(text) < 10:
        return None
    return text[:10]


def wrong_city_feed(row: Dict[str, Any]) -> bool:
    """The circulating 'Jefferson' ArcGIS layer is Miami-Dade. Never use it."""
    keys = {str(key).lower() for key in (row or {})}
    return "miami21zone" in keys or "folionumber" in keys


def _coord(row: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    """Latitude and longitude. Longitude in Louisiana is negative, so keep the sign."""
    loc = row.get("location_1") if isinstance(row.get("location_1"), dict) else {}
    source = loc or row

    def raw(value: Any) -> Optional[float]:
        if value in (None, ""):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    return raw(source.get("latitude")), raw(source.get("longitude"))


def nola_address(street: Any) -> str:
    text = _text(street).rstrip(",")
    if not text:
        return ""
    if "new orleans" in text.lower():
        return text
    return f"{text}, New Orleans, LA"


def normalize_permit(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    record_id = _text(row.get("numstring"))
    lat, lng = _coord(row)
    pin = _text(row.get("pin"))
    if "," in pin:
        pin = pin.split(",")[0].strip()
    return {
        "source_kind": "permit",
        "record_id": record_id,
        "code": _text(row.get("code")).upper(),
        "type_name": _text(row.get("type")),
        "description": _text(row.get("description")),
        "address": nola_address(row.get("address")),
        "owner": _text(row.get("owner")),
        "applicant": _text(row.get("applicant")),
        "contractor": _text(row.get("contractors")),
        "value": _number(row.get("constrval")),
        "issued_on": _day(row.get("issuedate")),
        "filed_on": _day(row.get("filingdate")),
        "status": _text(row.get("currentstatus")),
        "parcel_id": pin[:80],
        "land_use": _text(row.get("landuse")),
        "zoning": _text(row.get("zoning")),
        "subdivision": _text(row.get("subdivision")),
        "latitude": lat,
        "longitude": lng,
        "rejected_feed": "wrong-city" if wrong_city_feed(row) else "",
        "source_url": PERMITS_PAGE,
    }


def normalize_cpc(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    lat, lng = _coord(row)
    closed = _text(row.get("open_closed")).lower()
    return {
        "source_kind": "cpc",
        "record_id": _text(row.get("case_num")),
        "code": "",
        "type_name": _text(row.get("case_type")),
        "case_type": _text(row.get("case_type")),
        "description": _text(row.get("description")),
        "address": nola_address(row.get("address")),
        "owner": "",
        "applicant": "",
        "contractor": "",
        "value": None,
        "issued_on": None,
        "filed_on": _day(row.get("filing_date")),
        "status": _text(row.get("current_status")),
        "parcel_id": "",
        "land_use": "",
        "zoning": "",
        "subdivision": "",
        "latitude": lat,
        "longitude": lng,
        "open_closed": closed,
        "rejected_feed": "wrong-city" if wrong_city_feed(row) else "",
        "source_url": CPC_PAGE,
    }


def _default_opener(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def _query(base: str, where: str) -> str:
    return base + "?" + urllib.parse.urlencode({
        "$where": where,
        "$limit": FETCH_LIMIT,
        "$order": "issuedate DESC" if "rcm3" in base else "filing_date DESC",
    })


def fetch_recent(since: str, opener: Optional[Opener] = None) -> Dict[str, Any]:
    """Fetch permits and City Planning rows since YYYY-MM-DD. One try each.

    A failure is returned. It is not retried. `since` is inclusive.
    """
    opener = opener or _default_opener
    stamp = f"{since}T00:00:00.000"
    out: Dict[str, Any] = {
        "permits": [],
        "cpc": [],
        "errors": [],
        "truncated": False,
    }
    permit_where = f"issuedate >= '{stamp}' OR filingdate >= '{stamp}'"
    cpc_where = f"filing_date >= '{stamp}'"
    try:
        permits = opener(_query(PERMITS_URL, permit_where))
        if not isinstance(permits, list):
            raise ValueError("permit feed did not return a list")
        out["permits"] = permits
        out["truncated"] = len(permits) >= FETCH_LIMIT
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        log.warning("NOLA permit feed failed: %s", exc)
        out["errors"].append(f"permits: {exc}")
    try:
        cases = opener(_query(CPC_URL, cpc_where))
        if not isinstance(cases, list):
            raise ValueError("City Planning feed did not return a list")
        out["cpc"] = cases
        if len(cases) >= FETCH_LIMIT:
            out["truncated"] = True
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        log.warning("NOLA City Planning feed failed: %s", exc)
        out["errors"].append(f"cpc: {exc}")
    return out
