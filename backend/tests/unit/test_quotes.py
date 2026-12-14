from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from services import quote_airtable, quote_pricing as pricing, quote_workflow as quotes
from services import followup_clock_service as clock
from services import airtable_lists, airtable_service, intake_delivery, opportunity_service, send_log

NOW = datetime(2026, 12, 7, 18, tzinfo=timezone.utc)
PHONE = "+15045550124"
LEAD_ID = "rec" + "L" * 14
JOB_ID = "rec" + "J" * 14
TOKEN = "A" * 32


def _value(row, path):
    if path == "versions.hash":
        return row.get("versions", [{}])[-1].get("hash")
    for key in path.split("."):
        row = row.get(key, {}) if isinstance(row, dict) else {}
    return row


class Collection:
    def __init__(self):
        self.rows = []

    def insert_one(self, row):
        self.rows.append(deepcopy(row))

    def _find(self, query):
        def match(row, key, expected):
            observed = _value(row, key)
            if isinstance(expected, dict):
                if "$gt" in expected:
                    return isinstance(observed, datetime) and observed > expected["$gt"]
                if "$in" in expected:
                    return observed in expected["$in"]
            return observed == expected
        return next((row for row in self.rows if all(match(row, k, v) for k, v in query.items())), None)

    def find_one(self, query):
        return deepcopy(self._find(query))

    def find_one_and_update(self, query, changes, **_kwargs):
        row = self._find(query)
        if row is None:
            return None
        for operation, fields in changes.items():
            for path, value in fields.items():
                target = row
                *parents, name = path.split(".")
                for parent in parents:
                    target = target.setdefault(parent, {})
                if operation == "$set":
                    target[name] = deepcopy(value)
                elif operation == "$push":
                    target.setdefault(name, []).append(deepcopy(value))
                elif operation == "$unset":
                    target.pop(name, None)
        return deepcopy(row)

    def update_one(self, query, changes):
        self.find_one_and_update(query, changes)


@pytest.fixture
def card(monkeypatch):
    path = Path(__file__).parents[2] / "config/rate_card.example.json"
    monkeypatch.delenv("RATE_CARD_JSON", raising=False)
    monkeypatch.setenv("RATE_CARD_FILE", str(path))
    return pricing.load_card()


def walkthrough(**changes):
    return pricing.Walkthrough.model_validate({
        "lead_id": LEAD_ID, "address": "New Orleans", "job_type": "stable_tub_to_shower",
        "areas": [{"name": "Shower", "sqft": "30.00"}], "notes": "Replace shower surround.",
        "checked_stable": True, **changes,
    })


def test_package_base_overage_add_on_deposit_and_rounding(card):
    result = pricing.estimate(card, walkthrough(
        areas=[{"name": "Shower", "sqft": "30.01"}], add_ons=["haul_off"],
    ))
    assert [(line["amount"], line["floor"]) for line in result["lines"]] == [
        (1500, 1200), (251, 201), (200, 100),
    ]
    assert result["total"] == 1951 and result["deposit"] == 976 and result["balance"] == 975
    with pytest.raises(pricing.PricingError, match="stable"):
        pricing.estimate(card, walkthrough(checked_stable=False))


def test_sqft_minimum_complexity_floor_and_minimum_job_total(card):
    data = walkthrough(job_type="microcement_shower", areas=[{"name": "Shower", "sqft": "5"}],
                       proposed_total="4.00", complexity="detailed")
    result = pricing.estimate(card, data)
    assert result["lines"][0] == {"label": "Microcement shower", "amount": 660, "floor": 440, "sqft": "20"}
    assert result["lines"][1]["amount"] == -260
    assert result["minimum"] == 1000
    assert len(result["floor_issues"]) == 2


