"""The paper lock: no order opens or grows a live position while OPENALGO_PAPER_MODE is on."""

import importlib
import types

import pytest

import broker  # noqa: F401  (installs the import hook)
from utils import paper_lock

AUTH = "token"


@pytest.fixture(autouse=True)
def lock_on(monkeypatch):
    monkeypatch.setenv("OPENALGO_PAPER_MODE", "true")


def _positions(monkeypatch, quantity, readable=True):
    from services import positionbook_service

    row = {"symbol": "X", "exchange": "NSE", "product": "MIS", "quantity": quantity}
    monkeypatch.setattr(
        positionbook_service,
        "get_positionbook_with_auth",
        lambda *a, **k: (readable, {"data": [row], "message": "down"}, 200),
    )


def _module(sent):
    module = types.SimpleNamespace()

    def place_order_api(data, auth):
        sent.append(data)
        return "res", {}, "1"

    def modify_order(data, auth):
        sent.append(data)
        return {"status": "success"}, 200

    module.place_order_api = place_order_api
    module.modify_order = modify_order
    # Like the real brokers: the composite functions send through the module's place_order_api.
    module.place_smartorder_api = lambda data, auth: module.place_order_api(
        _order("SELL", 99), auth
    )
    module.close_all_positions = lambda key, auth: module.place_order_api(_order("SELL", 99), auth)
    paper_lock.guard_module(module, "zerodha")
    return module


def _order(action, quantity):
    return {
        "symbol": "X",
        "exchange": "NSE",
        "product": "MIS",
        "action": action,
        "quantity": quantity,
    }


@pytest.mark.parametrize(
    "held, action, quantity, sends",
    [
        (0, "BUY", 1, False),
        (10, "BUY", 1, False),
        (10, "SELL", 10, True),
        (10, "SELL", 11, False),
        (-10, "BUY", 5, True),
        (-10, "SELL", 5, False),
    ],
)
def test_only_reducing_orders_are_sent(monkeypatch, held, action, quantity, sends):
    _positions(monkeypatch, held)
    sent = []
    module = _module(sent)
    res, response, order_id = module.place_order_api(_order(action, quantity), AUTH)
    assert bool(sent) is sends
    if not sends:
        assert res.status == 403 and order_id is None and "Paper lock" in response["message"]
    assert (module.modify_order(_order(action, quantity), AUTH)[1] == 200) is sends


def test_unreadable_positions_refuse(monkeypatch):
    _positions(monkeypatch, 10, readable=False)
    sent = []
    _module(sent).place_order_api(_order("SELL", 1), AUTH)
    assert not sent


def test_square_off_passes_and_flatten_needs_zero_quantity(monkeypatch):
    _positions(monkeypatch, 0)
    sent = []
    module = _module(sent)
    module.close_all_positions("key", AUTH)
    module.place_smartorder_api({"position_size": "0", "quantity": "0"}, AUTH)
    assert len(sent) == 2
    module.place_smartorder_api({"position_size": "0", "quantity": "5"}, AUTH)
    module.place_smartorder_api({"position_size": "5", "quantity": "5"}, AUTH)
    assert len(sent) == 2


def test_lock_off_sends(monkeypatch):
    monkeypatch.setenv("OPENALGO_PAPER_MODE", "false")
    sent = []
    _module(sent).place_order_api(_order("BUY", 1), AUTH)
    assert sent


@pytest.mark.parametrize("name", ["zerodha", "angel", "kotak", "dhan"])
def test_every_broker_import_is_guarded(name):
    module = importlib.import_module(f"broker.{name}.api.order_api")
    assert hasattr(module.place_order_api, "__wrapped__")


def test_simulator_is_untouched():
    module = importlib.import_module("broker.stock_simulator.api.order_api")
    assert not hasattr(module.place_order_api, "__wrapped__")


def test_strategy_force_live_entry_is_refused(monkeypatch):
    import restx_api  # noqa: F401  (first: place_order_service alone is an import cycle)
    from database import settings_db
    from services.strategy_module import order_dispatch

    settings_db.init_db()
    _positions(monkeypatch, 0)
    monkeypatch.setattr(order_dispatch, "resolve_live_auth", lambda key: (AUTH, "zerodha", None))
    module = importlib.import_module("broker.zerodha.api.order_api")
    monkeypatch.setattr(
        "services.place_order_service.validate_order_data", lambda data: (True, data, None)
    )
    monkeypatch.setattr(module, "get_httpx_client", lambda: pytest.fail("reached the broker"))
    result = order_dispatch.dispatch_order(mode="live", api_key="k", order=_order("BUY", "1"))
    assert not result.ok and "Paper lock" in result.error


def test_switch_to_live_refused_unless_something_to_close(monkeypatch):
    from database import settings_db

    settings_db.init_db()
    settings_db.set_analyze_mode(True)
    monkeypatch.setattr(paper_lock, "_has_open_position", lambda: False)
    with pytest.raises(paper_lock.PaperLockError, match="switching to LIVE is refused"):
        settings_db.set_analyze_mode(False)
    assert settings_db.get_analyze_mode() is True
    monkeypatch.setattr(paper_lock, "_has_open_position", lambda: True)
    settings_db.set_analyze_mode(False)
    assert settings_db.get_analyze_mode() is False
    settings_db.set_analyze_mode(True)
