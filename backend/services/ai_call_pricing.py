"""Private price book for AI follow-up calls.

The repo is public, so NO real prices live here. The price book is read at
runtime from the API service's environment:

    AI_CALL_PRICING_JSON   the JSON below, as one env var (Render secret), or
    AI_CALL_PRICING_FILE   a path to the same JSON (Render secret file)

If neither is set or the JSON is invalid, the AI never says a number: every
call books a site visit instead.

Shape (numbers here are placeholders):

    {
      "version": "2026-12-01",
      "max_concessions": 2,          # price steps down from open toward floor
      "min_phone_close": 1500,       # below this total, no phone close
      "deposit_pct": null,           # e.g. 0.3 once Money Man sets it; null = Ryan invoices
      "underfloor_heating_free_max_sqft": 88,
      "exclusions": ["licensed plumbing", "glass", "fixtures", "haul-off"],
      "jobs": {
        "tub_to_shower": {"label": "tub-to-shower conversion", "kind": "package",
                          "open": 10, "floor": 8, "cap_sqft": 100, "over_sqft_floor": 1},
        "microcement_shower": {"label": "microcement shower", "kind": "sqft",
                               "open_per_sqft": 3, "floor_per_sqft": 2, "min_sqft": 80}
      }
    }

Price rule (enforced in code, never by the model):
  * package job: open..floor, plus (sqft - cap) * over_sqft_floor when over the cap
  * per-sq-ft job: max(sqft, min_sqft) * rate, open rate .. floor rate
  * offers step from open to floor in `max_concessions` equal steps, rounded
    to $50, and never go below the floor
"""
from __future__ import annotations

import json
import logging
import math
import os
from typing import Any, Dict, List, Optional

log = logging.getLogger("bloodhound.ai_call.pricing")

PACKAGE = "package"
SQFT = "sqft"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or number < 0:
        return None
    return number


def _valid_job(job: Any) -> bool:
    if not isinstance(job, dict):
        return False
    kind = job.get("kind")
    if kind == PACKAGE:
        open_, floor = _num(job.get("open")), _num(job.get("floor"))
        return bool(open_ and floor and open_ >= floor > 0)
    if kind == SQFT:
        open_, floor = _num(job.get("open_per_sqft")), _num(job.get("floor_per_sqft"))
        return bool(open_ and floor and open_ >= floor > 0)
    return False


def load() -> Optional[Dict[str, Any]]:
    """The price book, or None. Invalid jobs are dropped, never guessed."""
    raw = _env("AI_CALL_PRICING_JSON")
    if not raw:
        path = _env("AI_CALL_PRICING_FILE")
        if path:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = handle.read()
            except OSError as exc:
                log.warning("AI call price file unreadable: %s", type(exc).__name__)
                return None
    if not raw:
        return None
    try:
        book = json.loads(raw)
    except ValueError:
        log.warning("AI call price book is not valid JSON; no prices will be quoted")
        return None
    if not isinstance(book, dict) or not isinstance(book.get("jobs"), dict):
        return None
    jobs = {key: job for key, job in book["jobs"].items() if _valid_job(job)}
    if not jobs:
        return None
    book = dict(book)
    book["jobs"] = jobs
    return book


def job_types(book: Optional[Dict[str, Any]]) -> List[str]:
    return sorted((book or {}).get("jobs", {}).keys())


def _round50(value: float, up: bool) -> int:
    step = 50.0
    return int((math.ceil(value / step) if up else math.floor(value / step)) * step)


def price_range(book: Optional[Dict[str, Any]], job_type: str, sqft: Optional[float]) -> Optional[Dict[str, Any]]:
    """{"open": int, "floor": int, "sized": bool} or None when we can't price it."""
    if not book:
        return None
    job = book.get("jobs", {}).get(job_type)
    if not job:
        return None
    area = _num(sqft)
    if job["kind"] == PACKAGE:
        open_, floor = float(job["open"]), float(job["floor"])
        cap = _num(job.get("cap_sqft"))
        over = _num(job.get("over_sqft_floor")) or 0.0
        if cap and area and area > cap:
            extra = (area - cap) * over
            open_ += extra
            floor += extra
        sized = True  # a standard package covers a standard space up to the cap
    else:
        if not area:
            return None  # per-sq-ft work needs a size
        billable = max(area, _num(job.get("min_sqft")) or 0.0)
        open_ = billable * float(job["open_per_sqft"])
        floor = billable * float(job["floor_per_sqft"])
        sized = True
    floor_i = _round50(floor, up=True)
    open_i = max(_round50(open_, up=True), floor_i)
    minimum = _num(book.get("min_phone_close")) or 0.0
    if floor_i < minimum:
        return None
    return {"open": open_i, "floor": floor_i, "sized": sized, "label": job.get("label") or job_type}


def offer(rng: Dict[str, Any], concessions: int, max_concessions: int) -> int:
    """The price for this step. Step 0 is open; the last step is the floor."""
    steps = max(1, int(max_concessions or 1))
    step = max(0, min(int(concessions), steps))
    value = rng["open"] - (rng["open"] - rng["floor"]) * step / steps
    return max(rng["floor"], _round50(value, up=True))


def acceptable(rng: Optional[Dict[str, Any]], price: Any) -> bool:
    """A price the AI may agree to: inside [floor, open]."""
    value = _num(price)
    return bool(rng and value is not None and rng["floor"] <= value <= rng["open"])


def deposit_amount(book: Optional[Dict[str, Any]], price: int) -> Optional[int]:
    terms = deposit_terms(book, price)
    return terms["deposit"] if terms else None


def deposit_terms(book: Optional[Dict[str, Any]], price: int) -> Optional[Dict[str, Any]]:
    """Split of the agreed price: start-of-job deposit vs balance due on completion.

    None if deposit_pct is missing or invalid. The deposit is to begin the job
    and buy materials, never to hold a walkthrough or 'lock in a spot.'
    """
    pct = _num((book or {}).get("deposit_pct"))
    total = _num(price)
    if not pct or pct <= 0 or pct > 0.6 or not total:
        return None
    deposit = int(round(total * pct))
    return {
        "pct": pct,
        "deposit": deposit,
        "balance": int(total) - deposit,
        "pct_label": f"{int(round(pct * 100))}%",
        "rest_label": f"{int(round((1 - pct) * 100))}%",
    }


def deposit_sentence(book: Optional[Dict[str, Any]], price: int) -> Optional[str]:
    """'50% deposit ($X) to start the job and get materials ordered, and the remaining 50% ($X) when it's done.'"""
    terms = deposit_terms(book, price)
    if not terms:
        return None
    return (
        f"{terms['pct_label']} deposit (${terms['deposit']:,}) to start the job and get materials ordered, "
        f"and the remaining {terms['rest_label']} (${terms['balance']:,}) when it's done"
    )


def heating_perk(book: Optional[Dict[str, Any]], job_type: str, sqft: Optional[float]) -> bool:
    limit = _num((book or {}).get("underfloor_heating_free_max_sqft"))
    area = _num(sqft)
    if not limit or job_type not in {"full_bath", "microcement_floor", "bathroom_floor"}:
        return False
    return area is None or area <= limit


def exclusions(book: Optional[Dict[str, Any]]) -> List[str]:
    items = (book or {}).get("exclusions")
    if isinstance(items, list) and items:
        return [str(item) for item in items][:6]
    return ["licensed plumbing", "glass", "fixtures", "haul-off"]