@pytest.fixture
def workflow(monkeypatch, card):
    collection = Collection()
    lead = {"id": LEAD_ID, "decision_maker": "Sam", "phone": PHONE, "source": "phone/text"}
    sms, audit = [], []
    monkeypatch.setattr(quotes, "db", lambda: SimpleNamespace(quotes=collection))
    monkeypatch.setattr(quotes, "now", lambda: NOW)
    monkeypatch.setattr(quotes, "get_lead", lambda *a, **k: lead)
    monkeypatch.setattr(quotes.quote_photos, "references", lambda *_: ([], JOB_ID))
    monkeypatch.setattr(quotes, "_phone_policy", lambda *_: PHONE)
    monkeypatch.setattr(quotes.secrets, "token_urlsafe", lambda *_: TOKEN)
    monkeypatch.setattr(quotes, "get_audit_log", lambda: SimpleNamespace(record=lambda **event: audit.append(event)))
    def create_message(**message):
        sms.append(message)
        return SimpleNamespace(sid="SM" + "a" * 32)

    client = SimpleNamespace(messages=SimpleNamespace(create=create_message))
    monkeypatch.setattr(quotes.contact, "twilio_client", lambda: client)
    monkeypatch.setattr(quotes.contact, "from_number", lambda: "+15042300550")
    monkeypatch.setattr(send_log, "log_send", lambda **_: pytest.fail("Quote SMS must not write to the Outreach Log"))
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.setenv("PUBLIC_BACKEND_URL", "https://api.example")
    monkeypatch.setenv("CASHAPP_HANDLE", "example")
    monkeypatch.delenv("CASHAPP_URL", raising=False)
    monkeypatch.delenv("VENMO_URL", raising=False)
    monkeypatch.setenv("APP_PASSWORD", "staff")
    return SimpleNamespace(sms=sms, audit=audit, collection=collection)


def test_send_under_floor_requires_explicit_audited_override(workflow, monkeypatch):
    drafts = quotes.draft(walkthrough(proposed_total="5.00"))
    quote_id = str(drafts["_id"])
    revision = drafts["versions"][-1]["hash"]
    monkeypatch.setattr(quote_airtable, "sync", lambda *a, **k: pytest.fail("Airtable write before deposit"))
    for kwargs in ({}, {"override": True}, {"reason": "Approved exception"}):
        with pytest.raises(quotes.QuoteError, match="below the floor"):
            quotes.send(quote_id, quotes.SendQuote(version_hash=revision, **kwargs))
    assert not workflow.sms
    result = quotes.send(quote_id, quotes.SendQuote(version_hash=revision, override=True, reason="Approved exception"))
    assert result["status"] == "sent" and result["override"]["used"]
    assert result["audit"][0]["event"] == "floor_override"
    assert result["audit"][0]["reason"] == "Approved exception"
    assert workflow.audit[0]["action"] == "quote_floor_override"
    assert len(workflow.sms) == 1 and f"https://site.example/q/{TOKEN}" in workflow.sms[0]["body"]
    assert "$" not in workflow.sms[0]["body"]
    assert "status_callback" not in workflow.sms[0]
    assert result["token_hash"] != TOKEN


def test_missing_deposit_blocks_send(workflow, monkeypatch, card):
    monkeypatch.setattr(pricing, "load_card", lambda: card.model_copy(update={"deposit_pct": None}))
    saved = quotes.draft(walkthrough())
    with pytest.raises(quotes.QuoteError, match="deposit_pct"):
        quotes.send(str(saved["_id"]), quotes.SendQuote(version_hash=saved["versions"][-1]["hash"]))
    assert not workflow.sms


def _sent():
    item = quotes.draft(walkthrough())
    quote_id = str(item["_id"])
    version = item["versions"][-1]["hash"]
    quotes.send(quote_id, quotes.SendQuote(version_hash=version))
    return quote_id, version


