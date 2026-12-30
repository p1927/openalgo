"""Every Indian broker plugin sends a live exit above the freeze quantity in slices (Trade D676), and a
close-all that leaves a position open never reports success."""

import ast
import importlib
import pathlib
import types

import pytest

from services import close_position_service, reduce_only_service
from utils import freeze_slices

SYMBOL = "NIFTY30DEC2624000CE"
EXIT = {
    "symbol": SYMBOL,
    "exchange": "NFO",
    "product": "NRML",
    "action": "BUY",
    "quantity": "0",
    "position_size": "0",
    "pricetype": "MARKET",
    "strategy": "t",
    "apikey": "key",
}
# Crypto venues have no freeze quantity (and fractional sizes), and Alpaca is US.
NO_FREEZE = {"alpaca", "coindcx", "deltaexchange", "stock_simulator"}
ROOT = pathlib.Path(__file__).resolve().parents[1] / "broker"
BROKERS = sorted(
    p.parts[-3] for p in ROOT.glob("*/api/order_api.py") if p.parts[-3] not in NO_FREEZE
)


@pytest.fixture
def freeze(monkeypatch):
    monkeypatch.setattr(freeze_slices, "get_freeze_qty_for_option", lambda symbol, exchange: 1800)
    monkeypatch.setattr(freeze_slices, "_lot_size", lambda symbol, exchange: 65)


def _fake_place(sent, answers=()):
    answers = list(answers)

    def place(data, auth):
        sent.append((data["action"], int(data["quantity"])))
        if answers and answers.pop(0) == "refused":
            return (
                types.SimpleNamespace(status=400),
                {"status": "error", "message": "no margin"},
                None,
            )
        orderid = f"o{len(sent)}"
        return types.SimpleNamespace(status=200), {"status": "success", "orderid": orderid}, orderid

    return place


@pytest.mark.parametrize("broker", BROKERS)
def test_a_smart_exit_above_the_freeze_is_sliced(monkeypatch, freeze, broker):
    api = importlib.import_module(f"broker.{broker}.api.order_api")
    sent: list = []
    monkeypatch.setattr(api, "place_order_api", _fake_place(sent))
    monkeypatch.setattr(api, "get_open_position", lambda *a, **k: "3900")

    api.place_smartorder_api(dict(EXIT), "auth")

    assert sent == [("SELL", 1755), ("SELL", 1755), ("SELL", 390)]


@pytest.mark.parametrize("broker", BROKERS)
def test_no_exit_path_calls_the_broker_around_the_slicing(broker):
    tree = ast.parse((ROOT / broker / "api" / "order_api.py").read_text())
    exits = (
        "close_all_positions",
        "_square_off",
        "_place_and_forget",
        "place_smartorder",
        "_place_smartorder",
    )
    direct = [
        f"{fn.name}:{node.lineno}"
        for fn in tree.body
        if isinstance(fn, ast.FunctionDef) and fn.name.startswith(exits)
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "place_order_api"
    ]
    assert not direct


@pytest.mark.parametrize("answers,left", [((), None), (("ok", "refused"), "no margin")])
def test_close_all_never_reports_success_over_a_refused_exit(monkeypatch, freeze, answers, left):
    """Many plugins drop the broker's answer in their close-all loop."""
    reduce_only_service.reset_recent()  # an earlier case's exit of this contract is not sent again (D747)
    sent: list = []
    place = _fake_place(sent, answers)

    def close_all(api_key, auth):
        freeze_slices.place_exit(
            place, {"symbol": SYMBOL, "action": "SELL", "quantity": "3900"}, auth
        )
        return {"status": "success"}, 200

    monkeypatch.setattr(close_position_service, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(
        close_position_service,
        "import_broker_module",
        lambda broker: types.SimpleNamespace(close_all_positions=close_all),
    )

    success, response, status = close_position_service.close_position_with_auth(
        {}, "auth", "dhan", {}
    )

    if left is None:
        assert (success, status) == (True, 200)
    else:
        assert (success, status) == (False, 500)
        assert SYMBOL in response["message"] and left in response["message"]


@pytest.mark.parametrize("broker", BROKERS)
def test_a_close_all_order_is_one_the_slicer_can_read(broker):
    """A square-off built in the broker's own shape goes through place_native_exit / place_xts_exit."""
    tree = ast.parse((ROOT / broker / "api" / "order_api.py").read_text())
    for fn in tree.body:
        if not (isinstance(fn, ast.FunctionDef) and fn.name == "close_all_positions"):
            continue
        dicts = {
            target.id: {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
            for node in ast.walk(fn)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "place_exit":
                keys = dicts.get(getattr(node.args[1], "id", ""))
                assert keys is None or {"symbol", "exchange", "action", "quantity"} <= keys


@pytest.mark.parametrize(
    "broker", ["compositedge", "fivepaisaxts", "ibulls", "iifl", "jainamxts", "rmoney", "wisdom"]
)
def test_an_xts_close_all_above_the_freeze_is_sliced(monkeypatch, freeze, broker):
    api = importlib.import_module(f"broker.{broker}.api.order_api")
    sent: list = []

    def place(data, auth):
        sent.append((data["orderSide"], int(data["orderQuantity"])))
        return types.SimpleNamespace(status=200), {"status": "success"}, f"o{len(sent)}"

    row = {
        "Quantity": "3900",
        "ExchangeSegment": "NSEFO",
        "ExchangeInstrumentId": 1,
        "ProductType": "NRML",
    }
    monkeypatch.setattr(api, "place_order_api", place)
    monkeypatch.setattr(
        api, "get_positions", lambda auth: {"type": "success", "result": {"positionList": [row]}}
    )
    monkeypatch.setattr(freeze_slices, "get_symbol", lambda token, exchange: SYMBOL)
    if hasattr(api, "protected_order_type"):
        monkeypatch.setattr(api, "protected_order_type", lambda order, auth: ("MARKET", "0"))
    if hasattr(api, "get_symbol"):
        monkeypatch.setattr(api, "get_symbol", lambda token, exchange: SYMBOL)

    api.close_all_positions("key", "auth")

    assert sent == [("SELL", 1755), ("SELL", 1755), ("SELL", 390)]
