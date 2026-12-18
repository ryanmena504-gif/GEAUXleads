"""Normalization and syntactic validation of Airtable-sourced field values.

Everything downstream (eligibility, dedupe, ingestion diagnostics) reads fields
through these helpers so that a single definition of "this lead has a usable
phone number" exists in the codebase.

These are *syntactic* validators. They answer "could this value plausibly be
dialled / mailed / matched", not "does this endpoint exist". Nothing here
performs network calls.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Iterable, List, Optional, Set
from urllib.parse import urlparse

# Deliberately permissive: Airtable free-text columns hold values such as
# "user@example.com (personal)". We extract rather than reject.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Values operators type into Airtable to mean "nothing here".
_NULL_TOKENS = {
    "", "-", "--", "—", "n/a", "na", "none", "null", "unknown", "tbd",
    "not found", "not available", "no", "pending", "?",
}

# Substrings that make an email non-deliverable for outreach purposes even
# though it parses. Kept short and specific.
_PLACEHOLDER_EMAIL_TOKENS = (
    "example.com", "example.org", "test.com", "noreply", "no-reply",
    "donotreply", "do-not-reply", "email@", "yourname@", "info@example",
)

# North American numbering plan: 10 digits, or 11 leading with country code 1.
_NANP_LEN = 10


def is_blank(value: Any) -> bool:
    """True when the value carries no information."""
    if value is None:
        return True
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return False
    return str(value).strip().lower() in _NULL_TOKENS


def clean_text(value: Any) -> Optional[str]:
    """Collapse whitespace and map operator null-tokens to None."""
    if is_blank(value):
        return None
    if isinstance(value, (list, tuple)):
        value = next((v for v in value if not is_blank(v)), None)
        if value is None:
            return None
    text = unicodedata.normalize("NFKC", str(value)).strip()
    text = re.sub(r"\s+", " ", text)
    return text or None


def first_present(record: dict, keys: Iterable[str]) -> Optional[str]:
    """First non-blank cleaned value across an ordered list of keys."""
    for key in keys:
        cleaned = clean_text(record.get(key))
        if cleaned:
            return cleaned
    return None


# Contact phone / Contact email are the columns that actually hold numbers
# and addresses. Phone number / Email are the deprecated columns and are
# empty on the live Leads table. Readers consult the Contact columns first
# and use the old columns only when the Contact columns are blank.
#
# The two DTOs name those columns differently:
#   opportunity: phone/email ARE Contact phone/email; phone_alt/email_alt
#                are Phone number/Email
#   leads:       contact_phone/contact_email ARE the Contact columns;
#                phone_number/email are Phone number/Email
PHONE_READ_KEYS: tuple = ("contact_phone", "phone", "phone_number", "phone_alt")
EMAIL_READ_KEYS: tuple = ("contact_email", "email", "email_alt")


def resolved_phone(record: Optional[dict]) -> Optional[str]:
    """Phone to show, dial, or match. Contact phone wins over Phone number."""
    if not record:
        return None
    return first_present(record, PHONE_READ_KEYS)


def resolved_email(record: Optional[dict]) -> Optional[str]:
    """Email to show or send. Contact email wins over Email."""
    if not record:
        return None
    return first_present(record, EMAIL_READ_KEYS)


def publish_opportunity_contacts(opp: dict) -> None:
    """Collapse the opportunity DTO onto one phone and one email.

    Call once, immediately after the Airtable field map is copied.
    Before this runs, `phone`/`email` are the Contact columns and
    `phone_alt`/`email_alt` are the legacy columns. After it, `phone`
    and `email` are the value every reader should use, and
    `contact_phone`/`contact_email` remain the raw Contact columns so a
    later write can tell an empty Contact cell from a legacy fallback.

    Also strips Ryan Mena / The Shirtless Handyman's own contact values
    and self-scraped Fresh Intel sentences so polluted historical Airtable
    cells never leak onto opportunity detail pages or API responses.
    """
    contact_phone = clean_text(opp.get("phone"))
    legacy_phone = clean_text(opp.get("phone_alt"))
    contact_email = clean_text(opp.get("email"))
    legacy_email = clean_text(opp.get("email_alt"))
    if contact_phone and is_own_phone(contact_phone):
        contact_phone = None
    if legacy_phone and is_own_phone(legacy_phone):
        legacy_phone = None
    if contact_email and is_own_email(contact_email):
        contact_email = None
    if legacy_email and is_own_email(legacy_email):
        legacy_email = None
    opp["contact_phone"] = contact_phone
    opp["phone_number"] = legacy_phone
    opp["contact_email"] = contact_email
    opp["phone"] = contact_phone or legacy_phone
    opp["email"] = contact_email or legacy_email

    raw_new_info = opp.get("new_info_summary")
    if isinstance(raw_new_info, str) and raw_new_info.strip():
        cleaned_new_info = strip_own_contact_sentences(raw_new_info)
        opp["new_info_summary"] = cleaned_new_info
        if not cleaned_new_info:
            opp["flag_new_info"] = False


def publish_leads_contacts(lead: dict) -> None:
    """Collapse the leads DTO onto one phone and one email.

    Call once, after the leads field map is copied. Before this runs,
    `email` is the legacy Email column and `contact_email` is Contact
    email. After it, `email`/`phone` prefer the Contact columns, and
    `email_alt`/`phone_alt` keep the legacy values.
    """
    contact_phone = clean_text(lead.get("contact_phone"))
    legacy_phone = clean_text(lead.get("phone_number"))
    contact_email = clean_text(lead.get("contact_email"))
    legacy_email = clean_text(lead.get("email"))
    if contact_phone and is_own_phone(contact_phone):
        contact_phone = None
    if legacy_phone and is_own_phone(legacy_phone):
        legacy_phone = None
    if contact_email and is_own_email(contact_email):
        contact_email = None
    if legacy_email and is_own_email(legacy_email):
        legacy_email = None
    lead["contact_phone"] = contact_phone
    lead["phone_number"] = legacy_phone
    lead["phone_alt"] = legacy_phone
    lead["contact_email"] = contact_email
    lead["email_alt"] = legacy_email
    lead["phone"] = contact_phone or legacy_phone
    lead["email"] = contact_email or legacy_email


def contact_column_filled(record: dict, write_key: str) -> bool:
    """Whether the Contact column a research write would fill is already set.

    `phone` and `email` on a published DTO can be a legacy fallback. That
    fallback must not block a write into an empty Contact phone / Contact
    email cell. Records that were never published only have `phone`/`email`.
    """
    raw_key = {"phone": "contact_phone", "email": "contact_email"}.get(write_key)
    if raw_key and raw_key in record:
        return bool(clean_text(record.get(raw_key)))
    return bool(clean_text(record.get(write_key)))


# ---------------------------------------------------------------- phone
def phone_digits(value: Any) -> Optional[str]:
    """Digits of a phone number, normalized to NANP national form."""
    cleaned = clean_text(value)
    if not cleaned:
        return None
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits or None


def is_valid_phone(value: Any) -> bool:
    """A dialable NANP number for a lead: 10 digits, valid prefix, not Ryan's own."""
    digits = phone_digits(value)
    if not digits or len(digits) != _NANP_LEN:
        return False
    if len(set(digits)) == 1:  # 0000000000, 5555555555
        return False
    # NANP forbids 0/1 as the leading digit of the area code or the exchange.
    if digits[0] in "01" or digits[3] in "01":
        return False
    return not is_own_phone(digits)


