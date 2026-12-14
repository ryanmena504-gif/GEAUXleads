"""Guard against scraping Ryan Mena / The Shirtless Handyman's own contact info
onto lead records or Fresh Intel summaries.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from services import contact_finder_service as finder
from services import contact_research as research
from services import field_norm as fn


@pytest.mark.parametrize("value", [
    "504-264-4919",
    "(504) 264-4919",
    "+1 504 264 4919",
    "15042644919",
    "504.264.4919",
])
def test_is_own_phone_matches_all_formats(value):
    assert fn.is_own_phone(value)


def test_is_own_phone_allows_real_lead_numbers():
    assert not fn.is_own_phone("504-555-0199")
    assert not fn.is_own_phone(None)


@pytest.mark.parametrize("value", [
    "ryanmena@theshirtlesshandyman.com",
    "info@theshirtlesshandyman.com",
    "RyanMena504@gmail.com",
    "theshirtlesshandyman@gmail.com",
    "Ryan <ryanmena@theshirtlesshandyman.com>",
])
def test_is_own_email_blocks_owner_addresses_and_domain(value):
    assert fn.is_own_email(value)


def test_is_own_email_allows_real_lead_emails():
    assert not fn.is_own_email("owner@nolabuilders.com")
    assert not fn.is_own_email(None)


@pytest.mark.parametrize("value", [
    "https://www.theshirtlesshandyman.com/",
    "https://theshirtlesshandyman.com/book",
    "http://blog.theshirtlesshandyman.com/post",
])
def test_is_own_url_blocks_owner_domain(value):
    assert fn.is_own_url(value)


def test_is_own_url_allows_third_party_urls():
    assert not fn.is_own_url("https://nolaassessor.com/parcel/123")
    assert not fn.is_own_url("https://westbankbuilders.com")


@pytest.mark.parametrize("value", [
    "Ryan Mena",
    "The Shirtless Handyman",
    "Shirtless Handyman LLC",
])
def test_is_own_name_blocks_owner_and_brand(value):
    assert fn.is_own_name(value)


def test_strip_own_contact_sentences_drops_polluted_and_keeps_clean():
    polluted_only = (
        "Contact listed as 504-264-4919 and ryanmena@theshirtlesshandyman.com "
        "on theshirtlesshandyman.com."
    )
    assert fn.strip_own_contact_sentences(polluted_only) is None

    mixed = (
        "New interior renovation permit filed for 3018 N Rampart St. "
        "Reach Ryan at (504) 264-4919 or ryanmena@theshirtlesshandyman.com."
    )
    assert fn.strip_own_contact_sentences(mixed) == (
        "New interior renovation permit filed for 3018 N Rampart St."
    )


def test_daily_reviewer_drops_self_scraped_summary(monkeypatch):
    import services.perplexity_service as pplx
    from services.daily_reviewer_service import _check_for_new_info

    async def fake_research(research_type, query):
        return {
            "answer": (
                "Updated contact found: 504-264-4919 / "
                "ryanmena@theshirtlesshandyman.com (https://www.theshirtlesshandyman.com)."
            )
        }

    monkeypatch.setattr(pplx, "research_async", fake_research)
    opp = {"id": "recRampart", "name": "3018 N Rampart St", "project_address": "3018 N Rampart St"}
    assert asyncio.run(_check_for_new_info(opp)) is None


def test_daily_reviewer_keeps_real_sentence_when_mixed_with_self_contact(monkeypatch):
    import services.perplexity_service as pplx
    from services.daily_reviewer_service import _check_for_new_info

    async def fake_research(research_type, query):
        return {
            "answer": (
                "Owner filed a $95k interior bathroom remodel permit on Dec 10. "
                "The Shirtless Handyman can be reached at 504-264-4919."
            )
        }

    monkeypatch.setattr(pplx, "research_async", fake_research)
    opp = {"id": "recEastern", "name": "5109 Eastern St", "project_address": "5109 Eastern St"}
    assert asyncio.run(_check_for_new_info(opp)) == (
        "Owner filed a $95k interior bathroom remodel permit on Dec 10."
    )


def test_contact_finder_parse_result_strips_owner_contact():
    payload = json.dumps({
        "owner_name": "Ryan Mena",
        "phone": "504-264-4919",
        "email": "ryanmena@theshirtlesshandyman.com",
        "mailing_address": "3018 N Rampart St, New Orleans, LA",
        "contact_source": "business",
        "source_url": "https://www.theshirtlesshandyman.com/",
        "confidence": "High",
        "entity_context": "Listed on theshirtlesshandyman.com with phone 504-264-4919.",
    })
    parsed = finder.parse_result(payload)
    assert parsed["owner_name"] is None
    assert parsed["phone"] is None
    assert parsed["email"] is None
    assert parsed["source_url"] is None
    assert parsed["entity_context"] is None
    assert parsed["mailing_address"] == "3018 N Rampart St, New Orleans, LA"


def test_contact_finder_citation_fallback_skips_owner_domain(monkeypatch):
    import services.perplexity_service as pplx

    async def fake_research(research_type, query):
        return {
            "answer": json.dumps({
                "owner_name": "Jane Doe",
                "phone": "504-555-0199",
                "email": "none found",
                "mailing_address": "none found",
                "contact_source": "homeowner",
                "source_url": "https://www.theshirtlesshandyman.com/about",
                "confidence": "Medium",
                "entity_context": "Assessor lists Jane Doe.",
            }),
            "sources": [
                {"title": "Own site", "url": "https://www.theshirtlesshandyman.com/"},
                {"title": "Assessor", "url": "https://qpublic.schneidercorp.com/nola"},
            ],
        }

    monkeypatch.setattr(pplx, "research_async", fake_research)
    opp = {"id": "rec1", "name": "3018 N Rampart St", "project_address": "3018 N Rampart St"}
    parsed = asyncio.run(finder.run_contact_finder(opp))
    assert parsed["source_url"] == "https://qpublic.schneidercorp.com/nola"
    assert parsed["phone"] == "504-555-0199"


def test_build_research_updates_never_writes_owner_contact():
    opp = {"id": "rec1", "name": "5109 Eastern St", "project_address": "5109 Eastern St"}
    parsed = {
        "owner_name": "Ryan Mena",
        "phone": "(504) 264-4919",
        "email": "ryanmena@theshirtlesshandyman.com",
        "source_url": "https://theshirtlesshandyman.com",
        "entity_context": "Call 504-264-4919 or email ryanmena@theshirtlesshandyman.com.",
        "confidence": "High",
    }
    built = research.build_research_updates(opp, parsed, today="2026-12-13")
    updates = built["updates"]
    assert "phone" not in updates
    assert "email" not in updates
    assert "decision_maker" not in updates
    assert "owner" not in updates
    assert "source_url" not in updates
    assert built["outcome"] == "no_contact"
    assert "504-264-4919" not in (updates.get("notes") or "")
    assert "theshirtlesshandyman.com" not in (updates.get("notes") or "").lower()


def test_build_name_updates_ignores_owner_name():
    opp = {"id": "rec1", "name": "3018 N Rampart St"}
    updates = research.build_name_updates(opp, "Summary.\nDECISION_MAKER: Ryan Mena")
    assert "decision_maker" not in updates
    assert "owner" not in updates
