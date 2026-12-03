from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from services import lockin_service as lock

CT = ZoneInfo("America/Chicago")
SLOT = datetime(2026, 12, 8, 10, 0, tzinfo=CT)           # Tuesday 10 AM
BOOKED = datetime(2026, 12, 7, 11, 0, tzinfo=CT)         # Monday 11 AM


class Journal:
    """Stands in for the Airtable service: add_activity appends to the lead's log."""

    def __init__(self, lead):
        self.lead = lead

    def add_activity(self, lead_id, kind, note):
        stamp = (self.now or datetime.now(CT)).isoformat()
        line = f"{stamp} | {kind} | {note}"
        log = self.lead.get("activity_log_raw") or ""
        self.lead["activity_log_raw"] = f"{log}\n{line}".strip()

    now = None


def make_lead(**kw):
    lead = {"id": "recL1", "decision_maker": "Jane Doe", "contact_phone": "(504) 555-0142",
            "activity_log_raw": "", "notes": ""}
    lead.update(kw)
    return lead


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("AIRTABLE_ENABLED", "MISSED_CALL_SKIP_CONFIRMATION", "OWNER_PHONE",
                 "LEAD_NOTIFICATION_PHONE", "MISSED_CALL_NOTIFY_NUMBER"):
        monkeypatch.delenv(name, raising=False)


def sender():
    sent = []
    return sent, lambda to, body: sent.append((to, body)) or "SM1"


def book(lead, svc, send, now=BOOKED, **kw):
    svc.now = now
    return lock.register_booking(lead, SLOT, source="book", svc=svc, now=now, send=send,
                                 create_job=kw.pop("create_job", lambda *a: "recJOB"), **kw)


def test_booking_texts_confirmation_asking_address_and_photos_and_logs_job():
    lead, (sent, send) = make_lead(), sender()
    svc = Journal(lead)
    jobs = []
    out = book(lead, svc, send, create_job=lambda l, s, src: jobs.append((l["id"], s)) or "recJOB")
    assert out["status"] == "booked, confirmation texted" and out["job_logged"] is True
    body = sent[0][1]
    assert sent[0][0] == "+15045550142"
    assert "address" in body and "photos" in body and "Tuesday, December 8 at 10:00 AM" in body
    assert "$" not in body
    assert jobs == [("recL1", SLOT)]
    kinds = {k for _s, k, _n in lock._lines(lead)}
    assert {lock.K_BOOKED, lock.K_CONFIRM} <= kinds


def test_booking_twice_is_a_no_op():
    lead, (sent, send) = make_lead(), sender()
    svc = Journal(lead)
    book(lead, svc, send)
    assert book(lead, svc, send)["status"] == "already registered"
    assert len(sent) == 1


def test_dry_run_sends_and_writes_nothing():
    lead, (sent, send) = make_lead(), sender()
    out = book(lead, Journal(lead), send, dry_run=True)
    assert not sent and lead["activity_log_raw"] == "" and "dry run" in out["status"]


def test_stop_and_dnc_leads_get_no_text_but_the_visit_is_still_logged():
    lead, (sent, send) = make_lead(activity_log_raw="2026-12-01T10:00:00-06:00 | sms_opt_out | STOP"), sender()
    out = book(lead, Journal(lead), send)
    assert not sent and "no text" in out["status"]
    assert lock.K_BOOKED in {k for _s, k, _n in lock._lines(lead)}


def test_day_before_text_asks_for_yes_once_at_4pm_and_2h_reminder_once():
    lead, (sent, send) = make_lead(), sender()
    svc = Journal(lead)
    book(lead, svc, send)
    sent.clear()
    assert lock.tick([lead], svc=svc, now=datetime(2026, 12, 7, 15, 0, tzinfo=CT), send=send) == []
    svc.now = datetime(2026, 12, 7, 16, 5, tzinfo=CT)
    acts = lock.tick([lead], svc=svc, now=svc.now, send=send)
    assert [a["kind"] for a in acts] == ["day_before"] and "Reply YES to confirm" in sent[0][1]
    assert lock.tick([lead], svc=svc, now=datetime(2026, 12, 7, 16, 10, tzinfo=CT), send=send) == []
    lock.tick([lead], svc=svc, now=datetime(2026, 12, 7, 19, 5, tzinfo=CT), send=send, alert=lambda m: "SM")
    svc.now = datetime(2026, 12, 8, 8, 5, tzinfo=CT)
    acts = lock.tick([lead], svc=svc, now=svc.now, send=send, alert=lambda m: "SM")
    assert [a["kind"] for a in acts] == ["two_hour"] and "10:00 AM today" in sent[-1][1]
    assert lock.tick([lead], svc=svc, now=datetime(2026, 12, 8, 8, 20, tzinfo=CT), send=send,
                     alert=lambda m: "SM") == []
    assert all("$" not in body for _to, body in sent)