def format_phone(value: Any) -> Optional[str]:
    digits = phone_digits(value)
    if not digits or len(digits) != _NANP_LEN:
        return clean_text(value)
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


# ---------------------------------------------------------------- email
def normalize_email(value: Any) -> Optional[str]:
    """Extract and lowercase the first email address embedded in the value."""
    cleaned = clean_text(value)
    if not cleaned:
        return None
    match = _EMAIL_RE.search(cleaned)
    return match.group(0).lower() if match else None


def is_valid_email(value: Any) -> bool:
    email = normalize_email(value)
    if not email:
        return False
    if any(token in email for token in _PLACEHOLDER_EMAIL_TOKENS):
        return False
    return not is_own_email(email)


# ---------------------------------------------------------------- address
_STREET_SUFFIXES = {
    "street": "st", "st": "st", "avenue": "ave", "ave": "ave", "road": "rd",
    "rd": "rd", "boulevard": "blvd", "blvd": "blvd", "drive": "dr", "dr": "dr",
    "lane": "ln", "ln": "ln", "court": "ct", "ct": "ct", "place": "pl",
    "pl": "pl", "terrace": "ter", "ter": "ter", "circle": "cir", "cir": "cir",
    "highway": "hwy", "hwy": "hwy", "parkway": "pkwy", "pkwy": "pkwy",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}


