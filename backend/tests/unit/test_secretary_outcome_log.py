import logging

import server


def test_outcome_line_names_step_and_caller_text(caplog):
    caplog.set_level(logging.INFO)
    server._log_secretary_outcome(
        "recording", {"outcome": "unknown caller", "caller_sms": "deferred", "lead_id": ""},
    )
    assert "Secretary recording: outcome=unknown caller caller_sms=deferred lead=False" in caplog.text


def test_outcome_line_skips_non_dict(caplog):
    caplog.set_level(logging.INFO)
    server._log_secretary_outcome("turn", None)
    assert "Secretary turn" not in caplog.text
