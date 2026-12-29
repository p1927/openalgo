"""Samco splits positions into DAY and NET books. Every read must see both."""

from types import SimpleNamespace

import pytest

from broker.samco.api import order_api as samco


def _row(qty, side="BUY", symbol="NIFTY-FUT"):
    return {
        "tradingSymbol": symbol,
        "exchange": "NFO",
        "productCode": "NRML",
        "netQuantity": str(qty),
        "transactionType": side,
    }


def _books(monkeypatch, day, net):
    def get(url, headers=None, params=None):
        rows = {"DAY": day, "NET": net}[params["positionType"]]
        if rows is None:
            body = {"status": "Failure", "statusMessage": "Session Expired"}
        else:
            body = {"status": "Success", "positionDetails": rows}
        return SimpleNamespace(text="x", json=lambda: body)

    monkeypatch.setattr(samco, "get_httpx_client", lambda: SimpleNamespace(get=get))
    monkeypatch.setattr(samco, "get_br_symbol", lambda *a: "NIFTY-FUT")
    samco._invalidate_position_cache("auth")


@pytest.mark.parametrize(
    "day, net, expected",
    [
        ([], [_row(50)], "50"),  # carried forward, untouched today
        ([], [_row(50, "SELL")], "-50"),
        ([_row(75)], [], "75"),  # opened today
        ([_row(25, "SELL")], [_row(25)], "25"),  # carried 50, sold 25 today
    ],
)
def test_open_position_reads_day_and_net(monkeypatch, day, net, expected):
    _books(monkeypatch, day, net)
    assert samco.get_open_position("NIFTY", "NFO", "NRML", "auth") == expected


@pytest.mark.parametrize("failed", ["DAY", "NET"])
def test_half_a_book_is_an_error(monkeypatch, failed):
    _books(monkeypatch, None if failed == "DAY" else [], None if failed == "NET" else [])
    book = samco.get_positions("auth")
    assert book["status"] == "error"
    assert failed in book["message"]


@pytest.mark.parametrize("empty", ["DAY", "NET"])
def test_a_half_samco_calls_empty_does_not_block_the_exit(monkeypatch, empty):
    _books(monkeypatch, [_row(75)], [_row(75)])
    stub = samco.get_httpx_client()

    def get(url, headers=None, params=None):
        if params["positionType"] != empty:
            return stub.get(url, headers, params)
        body = {"status": "Failure", "statusMessage": "No data found"}
        return SimpleNamespace(text="x", json=lambda: body)

    monkeypatch.setattr(samco, "get_httpx_client", lambda: SimpleNamespace(get=get))
    assert samco.get_open_position("NIFTY", "NFO", "NRML", "auth") == "75"
    assert samco.get_positions("auth")["status"] == "Success"
