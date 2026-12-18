"""A missed call is parked, not a lead. Twilio and Airtable are faked."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from services import missed_call_queue as queue
from services import outbound_sms_service as texts
from services import phone_secretary_service as sec

CHICAGO = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=CHICAGO)
CALLER = "+15045550142"
DIGITS = "5045550142"


class Journal:
    def __init__(self, rows=()):
        self.leads = {row["id"]: dict(row) for row in rows}

    def all(self):
        return [dict(row) for row in self.leads.values()]

    def get(self, lead_id):
        row = self.leads.get(lead_id)
        return dict(row) if row else None

    def update_fields(self, lead_id, updates):
        self.leads[lead_id].update(updates)

    def add_activity(self, lead_id, kind, note):
        row = self.leads[lead_id]
        row["activity_log_raw"] = (row.get("activity_log_raw") or "") + f"\n{kind} | {note}"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-auth-token")
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15042300550")
    monkeypatch.setenv("MISSED_CALL_NOTIFY_NUMBER", "+15045559999")
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    monkeypatch.delenv("PHONE_MODE", raising=False)
    monkeypatch.delenv("MISSED_CALL_BLOCKLIST", raising=False)
    monkeypatch.delenv("MISSED_CALL_SKIP_CONFIRMATION", raising=False)
    sec.reset_state()
    queue.reset_state()
    yield
    sec.reset_state()
    queue.reset_state()


@pytest.fixture
def created(monkeypatch):
    rows = []

    def create(fields):
        rows.append(fields)
        return f"recNEW{len(rows)}"

    monkeypatch.setattr(sec, "create_inbound_lead", create)
    return rows


@pytest.fixture
def logged(monkeypatch):
    rows = []

    def log_send(**kwargs):
        rows.append(kwargs)
        return "recLOG"

    monkeypatch.setattr("services.send_log.log_send", log_send)
    return rows


def _call(number=CALLER, sid="CA1", duration="7"):
    return sec.remember_call({"CallSid": sid, "From": number, "CallDuration": duration})


def _finalize(session, leads=None, svc=None):
    ryan, caller = [], []

    async def load():
        return leads or []

    result = asyncio.run(sec.finalize(
        session, {"CallSid": session.call_sid, "From": session.caller, "To": "+15042300550"},
        "hangup", load_leads=load, research=None, svc=svc, now=NOW,
        send=lambda body: ryan.append(body) or "SMr",
        send_caller=lambda to, body: caller.append((to, body)) or "SMc",
    ))
    return result, ryan, caller


# ------------------------------------------------------------ missed calls park
def test_hangup_call_makes_no_lead_but_still_texts_the_caller(created, logged):
    result, ryan, caller = _finalize(_call())
    assert created == []
    assert result["lead_id"] is None
    assert len(caller) == 1 and caller[0][0] == CALLER
    assert ryan == []
    parked = [row for row in logged if row["label"].startswith(queue.PARKED_CALL)]
    assert len(parked) == 1
    assert "7s" in parked[0]["label"] and "hung up" in parked[0]["label"]
    assert parked[0]["to"] == CALLER
    assert queue.is_parked(DIGITS)


def test_short_calls_from_many_area_codes_never_create_leads(created, logged):
    for index, number in enumerate(["+14156353262", "+18333973692", "+18324768979", "+19708408755", "+15045550177"]):
        _finalize(_call(number, f"CA{index}", duration="6"))
    assert created == []


def test_repeat_call_inside_a_day_is_parked_again_but_texted_once(created, logged):
    _, _, first = _finalize(_call(sid="CA1"))
    _, _, second = _finalize(_call(sid="CA2"))
    assert len(first) == 1 and second == []
    assert created == []


def test_existing_lead_is_still_updated_by_a_call(created, logged):
    journal = Journal([{
        "id": "recOLD", "phone": DIGITS, "notes": "Texted last week",
        "mission_override": "Follow Up", "activity_log_raw": "",
    }])
    result, ryan, caller = _finalize(_call(), leads=journal.all(), svc=journal)
    assert result["lead_id"] == "recOLD"
    assert created == []
    assert "Inbound call" in journal.leads["recOLD"]["notes"]
    assert len(ryan) == 1 and len(caller) == 1


def test_voicemail_with_no_lead_is_parked(created, logged):
    session = _call()
    _finalize(session)
    session.transcription = "Hi, I need a quote on my shower"
    session.recording_url = "https://api.twilio.com/rec"
    asyncio.run(sec.finalize(
        session, {"CallSid": "CA1", "From": CALLER}, "transcription",
        load_leads=lambda: asyncio.sleep(0, result=[]), research=None, now=NOW,
        send=lambda body: "SMr",
    ))
    assert created == []
    assert any(row["label"].startswith(queue.PARKED_VOICEMAIL) for row in logged)


def test_follow_up_clock_fields_are_untouched_by_parking(created, logged):
    # The clock reads Clock Stage / Next Touch on a Lead; parking writes neither.
    _finalize(_call())
    assert created == []
    fields = sec.lead_fields(_session_with_project(), NOW)
    assert "Clock Stage" not in fields and "Next Touch" not in fields


def _session_with_project(duration="40"):
    session = sec.CallSession("CAx", CALLER, DIGITS)
    session.project = "microcement shower"
    session.duration = duration
    return session


# ------------------------------------------------------------ promotion
def test_text_describing_a_project_promotes_to_a_lead_with_the_parked_history(created, logged):
    _finalize(_call())
    lead_id = sec.persist_text(
        digits=DIGITS, body="I need a microcement shower in Uptown", media=[], leads=[], svc=None, now=NOW,
    )
    assert lead_id == "recNEW1"
    fields = created[0]
    assert fields["Priority"] == "Hot" and fields["Lead score"] == 90
    assert fields["Status"] == "New"
    assert fields["Contact phone"] == CALLER
    assert "Earlier, before this became a lead" in fields["Notes"]
    assert "Parked call" in fields["Notes"]


def test_text_with_no_project_is_parked_not_promoted(created, logged):
    for body in ("hello?", "who is this", "I was near and wanted to smoke him out"):
        assert sec.persist_text(digits=DIGITS, body=body, media=[], leads=[], svc=None, now=NOW) is None
    assert created == []
    assert sum(1 for row in logged if row["label"].startswith(queue.PARKED_TEXT)) == 3


def test_photo_only_text_is_parked(created, logged):
    assert sec.persist_text(
        digits=DIGITS, body="", media=["https://example.com/a.jpg"], leads=[], svc=None, now=NOW,
    ) is None
    assert created == []


def test_text_from_a_number_with_a_lead_still_attaches(created, logged):
    journal = Journal([{"id": "recOLD", "phone": DIGITS, "notes": "", "activity_log_raw": ""}])
    lead_id = sec.persist_text(
        digits=DIGITS, body="ok", media=[], leads=journal.all(), svc=journal, now=NOW,
    )
    assert lead_id == "recOLD" and created == []


def test_human_qualify_creates_a_warm_lead_without_a_project_and_hot_with_one(created, logged):
    _finalize(_call())
    result = sec.qualify_number(DIGITS, [], name="Maria", now=NOW)
    assert result == {"ok": True, "created": True, "lead_id": "recNEW1"}
    assert created[0]["Priority"] == "Warm" and created[0]["Lead score"] == 60
    assert "Marked qualified by hand" in created[0]["Notes"]

    other = sec.qualify_number("5045550188", [], project="tub to shower in Mid-City", now=NOW)
    assert other["created"] is True
    assert created[1]["Priority"] == "Hot"


def test_qualify_twice_does_not_create_a_second_lead(created, logged):
    sec.qualify_number(DIGITS, [], now=NOW)
    again = sec.qualify_number(DIGITS, [], now=NOW)
    assert again["created"] is False and len(created) == 1


# ------------------------------------------------------------ scoring
def test_short_call_with_no_project_is_never_hot():
    session = sec.CallSession("CA", CALLER, DIGITS)
    session.duration = "7"
    assert sec.lead_priority(session)[0] != "Hot"
    session.duration = "116"
    assert sec.lead_priority(session)[0] != "Hot"


def test_short_call_with_a_project_is_warm_and_long_one_is_hot():
    assert sec.lead_priority(_session_with_project("8")) == ("Warm", 65)
    assert sec.lead_priority(_session_with_project("45")) == ("Hot", 90)
    texted = _session_with_project("5")
    texted.texted = True
    assert sec.lead_priority(texted) == ("Hot", 90)


# ------------------------------------------------------------ blocklist, DNC, STOP
@pytest.mark.parametrize("digits", ["5042189482", "5042644409"])
def test_blocklisted_numbers_never_create_or_park_or_text(digits, created, logged):
    assert queue.is_blocked(digits)
    result, ryan, caller = _finalize(_call("+1" + digits, f"CA{digits}"))
    assert created == [] and caller == [] and ryan == []
    assert result["lead_id"] is None
    assert not any(row["label"].startswith("Parked") for row in logged)
    assert sec.persist_text(
        digits=digits, body="I need a shower remodel", media=[], leads=[], svc=None, now=NOW,
    ) is None
    assert created == []
    assert sec.qualify_number(digits, [], now=NOW)["error"] == "blocklisted number"


def test_blocklist_env_adds_numbers(monkeypatch, created, logged):
    monkeypatch.setenv("MISSED_CALL_BLOCKLIST", "(504) 555-0199, +1 504 555 0123")
    assert queue.is_blocked("5045550199") and queue.is_blocked("5045550123")
    _, _, caller = _finalize(_call("+15045550199"))
    assert caller == []


def test_stop_before_a_lead_exists_blocks_text_and_promotion(created, logged):
    sec.remember_opt_out(DIGITS)
    _, _, caller = _finalize(_call())
    assert caller == []
    assert sec.qualify_number(DIGITS, [], now=NOW)["error"] == "opted out"


def test_stop_survives_a_restart_through_the_outreach_log(monkeypatch, created, logged):
    rows = [{"Sent (CT)": "2026-12-03T10:00:00.000Z", "Subject": "Parked text: " + queue.STOP_NOTE}]
    monkeypatch.setattr(queue, "_logged_rows", lambda digits, prefix, limit=25: rows if prefix == queue.PARKED_TEXT else [])
    assert queue.opted_out(DIGITS)
    rows.append({"Sent (CT)": "2026-12-03T11:00:00.000Z", "Subject": "Parked text: " + queue.START_NOTE})
    assert not queue.opted_out(DIGITS)


def test_cooldown_survives_a_restart_through_the_outreach_log(monkeypatch, created, logged):
    sent = (NOW - timedelta(hours=3)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    monkeypatch.setattr(
        queue, "_logged_rows",
        lambda digits, prefix, limit=25: [{"Sent (CT)": sent}] if prefix == queue.AUTO_TEXT_LABEL else [],
    )
    _, _, caller = _finalize(_call())
    assert caller == []


def test_stop_text_with_no_lead_is_remembered(monkeypatch, created, logged):
    texts.handle_inbound({"From": CALLER, "Body": "STOP", "MessageSid": "SMabc"}, [], Journal(), now=NOW)
    assert any(queue.STOP_NOTE in row["label"] for row in logged)
    assert queue.opted_out(DIGITS)


def test_inbound_reply_with_a_project_creates_a_lead_end_to_end(created, logged):
    alerts, replies = [], []
    _finalize(_call())
    texts.handle_inbound(
        {"From": CALLER, "Body": "Need a bathroom redone in Mid-City", "MessageSid": "SMx"},
        [], Journal(), alert=lambda body: alerts.append(body) or "SMa",
        reply=lambda to, body: replies.append(body) or "SMr",
        now=NOW,
    )
    assert len(created) == 1 and created[0]["Priority"] == "Hot"
    assert len(alerts) == 1


def test_inbound_real_text_alerts_once_and_stop_does_not(created, logged):
    alerts = []
    texts.handle_inbound(
        {"From": CALLER, "Body": "Can you look at my floor", "MessageSid": "SM1"},
        [], Journal(), alert=lambda body: alerts.append(body) or "SMa", now=NOW,
    )
    assert len(alerts) == 1 and "floor" in alerts[0]
    texts.handle_inbound(
        {"From": CALLER, "Body": "ok thanks", "MessageSid": "SM2"},
        [], Journal(), alert=lambda body: alerts.append(body) or "SMa", now=NOW,
    )
    assert len(alerts) == 1
    texts.handle_inbound(
        {"From": CALLER, "Body": "Actually this is urgent, there is a leak", "MessageSid": "SM3"},
        [], Journal(), alert=lambda body: alerts.append(body) or "SMa", now=NOW,
    )
    assert len(alerts) == 2 and alerts[1].startswith("URGENT")
    texts.handle_inbound(
        {"From": "+15045550199", "Body": "STOP", "MessageSid": "SM4"},
        [], Journal(), alert=lambda body: alerts.append(body) or "SMa", now=NOW,
    )
    assert len(alerts) == 2


def test_inbound_from_do_not_contact_does_not_alert_even_when_urgent(created, logged):
    alerts = []
    lead = {"id": "recDNC", "phone": DIGITS, "status": "Do Not Contact", "notes": ""}
    texts.handle_inbound(
        {"From": CALLER, "Body": "emergency leak in the bathroom", "MessageSid": "SMd"},
        [lead], Journal([lead]), alert=lambda body: alerts.append(body) or "SMa", now=NOW,
    )
    assert alerts == []


def test_inbound_reply_without_a_project_makes_no_lead_but_asks_once(created, logged):
    alerts, replies = [], []
    _finalize(_call())
    texts.handle_inbound(
        {"From": CALLER, "Body": "who dis", "MessageSid": "SMx"}, [], Journal(),
        alert=lambda body: alerts.append(body) or "SMa",
        reply=lambda to, body: replies.append(body) or "SMr",
        now=NOW,
    )
    assert created == []
    assert len(alerts) == 1
    assert len(replies) == 1 and "project" in replies[0]


# ------------------------------------------------------------ routes
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("AIRTABLE_WEBHOOK_ENABLED", "false")
    from fastapi.testclient import TestClient
    from services.opportunity_service import reset_opportunity_service

    reset_opportunity_service()
    from server import app

    with TestClient(app) as test_client:
        yield test_client


def test_qualify_and_blocklist_routes_need_the_app_password(client, created, logged):
    assert client.post("/api/missed-calls/qualify", json={"phone": DIGITS}).status_code == 401
    headers = {"x-app-password": "pw"}
    blocked = client.post("/api/missed-calls/qualify", json={"phone": "(504) 218-9482"}, headers=headers)
    assert blocked.status_code == 422 and blocked.json()["error"] == "blocklisted number"
    made = client.post(
        "/api/missed-calls/qualify", json={"phone": "5045557771", "name": "Maria"}, headers=headers,
    )
    assert made.status_code == 200 and made.json()["created"] is True, made.json()
    listing = client.get("/api/missed-calls/blocklist", headers=headers).json()
    assert "5042189482" in listing["numbers"] and "5042644409" in listing["numbers"]
