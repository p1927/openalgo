"""Trade review ledger R4 row 60: fork sidecar brokers against bad, huge and secret-bearing input."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from broker.alpaca.api.data import BrokerData


def _quote(snapshot):
    with patch("broker.alpaca.api.data.alpaca_request", return_value=(200, snapshot)):
        return BrokerData("k").get_quotes("AAPL", "NASDAQ")


@pytest.mark.unit
def test_one_sided_book_without_a_trade_is_not_halved():
    """Alpaca sends `ap: 0` for no ask; the midpoint with it was half the price."""
    assert _quote({"latestQuote": {"bp": 150.0, "ap": 0}})["ltp"] == 150.0


@pytest.mark.unit
@pytest.mark.parametrize(
    "snapshot",
    [{"latestTrade": {"p": "n/a"}}, {"latestTrade": {"p": float("nan")}}, {"latestQuote": {"bp": 0, "ap": 0}}, {}],
)
def test_a_price_that_is_no_price_raises(snapshot):
    with pytest.raises(Exception, match="no trade or quote price"):
        _quote(snapshot)


@pytest.mark.unit
def test_a_bar_without_a_price_is_not_served_as_zero():
    bars = {"bars": [{"t": "2024-01-02T00:00:00Z", "o": 100, "h": 101, "l": 99, "v": 5}]}
    with patch("broker.alpaca.api.data.alpaca_request", return_value=(200, bars)):
        with pytest.raises(Exception, match="bar .* has no usable"):
            BrokerData("k").get_history("AAPL", "NASDAQ", "D", "2024-01-01", "2024-01-03")


@pytest.mark.unit
def test_a_transport_failure_log_and_answer_carry_no_key(caplog):
    from broker.alpaca.api._http import alpaca_request

    class Down:
        def request(self, *_a, **_k):
            raise OSError("connection reset")

    with patch("broker.alpaca.api._http.get_httpx_client", return_value=Down()):
        status, payload = alpaca_request("GET", "https://x/v2/account", "KEY-CANARY", api_secret="SECRET-CANARY")
    assert status == 599
    assert "CANARY" not in str(payload) + caplog.text


@pytest.mark.unit
def test_a_rebuild_with_more_keys_than_sqlite_binds_at_once():
    """SQLite takes 32766 variables a statement; a wide option chain has more symbols than that."""
    pytest.importorskip("trade_integrations")  # this repository's CI has no Trade checkout
    from broker.stock_simulator.database.master_contract_db import delete_matching_symtoken_rows
    from database.symbol import SymToken, db_session, init_db

    init_db()
    db_session.add(SymToken(symbol="S39999", exchange="NFO", brsymbol="x", token="IND1", name="other"))
    db_session.commit()
    try:
        delete_matching_symtoken_rows([(f"S{i}", "NFO") for i in range(40_000)])
        assert SymToken.query.filter_by(symbol="S39999").count() == 0
    finally:
        SymToken.query.filter_by(symbol="S39999").delete()
        db_session.commit()


@pytest.mark.unit
def test_the_broker_info_token_check_answers_booleans_not_secrets(monkeypatch):
    from services import brokerinfo_service as svc

    monkeypatch.setattr(svc, "verify_api_key", lambda _k: "u")
    monkeypatch.setattr(svc, "get_broker_name", lambda _k: "indmoney")
    monkeypatch.setattr(
        svc,
        "get_token_sync_status",
        lambda **_k: {"is_env_token_broker": True, "api_key": "KEY-CANARY", "api_secret": "SECRET-CANARY",
                      "env_matches_db": True, "env_secret_set": True, "db_token_set": True},
    )
    monkeypatch.setattr(svc, "get_analyze_mode", lambda: True)
    ok, body, status = svc.get_brokerinfo(api_key="x")
    assert (ok, status) == (True, 200) and "CANARY" not in str(body)
