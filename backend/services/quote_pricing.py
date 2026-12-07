from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import json
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

Money = Annotated[Decimal, Field(gt=0, le=10_000_000, max_digits=10, decimal_places=4)]
PriceInput = Annotated[Decimal, Field(gt=0, le=10_000_000, decimal_places=2)]
AreaSize = Annotated[Decimal, Field(gt=0, le=100_000, decimal_places=2)]
JobType = Literal["microcement shower", "full bath", "Venetian plaster", "tub-to-shower", "other"]
EXCLUSIONS = ["Plumbing by a licensed plumber", "Glass or enclosure", "Fixtures", "Haul-off"]
CENT = Decimal("0.01")


class PricingError(ValueError):
    pass


class RatedLine(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    open: Money
    floor: Money

    @model_validator(mode="after")
    def check_floor(self):
        if self.open < self.floor:
            raise ValueError("Opening price is below its floor")
        return self


class Job(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    kind: Literal["package", "sqft"]
    open: Money | None = None
    floor: Money | None = None
    cap_sqft: AreaSize | None = None
    over_sqft_rate: Money | None = None
    over_sqft_floor: Money | None = None
    open_per_sqft: Money | None = None
    floor_per_sqft: Money | None = None
    min_sqft: AreaSize | None = None
    walkthrough_only: bool = False
    airtable_job_type: JobType = "other"

    @model_validator(mode="after")
    def check_rates(self):
        opening, floor = (self.open, self.floor) if self.kind == "package" else (
            self.open_per_sqft, self.floor_per_sqft,
        )
        if opening is None or floor is None or opening < floor:
            raise ValueError("Each job needs an opening rate at or above its floor")
        if self.over_sqft_floor is not None and (
            self.cap_sqft is None or self.over_sqft_rate is None or self.over_sqft_rate < self.over_sqft_floor
        ):
            raise ValueError("Invalid package overage rates")
        return self


class Complexity(BaseModel):
    # A named complexity modifier cannot silently discount required margin.
    label: str = Field(min_length=1, max_length=100)
    multiplier: Decimal = Field(ge=1, le=10, decimal_places=4)


class Card(BaseModel):
    version: str = Field(min_length=1, max_length=100)
    deposit_pct: Decimal | None = Field(default=None, gt=0, lt=1)
    min_job_total: Money
    quote_valid_days: int = Field(default=30, ge=1, le=365)
    exclusions: list[str] = Field(default_factory=lambda: EXCLUSIONS[:], max_length=20)
    jobs: dict[str, Job] = Field(min_length=1)
    add_ons: dict[str, RatedLine] = Field(default_factory=dict)
    complexity: dict[str, Complexity] = Field(default_factory=dict)


class Area(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    sqft: AreaSize


class Walkthrough(BaseModel):
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}
    lead_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    address: str = Field(min_length=1, max_length=250)
    job_type: str = Field(min_length=1, max_length=100)
    areas: list[Area] = Field(min_length=1, max_length=20)
    finish: str = Field(default="", max_length=150)
    add_ons: list[str] = Field(default_factory=list, max_length=20)
    complexity: str = Field(default="", max_length=100)
    notes: str = Field(min_length=1, max_length=2000)
    add_on_notes: str = Field(default="", max_length=500)
    complexity_notes: str = Field(default="", max_length=500)
    checked_stable: bool = False
    proposed_total: PriceInput | None = None
    materials_cost: PriceInput | None = None


def load_card():
    raw = (os.environ.get("RATE_CARD_JSON") or "").strip()
    try:
        if not raw:
            path = (os.environ.get("RATE_CARD_FILE") or "").strip()
            if path:
                raw = Path(path).read_text(encoding="utf-8")
        if not raw:
            raise PricingError("Configure RATE_CARD_JSON or RATE_CARD_FILE on the API.")
        return Card.model_validate(json.loads(raw, parse_float=Decimal))
    except (OSError, ValueError, ValidationError) as exc:
        if isinstance(exc, PricingError):
            raise
        raise PricingError("The private rate card is invalid; check its configuration.") from None


def cents(value, *, floor=False):
    return int((Decimal(value) / CENT).to_integral_value(rounding=ROUND_CEILING if floor else ROUND_HALF_UP))


def estimate(card, data):
    job = card.jobs.get(data.job_type)
    if not job:
        raise PricingError("Select a job type from the private rate card.")
    if job.walkthrough_only and not data.checked_stable:
        raise PricingError("This package requires a checked and stable substrate.")
    modifier = card.complexity.get(data.complexity)
    if data.complexity and modifier is None:
        raise PricingError("Select a configured complexity or enter it as a note.")
    scale = modifier.multiplier if modifier else Decimal(1)
    sqft = sum(area.sqft for area in data.areas)
    lines = []

    def line(label, opening, floor, *, qty=None, modifier=scale):
        required = cents(floor * modifier, floor=True)
        lines.append({
            "label": label, "amount": max(cents(opening * modifier), required), "floor": required,
            **({"sqft": str(qty)} if qty is not None else {}),
        })

    if job.kind == "package":
        line(job.label, job.open, job.floor)
        if job.cap_sqft is not None and sqft > job.cap_sqft:
            extra = sqft - job.cap_sqft
            if job.over_sqft_rate is None:
                raise PricingError("This area exceeds the package cap and no overage rate is configured.")
            line("Package overage", job.over_sqft_rate * extra,
                 (job.over_sqft_floor or job.over_sqft_rate) * extra, qty=extra)
    else:
        billable = max(sqft, job.min_sqft or sqft)
        line(job.label, job.open_per_sqft * billable, job.floor_per_sqft * billable, qty=billable)
    for key in dict.fromkeys(data.add_ons):
        item = card.add_ons.get(key)
        if not item:
            raise PricingError("Select configured add-ons or enter them as notes.")
        line(item.label, item.open, item.floor, modifier=Decimal(1))

    recommended = sum(item["amount"] for item in lines)
    total = cents(data.proposed_total) if data.proposed_total is not None else recommended
    if total != recommended:
        lines.append({"label": "Walkthrough price adjustment", "amount": total - recommended, "floor": None})
    floor = sum(item["floor"] or 0 for item in lines)
    minimum = cents(card.min_job_total, floor=True)
    issues = []
    if total < floor:
        issues.append("The final price after adjustment is below the combined floor for the priced lines.")
    if total < minimum:
        issues.append("The final price is below the minimum job total.")
    deposit = cents((Decimal(total) * CENT) * card.deposit_pct) if card.deposit_pct is not None else None
    return {
        "rate_version": card.version, "valid_days": card.quote_valid_days, "job_label": job.label,
        "airtable_job_type": job.airtable_job_type, "sqft": str(sqft),
        "lines": lines, "total": total, "floor": floor, "minimum": minimum, "floor_issues": issues,
        "deposit": deposit, "deposit_pct": str(card.deposit_pct) if card.deposit_pct is not None else None,
        "balance": total - deposit if deposit is not None else None, "exclusions": card.exclusions,
        "complexity_label": modifier.label if modifier else None,
    }