def normalize_address(value: Any) -> Optional[str]:
    """Canonical address key: lowercased, punctuation-free, suffixes abbreviated.

    "1234 St. Charles Avenue, Apt 2" and "1234 saint charles ave apt 2" both
    reduce to the same key so dedupe can match them.
    """
    cleaned = clean_text(value)
    if not cleaned:
        return None
    text = cleaned.lower().replace("&", " and ")
    text = re.sub(r"\bsaint\b", "st", text)
    text = re.sub(r"[^\w\s]", " ", text)
    tokens = [_STREET_SUFFIXES.get(t, t) for t in text.split() if t]
    return " ".join(tokens) or None


def has_address(record: dict, keys: Iterable[str] = ("address", "project_address")) -> bool:
    """An address is usable only when it carries a street line, not just a city."""
    raw = first_present(record, keys)
    if not raw:
        return False
    # A bare city name ("New Orleans") is not an address we can visit or mail.
    return bool(re.search(r"\d", raw)) and len(raw) >= 6


# ---------------------------------------------------------------- names
_ORG_SUFFIX_RE = re.compile(
    r"\b(llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|ltd|"
    r"limited|plc|lp|llp|pllc|group|holdings)\b\.?"
)


def normalize_name(value: Any) -> Optional[str]:
    """Canonical person/business name key for dedupe matching."""
    cleaned = clean_text(value)
    if not cleaned:
        return None
    text = cleaned.lower()
    text = _ORG_SUFFIX_RE.sub(" ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split()) or None


def normalize_permit(value: Any) -> Optional[str]:
    """Permit numbers vary in punctuation between sources; strip to alnum."""
    cleaned = clean_text(value)
    if not cleaned:
        return None
    key = re.sub(r"[^A-Za-z0-9]", "", cleaned).upper()
    # Guard against a permit column holding a status word rather than a number.
    return key if len(key) >= 4 and any(c.isdigit() for c in key) else None


# ---------------------------------------------------------------- numbers
def coerce_number(value: Any) -> Optional[float]:
    """Parse Airtable currency/number cells that may arrive as text or lists.

    Returns None for genuinely absent values so callers can distinguish
    "no estimate recorded" from "estimated at $0".
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (list, tuple)):
        value = next((v for v in value if v not in (None, "")), None)
        if value is None:
            return None
        return coerce_number(value)
    cleaned = clean_text(value)
    if not cleaned:
        return None
    stripped = re.sub(r"[^\d.\-]", "", cleaned.replace(",", ""))
    if stripped in ("", "-", ".", "-."):
        return None
    try:
        return float(stripped)
    except ValueError:
        return None


def coerce_int_or_float(value: Any) -> Optional[float | int]:
    """coerce_number, collapsed to int when the value is whole."""
    number = coerce_number(value)
    if number is None:
        return None
    return int(number) if float(number).is_integer() else number


def as_list(value: Any) -> List[Any]:
    """Coerce Airtable multi-select / free-text values to a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return [v for v in value if not is_blank(v)]
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    return [value]


def contains_token(value: Any, tokens: Iterable[str]) -> bool:
    """Case-insensitive substring match against a value of any Airtable type."""
    if value is None:
        return False
    if isinstance(value, (list, tuple)):
        return any(contains_token(v, tokens) for v in value)
    haystack = str(value).lower()
    return any(token in haystack for token in tokens)


# ---------------------------------------------------------------- own-contact guard
# Ryan Mena / The Shirtless Handyman identifiers. Scrapers and AI research
# helpers sometimes echo our own brand contact info back onto a lead record
# because our trade context names The Shirtless Handyman. Never treat our
# own phone, email, domain, BuildZoom listing, or brand copy as a lead's
# contact or fresh intel.
_OWN_PHONES_DEFAULT = frozenset({"5042644919", "5042300550"})
_OWN_EMAILS_DEFAULT = frozenset({
    "ryanmena@theshirtlesshandyman.com",
    "ryanmena504@gmail.com",
    "theshirtlesshandyman@gmail.com",
    "ryanmena@myyahoo.com",
})
_OWN_DOMAINS_DEFAULT = ("theshirtlesshandyman.com",)
_OWN_NAMES_DEFAULT = frozenset({
    "ryan mena",
    "the shirtless handyman",
    "shirtless handyman",
})
_OWN_TEXT_MARKERS = (
    "the shirtless handyman",
    "shirtless handyman",
    "46718168k",
    "4112 state st dr",
    "seamless studio",
    "blog posts by ryan mena",
    "founder ryan mena",
    "ryan mena as founder",
    "meet ryan",
)
_PHONE_CHUNK_RE = re.compile(r"(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}")
_SENTENCE_SPLIT_RE = re.compile(r"(?:\r?\n)+|(?<=[.!?])\s+")
_OWN_STUB_RE = re.compile(
    r"^(?:yes[.!—–\-]*|yes[—–\-,\s]+(?:there is )?(?:genuinely )?new public information(?: has emerged)?[:.]?|\(sources:[^)]*\))$",
    re.I,
)


def _own_phones() -> Set[str]:
    phones = set(_OWN_PHONES_DEFAULT)
    for env_key in (
        "OWNER_PHONE",
        "LEAD_NOTIFICATION_PHONE",
        "TWILIO_FROM_NUMBER",
        "MISSED_CALL_FROM_NUMBER",
        "MISSED_CALL_NOTIFY_NUMBER",
    ):
        digits = phone_digits(os.environ.get(env_key))
        if digits and len(digits) == _NANP_LEN:
            phones.add(digits)
    return phones


def is_own_phone(value: Any) -> bool:
    """True when `value` matches Ryan's own cell or Twilio business phone."""
    digits = phone_digits(value)
    return bool(digits and digits in _own_phones())


def is_own_email(value: Any) -> bool:
    """True when `value` is one of Ryan's own emails or uses his domain."""
    email = normalize_email(value)
    if not email:
        return False
    if email in _OWN_EMAILS_DEFAULT:
        return True
    _, _, host = email.partition("@")
    return any(host == d or host.endswith("." + d) for d in _OWN_DOMAINS_DEFAULT)


def is_own_url(value: Any) -> bool:
    """True when `value` points to Ryan's own domain."""
    text = clean_text(value)
    if not text:
        return False
    parsed = urlparse(text if "://" in text else f"https://{text}")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in _OWN_DOMAINS_DEFAULT)


