"""AI follow-up calls: off by default, inbound-first only, prices only from
the private book and never below the floor, honest identity/license lines,
Jobs/Leads/texts after the call. Twilio, OpenAI, Square, Airtable are faked.
Prices here are placeholders, not Ryan's."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest

from services import ai_call_pricing as pricing
from services import ai_call_service as ai
from services import voice_audio

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=ZoneInfo("America/Chicago"))  # Tuesday
ORIGIN = "https://geauxleads.onrender.com"
BOOK = {
    "version": "test",
    "max_concessions": 2,
    "min_phone_close": 500,
    "deposit_pct": 0.25,
    "underfloor_heating_free_max_sqft": 88,
    "jobs": {
        "tub_to_shower": {"label": "tub-to-shower conversion", "kind": "package",
                          "open": 3000, "floor": 2000, "cap_sqft": 100, "over_sqft_floor": 10},
        "full_bath": {"label": "full bathroom", "kind": "package", "open": 4000, "floor": 3000, "cap_sqft": 200},
        "microcement_shower": {"label": "microcement shower", "kind": "sqft",
                               "open_per_sqft": 20, "floor_per_sqft": 15, "min_sqft": 50},
        "broken": {"kind": "package", "open": 10, "floor": 50},
    },
}
INBOUND_LEAD = {
    "id": "recAAA",
    "decision_maker": "Jane Doe",
    "contact_phone": "(504) 555-0142",
    "opportunity_type": "Shower",
    "activity_log_raw": "2026-11-30T10:00:00-06:00 | inbound_call | Jane called about a shower",
    "notes": "Inbound call 10:00 AM CT.",
    "source": "Other ",
}


def no_spoken_price(text: str) -> bool:
    """Spoken lines must not contain exact dollar figures or per-sq-ft rates."""
    import re
    t = text or ""
    if "$" in t:
        return False
    if re.search(r"\b\d{1,3},\d{3}\b", t):
        return False
    if re.search(r"per\s*(?:sq\.?|square)\s*f", t, re.I):
        return False
    return True


class Journal:
    def __init__(self, leads):
        self.leads = {lead["id"]: dict(lead) for lead in leads}

    def get(self, lead_id):
        return self.leads.get(lead_id)

    def update_fields(self, lead_id, fields):
        self.leads[lead_id].update(fields)

    def add_activity(self, lead_id, kind, note):
        lead = self.leads[lead_id]
        lead["activity_log_raw"] = (lead.get("activity_log_raw") or "") + f"\n{kind} | {note}"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AI_CALL_PRICING_JSON", json.dumps(BOOK))
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-auth-token")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15042300550")
    monkeypatch.setenv("OWNER_PHONE", "+15042644919")
    monkeypatch.setenv("PUBLIC_BACKEND_URL", ORIGIN)
    for name in ("AI_CALLS", "OPENAI_API_KEY", "RYAN_CALENDAR_ICS_URL", "SQUARE_ACCESS_TOKEN",
                 "SQUARE_LOCATION_ID", "SQUARE_DEPOSIT_URL", "AI_CALL_PRICING_FILE",
                 "CASHAPP_URL", "CASHAPP_HANDLE", "VENMO_URL", "VENMO_HANDLE"):
        monkeypatch.delenv(name, raising=False)
    ai.reset_state()
    voice_audio.reset()
    yield
    ai.reset_state()


def scripted(*decisions):
    queue = list(decisions)

    async def ask(_session):
        return queue.pop(0) if queue else {"action": "goodbye", "say": "Bye now!"}

    return ask


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- price book
def test_price_book_drops_invalid_jobs_and_needs_env(env, monkeypatch):
    book = pricing.load()
    assert "broken" not in book["jobs"] and "tub_to_shower" in book["jobs"]
    monkeypatch.delenv("AI_CALL_PRICING_JSON")
    assert pricing.load() is None
    monkeypatch.setenv("AI_CALL_PRICING_JSON", "{not json")
    assert pricing.load() is None


def test_offers_step_down_and_never_below_floor(env):
    book = pricing.load()
    rng = pricing.price_range(book, "tub_to_shower", None)
    assert (rng["open"], rng["floor"]) == (3000, 2000)
    assert [pricing.offer(rng, i, 2) for i in range(5)] == [3000, 2500, 2000, 2000, 2000]
    assert pricing.acceptable(rng, 2000) and not pricing.acceptable(rng, 1999)
    over = pricing.price_range(book, "tub_to_shower", 120)
    assert over["floor"] == 2200  # 20 sq ft over the cap at the overage floor rate


def test_sqft_jobs_need_a_size_and_respect_min(env):
    book = pricing.load()
    assert pricing.price_range(book, "microcement_shower", None) is None
    small = pricing.price_range(book, "microcement_shower", 30)
    assert small["floor"] == 750 and small["open"] == 1000  # billed at the 50 sq ft minimum


def test_repo_has_no_real_prices():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for path in (root / "services" / "ai_call_pricing.py", root / "services" / "ai_call_service.py"):
        text = path.read_text()
        for real in ("4500", "4,500", "4750", "4,750", "2900", "2,900"):
            assert real not in text, f"{real} in {path.name}"


# ---------------------------------------------------------------- who we may call
def test_off_by_default_places_nothing(env):
    assert ai.mode() == "off"
    with pytest.raises(ValueError, match="off"):
        run(ai.start_call(INBOUND_LEAD, now=NOW))


def test_test_mode_refuses_real_leads(env, monkeypatch):
    monkeypatch.setenv("AI_CALLS", "test")
    with pytest.raises(ValueError, match="test call"):
        run(ai.start_call(INBOUND_LEAD, now=NOW))


def test_only_people_who_contacted_us_first(env):
    assert ai.refusal(INBOUND_LEAD, NOW) is None
    cold = {"id": "recB", "contact_phone": "5045550199", "source": "NOLA permits public record",
            "notes": "Permit 24-1234", "activity_log_raw": ""}
    assert "never contacted us first" in ai.refusal(cold, NOW)
    texted = dict(cold, notes="Text from (504) 555-0199 at 9:00 AM CT.\nI want my tub turned into a shower\nPhoto: https://x")
    assert ai.refusal(texted, NOW) is None
    bare_photo = dict(cold, notes="Text from (504) 555-0199 at 9:00 AM CT.\nPhoto: https://x")
    assert "stated project" in ai.refusal(bare_photo, NOW)


def test_caller_with_no_stated_project_gets_a_text_not_a_call(env):
    rang_only = {"id": "recC", "contact_phone": "5045550177", "opportunity_type": "",
                 "source": "Inbound call", "signal_found": "Inbound phone call",
                 "activity_log_raw": "2026-12-03T09:00:00-06:00 | inbound_call | Hung up before speaking",
                 "notes": "Inbound call 9:00 AM CT from (504) 555-0177.\nHung up before speaking (4s)"}
    assert "stated project" in ai.refusal(rang_only, NOW)
    asked = dict(rang_only, notes=rang_only["notes"] + "\nCallback: after 3pm")
    assert ai.refusal(asked, NOW) is None
    with_project = dict(rang_only, notes=rang_only["notes"] + "\nProject: tub to shower")
    assert ai.refusal(with_project, NOW) is None
    placeholder = dict(rang_only, notes=rang_only["notes"] + "\nProject: texted the shop")
    assert "stated project" in ai.refusal(placeholder, NOW)


def test_do_not_contact_and_non_lead_numbers_are_never_called(env, monkeypatch):
    dnc = dict(INBOUND_LEAD, notes="Inbound call.\nMarked Do Not Contact: Yelp ad rep")
    assert "do not" in ai.refusal(dnc, NOW).lower()
    monkeypatch.setenv("MISSED_CALL_SKIP_CONFIRMATION", "5045550142")
    assert "non-lead" in ai.refusal(INBOUND_LEAD, NOW)


def test_calls_are_paced_one_at_a_time_with_a_daily_cap(env, monkeypatch):
    from datetime import timedelta
    ai._placed.append(NOW - timedelta(minutes=3))
    assert "one at a time" in ai.refusal(INBOUND_LEAD, NOW)
    assert ai.refusal(INBOUND_LEAD, NOW + timedelta(minutes=20)) is None
    ai._placed[:] = [NOW - timedelta(hours=1, minutes=i) for i in range(5)]
    monkeypatch.setenv("AI_CALL_DAILY_CAP", "5")
    assert "daily AI call limit" in ai.refusal(INBOUND_LEAD, NOW + timedelta(minutes=30))


def test_opt_out_window_and_repeat_limits(env):
    stop = dict(INBOUND_LEAD, activity_log_raw=INBOUND_LEAD["activity_log_raw"] + "\nsms_opt_out | STOP")
    assert "STOP" in ai.refusal(stop, NOW)
    late = NOW.replace(hour=19)
    assert "calling window" in ai.refusal(INBOUND_LEAD, late)
    called = dict(INBOUND_LEAD, activity_log_raw=INBOUND_LEAD["activity_log_raw"]
                  + "\nai_call | ai_call 2026-12-01T09:00:00-06:00 outcome=no answer")
    assert "24 hours" in ai.refusal(called, NOW)


# ---------------------------------------------------------------- the conversation
def test_quote_counter_floor_and_close(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.slots = ai.candidate_slots(NOW, None)

    async def go():
        out = []
        lines = [
            "What's it going to cost?",
            "That's way too high. Can you do twelve hundred?",
            "Still too much. What's the lowest you can go?",
            "Come on, eighteen hundred is all I've got.",
            "Okay, deal.",
            "Thursday works.",
        ]
        for line, decision in zip(lines, (
            {"action": "quote", "job_type": "tub_to_shower", "say": "Great, let me get you a number."},
            {"action": "counter", "customer_offer": 1500, "say": "I can do $1,500 for you!"},
            {"action": "counter", "customer_offer": None},
            {"action": "counter", "customer_offer": 1800},
            {"action": "accept"},
            {"action": "book_visit", "slot": 1},
        )):
            session.user_turns += 1
            session.turns.append({"role": "user", "text": line})
            out.append(await ai.reply(session, ask=scripted(decision), now=NOW))
        return out

    said = run(go())
    assert "few-thousand range" in said[0][0] and "walkthrough" in said[0][0].lower()
    assert "few-thousand range" in said[1][0] and "1,500" not in said[1][0]  # model's number thrown away
    # Floor and further counters still have no spoken figures; internals keep stepping down.
    assert no_spoken_price(said[2][0]) and "walkthrough" in said[2][0].lower()
    assert no_spoken_price(said[3][0]) and "walkthrough" in said[3][0].lower()
    assert session.last_offer == 2000
    assert session.agreed_price == 2000 and session.outcome == "closed"
    assert "walkthrough" in said[4][0] and "or" in said[4][0]
    assert no_spoken_price(said[4][0])
    assert session.visit_slot and session.visit_slot in said[5][0]
    assert all(no_spoken_price(turn[0]) for turn in said)


def test_customer_offer_inside_range_is_taken(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")

    async def go():
        await ai.reply(session, ask=scripted({"action": "quote", "job_type": "full_bath"}), now=NOW)
        session.turns.append({"role": "user", "text": "Can you do 3,420?"})
        session.user_turns += 1
        return await ai.reply(session, ask=scripted({"action": "counter", "customer_offer": "3,420"}), now=NOW)

    say, _ = run(go())
    assert session.agreed_price == 3400
    assert "walkthrough" in say.lower() and no_spoken_price(say)


def test_no_price_book_means_walkthrough_not_a_number(env, monkeypatch):
    monkeypatch.delenv("AI_CALL_PRICING_JSON")
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.slots = ai.candidate_slots(NOW, None)
    say, nxt = run(ai.reply(session, ask=scripted({"action": "quote", "job_type": "tub_to_shower"}), now=NOW))
    assert "$" not in say and "walkthrough" in say and nxt == "ask"


def test_sqft_job_asks_for_size(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    say, _ = run(ai.reply(session, ask=scripted({"action": "quote", "job_type": "microcement_shower"}), now=NOW))
    assert "how big" in say.lower() and "$" not in say


@pytest.mark.parametrize("bad, expect", [
    ("Ryan is fully licensed and insured.", "in progress"),
    ("He's licensed and insured, don't worry.", "in progress"),
    ("Hi, this is Ryan.", "AI assistant"),
    ("No, I'm a real person!", "AI assistant"),
    ("That'll run about five thousand dollars.", ""),
    ("Probably around 4k.", ""),
])
def test_model_slips_are_replaced(bad, expect):
    cleaned = ai.clean_say(bad)
    assert (expect in cleaned) if expect else cleaned == ""


def test_one_failed_model_turn_asks_to_repeat_and_keeps_the_call(env):
    """Call CA0ffea3...: Ryan talked over the opening, the model timed out, and the closer hung up."""
    session = ai.AICall(INBOUND_LEAD, "+15045550142")

    async def none(_s):
        return None
    say, nxt = run(ai.reply(session, ask=none, now=NOW))
    assert nxt == "ask" and "one more time" in say
    assert session.outcome == "in progress" and "trouble" not in say


def test_two_failed_turns_in_a_row_is_an_outage(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")

    async def none(_s):
        return None
    run(ai.reply(session, ask=none, now=NOW))
    say, nxt = run(ai.reply(session, ask=none, now=NOW))
    assert nxt == "end" and "Ryan" in say and session.outcome.startswith("needs Ryan")


def test_a_good_turn_resets_the_failure_count(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")

    async def none(_s):
        return None
    run(ai.reply(session, ask=none, now=NOW))
    run(ai.reply(session, ask=scripted({"action": "ask", "say": "Tell me about the tub."}), now=NOW))
    assert session.model_failures == 0
    _, nxt = run(ai.reply(session, ask=none, now=NOW))
    assert nxt == "ask" and session.outcome == "in progress"


def test_talking_over_the_opening_gets_a_reply_not_a_hangup(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    ai.answer_twiml(session)
    flaky = {"n": 0}

    async def ask(_s):
        flaky["n"] += 1
        return None if flaky["n"] == 1 else {"action": "ask", "say": "Ha, got it, I'll treat this like a real call. What's the project?"}

    xml = run(ai.handle_turn(session, "Hold on, hold on. This is a test call.", ask=ask, now=NOW))
    root = ElementTree.fromstring(xml)
    assert root.find("Gather") is not None
    assert session.outcome == "in progress"
    xml = run(ai.handle_turn(session, "Okay, tub to shower.", ask=ask, now=NOW))
    assert "Gather" in xml and session.outcome == "in progress"


def test_ask_model_retries_once_inside_the_turn(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    calls = {"n": 0}

    async def flaky(_s, _key):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.TimeoutError()
        return {"action": "ask", "say": "Sure thing."}

    monkeypatch.setattr(ai, "_complete", flaky)
    assert run(ai.ask_model(session)) == {"action": "ask", "say": "Sure thing."}
    assert calls["n"] == 2


def test_ask_model_gives_up_after_the_second_try(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    calls = {"n": 0}

    async def bad(_s, _key):
        calls["n"] += 1
        return {}

    monkeypatch.setattr(ai, "_complete", bad)
    assert run(ai.ask_model(session)) is None
    assert calls["n"] == 2


def test_gather_uses_the_speech_wait_from_settings(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    assert ElementTree.fromstring(ai.answer_twiml(session)).find("Gather").get("speechTimeout") == "auto"
    session.speech_wait = "2"
    assert ElementTree.fromstring(ai.answer_twiml(session)).find("Gather").get("speechTimeout") == "2"


def test_speech_wait_setting_is_validated_and_read_at_call_start(env, monkeypatch):
    from services import user_settings_service as us

    assert us.validate_patch({"ai_call_speech_wait": "AUTO"}) == {"ai_call_speech_wait": "auto"}
    assert us.validate_patch({"ai_call_speech_wait": 2}) == {"ai_call_speech_wait": "2"}
    assert us.validate_patch({"ai_call_speech_wait": "2.6"}) == {"ai_call_speech_wait": "3"}
    for bad in ("0", "9", "soon", "-1"):
        with pytest.raises(ValueError):
            us.validate_patch({"ai_call_speech_wait": bad})
    assert us.normalize_speech_wait(None) == "auto" and us.normalize_speech_wait("junk") == "auto"
    assert us.DEFAULTS["ai_call_speech_wait"] == "auto"

    class Store:
        async def get(self):
            return {"ai_call_speech_wait": "3"}

    monkeypatch.setattr(us, "get_user_settings_service", lambda: Store())
    assert run(ai.current_speech_wait()) == "3"

    class Broken:
        async def get(self):
            raise RuntimeError("airtable down")

    monkeypatch.setattr(us, "get_user_settings_service", lambda: Broken())
    assert run(ai.current_speech_wait()) == "auto"


def test_turn_logs_timing(env, caplog):
    import logging
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.greeted = True
    with caplog.at_level(logging.INFO, logger="bloodhound.ai_call"):
        run(ai.handle_turn(session, "Tub to shower please", ask=scripted({"action": "ask", "say": "Sure."}), now=NOW))
    assert any("AI call turn timing" in r.getMessage() and "model_ms=" in r.getMessage() for r in caplog.records)


def test_answer_twiml_listens_quietly_first(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    xml = ai.answer_twiml(session)
    root = ElementTree.fromstring(xml)
    gather = root.find("Gather")
    assert gather is not None and gather.get("input") == "speech"
    assert gather.get("timeout") == "7"
    assert list(gather) == []  # no greeting on pickup; we wait for them to answer
    assert "t=" + session.token in gather.get("action")


def test_calendar_conflicts_are_skipped():
    ics = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID=America/Chicago:20261202T080000\r\n"
        "DTEND;TZID=America/Chicago:20261202T180000\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261203\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    busy = ai.busy_blocks(ics)
    slots = ai.candidate_slots(NOW, busy)
    days = [slot.date().isoformat() for slot in slots]
    assert "2026-12-02" not in days and "2026-12-03" not in days
    assert slots[0].date().isoformat() == "2026-12-04"


# ---------------------------------------------------------------- after the call
def test_finalize_writes_job_texts_customer_and_ryan(env):
    svc = Journal([INBOUND_LEAD])
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 2500, "closed"
    session.visit_slot = "Thursday at 1 p.m."
    session.turns = [{"role": "user", "text": "Sounds good, let's do it."}]
    sent = {}
    jobs = []

    res = run(ai.finalize(
        session, {"CallStatus": "completed", "CallDuration": "180"}, svc=svc, now=NOW,
        send_ryan=lambda body: sent.setdefault("ryan", body) and "SMryan",
        send_customer=lambda to, body: sent.setdefault("customer", (to, body)) and "SMcust",
        make_link=lambda s, amount: f"https://square.link/u/test{amount}",
        create_job=lambda s, when: jobs.append(s) or "recJOB",
    ))
    assert res["outcome"] == "closed" and jobs
    to, body = sent["customer"]
    assert to == "+15045550142" and "$2,500" in body and "square.link/u/test625" in body
    assert "25% deposit ($625) to start the job and get materials ordered" in body
    assert "remaining 75% ($1,875) when it's done" in body
    assert "lock in" not in body.lower() and "spot" not in body.lower()
    assert "CLOSED" in sent["ryan"] and "floor $2,000" in sent["ryan"] and "Jobs row added" in sent["ryan"]
    assert "start the job and get materials ordered" in sent["ryan"]
    assert "lock in" not in sent["ryan"].lower()
    assert "calendar NOT checked" in sent["ryan"]
    assert "ai_call" in svc.leads["recAAA"]["activity_log_raw"]
    assert "AI follow-up call" in svc.leads["recAAA"]["notes"]
    # second status callback does nothing
    assert run(ai.finalize(session, {"CallStatus": "completed"}, svc=svc))["outcome"] == "already finalized"


def test_test_call_never_writes_airtable(env):
    svc = Journal([INBOUND_LEAD])
    session = ai.AICall({"id": "test", "decision_maker": "Ryan"}, "+15042644919", test=True)
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 3000, "closed"
    jobs, sent = [], []
    run(ai.finalize(session, {"CallStatus": "completed"}, svc=svc, now=NOW,
                    send_ryan=lambda b: sent.append(b) or "SM1",
                    send_customer=lambda t, b: "SM2",
                    make_link=lambda s, a: None,
                    create_job=lambda s, w: jobs.append(s) or "recJOB"))
    assert not jobs and sent[0].startswith("TEST AI call")


def test_opted_out_on_call_gets_no_text_and_note(env):
    svc = Journal([INBOUND_LEAD])
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    run(ai.reply(session, ask=scripted({"action": "optout"}), now=NOW))
    texts = []
    run(ai.finalize(session, {"CallStatus": "completed"}, svc=svc, now=NOW,
                    send_ryan=lambda b: "SM", send_customer=lambda t, b: texts.append(b)))
    assert not texts and "Do not call" in svc.leads["recAAA"]["notes"]


def test_simulate_runs_without_twilio(env):
    res = run(ai.simulate(INBOUND_LEAD, ["Yes, tub to shower, standard size.", "Okay, deal."], ask=scripted(
        {"action": "quote", "job_type": "tub_to_shower"}, {"action": "accept"}), now=NOW))
    assert res["outcome"] == "closed" and res["agreed_price"] == 3000 and res["floor"] == 2000
    assert res["refusal_if_real"] is None


def test_status_shows_no_prices(env):
    out = ai.status()
    assert out["mode"] == "off" and out["pricing_loaded"] is True
    assert "3000" not in json.dumps(out)


def test_price_question_after_quote_does_not_discount(env):
    """A plain 'how much is it?' is not pushback. Stay on the opening price."""
    session = ai.AICall(INBOUND_LEAD, "+15045550142")

    async def go():
        first, _ = await ai.reply(session, ask=scripted({"action": "quote", "job_type": "tub_to_shower"}), now=NOW)
        session.turns.append({"role": "user", "text": "How much would that be?"})
        session.user_turns += 1
        second, _ = await ai.reply(
            session, ask=scripted({"action": "counter", "say": "Let me see if I can do better."}), now=NOW
        )
        return first, second

    first, second = run(go())
    assert "few-thousand range" in first and no_spoken_price(first)
    assert "few-thousand range" in second and no_spoken_price(second)
    assert session.last_offer == 3000  # stayed on the opening offer; no discount


def test_unknown_size_books_a_walkthrough(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.slots = ai.candidate_slots(NOW, None)

    async def go():
        session.user_turns = 3
        session.turns.append({"role": "user", "text": "I don't really know the size. I haven't measured anything."})
        return await ai.reply(
            session,
            ask=scripted({"action": "ask", "say": "Can you at least describe the space a bit?"}),
            now=NOW,
        )

    say, nxt = run(go())
    assert nxt == "ask" and "walkthrough" in say.lower()
    assert session.outcome == "walkthrough offered"
    assert "$" not in say


def test_real_person_question_admits_ai(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.turns.append({"role": "user", "text": "Be honest, are you a real person?"})
    session.user_turns = 1
    say, _ = run(ai.reply(
        session,
        ask=scripted({"action": "ask", "say": "I promise, I'm just here to assist you! Can you share the size?"}),
        now=NOW,
    ))
    assert "AI assistant" in say
    assert "real person" not in say.lower() or "AI" in say


def test_wants_ryan_does_not_ask_to_schedule(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.turns.append({"role": "user", "text": "I'll have Ryan call me himself."})
    session.user_turns = 1
    say, nxt = run(ai.reply(
        session,
        ask=scripted({"action": "human", "say": "I can definitely arrange that! Would you like me to schedule a call with Ryan?"}),
        now=NOW,
    ))
    assert nxt == "end" and "Ryan call you himself" in say
    assert "schedule" not in say.lower()
    assert session.outcome == "wants Ryan"


def test_invented_offer_is_ignored_and_lowest_goes_to_floor(env):
    """The model cannot close at a number the customer never said."""
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.slots = ai.candidate_slots(NOW, None)

    async def go():
        session.turns.append({"role": "user", "text": "What's it going to cost?"})
        session.user_turns = 1
        await ai.reply(session, ask=scripted({"action": "quote", "job_type": "tub_to_shower"}), now=NOW)
        session.turns.append({"role": "user", "text": "That's way too high. Can you do twelve hundred?"})
        session.user_turns += 1
        mid, _ = await ai.reply(
            session, ask=scripted({"action": "counter", "customer_offer": 2000}), now=NOW
        )
        session.turns.append({"role": "user", "text": "Still too much. What's the lowest you can go?"})
        session.user_turns += 1
        low, _ = await ai.reply(
            session, ask=scripted({"action": "counter", "customer_offer": 2500, "say": "I can do $2,500."}), now=NOW
        )
        return mid, low

    mid, low = run(go())
    assert session.agreed_price is None
    assert "few-thousand range" in mid and "1,200" not in mid and no_spoken_price(mid)
    # 2500 was invented on "what's the lowest?" and must not become the close
    assert session.last_offer == 2000
    assert "walkthrough" in low.lower() and no_spoken_price(low)
    assert "Perfect, so that's $2,500" not in low


def test_lets_do_it_closes_at_the_quoted_price(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.slots = ai.candidate_slots(NOW, None)

    async def go():
        session.turns.append({"role": "user", "text": "It's a standard tub to shower conversion."})
        session.user_turns = 1
        first, _ = await ai.reply(
            session, ask=scripted({"action": "quote", "job_type": "tub_to_shower"}), now=NOW
        )
        session.turns.append({"role": "user", "text": "Okay, that's in the ballpark. Let's do it."})
        session.user_turns += 1
        close, _ = await ai.reply(
            session, ask=scripted({"action": "visit", "say": "Ryan will need to come by for a walkthrough."}), now=NOW
        )
        return first, close

    first, close = run(go())
    assert session.outcome == "closed"
    assert session.agreed_price == session.last_offer
    assert no_spoken_price(first) and no_spoken_price(close)
    assert "walkthrough" in close.lower()
    assert "exact number" in close.lower() or "walkthrough" in close.lower()
    assert "25% deposit" not in close and "lock in" not in close.lower() and "spot" not in close.lower()


def test_spoken_amounts_ignore_square_feet_and_parse_thousands(env):
    assert 250 not in ai.spoken_amounts("It's about 250 square feet, open and pretty much a rectangle.")
    assert ai.spoken_amounts("Can you do two thousand?") == [2000.0]
    assert ai.spoken_amounts("Three thousand is all I've got.") == [3000.0]
    assert ai.spoken_offer("What's the lowest you can go?", 4800) is None
    assert ai.spoken_offer("Can you do forty eight hundred?", 4800) == 4800.0


def test_walkthrough_only_text_has_no_deposit(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.outcome = "walkthrough booked"
    session.visit_slot = "tomorrow at 9 a.m."
    session.job_type = "tub_to_shower"
    body = ai.customer_text(session, None, 625)
    assert body and "walkthrough" in body.lower()
    assert "deposit" not in body.lower()
    assert "lock in" not in body.lower()


def test_deposit_sentence_wording(env):
    book = pricing.load()
    line = pricing.deposit_sentence(book, 4000)
    assert line == (
        "25% deposit ($1,000) to start the job and get materials ordered, "
        "and the remaining 75% ($3,000) when it's done"
    )
    assert "lock in" not in line


def test_real_close_without_square_has_no_fake_link(env):
    """A real close with Square unset never texts a placeholder link."""
    svc = Journal([INBOUND_LEAD])
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 2500, "closed"
    session.visit_slot = "Thursday at 1 p.m."
    sent = {}
    run(ai.finalize(
        session, {"CallStatus": "completed"}, svc=svc, now=NOW,
        send_ryan=lambda body: sent.setdefault("ryan", body) or "SMryan",
        send_customer=lambda to, body: sent.setdefault("customer", body) or "SMcust",
        create_job=lambda s, when: "recJOB",
    ))
    body = sent["customer"]
    assert "Ryan will send the deposit invoice" in body
    assert "square.link" not in body.lower()
    assert "example" not in body.lower()
    assert "http" not in body.lower()
    assert "No Square link set - Ryan will send the deposit invoice" in sent["ryan"]


def test_placeholder_deposit_url_is_dropped(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 2500, "closed"
    body = ai.customer_text(session, "https://square.link/u/EXAMPLE", 625)
    assert "Ryan will send the deposit invoice" in body
    assert "square.link" not in body and "EXAMPLE" not in body
    assert ai._real_deposit_link("https://square.link/u/EXAMPLE") is None
    assert ai._real_deposit_link("https://squareup.com/u/realpay") == "https://squareup.com/u/realpay"


def test_close_without_square_offers_cashapp(env, monkeypatch):
    monkeypatch.setenv("CASHAPP_URL", "https://cash.app/$theshirtlesshandyman")
    monkeypatch.setenv("CASHAPP_HANDLE", "TheShirtlessHandyman")
    svc = Journal([INBOUND_LEAD])
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 2500, "closed"
    sent = {}
    run(ai.finalize(
        session, {"CallStatus": "completed"}, svc=svc, now=NOW,
        send_ryan=lambda body: sent.setdefault("ryan", body) or "SMryan",
        send_customer=lambda to, body: sent.setdefault("customer", body) or "SMcust",
        create_job=lambda s, when: "recJOB",
    ))
    body = sent["customer"]
    assert "Ryan will send the deposit invoice" in body
    assert "https://cash.app/$theshirtlesshandyman" in body
    assert "Cash App" in body
    assert "note your name and address" in body
    assert "Venmo" not in body
    assert "EXAMPLE" not in body
    assert "https://cash.app/$theshirtlesshandyman" in sent["ryan"]


def test_venmo_is_omitted_without_a_real_url(env, monkeypatch):
    monkeypatch.setenv("VENMO_HANDLE", "TheShirtlessHandyman")
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 2500, "closed"
    body = ai.customer_text(session, None, 625)
    assert "Venmo" not in body and "venmo.com" not in body
    monkeypatch.setenv("VENMO_URL", "https://venmo.com/u/TheShirtlessHandyman")
    body = ai.customer_text(session, None, 625)
    assert "Venmo @TheShirtlessHandyman at https://venmo.com/u/TheShirtlessHandyman" in body
    assert "note your name and address" in body


def test_placeholder_cashapp_url_is_dropped(env, monkeypatch):
    monkeypatch.setenv("CASHAPP_URL", "https://cash.app/$EXAMPLE")
    assert ai.cashapp_url() is None
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.job_type, session.agreed_price, session.outcome = "tub_to_shower", 2500, "closed"
    body = ai.customer_text(session, None, 625)
    assert "cash.app" not in body
    assert "Ryan will send the deposit invoice" in body


# ---------------------------------------------------------------- latency: stream + filler
class _Delta:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.delta = _Delta(content)


class _Chunk:
    def __init__(self, content):
        self.choices = [_Choice(content)]


class _FakeStream:
    def __init__(self, pieces):
        self.pieces = list(pieces)
        self.consumed = 0
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for piece in self.pieces:
            self.consumed += 1
            yield _Chunk(piece)

    async def close(self):
        self.closed = True


def _fake_client(stream):
    class Completions:
        async def create(self, **kwargs):
            assert kwargs["stream"] is True and kwargs["max_tokens"] <= 100
            return stream

    class Client:
        chat = type("Chat", (), {"completions": Completions()})()

    return Client()


def test_stream_stops_once_the_action_ignores_the_models_words(env, monkeypatch):
    pieces = ['{"action": "quo', 'te", "job_type": "tub_to_shower", ', '"sqft": null, "say"', ': "Sure, that one', ' is a good fit."}']
    stream = _FakeStream(pieces)
    monkeypatch.setattr(ai, "_client_for", lambda key: _fake_client(stream))
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    decision = run(ai._complete(session, "sk-test"))
    assert decision["action"] == "quote" and decision["job_type"] == "tub_to_shower"
    assert stream.closed and stream.consumed == 4  # never waited for the spoken sentence


def test_stream_reads_to_the_end_when_the_model_must_speak(env, monkeypatch):
    pieces = ['{"action": "ask", "say": "Ha, ', 'got it. What is the project?"}']
    stream = _FakeStream(pieces)
    monkeypatch.setattr(ai, "_client_for", lambda key: _fake_client(stream))
    decision = run(ai._complete(ai.AICall(INBOUND_LEAD, "+15045550142"), "sk-test"))
    assert decision == {"action": "ask", "say": "Ha, got it. What is the project?"}
    assert stream.consumed == 2  # read to the end before answering


def test_stream_with_broken_json_raises_so_the_turn_retries(env, monkeypatch):
    stream = _FakeStream(['{"action": "ask", "sa'])
    monkeypatch.setattr(ai, "_client_for", lambda key: _fake_client(stream))
    with pytest.raises(ValueError):
        run(ai._complete(ai.AICall(INBOUND_LEAD, "+15045550142"), "sk-test"))


def test_prompt_is_short_and_keeps_the_guardrails(env):
    low = ai._SYSTEM_PROMPT.lower()
    assert len(ai._SYSTEM_PROMPT.split()) < 480
    for must in ("never say a dollar amount", "louisiana business license", "ai assistant",
                 "never imply you are human", "never say licensed and insured"):
        assert must in low


def test_filler_plays_at_once_and_the_model_runs_behind_it(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.greeted = True
    started = {"n": 0}

    async def go():
        gate = asyncio.Event()

        async def ask(_s):
            started["n"] += 1
            await gate.wait()
            return {"action": "ask", "say": "Tell me about the tub."}

        xml = await ai.start_turn(session, "I want to turn my tub into a shower", ask=ask, now=NOW)
        await asyncio.sleep(0)
        assert started["n"] == 1  # the model call began before the filler even finished
        root = ElementTree.fromstring(xml)
        assert root.find("Gather") is None
        assert root.find("Say") is not None and root.find("Redirect") is not None
        assert "ai-call/reply" in root.find("Redirect").text and "t=" + session.token in root.find("Redirect").text
        gate.set()
        return await ai.finish_turn(session)

    out = run(go())
    root = ElementTree.fromstring(out)
    assert root.find("Gather") is not None and "tub" in "".join(root.find("Gather").itertext())
    assert session.pending is None and session.filler


def test_question_gets_a_question_filler_and_rotation_avoids_repeats(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    assert ai.pick_filler(session, "how long does it take") == "Good question."
    seen = set()
    for turn in range(4):
        session.user_turns = turn
        seen.add(ai.pick_filler(session, "yeah it is a standard tub"))
    assert len(seen) == 4


@pytest.mark.parametrize("text", [
    "stop calling me", "are you a robot", "is this an AI", "I want to talk to Ryan himself",
    "are you licensed", "yes", "",
])
def test_no_filler_when_it_would_sound_wrong(env, text):
    assert ai.pick_filler(ai.AICall(INBOUND_LEAD, "+15045550142"), text) == ""


def test_no_filler_means_the_answer_comes_back_inline(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.greeted = True
    xml = run(ai.start_turn(session, "stop calling me", ask=scripted({"action": "optout"}), now=NOW))
    root = ElementTree.fromstring(xml)
    assert root.find("Redirect") is None and session.outcome == "opted out"


def test_filler_can_be_switched_off(env, monkeypatch):
    monkeypatch.setenv("AI_CALL_FILLER", "off")
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.greeted = True
    xml = run(ai.start_turn(session, "I want a new shower", ask=scripted({"action": "ask", "say": "Which one?"}), now=NOW))
    assert ElementTree.fromstring(xml).find("Redirect") is None


def test_reply_without_a_pending_turn_never_leaves_dead_air(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    root = ElementTree.fromstring(run(ai.finish_turn(session)))
    assert root.find("Gather") is not None and "one more time" in "".join(root.find("Gather").itertext())


def test_stalled_reply_ends_politely(env, monkeypatch):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")

    async def go():
        async def never():
            await asyncio.sleep(60)

        session.pending = asyncio.ensure_future(never())
        monkeypatch.setattr(asyncio, "wait_for", _fast_timeout)
        try:
            return await ai.finish_turn(session)
        finally:
            session.pending and session.pending.cancel()

    async def _fast_timeout(aw, timeout):
        raise asyncio.TimeoutError()

    xml = run(go())
    assert "trouble" in xml and session.outcome.startswith("needs Ryan")


def test_reply_route_is_signed_not_password_gated():
    from services.access_control import is_twilio_signed_path
    assert is_twilio_signed_path("/api/twilio/voice/ai-call/reply")


def test_classic_answer_listens_quietly_for_seven_seconds(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    xml = ai.answer_twiml(session)
    assert 'timeout="7"' in xml and "<Gather" in xml
    assert session.greeted is False and session.turns == []
    assert "<Say" not in xml.split("<Gather")[0]


def test_classic_first_words_get_only_the_intro(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    xml = run(ai.handle_turn(session, "Yeah?", ask=scripted({"action": "ask", "say": "Should not be said."}), now=NOW))
    assert "is this Jane?" in xml and "Shirtless Handyman" in xml
    assert "Should not be said" not in xml
    assert session.greeted is True and session.user_turns == 1


def test_classic_silence_gets_a_soft_name_check(env):
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    xml = run(ai.handle_turn(session, "", ask=scripted({"action": "ask", "say": "Should not be said."}), now=NOW))
    assert "Hi, is this Jane?" in xml and "Shirtless Handyman" not in xml
    assert "Should not be said" not in xml
    assert session.greeted is True and session.user_turns == 0


def test_machine_is_hung_up_without_a_voicemail(env, monkeypatch):
    updates = []

    class FakeCall:
        def update(self, **kw):
            updates.append(kw)

    class FakeClient:
        def calls(self, sid):
            return FakeCall()

    monkeypatch.setattr("services.outbound_contact.twilio_client", lambda: FakeClient())
    session = ai.AICall(INBOUND_LEAD, "+15045550142")
    session.sid = "CAmachine"
    ai.handle_amd(session, {"AnsweredBy": "machine_end_beep", "CallSid": "CAmachine"})
    assert session.outcome == "voicemail" and session.answered_by == "machine_end_beep"
    assert updates and "<Hangup/>" in updates[0]["twiml"]
    assert ai._VOICEMAIL_LINE not in updates[0]["twiml"]
    updates.clear()
    human = ai.AICall(INBOUND_LEAD, "+15045550142")
    human.sid = "CAhuman"
    ai.handle_amd(human, {"AnsweredBy": "human"})
    assert updates == [] and human.outcome == "in progress"
