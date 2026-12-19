"""Suppression List numbers act as non-leads on every phone path."""
from datetime import datetime, timedelta, timezone

import pytest

from services import missed_call_queue as queue


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(queue, "_suppression_cache", {"digits": set(), "at": None})


ROWS = [
    {"fields": {"Suppression Key": "+15045550101", "Active": True}},
    {"fields": {"Suppression Key": "(504) 555-0102", "Active": True}},
    {"fields": {"Suppression Key": "+15045550103", "Active": False}},
    {"fields": {"Suppression Key": "someone@example.com", "Active": True}},
    {"fields": {"Active": True}},
]


def test_only_active_phone_rows_count():
    assert queue.suppression_digits_from_rows(ROWS) == {"5045550101", "5045550102"}


def test_list_is_cached_between_reads():
    calls = []

    def loader():
        calls.append(1)
        return ROWS

    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    assert "5045550101" in queue.suppression_list_digits(now, loader)
    assert "5045550101" in queue.suppression_list_digits(now + timedelta(minutes=5), loader)
    assert len(calls) == 1
    queue.suppression_list_digits(now + timedelta(minutes=11), loader)
    assert len(calls) == 2


def test_failed_read_keeps_last_good_copy():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    queue.suppression_list_digits(now, lambda: ROWS)

    def broken():
        raise RuntimeError("airtable down")

    assert "5045550102" in queue.suppression_list_digits(now + timedelta(minutes=11), broken)


def test_off_when_airtable_disabled(monkeypatch):
    monkeypatch.setenv("AIRTABLE_ENABLED", "false")
    assert queue.suppression_list_digits() == set()


def test_suppressed_friend_gets_no_text_and_no_ai_call(monkeypatch):
    monkeypatch.setattr(queue, "suppression_list_digits", lambda *a, **k: {"5045550101"})
    from services import phone_secretary_service as ps
    from services import ai_call_service as ai

    now = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
    assert "5045550101" in ps.non_lead_digits()
    assert ps.caller_sms_block_reason("5045550101", [], now) == "non-lead"
    lead = {
        "id": "recFRIEND000001",
        "contact_phone": "+15045550101",
        "notes": "Inbound call 2:32 PM CT from (504) 555-0101.\nProject: shower remodel",
    }
    assert ai.refusal(lead, now) == "this number is on the non-lead / owner list"
