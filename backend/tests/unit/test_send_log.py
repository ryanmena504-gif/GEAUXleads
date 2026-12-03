from services import send_log


class _Table:
    def __init__(self, store):
        self.store = store

    def create(self, fields, typecast=False):
        self.store.append((fields, typecast))
        return {"id": "recLOG"}


class _Api:
    def __init__(self, store):
        self.store = store

    def table(self, base, table):
        self.store.append(("table", base, table))
        return _Table(self.store)


def _env(monkeypatch):
    monkeypatch.setenv("AIRTABLE_ENABLED", "true")
    monkeypatch.setenv("AIRTABLE_API_KEY", "key")
    monkeypatch.setenv("AIRTABLE_BASE_ID", "appBASE")
    monkeypatch.delenv("AIRTABLE_OUTREACH_LOG_TABLE", raising=False)


def test_sms_row_matches_existing_rows():
    f = send_log.build_fields(channel="sms", to="+15045550142", label="Missed-call auto-text: hi",
                              lead_id="recAAA", sid="SM1")
    assert f["Inbox"] == "Twilio SMS" and f["Lead"] == ["recAAA"]
    assert f["Company"] == "(504) 555-0142"
    assert f["Subject"].endswith("SID SM1")
    assert f["Type"] == "inbound follow-up" and f["Reply status"] == "no reply"
    assert "Recipient" not in f and f["Sent (CT)"].endswith("Z")


def test_call_row_has_no_inbox_and_no_new_select_options():
    f = send_log.build_fields(channel="call", to="+15045550142", name="Jane", label="AI call: voicemail")
    assert "Inbox" not in f and f["Company"].startswith("Jane ")


def test_log_send_writes_without_typecast(monkeypatch):
    store = []
    _env(monkeypatch)
    monkeypatch.setattr("services.airtable_client.make_api", lambda key: _Api(store))
    assert send_log.log_send(channel="sms", to="+15045550142", label="x") == "recLOG"
    assert store[0] == ("table", "appBASE", "tblR5oiPvECpBJ3RH")
    assert store[1][1] is False


def test_log_send_is_off_without_airtable_and_never_raises(monkeypatch):
    monkeypatch.delenv("AIRTABLE_ENABLED", raising=False)
    assert send_log.log_send(channel="sms", to="+15045550142", label="x") is None
    _env(monkeypatch)

    def boom(key):
        raise RuntimeError("down")

    monkeypatch.setattr("services.airtable_client.make_api", boom)
    assert send_log.log_send(channel="sms", to="+15045550142", label="x") is None


def test_caller_text_is_logged(monkeypatch):
    from services import phone_secretary_service as sec

    store = []
    _env(monkeypatch)
    monkeypatch.setattr("services.airtable_client.make_api", lambda key: _Api(store))
    monkeypatch.setenv("MISSED_CALL_FROM_NUMBER", "+15045550100")

    class _Msgs:
        def create(self, **kw):
            class M:
                sid = "SMabc"
            return M()

    class _Client:
        messages = _Msgs()

    monkeypatch.setattr("services.outbound_contact.twilio_client", lambda: _Client())
    assert sec.send_caller_sms("+15045550142", "Hello", lead_id="recZ", label="Missed-call auto-text") == "SMabc"
    row = store[1][0]
    assert row["Lead"] == ["recZ"] and "Missed-call auto-text" in row["Subject"]
