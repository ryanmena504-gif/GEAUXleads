"""Trade Partner Finder: read-only, locked until Ryan says yes."""
from services import discovery_service as ds
from services.csv_export_service import build_csv


class _FakeReader:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


def _row(rid, name, fit, gate=None, email="owner@example.com", phone="504-555-0100"):
    row = {
        "id": rid,
        "created_time": "2026-12-21T18:00:00.000Z",
        "business": name,
        "partner_type": "Interior Designer",
        "fit": fit,
        "public_business_email": email,
        "public_business_phone": phone,
        "linkedin_link": "https://www.linkedin.com/search/results/people/?keywords=x",
    }
    if gate is not None:
        row["outreach_gate"] = gate
    return row


def _use(monkeypatch, rows):
    monkeypatch.setattr(ds, "get_trade_partner_reader", lambda: _FakeReader(rows))


def test_new_records_are_locked_and_hide_contact(monkeypatch):
    _use(monkeypatch, [_row("rec1", "Studio A", 5)])
    [item] = ds.list_trade_partners()
    assert item["outreach_ready"] is False
    assert item["outreach_gate"] == "Locked - needs Ryan's yes"
    assert item["email"] is None and item["phone"] is None
    assert item["has_email"] is True and item["has_phone"] is True
    assert item["linkedin_url"].startswith("https://www.linkedin.com/search/")


def test_only_ryans_value_unlocks(monkeypatch):
    rows = [
        _row("rec1", "Bot said approved", 4, gate="Approved"),
        _row("rec2", "Bot said cleared", 4, gate="cleared"),
        _row("rec3", "Ryan said yes", 4, gate="Ready to pitch"),
    ]
    _use(monkeypatch, rows)
    ready = {i["id"]: i for i in ds.list_trade_partners()}
    assert ready["rec1"]["outreach_ready"] is False
    assert ready["rec2"]["outreach_ready"] is False
    assert ready["rec3"]["outreach_ready"] is True
    assert ready["rec3"]["email"] == "owner@example.com"
    assert [i["id"] for i in ds.list_trade_partners("ready")] == ["rec3"]
    assert ds.trade_partner_status_counts() == {"all": 3, "ready": 1, "locked": 2}


def test_best_fit_first(monkeypatch):
    _use(monkeypatch, [_row("a", "Zed", 3), _row("b", "Alpha", 5), _row("c", "Beta", 5)])
    assert [i["name"] for i in ds.list_trade_partners()] == ["Alpha", "Beta", "Zed"]


def test_csv_leaves_locked_contacts_blank(monkeypatch):
    _use(monkeypatch, [_row("rec1", "Studio A", 5)])
    body = build_csv("trade_partners", ds.list_trade_partners())
    assert "owner@example.com" not in body
    assert "Studio A" in body


def test_no_reader_means_empty(monkeypatch):
    monkeypatch.setattr(ds, "get_trade_partner_reader", lambda: None)
    assert ds.list_trade_partners() == []
    assert ds.trade_partner_status_counts() == {}