def is_own_name(value: Any) -> bool:
    """True when `value` is Ryan Mena or The Shirtless Handyman."""
    norm = normalize_name(value)
    return bool(norm and norm in _OWN_NAMES_DEFAULT)


def contains_own_contact(value: Any) -> bool:
    """True when free text contains Ryan's phone, email, domain, or self-scraped brand info."""
    if not isinstance(value, str) or not value.strip():
        return False
    lowered = value.lower()
    if any(domain in lowered for domain in _OWN_DOMAINS_DEFAULT):
        return True
    if any(marker in lowered for marker in _OWN_TEXT_MARKERS):
        return True
    for match in _EMAIL_RE.findall(value):
        if is_own_email(match):
            return True
    own_phones = _own_phones()
    for match in _PHONE_CHUNK_RE.findall(value):
        digits = phone_digits(match)
        if digits and digits in own_phones:
            return True
    return False


def strip_own_contact_sentences(value: Any) -> Optional[str]:
    """Drop sentences/lines that leak Ryan's own phone, email, domain, or brand listing.

    Returns None when nothing substantive remains after filtering.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if not contains_own_contact(text):
        return text
    kept = [
        part.strip()
        for part in _SENTENCE_SPLIT_RE.split(text)
        if part.strip()
        and not contains_own_contact(part)
        and not _OWN_STUB_RE.fullmatch(part.strip())
    ]
    cleaned = " ".join(kept).strip()
    return cleaned or None
