"""What counts as a lead, using permits that reached Ryan's Leads table by mistake.

A lead names his work: a shower, a bathroom remodel, a plaster finish, new
floors or countertops. A neighborhood, a contractor of record or an interior
demo can rank a permit, but cannot make one a lead.
"""
from __future__ import annotations

from datetime import date

import pytest

from services.permit_fit import score_candidate, trade_scope

TODAY = date(2026, 12, 20)


def _permit(description: str, code: str = "RENO", **extra) -> dict:
    row = {
        "source_kind": "permit",
        "record_id": "26-00001-" + (code or "X"),
        "code": code,
        "type_name": "Renovation (Structural or Non-structural)",
        "description": description,
        "address": "5534 Garfield St",
        "contractor": "Some Builder LLC",
        "owner": "Jane Doe",
        "value": 40000,
        "issued_on": "2026-12-15",
        "zoning": "HU-RD2",
        "subdivision": "Uptown",
    }
    row.update(extra)
    return row


NOT_LEADS = [
    ("RENO", "EMERGENCY SHORING to support the front wall from buckling."),
    ("RENO", "Foundation repair of property"),
    ("RENO", "Foundation Repair and Leveling per executed contract"),
    ("RNVN", "Replace hurricane Ida damaged shutters for interior courtyard facing doors and sidelights."),
    ("RENO", "This application is for a non-structural permit to repair the existing site wall and patch small holes in the exterior masonry walls."),
    ("RENO", "Exterior repairs and restoration to the common areas of 1109 Royal Street, Units A-D."),
    ("RENO", "Deck and Patio cover addition"),
    ("RENO", "Elevate existing residence thru the city of New Orleans elevation grant program"),
    ("RENO", "Renovation of an existing two-family home. Scope consists of doors, painting, and cabinets."),
    ("RNVN", "Renovation of an existing residential building into a finished white box."),
    ("RENO", "Interior remodel of an existing FedEx Office Business Center located within the Hilton Hotel"),
    ("RENO", "Interior renovation of all existing guest room floors 2-5. No exterior or courtyard work is included."),
    ("RENO", "Buildout of bar top and installation of bar equipment at existing hotel lobby."),
    ("RENO", "Interior renovation in an existing restaurant. Scope: swap of finishes, cabinetry, and light fixtures."),
    ("RENO", "Work on the second floor. Equipment swap of an existing Cath Lab at Baptist Medical Center."),
    ("RENO", "Renovation and expansion of an existing Dental Office."),
    ("RENO", "Interior and Exterior renovation, maintenance and repair work at Redemptorist Elderly Apartments."),
    ("RENO", "Non-structural renovation of an existing 146-unit apartment building including flooring and plumbing fixtures."),
    ("RENO", "T-Mobile proposes to remove (3) antennas, (3) radios, and (3) sector mounts."),
    ("DEMI", "Remove interior wall covering (plaster/sheetrock) and dispose of debris"),
    ("DEMI", "Exploratory demolition to uncover existing conditions. Removal of existing cabinets and plumbing fixtures."),
    ("RNVS", "Structural Renovation of residential home"),
    ("RENO", "mechanicals, lvl beam, finish trades per approved plans"),
    ("RENO", "Replacing rotted tongue and groove flooring for balcony. Using pressure treated tongue and groove flooring."),
    ("ELEC", "Electrical work at secon floor renovation per plan"),
    ("NEWC", "New construction of 2385 square ft 3 bedroom 2 bathroom double"),
    ("NEWC", "New construction of a 2,638 sq ft, 2-story, duplex. Each unit to have 3 beds and 2.5 baths."),
    ("HVAC", "Mechanical HVAC. Install a 2.5-ton heat pump system with ductwork. Kitchen hood vent. Bathroom vent and dryer vent"),
    ("ELEC", "rewire sunroom, utility room, bathroom, and kitchen"),
    ("ELEC", "Rewire a 4-bedroom 4- bath single family house and a 2-bedroom 2-bath detached apartment"),
    ("ELEC", "Convert Garage/Shop to Home Office. Add Switches, Lights and Receptacles. Add Bathroom Exhaust Fan"),
]


@pytest.mark.parametrize("code,description", NOT_LEADS)
def test_work_outside_his_trade_is_not_a_lead(code, description):
    fit = score_candidate(_permit(description, code=code), today=TODAY)
    assert not fit.keep, (description, fit.score, fit.reasons)


LEADS = [
    ("RENO", "remodel of a bathroom, redoing plumbing and electrical"),
    ("RNVN", "Bathroom remodel; converting tub to shower."),
    ("RENO", "Aesthetic Remodeling of 3 bathrooms. Paint, tile, fixtures reset."),
    ("RENO", "Selective demolition and new partitions to create an additional bathroom."),
    ("RENO", "Convert finished 24x20 Backyard Play/Game room into a Home Spa to include: 1/2 Bath-Changing Room, Steam Shower, Sauna and Cold Plunge."),
    ("RENO", "Repair drywall, install flooring, new windows, exterior door, bathroom renovation and kitchen renovation."),
    ("RENO", "Interior renovation. Included will be repairing and refinishing original wood floors; adding new subfloor and tile in kitchen, office and bathroom."),
    ("RENO", "Renovation of second floor. Renovations consisting of drywall, flooring, partial electrical, plumbing and HVAC, balcony deck flooring."),
    ("RENO", "Kitchen remodel with new countertops and backsplash."),
    ("RNVN", "Install Venetian plaster in the living room and entry hall."),
    ("PLMB", "Plumbing - Remodel master bath. Add first floor laundry room."),
    ("ELEC", "Electrical for bathroom remodel"),
    ("RENO", "Interior renovations limited to remodeling an existing kitchen and relocation of washer/dryer."),
    ("RENO", "Renovation of a single family residence. Scope includes kitchen upgrades and new backsplash."),
    ("PLMB", "Install new PLBM for bathroom addition, including lavatory, toilet, shower, sanitary waste."),
    ("RNVN", "Hvac replacement and repairs, sheetrock repairs and paint, install laminate and tile floors"),
    ("RNVS", "Renovation of a home due to a fire. Scope includes drywall, floors, trim, paint, counters."),
]


@pytest.mark.parametrize("code,description", LEADS)
def test_his_kind_of_work_is_a_lead(code, description):
    fit = score_candidate(_permit(description, code=code), today=TODAY)
    assert fit.keep, (description, fit.score, fit.reasons)


def test_room_counts_and_plaster_tear_out_are_not_trade_words():
    assert "bath" not in trade_scope("Each unit to have 3 beds and 2.5 baths").lower()
    assert "bath" not in trade_scope("4 bed/3.5 bath, two story").lower()
    assert "bath" in trade_scope("Aesthetic Remodeling of 3 bathrooms").lower()
    assert "plaster" not in trade_scope("Remove interior wall covering (plaster/sheetrock)").lower()
    assert "plaster" in trade_scope("New Venetian plaster finish in the hall").lower()


def test_a_street_name_does_not_make_a_home_commercial():
    fit = score_candidate(
        _permit("Bathroom remodel; converting tub to shower.", address="900 Convention Center Blvd"),
        today=TODAY,
    )
    assert fit.keep


def test_neighborhood_and_contractor_alone_no_longer_qualify():
    fit = score_candidate(
        _permit("Renovation of existing 2-story single family residence. Plumbing, electrical & mechanical"),
        today=TODAY,
    )
    assert not fit.keep
