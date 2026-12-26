"""High-fit NOLA permits and City Planning cases, without a paid lookup."""
from __future__ import annotations

from datetime import date

from services.contact_research import is_residential_permit
from services.mail_door import KEEP_MAIL_DOOR, disposition, guard_phone_text_mission, phone_text_block_reason
from services.nola_open_data import normalize_cpc, normalize_permit, wrong_city_feed
from services.permit_fit import PARTY_CONTRACTOR, PARTY_OWNER, PARTY_PLANNING, score_candidate
from services.promotion_service import L
from services.public_intake_service import (
    LEAD_EXTRA,
    MemoryIntakeStore,
    lead_fields,
    run_public_intake,
    select_candidates,
)

TODAY = date(2026, 11, 30)
PHONE_FIELD = "fldSjEHnlKDfiJRob"

VALLETTE = {
    "numstring": "26-28298-RENO",
    "code": "RENO",
    "type": "Renovation (Structural or Non-structural)",
    "description": "remodel of a bathroom, redoing plumbing and electrical",
    "address": "422 Vallette St",
    "owner": "Michael Horace Bouvier",
    "applicant": "Quillen Construction Group Inc",
    "contractors": "Quillen Construction Group LLC",
    "constrval": "43124.0",
    "issuedate": "2026-11-13T15:32:32.000",
    "filingdate": "2026-09-30T08:26:24.000",
    "currentstatus": "Permit Issued",
    "pin": "513107819",
    "landuse": "Single Family",
    "zoning": "HU-RD2",
    "subdivision": "Algiers Point",
    "location_1": {"latitude": "29.951627", "longitude": "-90.048578"},
}
TUB = {
    "numstring": "26-18688-RNVN",
    "code": "RNVN",
    "type": "Renovation (Non-Structural)",
    "description": "Bathroom remodel; converting tub to shower.",
    "address": "2100 Saint Charles Ave Pent F-Pent G",
    "owner": "Anita C Hymel, Frederick D Weil, and many other condo owners",
    "applicant": "Pelican State Contractors LLC",
    "contractors": "Edward Rafidi",
    "constrval": "19905.0",
    "issuedate": "2026-08-05T13:06:41.000",
    "filingdate": "2026-06-25T16:00:06.000",
    "currentstatus": "Permit Issued",
    "zoning": "HU-RD2",
    "subdivision": "Garden District",
}
GAS = {
    "numstring": "26-34790-FGAS",
    "code": "FGAS",
    "type": "Mechanical Fuel Gas",
    "description": "6 month gas test inspection.",
    "address": "8552 Bill St",
    "owner": "The Feelgood Construction LLC",
    "applicant": "Mckinley Smith III",
    "contractors": "Mckinley Smith III",
    "constrval": "350.0",
    "issuedate": "2026-11-29T19:20:55.000",
    "filingdate": "2026-11-24T09:45:23.000",
    "currentstatus": "Permit Issued",
}
HOTEL = {
    "case_type": "Conditional Use",
    "case_num": "26-1855",
    "address": "327 Tchoupitoulas St",
    "filing_date": "2026-11-24T15:33:39.000",
    "current_status": "Application Submitted",
    "open_closed": "Open",
    "description": "Requesting conditional use approval to permit a hotel in the CBD-2 Commercial and Mixed-Use District.",
    "latitude": "29.949842",
    "longitude": "-90.066992",
}
TACO = {
    "case_type": "NPP",
    "case_num": "26-1861",
    "address": "3222 S Carrollton Ave",
    "filing_date": "2026-11-25T13:38:37.000",
    "current_status": "Application Submitted",
    "open_closed": "Open",
    "description": "NPP for a Taco Bell in an HU-MU",
}
ROOF = {
    "numstring": "26-10000-RENO",
    "code": "RENO",
    "type": "Renovation (Non-Structural)",
    "description": "Tear off and replace the roof.",
    "address": "1 Roof St",
    "owner": "Ada Lovelace",
    "contractors": "Roofing LLC",
    "constrval": "12000",
    "issuedate": "2026-11-20T00:00:00.000",
    "currentstatus": "Permit Issued",
}


