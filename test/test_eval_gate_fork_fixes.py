"""Fork fixes found by the eval gates: Alpaca keys masked in logs, the trade-plan symbol checked,
the listed-strikes side table kept bounded, the autofill password never cached."""

from __future__ import annotations

import pytest
from flask import Flask

from blueprints import trade_plan
from utils.logging import redact_text


@pytest.mark.parametrize(
    "line",
    [
        "APCA-API-KEY-ID: AKZZ1234567890",
        "APCA-API-SECRET-KEY: s3cr3tS3cr3t",
        "{'APCA-API-KEY-ID': 'AKZZ1234567890', 'APCA-API-SECRET-KEY': 's3cr3tS3cr3t'}",
    ],
)
def test_alpaca_headers_are_masked(line):
    shown = redact_text(line)
    assert "AKZZ1234567890" not in shown and "s3cr3tS3cr3t" not in shown


@pytest.mark.parametrize("symbol", ["NIFTY", "M&M", "BAJAJ-AUTO", "brk.b", "^NSEI"])
def test_a_ticker_names_a_plan_under_the_hub(monkeypatch, tmp_path, symbol):
    monkeypatch.setattr(trade_plan, "_hub_root", lambda: tmp_path)
    path = trade_plan._safe_plan_path(symbol)
    assert path.parent.parent.parent == tmp_path


@pytest.mark.parametrize("symbol", ["", "..", ".", "a..b", "..\\x", "C:", "NIFTY\x00"])
def test_a_symbol_that_is_no_ticker_names_no_file(monkeypatch, tmp_path, symbol):
    monkeypatch.setattr(trade_plan, "_hub_root", lambda: tmp_path)
    assert trade_plan._safe_plan_path(symbol) is None


def test_autofill_answer_is_never_stored(monkeypatch):
    from blueprints import auth

    monkeypatch.setenv("OPENALGO_USERNAME", "someone")
    monkeypatch.setenv("OPENALGO_PASSWORD", "a-password")
    with Flask(__name__).test_request_context(environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        response = auth.dev_autofill_credentials()
    assert response.get_json()["available"] is True
    assert response.headers["Cache-Control"] == "no-store"
