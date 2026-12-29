"""A contract the replay has no bar for is not found, not a server fault."""

from types import SimpleNamespace

import pytest

from services import depth_service, quotes_service


class NoBar(RuntimeError):
    status_code = 404


class Data:
    def __init__(self, auth_token):
        pass

    def get_quotes(self, symbol, exchange):
        raise NoBar("No replay bar for X/NFO")

    get_depth = get_quotes


@pytest.mark.parametrize(
    ("service", "call"),
    [(quotes_service, "get_quotes_with_auth"), (depth_service, "get_depth_with_auth")],
)
def test_no_bar_answers_404_with_the_reason(monkeypatch, service, call) -> None:
    monkeypatch.setattr(service, "validate_symbol_exchange", lambda *a, **k: (True, ""))
    monkeypatch.setattr(service, "import_broker_module", lambda b: SimpleNamespace(BrokerData=Data))

    ok, body, status = getattr(service, call)("auth", None, "stock_simulator", "X", "NFO")

    assert (ok, status, body["message"]) == (False, 404, "No replay bar for X/NFO")


def test_multiquotes_answers_404_with_the_reason(monkeypatch) -> None:
    class Stopped(Data):
        def get_multiquotes(self, symbols):
            raise NoBar("simulator is off (replay_stopped): start a replay")

    monkeypatch.setattr(
        quotes_service,
        "validate_symbols_bulk",
        lambda symbols, **_: (True, [{**s, "valid": True} for s in symbols], None),
    )
    monkeypatch.setattr(quotes_service, "import_broker_module", lambda b: SimpleNamespace(BrokerData=Stopped))

    ok, body, status = quotes_service.get_multiquotes_with_auth(
        "auth", None, "stock_simulator", [{"symbol": "X", "exchange": "NFO"}]
    )

    assert (ok, status, body["message"]) == (False, 404, "simulator is off (replay_stopped): start a replay")