def _feed():
    return {"permits": [VALLETTE, TUB, GAS, ROOF], "cpc": [HOTEL, TACO], "errors": [], "truncated": False}


def test_recorded_vallette_permit_is_a_contractor_bathroom_lead():
    fit = score_candidate(normalize_permit(VALLETTE), today=TODAY)
    assert fit.keep
    assert fit.score >= 70
    assert fit.party == PARTY_CONTRACTOR
    assert fit.opportunity_type == "Bathroom"
    assert fit.service_fit == "high"
    assert "Quillen" in " ".join(fit.reasons)


def test_tub_to_shower_scores_even_when_it_is_older_than_the_daily_window():
    fit = score_candidate(normalize_permit(TUB), today=TODAY)
    assert fit.keep
    assert fit.opportunity_type == "bathroom_remodel_tub_to_shower"
    assert fit.party == PARTY_CONTRACTOR
    picked = select_candidates([normalize_permit(TUB)], [], today=TODAY, lookback=21, cap=5)
    assert picked == []


def test_roof_waterproofing_and_facade_work_are_outside_the_lane():
    roof = {
        "numstring": "26-29879-RENO",
        "code": "RENO",
        "type": "Renovation",
        "description": "remove existing slate and install ice and water membrane waterproofing on the roof",
        "address": "523 Dumaine St",
        "contractors": "Lapeyre Construction LLC",
        "constrval": "229500",
        "issuedate": "2026-11-18T00:00:00.000",
        "zoning": "VCR-2",
        "subdivision": "French Quarter",
    }
    facade = {
        "numstring": "26-30977-RENO",
        "code": "RENO",
        "type": "Renovation",
        "description": "Tuckpointing and waterproofing facade. No interior work.",
        "address": "410 Natchez St",
        "contractors": "Allied Xteriors LLC",
        "constrval": "64408",
        "issuedate": "2026-11-20T00:00:00.000",
    }
    assert score_candidate(normalize_permit(roof), today=TODAY).out_of_lane
    assert score_candidate(normalize_permit(facade), today=TODAY).out_of_lane
    assert score_candidate(normalize_permit(GAS), today=TODAY).out_of_lane
    assert score_candidate(normalize_permit(ROOF), today=TODAY).out_of_lane
    assert score_candidate(normalize_cpc(TACO), today=TODAY).out_of_lane
    new_duplex = {
        "numstring": "26-24767-NEWC",
        "code": "NEWC",
        "type": "New Construction",
        "description": "New construction of 2 duplexes. Each unit is to have 2 beds and 2 baths.",
        "address": "2017 Piety St",
        "contractors": "J & B Home Investments LLC",
        "constrval": "200000",
        "issuedate": "2026-11-20T00:00:00.000",
        "zoning": "HU-RD2",
    }
    assert score_candidate(normalize_permit(new_duplex), today=TODAY).out_of_lane
    fedex = {
        "numstring": "26-25642-RENO",
        "code": "RENO",
        "type": "Renovation",
        "description": "Interior remodel of an existing FedEx Office located within the Hilton Hotel.",
        "address": "2 Poydras St",
        "contractors": "Some GC LLC",
        "constrval": "80000",
        "issuedate": "2026-11-20T00:00:00.000",
    }
    fedex_fit = score_candidate(normalize_permit(fedex), today=TODAY)
    assert "Hotel" not in " ".join(fedex_fit.reasons)


def test_hotel_case_is_kept_and_a_closed_case_is_not_filed():
    hotel = normalize_cpc(HOTEL)
    fit = score_candidate(hotel, today=TODAY)
    assert fit.keep
    assert fit.party == PARTY_PLANNING
    assert fit.opportunity_type == "Commercial renovation - restrooms/interior"
    closed = dict(hotel, open_closed="closed")
    assert select_candidates([closed], [], today=TODAY, lookback=21, cap=5) == []


