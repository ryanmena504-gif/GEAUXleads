from datetime import datetime, timezone
from io import BytesIO
import logging
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from services import intake_delivery as delivery, intake_routes as routes, intake_schedule as schedule, intake_store as store
from services import outbound_contact as contact

TOKEN = "A" * 32
PHONE = "+15045550124"


def at(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class IntakeLeads:
    def __init__(self):
        self.data = {}

    def find_one(self, values, **_kw):
        return next((row for row in self.data.values() if all(row.get(k) == v for k, v in values.items())), None)

    def find_one_and_update(self, values, operations, **_kw):
        if "phone_key" in values:
            for row in self.data.values():
                if row.get("phone_key") == values["phone_key"] and row["source"] == "missed_call" and "airtable_id" not in row:
                    row.update(operations["$set"])
                    return row
            return None
        return self.data.setdefault(values["_id"], {**values, **operations["$setOnInsert"]})


def test_tokens_are_unique_stable_and_bind_a_parked_caller(monkeypatch):
    db = SimpleNamespace(intake_leads=IntakeLeads())
    monkeypatch.setattr(store, "ready", lambda: db)
    original = store.issue_lead(identity="missed:" + PHONE, name="Sam", phone=PHONE, source="missed_call")
    duplicate = store.issue_lead(identity="missed:" + PHONE, phone=PHONE, source="missed_call")
    other = store.issue_lead(identity="web_form:123", phone="+15045550125", source="web_form")
    linked = store.issue_lead(identity="airtable:rec123", airtable_id="rec123", phone=PHONE, source="lead")
    assert store.TOKEN_RE.fullmatch(original["token"])
    assert original["token"] == duplicate["token"] == linked["token"]
    assert original["token"] != other["token"]
    assert store.token_lead(linked["token"])["name"] == "Sam"
    assert store.token_lead("bad token") is None


def test_default_slots_use_chicago_time_across_dst_and_sunday_is_closed():
    slots = schedule.available_slots(schedule.DEFAULT, at("2026-03-07T12:00Z"), [])
    assert at("2026-03-07T15:00Z") in slots  # Saturday 9 AM CST
    assert not any(slot.astimezone(schedule.CHICAGO).date().day == 8 for slot in slots)
    assert at("2026-03-09T14:00Z") in slots  # Monday 9 AM CDT
    assert at("2026-03-09T15:00Z") not in slots


def test_buffer_boundaries_daily_cap_and_manual_block():
    now = at("2026-12-07T12:00Z")
    slots = schedule.available_slots(schedule.DEFAULT, now, [at("2026-12-07T16:00Z")])
    assert at("2026-12-07T15:00Z") not in slots  # overlaps 10 AM visit
    assert at("2026-12-07T17:00Z") not in slots
    assert at("2026-12-07T19:00Z") in slots
    slots = schedule.available_slots(schedule.DEFAULT, now, [at(h) for h in (
        "2026-12-07T15:00Z", "2026-12-07T17:00Z", "2026-12-07T19:00Z",
    )])
    assert at("2026-12-07T21:00Z") not in slots  # enough room, but already three appointments
    assert at("2026-12-08T15:00Z") in slots
    slots = schedule.available_slots(
        schedule.Schedule(windows=schedule.DEFAULT.windows, blocked_dates=["2026-12-07"]), now, [],
        [(at("2026-12-08T16:30Z"), at("2026-12-08T17:00Z"))],
    )
    assert at("2026-12-07T15:00Z") not in slots
    assert at("2026-12-08T15:00Z") not in slots  # 9 AM visit ends at 10:30, no buffer
    slots = schedule.available_slots(schedule.DEFAULT, now, [at("2026-12-07T15:00Z")])
    assert at("2026-12-07T17:00Z") in slots  # exactly 30 minutes after the visit


def test_store_counts_earlier_visits_toward_todays_cap():
    def find(query, *args, **kwargs):
        return [{"slot": at(h)} for h in (
            "2026-12-07T15:00Z", "2026-12-07T17:00Z", "2026-12-07T19:00Z",
        ) if at(h) >= query["slot"]["$gte"]]

    db = SimpleNamespace(intake_jobs=SimpleNamespace(find=find),
                         intake_settings=SimpleNamespace(find_one=lambda *args, **kwargs: None))
    result = store.open_slots(db, at("2026-12-07T20:45Z"), ([], []))
    assert at("2026-12-07T21:00Z") not in result


@pytest.mark.parametrize("blocked_by", ["dnc", "stop", "suppression"])
def test_send_intake_link_skips_dnc_stop_and_suppression(monkeypatch, blocked_by):
    record = {"id": "rec123", "phone": PHONE, "status_raw": "Do Not Contact" if blocked_by == "dnc" else "New"}
    monkeypatch.setattr(delivery, "_caller_block", lambda *args: "opted out" if blocked_by == "stop" else None)
    monkeypatch.setattr(delivery, "opted_out", lambda _d: False)
    monkeypatch.setattr(delivery, "suppressed", lambda _p, _e: blocked_by == "suppression")
    monkeypatch.setattr(contact, "current_time", lambda: at("2026-12-07T18:00Z"))
    monkeypatch.setattr(delivery, "send_text", lambda *_a, **_k: pytest.fail("sent a blocked text"))
    with pytest.raises(contact.ContactRefused) as error:
        delivery.send_link(record)
    assert error.value.code == "opted_out"


def test_customer_receives_calendar_and_reschedule_links(monkeypatch):
    texts = []
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.setenv("PUBLIC_BACKEND_URL", "https://api.example")
    monkeypatch.setattr(delivery, "_caller_block", lambda *args: None)
    monkeypatch.setattr(delivery, "opted_out", lambda _d: False)
    monkeypatch.setattr(delivery, "suppressed", lambda _p, _e: False)
    monkeypatch.setattr(delivery, "send_text", lambda to, body, *_a, **_k: texts.append((to, body)) or "SM1")
    lead = {"token": TOKEN, "phone": PHONE, "source": "missed_call"}
    job = {"slot": at("2026-12-07T20:00Z"), "answers": {"phone": PHONE}}
    assert delivery.deliver("confirmation", lead, job, at("2026-12-07T18:00Z")) == "done"
    to, message = texts[0]
    assert to == PHONE
    assert "$" not in message
    assert f"https://api.example/api/intake/public/{TOKEN}/calendar.ics" in message
    assert f"https://site.example/start/{TOKEN}/reschedule" in message


@pytest.mark.parametrize(("status", "expected_status"), [
    ("intake received", "scheduled"), ("scheduled", "scheduled"),
    ("quoted", "quoted"), ("deposit received", "deposit received"),
    ("in progress", "in progress"), ("invoiced", "invoiced"), ("paid", "paid"), ("lost", "lost"),
])
def test_intake_booking_sync_preserves_existing_job_sqft_and_advanced_status(monkeypatch, status, expected_status):
    status_id, sqft_id, date_id = "fldmor27k5gYCLDBn", "fldxUBSqcEKmJHUQV", "fldrH81kC8y809LT8"
    job_id = "recJob"
    existing = {status_id: status, sqft_id: 85, date_id: "2026-12-07"}
    schema = SimpleNamespace(fields=[
        SimpleNamespace(id=status_id, name="Status", type="singleSelect",
                        options=SimpleNamespace(choices=[SimpleNamespace(name="scheduled")])),
        SimpleNamespace(id=sqft_id, name="Sq Ft", type="number"),
        SimpleNamespace(id=date_id, name="Visit Date", type="date"),
    ])

    def get(rid, *, use_field_ids):
        assert rid == job_id and use_field_ids
        return {"fields": existing.copy()}

    def update(rid, fields, *, typecast):
        assert rid == job_id and not typecast
        existing.update(fields)

    jobs = SimpleNamespace(get=get, update=update, schema=lambda: schema)
    leads = SimpleNamespace(get=lambda _rid: {"fields": {}}, schema=lambda: SimpleNamespace(fields=[]))
    monkeypatch.setenv("AIRTABLE_API_KEY", "fake")
    monkeypatch.setattr(delivery, "_base", lambda _: SimpleNamespace(table=lambda tid: jobs if tid == delivery.JOBS else leads))
    monkeypatch.setattr(store, "ready", lambda: None)
    lead = {"token": TOKEN, "airtable_id": "recLead", "source": "lead"}
    job = {"airtable_job_id": job_id, "slot": at("2026-12-08T16:00Z"), "status": "Walkthrough booked",
           "photos": [], "answers": {"name": "Sam", "phone": PHONE, "project_type": "Microcement",
                                      "description": "Shower", "size": "Square feet", "sqft": 50,
                                      "location": "New Orleans", "timeline": "ASAP"}}
    delivery.deliver("airtable", lead, job, at("2026-12-07T18:00Z"))
    assert existing == {status_id: expected_status, sqft_id: 85, date_id: "2026-12-08"}


def test_missed_call_appends_link_and_keeps_stop_line(monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.setattr(delivery, "opted_out", lambda _d: False)
    monkeypatch.setattr(delivery, "suppressed", lambda _p, _e: False)
    monkeypatch.setattr(store, "issue_lead", lambda **_kwargs: {"token": TOKEN})
    body = delivery.missed_call_body("Sorry I missed you. Reply STOP to opt out.", PHONE[-10:], None, "", {},
                                    at("2026-12-07T18:00Z"))
    assert body.startswith("Sorry I missed you.")
    assert f"https://site.example/start/{TOKEN}" in body
    assert body.endswith(contact.STOP_LINE)


def test_photo_resize_and_metadata_removal():
    original = BytesIO()
    exif = Image.Exif()
    exif[270] = "private description"
    Image.new("RGB", (2400, 1200)).save(original, format="JPEG", exif=exif)
    original.seek(0)
    result = routes._image(SimpleNamespace(file=original))
    with Image.open(BytesIO(result)) as image:
        assert image.size == (1600, 800)
        assert not image.getexif()


def test_ops_and_source_keys_do_not_unlock_admin(monkeypatch):
    from server import app

    monkeypatch.setenv("APP_PASSWORD", "staff")
    monkeypatch.setenv("INTAKE_API_KEY", "ops")
    monkeypatch.setenv("INTAKE_SOURCE_SECRET", "source")
    monkeypatch.setattr(store, "token_lead", lambda _token: None)
    client = TestClient(app)
    path = "/api/intake/recent"
    since = {"since": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()}
    assert client.get(path, params=since, headers={"X-App-Password": "staff"}).status_code == 401
    assert client.get("/api/intake/admin/availability", headers={"X-API-Key": "ops"}).status_code == 401
    assert client.get(f"/api/intake/public/{TOKEN}").status_code == 404
    assert client.post(f"/api/intake/public/{TOKEN}", data={"answers": "{}"}).status_code == 404
    source = {"source": "web_form", "source_id": "lead-1", "phone": PHONE}
    assert client.post("/api/intake/sources", json=source, headers={"X-API-Key": "ops"}).status_code == 401
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.setattr(store, "issue_lead", lambda **kw: kw)
    queued = []
    monkeypatch.setattr(delivery, "queue_invite", queued.append)
    assert client.post("/api/intake/sources", json=source, headers={"X-Intake-Source-Secret": "source"}).status_code == 202
    assert queued[0]["source"] == "web_form" and queued[0]["phone"] == PHONE


def test_airtable_mapping_ignores_unknown_readonly_and_unavailable_choices():
    fields = [
        SimpleNamespace(id="a", name="Status", type="singleSelect",
                        options=SimpleNamespace(choices=[SimpleNamespace(name="Walkthrough booked")])),
        SimpleNamespace(id="b", name="Notes", type="multilineText"),
        SimpleNamespace(id="c", name="Calculated", type="formula"),
    ]
    table = SimpleNamespace(schema=lambda: SimpleNamespace(fields=fields))
    assert delivery._fields(table, {"Status": "Intake received", "Notes": "Intake", "Calculated": "no", "New": "no"}) == {
        "b": "Intake",
    }
    assert delivery._fields(table, {"Status": "Walkthrough booked"}) == {"a": "Walkthrough booked"}


def test_access_log_redacts_the_intake_capability():
    message = '%s - "%s %s HTTP/%s" %d'
    path = f"/api/intake/public/{TOKEN}/calendar.ics"
    entry = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, message, ("client", "GET", path, "1.1", 200), None)
    assert routes.RedactIntakeToken().filter(entry)
    assert TOKEN not in entry.getMessage()
    assert "/api/intake/public/[redacted]/calendar.ics" in entry.getMessage()


def test_missed_call_text_goes_out_sunday_night(monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.setattr(delivery, "opted_out", lambda _d: False)
    monkeypatch.setattr(delivery, "suppressed", lambda _p, _e: False)
    monkeypatch.setattr(store, "issue_lead", lambda **_kwargs: {"token": TOKEN})
    queued = []
    monkeypatch.setattr(delivery, "queue_invite", lambda lead: queued.append(lead))
    # Sunday Dec 20 2026, 9:48 PM Central
    body = delivery.missed_call_body("Sorry I missed you. Reply STOP to opt out.", PHONE[-10:], None, "", {},
                                    at("2026-12-21T03:48Z"))
    assert body.startswith("Sorry I missed you.")
    assert f"https://site.example/start/{TOKEN}" in body
    assert queued == []


def test_missed_call_text_still_stops_for_opt_out_at_night(monkeypatch):
    monkeypatch.setattr(delivery, "opted_out", lambda _d: True)
    monkeypatch.setattr(delivery, "suppressed", lambda _p, _e: False)
    with pytest.raises(contact.ContactRefused):
        delivery.missed_call_body("Sorry I missed you.", PHONE[-10:], None, "", {}, at("2026-12-21T03:48Z"))


def test_outreach_text_still_waits_for_texting_hours():
    with pytest.raises(contact.ContactRefused) as blocked:
        contact.assert_text_allowed({"phone": PHONE}, at("2026-12-21T03:48Z"))
    assert blocked.value.code == "outside_texting_window"