def test_public_token_gates_quote_and_signature_is_bound_to_version(workflow, monkeypatch):
    from server import app

    client = TestClient(app)
    prefix = "/api/quotes/public/"
    unknown = client.get(prefix + "B" * 32)
    assert unknown.status_code == 404
    assert unknown.json() == client.get(prefix + "not-a-token").json()
    assert client.get("/api/quotes").status_code == 401
    quote_id, version = _sent()
    path = prefix + TOKEN
    opened = client.get(path)
    assert opened.status_code == 200
    assert "noindex" in opened.headers["X-Robots-Tag"]
    data = opened.json()
    assert data["status"] == "viewed"
    assert "floor" not in data["lines"][0] and "floor" not in data
    assert data["payment_links"] == []
    assert quotes.by_id(quote_id)["viewed_at"] == NOW
    monkeypatch.setattr(quotes, "now", lambda: NOW + timedelta(minutes=1))
    client.get(path)
    assert quotes.by_id(quote_id)["viewed_at"] == NOW
    body = {"name": "Sam", "agree": True, "version_hash": "a" * 64}
    assert client.post(path + "/sign", json=body).status_code == 409
    body["version_hash"] = version
    signed = client.post(path + "/sign", json=body, headers={"User-Agent": "Quote test browser"})
    assert signed.status_code == 200
    assert signed.json()["status"] == "signed" and signed.json()["payment_links"][0]["method"] == "Cash App"
    signature = quotes.by_id(quote_id)["signature"]
    assert signature["name"] == "Sam" and signature["version_hash"] == version and signature["ip"] == "testclient"
    assert signature["user_agent"] == "Quote test browser"
    assert signature["at_chicago"].endswith("-06:00") and signature["at_utc"].endswith("+00:00")
    monkeypatch.setattr(quotes, "now", lambda: NOW + timedelta(days=40))
    assert client.get(path).json() == unknown.json()
    assert client.post(path + "/sign", json=body).status_code == 404


def test_confirmation_updates_airtable_and_texts_once(workflow, monkeypatch):
    sync = []
    def fake_sync(record, *, save_job):
        sync.append(record)
        save_job(JOB_ID)

    monkeypatch.setattr(quote_airtable, "sync", fake_sync)
    quote_id, version = _sent()
    data = quotes.Payment(amount="9.00", method="Venmo", reference="verified")
    with pytest.raises(quotes.QuoteError, match="must sign"):
        quotes.deposit(quote_id, data)
    quotes.sign(TOKEN, quotes.Signature(name="Sam", agree=True, version_hash=version), "127.0.0.1", "agent")
    assert len(workflow.sms) == 1 and not sync
    result = quotes.deposit(quote_id, data)
    assert result["status"] == "deposit confirmed" and result["airtable_job_id"] == JOB_ID
    assert result["payment"]["amount"] == 900
    assert result["payment"]["reference"] == "verified"
    assert result["audit"][0]["event"] == "deposit_confirmed"
    assert result["delivery"] == {"quote_sms": "sent", "airtable": "updated", "deposit_sms": "sent"}
    assert quotes.deposit(quote_id, data) == result
    assert len(sync) == 1 and len(workflow.sms) == 2
    assert "Deposit received: $9.00. Balance due when the work is done: $8.50." in workflow.sms[1]["body"]
    assert "status_callback" not in workflow.sms[1]


