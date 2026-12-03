"""Weekday follow-up clock. No Twilio, no Gmail, no Airtable."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from services import followup_clock_service as clock
from services import send_log
from services.airtable_service import EDITABLE_FIELDS, KNOWN_FIELD_MAP, WRITE_ALIAS
from services.leads_service import EDITABLE_FIELDS as LEADS_EDITABLE
from services.leads_service import LEADS_FIELD_MAP
from services.outbound_contact import ensure_stop_line

CT = ZoneInfo("America/Chicago")
# Monday. 24h / 48h / day 3 / day 7 / day 10 all land on or after the start date.
ANCHOR = datetime(2026, 12, 7, 10, 0, tzinfo=CT)
DAVID = "rec0j9cc6xbHaBh4U"


class Journal:
    def __init__(self, lead):
        self.lead = lead

    def add_activity(self, lead_id, kind, note):
        line = f"{datetime.now(CT).isoformat()} | {kind} | {note}"
        raw = self.lead.get("activity_log_raw") or ""
        self.lead["activity_log_raw"] = f"{raw}\n{line}".strip()

    def update_fields(self, lead_id, updates):
        self.lead.update(updates)


def make_lead(**kw):
    lead = {
        "id": "recL1",
        "decision_maker": "Jane Doe",
        "contact_phone": "(504) 555-0142",
        "phone": "(504) 555-0142",
        "clock_stage": clock.STAGE_YES,
        "clock_anchor": ANCHOR.isoformat(),
        "next_touch": "2026-12-07",
        "touch_count": 0,
        "high_value": False,
        "estimated_value": 2500,
        "activity_log_raw": "",
        "notes": "",
        "source": "Other ",
        "sms_permission": "Yes",
    }
    lead.update(kw)
    return lead


def at(day, hour=10):
    return ANCHOR + timedelta(days=day, hours=hour - 10)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    for name in (
        "AIRTABLE_ENABLED", "GMAIL_APP_PASSWORD", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
        "TWILIO_FROM_NUMBER", "MISSED_CALL_FROM_NUMBER", "OWNER_PHONE", "LEAD_NOTIFICATION_PHONE",
        "MISSED_CALL_NOTIFY_NUMBER", "MISSED_CALL_SKIP_CONFIRMATION", "FOLLOWUP_CLOCK_TICKS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FOLLOWUP_CLOCK_START_DATE", "2026-12-04")


def sender():
    sent = []
    return sent, lambda to, body: sent.append((to, body)) or "SM1"


def test_field_map_includes_clock_stage_and_leaves_the_cold_sequence_alone():
    assert KNOWN_FIELD_MAP["Clock Stage"] == "clock_stage"
    assert KNOWN_FIELD_MAP["Next Touch"] == "next_touch"
    assert WRITE_ALIAS["clock_stage"] == "Clock Stage"
    assert "Clock Stage" in EDITABLE_FIELDS
    assert "Clock Stage" in LEADS_EDITABLE
    assert LEADS_FIELD_MAP["Clock Stage"] == "clock_stage"
    assert KNOWN_FIELD_MAP["Outreach attempt"] == "outreach_attempt"
    assert WRITE_ALIAS["next_follow_up"] == "Next followup"


def test_dry_run_sends_and_writes_nothing():
    lead = make_lead(next_touch="2026-12-08")
    sent, send = sender()
    alerts = []
    rows = []
    acts = clock.tick(
        [lead], svc=Journal(lead), now=at(1), send=send, alert=alerts.append,
        log_send=rows.append, dry_run=True,
    )
    assert acts and acts[0]["status"] == "dry run" and acts[0]["step"] == "nudge"
    assert not sent and not alerts and not rows
    assert lead["activity_log_raw"] == ""
    assert lead["touch_count"] == 0
    assert lead["next_touch"] == "2026-12-08"


def test_same_day_confirmation_and_deposit_are_not_sent_by_this_clock():
    sent, send = sender()
    missed = make_lead(clock_stage=clock.STAGE_MISSED, next_touch="2026-12-07")
    quote = make_lead(id="recQ", clock_stage=clock.STAGE_QUOTE, next_touch="2026-12-07")
    acts = clock.tick([missed, quote], now=ANCHOR + timedelta(minutes=10), send=send, alert=lambda m: "SM")
    assert acts == [] and not sent
    for stage, step in ((clock.STAGE_MISSED, "nudge"), (clock.STAGE_YES, "nudge"),
                        (clock.STAGE_YES, "final"), (clock.STAGE_QUOTE, "nudge"), (clock.STAGE_QUOTE, "final")):
        body = clock.customer_text(make_lead(), stage, step)
        assert "DEPOSIT AMOUNT" not in body
        assert not clock.price_leak(body)


def test_missed_call_texts_at_24h_flags_on_day_3_then_stops():
    lead = make_lead(clock_stage=clock.STAGE_MISSED, next_touch="2026-12-08")
    sent, send = sender()
    alerts = []
    svc = Journal(lead)
    early = clock.tick([lead], svc=svc, now=ANCHOR + timedelta(hours=23), send=send, alert=alerts.append)
    assert early == [] and not sent
    nudged = clock.tick([lead], svc=svc, now=at(1), send=send, alert=alerts.append)
    assert nudged[0]["step"] == "nudge" and len(sent) == 1 and not alerts
    assert lead["next_touch"] == "2026-12-10"
    assert clock.tick([lead], svc=svc, now=at(2), send=send, alert=alerts.append) == []
    flagged = clock.tick([lead], svc=svc, now=at(3), send=send, alert=lambda m: alerts.append(m) or "SMR")
    assert flagged[0]["kind"] == "flag" and "parked" in flagged[0]["status"]
    assert alerts and alerts[0].startswith("Call this one personally: Jane Doe")
    assert lead["next_touch"] is None
    assert lead.get("priority_raw") != "Cold"
    assert "Lost" not in str(lead.get("status") or "")
    assert len(sent) == 1
    assert clock.tick([lead], svc=svc, now=at(4), send=send, alert=alerts.append) == []


def test_yes_before_quote_ends_warm_with_a_30_day_check():
    lead = make_lead(next_touch="2026-12-08")
    sent, send = sender()
    alerts = []
    svc = Journal(lead)
    clock.tick([lead], svc=svc, now=at(1), send=send, alert=alerts.append)
    assert len(sent) == 1 and lead["next_touch"] == "2026-12-10"
    clock.tick([lead], svc=svc, now=at(3), send=send, alert=lambda m: alerts.append(m) or "SMR")
    assert alerts and lead["next_touch"] == "2026-12-14"
    final = clock.tick([lead], svc=svc, now=at(7), send=send, alert=alerts.append)
    assert final[0]["step"] == "final" and "parked warm" in final[0]["status"]
    assert lead["priority_raw"] == "Warm"
    assert lead["priority_raw"] != "Cold"
    assert lead["next_touch"] == "2027-01-13"
    assert len(sent) == 2
    assert "next_follow_up" not in lead and "outreach_attempt" not in lead


def test_quote_sent_nudges_at_48h_flags_day_5_and_final_text_day_10():
    lead = make_lead(clock_stage=clock.STAGE_QUOTE, next_touch="2026-12-09")
    sent, send = sender()
    alerts = []
    svc = Journal(lead)
    assert clock.tick([lead], svc=svc, now=at(1), send=send, alert=alerts.append) == []
    nudged = clock.tick([lead], svc=svc, now=at(2), send=send, alert=alerts.append)
    assert nudged[0]["step"] == "nudge" and "ballpark" in sent[0][1]
    assert lead["next_touch"] == "2026-12-12"
    saturday = clock.tick([lead], svc=svc, now=at(5), send=send, alert=lambda m: alerts.append(m) or "SMR")
    assert saturday[0]["status"] == "outside the weekday texting window" and not alerts
    flagged = clock.tick([lead], svc=svc, now=at(7), send=send, alert=lambda m: alerts.append(m) or "SMR")
    assert flagged[0]["kind"] == "flag" and alerts
    assert lead["next_touch"] == "2026-12-17"
    final = clock.tick([lead], svc=svc, now=at(10), send=send, alert=alerts.append)
    assert final[0]["step"] == "final"
    assert lead["priority_raw"] == "Warm" and lead["priority_raw"] != "Cold"
    assert lead["next_touch"] == "2027-01-16"
    assert len(sent) == 2


def test_high_value_gets_the_flag_and_no_text():
    lead = make_lead(clock_stage=clock.STAGE_MISSED, high_value=True, next_touch="2026-12-08",
                     estimated_value=4000)
    priced = make_lead(id="rec10", clock_stage=clock.STAGE_QUOTE, estimated_job_value=10000,
                       next_touch="2026-12-12", decision_maker="Pat Price")
    sent, send = sender()
    alerts = []
    svc = Journal(lead)
    assert clock.tick([lead], svc=svc, now=at(1), send=send, alert=alerts.append) == []
    flagged = clock.tick([lead], svc=svc, now=at(3), send=send, alert=lambda m: alerts.append(m) or "SMR")
    assert not sent and flagged[0]["kind"] == "flag"
    assert "High value" in alerts[0]
    assert lead["next_touch"] is None and lead.get("priority_raw") != "Cold"
    alerts.clear()
    clock.tick([priced], svc=Journal(priced), now=at(7), send=send, alert=lambda m: alerts.append(m) or "SMR")
    assert not sent and alerts[0].startswith("Call this one personally: Pat Price")
    assert priced["priority_raw"] == "Warm"
    assert priced["next_touch"] == "2027-01-13"


def test_a_reply_stops_the_clock_without_adding_a_touch():
    lead = make_lead(next_touch="2026-12-08", touch_count=1)
    svc = Journal(lead)
    out = clock.handle_reply(lead, svc=svc)
    assert out["kind"] == "reply"
    assert lead["next_touch"] is None and lead["touch_count"] == 1
    sent, send = sender()
    assert clock.tick([lead], svc=svc, now=at(3), send=send, alert=lambda m: "SM") == []
    assert not sent


def test_dnc_stop_and_david_ware_are_skipped():
    sent, send = sender()
    dnc = make_lead(id="recDNC", status="Do Not Contact", next_touch="2026-12-08")
    stopped = make_lead(
        id="recSTOP", next_touch="2026-12-08",
        activity_log_raw="2026-12-01T10:00:00-06:00 | sms_opt_out | STOP",
    )
    david = make_lead(id=DAVID, decision_maker="David Ware", next_touch="2026-12-08")
    acts = clock.tick([dnc, stopped, david], now=at(1), send=send, alert=lambda m: "SM")
    assert not sent
    assert [a["status"] for a in acts] == [
        "This lead is marked Do Not Contact. Nothing was sent.",
        "This lead texted STOP. Nothing was sent.",
        "david ware",
    ]
    assert david["next_touch"] == "2026-12-08"


def test_start_date_blocks_live_sends():
    anchor = datetime(2026, 12, 2, 10, 0, tzinfo=CT)
    lead = make_lead(clock_anchor=anchor.isoformat(), clock_stage=clock.STAGE_MISSED, next_touch="2026-12-03")
    sent, send = sender()
    blocked = clock.tick([lead], svc=Journal(lead), now=datetime(2026, 12, 3, 10, 0, tzinfo=CT), send=send)
    assert not sent and blocked[0]["status"] == "before start date"
    preview = clock.tick([lead], now=datetime(2026, 12, 3, 10, 0, tzinfo=CT), send=send, dry_run=True)
    assert preview[0]["status"] == "dry run" and not sent
    sent_ok = clock.tick(
        [lead], svc=Journal(lead), now=datetime(2026, 12, 4, 10, 0, tzinfo=CT), send=send, alert=lambda m: "SM",
    )
    assert sent and sent_ok[0]["status"] == "sent"


def test_wording_has_no_exact_price_and_varies_by_stage():
    bodies = [
        clock.customer_text(make_lead(), clock.STAGE_MISSED, "nudge"),
        clock.customer_text(make_lead(), clock.STAGE_YES, "nudge"),
        clock.customer_text(make_lead(), clock.STAGE_YES, "final"),
        clock.customer_text(make_lead(), clock.STAGE_QUOTE, "nudge"),
        clock.customer_text(make_lead(), clock.STAGE_QUOTE, "final"),
    ]
    assert len(set(bodies)) == 5
    for body in bodies:
        assert "Ryan's assistant" in body and clock.BOOK_URL in body
        assert "$" not in body and not clock.price_leak(body)
        assert not clock.price_leak(ensure_stop_line(body))
        assert "Reply STOP to opt out" in ensure_stop_line(body)
    assert "ballpark" in bodies[3]
    assert "missed you" in bodies[0].lower()
    assert "wanted to move ahead" in bodies[1]


def test_logging_fields_for_a_text():
    lead = make_lead(next_touch="2026-12-08")
    sent, send = sender()
    rows = []

    def capture(**kwargs):
        rows.append(send_log.build_fields(**kwargs))
        return "recLOG"

    clock.tick([lead], svc=Journal(lead), now=at(1), send=send, log_send=capture, alert=lambda m: "SM")
    assert sent[0][0] == "+15045550142" and "Reply STOP to opt out" in sent[0][1]
    row = rows[0]
    assert row["Type"] == "lead follow-up" and row["Inbox"] == "Twilio SMS"
    assert row["Lead"] == ["recL1"] and row["Reply status"] == "no reply"
    assert "SID SM1" in row["Subject"]
    assert "Cold" not in str(lead.get("priority_raw") or "")


def test_blank_stage_is_not_texted_and_ticks_off_sends_nothing(monkeypatch):
    sent, send = sender()
    blank = make_lead(clock_stage="", next_touch="2026-12-08")
    acts = clock.tick([blank], now=at(1), send=send, alert=lambda m: "SM")
    assert not sent and acts[0]["status"] == "clock stage not set"
    monkeypatch.setenv("FOLLOWUP_CLOCK_TICKS", "off")
    assert clock.tick([make_lead(next_touch="2026-12-08")], now=at(1), send=send) == [
        {"kind": "off", "status": "follow-up clock off"}
    ]


def test_one_overdue_step_per_morning_and_a_stale_sequence_parks():
    lead = make_lead(next_touch="2026-12-10")
    sent, send = sender()
    svc = Journal(lead)
    # Day 3 is also due, but only the 24h nudge goes out this morning.
    acts = clock.tick([lead], svc=svc, now=at(3), send=send, alert=lambda m: "SM")
    assert [a["step"] for a in acts] == ["nudge"] and len(sent) == 1
    assert lead["next_touch"] == "2026-12-11"
    stale = make_lead(id="recOLD", clock_anchor=datetime(2026, 10, 1, 10, 0, tzinfo=CT).isoformat(),
                      next_touch="2026-12-08")
    parked = clock.tick([stale], svc=Journal(stale), now=at(1), send=send, alert=lambda m: "SM")
    assert parked[0]["kind"] == "park" and parked[0].get("priority") == "Warm"
    assert stale["priority_raw"] == "Warm" and stale["next_touch"] == "2027-01-07"
    assert len(sent) == 1


def test_monthly_check_flags_ryan_and_does_not_text():
    lead = make_lead(
        next_touch="2027-01-13",
        priority_raw="Warm",
        activity_log_raw="2026-12-14T16:00:00+00:00 | followup_clock_parked | sequence parked",
    )
    sent, send = sender()
    alerts = []
    acts = clock.tick(
        [lead], svc=Journal(lead), now=datetime(2027, 1, 13, 10, 0, tzinfo=CT),
        send=send, alert=lambda m: alerts.append(m) or "SMR",
    )
    assert not sent and acts[0]["kind"] == "monthly"
    assert alerts[0].startswith("Monthly check: Jane Doe")
    assert lead["priority_raw"] == "Warm"
    assert lead["next_touch"] == "2027-02-12"


def test_shop_number_and_morning_window():
    assert clock.SHOP_FROM == "+15042300550"
    assert clock.DEFAULT_START == "2026-12-04"
    assert clock.texting_hours(at(1))
    assert not clock.texting_hours(at(5))  # Saturday
    assert clock.morning_after(ANCHOR, 3) == at(3)
    assert clock.should_run_scheduled(datetime(2026, 12, 3, 10, 0, tzinfo=CT), already_ran=False) is False
    assert clock.should_run_scheduled(at(1), already_ran=False) is True
