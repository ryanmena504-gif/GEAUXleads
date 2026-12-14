"""Manual Notes, contact fields, and touch-log persistence on opportunity records."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from services import airtable_service as at_svc


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    from services.opportunity_service import reset_opportunity_service

    reset_opportunity_service()
    from server import app

    with TestClient(app) as test_client:
        yield test_client


def _first_opp_id(client: TestClient) -> str:
    res = client.get("/api/opportunities", headers={"x-app-password": "pw"})
    assert res.status_code == 200
    items = res.json()
    assert items
    return items[0]["id"]


def test_airtable_allowlist_covers_manual_notes_contact_and_activity_fields():
    expected = {
        "notes": "Notes",
        "decision_maker": "Contact name",
        "company": "Contact company",
        "phone": "Contact phone",
        "email": "Contact email",
        "activity_log": "Activity Log",
    }
    for snake, at_name in expected.items():
        assert at_svc.WRITE_ALIAS[snake] == at_name
        assert at_name in at_svc.EDITABLE_FIELDS


def test_patch_fields_persists_notes_and_manual_contact_fields(client):
    opp_id = _first_opp_id(client)
    headers = {"x-app-password": "pw"}

    res = client.patch(
        f"/api/opportunities/{opp_id}/fields",
        json={
            "decision_maker": "  Raymond Armant  ",
            "company": " Trapolin-Peer Architects ",
            "email": "RARMANT@TrapolinPeer.com",
            "phone": "(504) 523-2772",
            "notes": "Zoning Docket 010/27 — 511 Esplanade Ave\nTouch 1 emailed Dec 14, 2026.",
            "next_follow_up": "2026-12-17",
        },
        headers=headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["decision_maker"] == "Raymond Armant"
    assert body["company"] == "Trapolin-Peer Architects"
    assert body["email"] == "rarmant@trapolinpeer.com"
    assert body["phone"] == "(504) 523-2772"
    assert "Zoning Docket 010/27" in body["notes"]
    assert body["next_follow_up"] == "2026-12-17"


def test_patch_fields_rejects_invalid_email_and_phone(client):
    opp_id = _first_opp_id(client)
    headers = {"x-app-password": "pw"}

    bad_email = client.patch(
        f"/api/opportunities/{opp_id}/fields",
        json={"email": "not-an-email"},
        headers=headers,
    )
    assert bad_email.status_code == 422

    bad_phone = client.patch(
        f"/api/opportunities/{opp_id}/fields",
        json={"phone": "123"},
        headers=headers,
    )
    assert bad_phone.status_code == 422


def test_post_activity_logs_manual_touch_and_collapses_newlines(client):
    opp_id = _first_opp_id(client)
    headers = {"x-app-password": "pw"}

    res = client.post(
        f"/api/opportunities/{opp_id}/activity",
        json={
            "type": "email",
            "note": "Touch 1 emailed Raymond Armant (rarmant@trapolinpeer.com)\nDec 14, 2026 9:11 AM CT",
        },
        headers=headers,
    )
    assert res.status_code == 200
    timeline = res.json()["activity_timeline"]
    assert timeline
    latest = timeline[0]
    assert latest["type"] == "email"
    assert "\n" not in latest["note"]
    assert "Raymond Armant" in latest["note"]
    assert "9:11 AM CT" in latest["note"]