@pytest.mark.parametrize("stage", ["quote-sent", clock.STAGE_YES])
def test_airtable_updates_existing_job_and_lead_without_typecast(workflow, monkeypatch, stage):
    quote_id, version = _sent()
    quotes.sign(TOKEN, quotes.Signature(name="Sam", agree=True, version_hash=version), "", "")
    record = quotes.by_id(quote_id)
    record["payment"] = {"amount": 900, "method": "Venmo", "at_chicago": "2026-12-07T12:00:00-06:00",
                         "at_utc": NOW.isoformat()}

    def field(name, kind, id=None, **options):
        return SimpleNamespace(name=name, id=id or name, type=kind, options=SimpleNamespace(**options))
    def select(name, id, *values):
        return field(name, "singleSelect", id, choices=[SimpleNamespace(name=value) for value in values])
    j = quote_airtable.JOB
    fields = [
        field("Name", "singleLineText", j["name"]), field("Lead", "multipleRecordLinks", j["lead"], linked_table_id=intake_delivery.LEADS),
        field("Quote Amount", "currency", j["quote"]), field("Deposit", "currency", j["deposit"]),
        field("Deposit Date", "date", j["date"]), field("Sq Ft", "number", j["sqft"]),
        select("Status", j["status"], "scheduled", "deposit received"), select("Job Type", j["type"], "tub-to-shower"),
        select("Source", j["source"], "phone/text"),
    ]
    lead_fields = [
        field("Jobs", "multipleRecordLinks", linked_table_id=intake_delivery.JOBS),
        field("Job won", "checkbox"), field("Activity Log", "multilineText"),
        field("Estimated job value", "currency"), field("Closed revenue", "formula"), select("Status", "Status", "Won"),
        field("Next Touch", "date", "fldNextTouch"),
    ]
    writes = []
    def table(name, schema, example):
        return SimpleNamespace(schema=lambda: SimpleNamespace(fields=schema),
                               get=lambda *_a, **_k: {"fields": example},
                               update=lambda rid, fields, **kw: writes.append((name, rid, fields, kw)),
                               create=lambda *_a, **_k: pytest.fail("should use linked job"))

    job = table("jobs", fields, {j["lead"]: [LEAD_ID], j["status"]: "scheduled"})
    next_touch = "2026-12-09"
    lead_data = {"Jobs": [JOB_ID], "Activity Log": "older", "Clock Stage": stage, "Next Touch": next_touch}
    lead = table("leads", lead_fields, lead_data)
    lead.get = lambda _rid: {"id": LEAD_ID, "fields": lead_data.copy()}
    lead.all = lambda: [lead.get(LEAD_ID)]
    write_lead = lead.update

    def update_lead(rid, changes, **kwargs):
        write_lead(rid, changes, **kwargs)
        names = {item.id: item.name for item in lead_fields}
        lead_data.update({names[key]: value for key, value in changes.items()})

    lead.update = update_lead
    lead_schema = SimpleNamespace(id=intake_delivery.LEADS, name="Leads", fields=lead_fields + [
        select("Clock Stage", "fldClockStage", "quote-sent", clock.STAGE_YES),
    ])
    base = SimpleNamespace(table=lambda tid: job if tid == intake_delivery.JOBS else lead,
                           schema=lambda: SimpleNamespace(tables=[lead_schema]))
    api = SimpleNamespace(base=lambda *_: base, table=lambda *_: lead)
    monkeypatch.setenv("AIRTABLE_ENABLED", "true")
    monkeypatch.setenv("AIRTABLE_API_KEY", "fake")
    monkeypatch.setattr(quote_airtable.airtable_client, "make_api", lambda _: api)
    monkeypatch.setattr(airtable_service, "make_api", lambda _: api)
    service = airtable_service.AirtableOpportunityService("fake", intake_delivery.BASE, intake_delivery.LEADS)
    monkeypatch.setattr(opportunity_service, "_service_singleton", service)
    airtable_lists.invalidate_reader(service, lead)
    due = NOW + timedelta(days=2)
    before = clock.tick(service.all(), now=due, dry_run=True)
    assert before[0]["kind"] == "followup"
    saved = []
    quote_airtable.sync(record, save_job=saved.append)
    assert saved == [JOB_ID]
    assert writes[0][0:2] == ("jobs", JOB_ID)
    assert writes[0][2][j["status"]] == "deposit received"
    assert writes[0][2][j["quote"]] == 17.5 and writes[0][2][j["deposit"]] == 9
    assert writes[1][2]["Job won"] and writes[1][2]["Jobs"] == [JOB_ID]
    assert "deposit_confirmed" in writes[1][2]["Activity Log"] and "Closed revenue" not in writes[1][2]
    assert all(write[3] == {"typecast": False} for write in writes)
    if stage == "quote-sent":
        assert "No deposit has come in" in before[0]["text"]
        assert writes[1][2]["fldNextTouch"] is None
        assert clock.tick(service.all(), now=due, dry_run=True) == []
    else:
        assert "fldNextTouch" not in writes[1][2]


def test_quote_summary_exposes_sent_at_viewed_at_and_deposit(workflow):
    from services import quote_routes

    quote_id, _version = _sent()
    sent_summary = quote_routes._summary(quotes.by_id(quote_id))
    assert sent_summary["status"] == "sent"
    assert sent_summary["sent_at"] == NOW
    assert sent_summary["viewed_at"] is None
    assert sent_summary["deposit"] == 875

    quotes.viewed(TOKEN)
    viewed_summary = quote_routes._summary(quotes.by_id(quote_id))
    assert viewed_summary["status"] == "viewed"
    assert viewed_summary["sent_at"] == NOW
    assert viewed_summary["viewed_at"] == NOW
    assert viewed_summary["deposit"] == 875