def test_owner_builder_bathroom_stays_without_a_phone():
    row = dict(VALLETTE, contractors="", owner="Jane Q Doe", numstring="26-30001-RENO")
    candidate = normalize_permit(row)
    fit = score_candidate(candidate, today=TODAY)
    assert fit.keep
    assert fit.party == PARTY_OWNER
    fields = lead_fields(candidate, fit)
    assert PHONE_FIELD not in fields
    assert fields[LEAD_EXTRA["notes"]] == "Party: owner-builder"
    assert fields[LEAD_EXTRA["recommended_action"]].startswith("Visit")
    assert "text" not in fields[LEAD_EXTRA["recommended_action"]].lower()
    assert "call" not in fields[LEAD_EXTRA["recommended_action"]].lower()
    assert LEAD_EXTRA["partnership"] not in fields


def test_person_who_is_also_the_owner_is_an_owner_builder():
    row = dict(
        VALLETTE,
        contractors="William Chandler",
        owner="William Chandler",
        numstring="26-30002-RNVN",
    )
    fit = score_candidate(normalize_permit(row), today=TODAY)
    assert fit.party == PARTY_OWNER


def test_miami_layer_is_rejected():
    row = {"Miami21Zone": "T6", "FolioNumber": "123", "numstring": "C-1"}
    assert wrong_city_feed(row)
    fit = score_candidate(normalize_permit(row), today=TODAY)
    assert fit.out_of_lane
    assert not fit.keep


def test_daily_cap_dedupes_and_does_not_invent_a_phone_or_a_new_select():
    candidates = [normalize_permit(VALLETTE), normalize_permit(GAS), normalize_cpc(HOTEL)]
    picked = select_candidates(candidates, ["26-28298-RENO"], today=TODAY, lookback=21, cap=12)
    assert [item["fit"].record_id for item in picked] == ["26-1855"]
    store = MemoryIntakeStore()
    result = run_public_intake(
        dry_run=False,
        store=store,
        fetcher=lambda _since: _feed(),
        today=TODAY,
        cap=2,
        lookback=21,
    )
    assert result["ok"]
    assert result["created"] == 2
    assert result["fetched_permits"] == 4
    ids = {lead["record_id"] for lead in result["leads"] if lead.get("lead_id")}
    assert "26-34790-FGAS" not in ids
    assert "26-18688-RNVN" not in ids
    assert "26-28298-RENO" in ids
    written = store.leads[0]["fields"]
    assert PHONE_FIELD not in written
    assert written[L["source"]] in {"Permit", "Other "}
    assert written[L["enrichment_status"]] == "Needs research"
    assert "Party:" in written[LEAD_EXTRA["notes"]]
    again = run_public_intake(
        dry_run=False,
        store=store,
        fetcher=lambda _since: _feed(),
        today=TODAY,
        cap=2,
        lookback=21,
    )
    assert again["created"] == 0


def test_a_failed_write_is_not_retried_in_the_same_run():
    class Once:
        def __init__(self):
            self.calls = 0

        def known_keys(self):
            return []

        def create_lead(self, _fields):
            self.calls += 1
            raise RuntimeError("airtable down")

        def create_signal(self, _fields):
            raise AssertionError("no signal after the lead write failed")

        def link_lead(self, *_args):
            raise AssertionError("no link")

    store = Once()
    result = run_public_intake(
        dry_run=False,
        store=store,
        fetcher=lambda _since: {"permits": [VALLETTE], "cpc": [], "errors": []},
        today=TODAY,
        cap=3,
        lookback=21,
    )
    assert result["created"] == 0
    assert result["failed"] == 1
    assert store.calls == 1


def test_dry_run_and_a_dead_feed_do_not_write():
    store = MemoryIntakeStore()
    dry = run_public_intake(
        dry_run=True,
        store=store,
        fetcher=lambda _since: _feed(),
        today=TODAY,
        cap=5,
        lookback=21,
    )
    assert dry["wrote"] is False
    assert store.leads == []
    assert dry["candidates"] >= 1
    dead = run_public_intake(
        dry_run=False,
        store=store,
        fetcher=lambda _since: {"permits": [], "cpc": [], "errors": ["permits: timed out"]},
        today=TODAY,
    )
    assert dead["ok"] is False
    assert store.leads == []