def test_no_yes_by_evening_before_flags_ryan_once():
    lead, (sent, send) = make_lead(), sender()
    svc = Journal(lead)
    book(lead, svc, send)
    svc.now = datetime(2026, 12, 7, 16, 5, tzinfo=CT)
    lock.tick([lead], svc=svc, now=svc.now, send=send)
    alerts = []
    svc.now = datetime(2026, 12, 7, 18, 0, tzinfo=CT)
    assert lock.tick([lead], svc=svc, now=svc.now, send=send, alert=alerts.append) == []
    svc.now = datetime(2026, 12, 7, 19, 5, tzinfo=CT)
    acts = lock.tick([lead], svc=svc, now=svc.now, send=send, alert=lambda m: alerts.append(m) or "SM")
    assert [a["kind"] for a in acts] == ["no_yes_flag"] and "UNCONFIRMED" in alerts[0]
    assert lock.tick([lead], svc=svc, now=datetime(2026, 12, 7, 19, 30, tzinfo=CT), send=send,
                     alert=alerts.append) == []


def test_yes_reply_confirms_and_stops_the_flag():
    lead, (sent, send) = make_lead(), sender()
    svc = Journal(lead)
    book(lead, svc, send)
    svc.now = datetime(2026, 12, 7, 16, 5, tzinfo=CT)
    lock.tick([lead], svc=svc, now=svc.now, send=send)
    svc.now = datetime(2026, 12, 7, 17, 0, tzinfo=CT)
    out = lock.handle_inbound_text(lead, "Yes!", svc=svc, now=svc.now, send=send)
    assert out and out["confirmed"] == "2026-12-08T10:00"
    alerts = []
    assert lock.tick([lead], svc=svc, now=datetime(2026, 12, 7, 19, 30, tzinfo=CT), send=send,
                     alert=alerts.append) == []
    assert not alerts
    assert lock.handle_inbound_text(lead, "what time again", svc=svc, now=svc.now, send=send) is None


def test_monday_visit_gets_its_day_before_text_on_friday_afternoon():
    slot = datetime(2026, 12, 14, 9, 0, tzinfo=CT)  # Monday
    assert lock.day_before_time(slot, None) == datetime(2026, 12, 11, 16, 0, tzinfo=CT)


def test_late_booking_does_not_text_the_day_before_within_hours_of_the_confirmation():
    when = lock.day_before_time(SLOT, datetime(2026, 12, 7, 15, 30, tzinfo=CT))
    assert when == datetime(2026, 12, 7, 18, 30, tzinfo=CT)


def test_deposit_template_has_no_dollar_amount_and_will_not_send_with_the_placeholder(monkeypatch):
    monkeypatch.setenv("CASHAPP_HANDLE", "shirtlesshandyman")
    text = lock.deposit_request_template(make_lead(), SLOT)
    assert "50%" in text and "Venmo or Cash App" in text and lock.DEPOSIT_PLACEHOLDER in text
    assert "$" not in text.replace("$shirtlesshandyman", "").replace("cash.app/$shirtlesshandyman", "")
    assert lock.deposit_text_ready(text)
    filled = lock.deposit_request_template(make_lead(), SLOT, "the amount Money Man quoted you")
    assert lock.deposit_text_ready(filled) is None


def test_ai_call_walkthrough_registers_the_booking(monkeypatch):
    import asyncio
    from services import ai_call_service as ai
    lead = make_lead(opportunity_type="Shower")
    svc = Journal(lead)
    svc.get = lambda _id: lead
    svc.update_fields = lambda _id, upd: None
    session = ai.AICall(lead, "+15045550142")
    session.outcome, session.visit_slot, session.visit_at = "walkthrough booked", "tomorrow at 10 a.m.", SLOT
    texts = []
    out = asyncio.run(ai.finalize(session, {"CallStatus": "completed"}, svc=svc,
                                  now=datetime(2026, 12, 7, 11, 0, tzinfo=CT),
                                  send_ryan=lambda b: "SMr", send_customer=lambda t, b: texts.append(b) or "SM2",
                                  create_job=lambda s, w: "recJ"))
    assert lock.K_BOOKED in {k for _s, k, _n in lock._lines(lead)}
    assert out["outcome"] == "walkthrough booked"


def test_job_fields_include_visit_date_and_keep_the_name():
    lead = make_lead()
    fields = lock.job_fields(lead, SLOT, "book")
    from services import ai_call_service as ai
    assert fields[ai.F_JOB_VISIT_DATE] == "2026-12-08"
    assert fields[ai.F_JOB_STATUS] == "scheduled"
    assert "Tue Dec 8 10:00 AM CT" in fields[ai.F_JOB_NAME]
    assert fields[ai.F_JOB_LEAD] == ["recL1"]


def test_deposit_text_mentions_name_and_address_once(monkeypatch):
    monkeypatch.setenv("CASHAPP_HANDLE", "shirtlesshandyman")
    text = lock.deposit_request_template(make_lead(), SLOT)
    assert text.lower().count("name and address") == 1
