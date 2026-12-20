"""The send gate blocks the Dec 18, 2026 batch's wrong sends.

Every description below is copied from a lead Chief emailed that day.
"""
from services import outreach_policy as policy
from services.followup_clock_service import first_name as clock_first_name
from services.lockin_service import first_name as lockin_first_name
from services.permit_fit import person_first_name, scope_verdict


def _lead(**extra):
    base = {
        "id": "recTEST",
        "name": "3219 Joseph St, New Orleans, LA 70125",
        "address": "3219 Joseph St, New Orleans, LA 70125",
        "contact_email": "owner@example.com",
        "contact_name": "Pat Owner",
        "opportunity_type": "Bathroom",
        "lead_score": 80,
        "contact_confidence": "High",
        "first_message": "Hi Pat, Ryan with The Shirtless Handyman.",
    }
    base.update(extra)
    return base


def codes(result):
    return {f.code for f in result.blockers}


NEW_BUILD = ("New construction of a two-family, one story 2,456 sq.ft dewlling. "
             "3 bedroom 2 bath double (6 bedroom and 4 bathroom total)  with two driveways.")
DECK = "The Scope of Work includes the conversion of an existing open deck into a covered, screened deck."
STRUCTURAL = "Structural Renovation of residential home"
THREE_BATHS = ("Renovate three existing bathrooms. Remove existing floor and wall tile, toilets, vanities, "
               "and fixtures. Waterproof all standing showers and replace one existing bathtub.")
SPA = ("Convert finished 24x20 Backyard Play/Game room into a Home Spa to include: 1/2 Bath-Changing Room, "
       "Steam Shower, Sauna and Cold Plunge. Add HVAC 2 Zone Mini Split, Add New 12' Double Slider and "
       "New Entry Door Adjacent Garage")
FLOORS = ("Interior renovation of a two-story raised single-family home, new flooring, paint/sheetrock, "
          "cabinets, and bathroom updates with related plumbing and electrical work by licensed trades.")


def test_wrong_sends_are_blocked():
    for text in (NEW_BUILD, DECK, STRUCTURAL):
        assert scope_verdict(text), text
        result = policy.evaluate(_lead(permit_description=text))
        assert "not_my_trade" in codes(result), text
        assert not result.eligible


def test_good_sends_still_pass_the_trade_check():
    for text in (THREE_BATHS, SPA, FLOORS):
        assert scope_verdict(text) is None, text
        result = policy.evaluate(_lead(permit_description=text))
        assert "not_my_trade" not in codes(result), text


def test_no_permit_description_is_not_judged():
    # Property managers have no permit. The trade check stays out of their way.
    result = policy.evaluate(_lead())
    assert "not_my_trade" not in codes(result)


def test_teammate_flag_in_notes_blocks_the_send():
    notes = ("[2026-12-17 Pipeline Cleaner] FLAG FOR CHIEF/RYAN (NON-MICROCEMENT RESIDENTIAL CRAFT, "
             "$29,104): Scope is converting existing open deck to covered/screened deck.")
    result = policy.evaluate(_lead(permit_description=THREE_BATHS, notes=notes))
    assert "flagged_not_my_trade" in codes(result)


def test_passed_lead_is_blocked():
    assert "lead_passed" in codes(policy.evaluate(_lead(rejection_reason="Wrong trade")))
    assert "lead_passed" in codes(policy.evaluate(_lead(hunt_status="Rejected")))
    # airtable_service names the same column "outcome".
    assert "lead_passed" in codes(policy.evaluate(_lead(outcome="Commercial")))
    assert "lead_passed" not in codes(policy.evaluate(_lead(hunt_status="Pursue")))


def test_company_greeting_is_blocked():
    lead = _lead(contact_name="Maumus Gunn LLC (permit applicant; property ownership unconfirmed)",
                 first_message="Hey Maumus, it looks like you're working on refinishing the floors.")
    assert "greeting_uses_company_name" in codes(policy.evaluate(lead))
    ok = _lead(contact_name="Maumus Gunn LLC", first_message="Hi there, Ryan with The Shirtless Handyman.")
    assert "greeting_uses_company_name" not in codes(policy.evaluate(ok))
    person = _lead(contact_name="Alex Hill — Ladcon Builds (GC)", first_message="Hi Alex, Ryan here.")
    assert "greeting_uses_company_name" not in codes(policy.evaluate(person))


def test_first_names_skip_companies():
    assert person_first_name("Maumus Gunn LLC (permit applicant)") == ""
    assert person_first_name("MGI Construction LLC (GC)") == ""
    assert person_first_name("Alex Hill — Ladcon Builds (GC)") == "Alex"
    assert person_first_name("Jack Egle / Felicity Property Co.") == "Jack"
    assert person_first_name("Dominic Godbold (GC)") == "Dominic"
    assert lockin_first_name({"contact_name": "Maumus Gunn LLC"}) == ""
    assert clock_first_name({"decision_maker": "Maumus Gunn LLC"}) == ""
    assert clock_first_name({"decision_maker": "Terry Jackson (Owner, PMI New Orleans)"}) == "Terry"


def test_email_now_refuses_off_trade_sends():
    from services.outreach_policy import trade_block_message
    deck = _lead(permit_description=DECK)
    assert "Nothing was sent" in trade_block_message(deck, "Hi Pat, quick question.")
    company = _lead(contact_name="Maumus Gunn LLC")
    assert trade_block_message(company, "Hey Maumus, saw your floors.")
    good = _lead(permit_description=THREE_BATHS)
    assert trade_block_message(good, "Hi Pat, saw the bath remodel.") is None
    # A low score never stops a send Ryan chose.
    assert trade_block_message(_lead(lead_score=1, contact_confidence="Low")) is None