def test_contractor_research_does_not_chase_the_homeowner_phone():
    contractor = {
        "source": "Permit",
        "permit_number": "26-28298-RENO",
        "project_type": "Bathroom",
        "notes": "Party: contractor-of-record",
        "company": "Quillen Construction Group LLC",
    }
    owner = {
        "source": "Permit",
        "permit_number": "26-30001-RENO",
        "project_type": "Bathroom",
        "notes": "Party: owner-builder",
    }
    assert is_residential_permit(contractor) is False
    assert is_residential_permit(owner) is True
    assert is_residential_permit({
        "source": "Permit",
        "permit_number": "23-100",
        "project_type": "bathroom remodel",
    }) is True


def test_owner_builder_mission_is_a_visit_and_city_planning_cannot_be_texted():
    owner = {
        "source": "Permit",
        "project_address": "422 Vallette St, New Orleans, LA",
        "permit_description": "remodel of a bathroom",
        "contact_phone": "504-231-8890",
        "notes": "Party: owner-builder",
    }
    assert guard_phone_text_mission("Call Today", owner) == "Visit Property"
    assert phone_text_block_reason(owner) == "permit-or-sale-no-consent"
    planning = {
        "source": "Other ",
        "project_address": "327 Tchoupitoulas St, New Orleans, LA",
        "project_type": "Commercial renovation - restrooms/interior",
        "notes": "Party: city-planning",
    }
    assert disposition(planning) == KEEP_MAIL_DOOR
    with_phone = dict(planning, contact_phone="504-231-8890")
    assert phone_text_block_reason(with_phone) == "public-record-no-consent"
    assert guard_phone_text_mission("Send Text", with_phone) == "Research First"


class _Table:
    def __init__(self, rows):
        self.rows = rows

    def all(self, fields=None):
        return [
            {"fields": {k: v for k, v in row.items() if not fields or k in fields}}
            for row in self.rows
        ]


def _airtable_store(leads, raw):
    from services.public_intake_service import AirtableIntakeStore

    store = AirtableIntakeStore.__new__(AirtableIntakeStore)
    store._leads = _Table(leads)
    store._raw = _Table(raw)
    return store


def _raw_row(status):
    row = {
        "Source Record ID": "26-28298-RENO",
        "Dedupe Key": "nola_blds_permits|26-28298-RENO",
        "Signal ID": "nola_blds_permits|26-28298-RENO",
    }
    if status is not None:
        row["Promotion Status"] = status
    return row


def test_an_unjudged_raw_copy_does_not_hide_a_permit():
    """Dec 24, 2026: Make copied a permit at 11:16 UTC and the 13:02 intake skipped it."""
    for status in (None, "", "Raw"):
        known = _airtable_store([], [_raw_row(status)]).known_keys()
        picked = select_candidates([normalize_permit(VALLETTE)], known, today=TODAY, lookback=21, cap=12)
        assert [item["fit"].record_id for item in picked] == ["26-28298-RENO"], status


def test_a_judged_or_passed_signal_still_blocks_a_repeat():
    for status in (
        "AI Decided",
        "Promoted to Leads",
        "Passed by Ryan: Wrong trade",
        "Disqualified: weak permit/admin signal",
    ):
        known = _airtable_store([], [_raw_row(status)]).known_keys()
        assert select_candidates(
            [normalize_permit(VALLETTE)], known, today=TODAY, lookback=21, cap=12
        ) == [], status


def test_a_permit_already_on_the_leads_list_is_never_added_twice():
    known = _airtable_store([{"Permit number": "26-28298-RENO"}], [_raw_row("Raw")]).known_keys()
    assert select_candidates(
        [normalize_permit(VALLETTE)], known, today=TODAY, lookback=21, cap=12
    ) == []
