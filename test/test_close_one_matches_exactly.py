"""A close of one symbol sizes itself from that symbol and product only, and says when nothing was held."""

import importlib
from types import SimpleNamespace
import pytest
import restx_api  # noqa
# isort: split
import services.close_position_service as closing
import services.place_smart_order_service as smart
import services.reduce_only_service as reduce_only
import services.flow_executor_service as fx
import services.flow_openalgo_client as fc


@pytest.fixture
def live(monkeypatch):
    for m in (closing, smart):
        monkeypatch.setattr(m, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(closing, "add_leftover_stops", lambda *a, **k: None)
    monkeypatch.setattr(reduce_only, "add_leftover_stops", lambda *a, **k: None)
    monkeypatch.setattr(closing, "get_auth_token_broker", lambda k: ("tok", "zerodha"))
    import services.order_router_service as r
    monkeypatch.setattr(r, "refuse_unless_auto", lambda *a, **k: None)
    monkeypatch.setattr(fc, "mode_change_refusal", lambda a: None)
    def use(plugin):
        monkeypatch.setattr(closing, "import_broker_module", lambda n: plugin)
        monkeypatch.setattr(smart, "import_broker_module", lambda n: plugin)
    return use


def real_plugin(monkeypatch, name, rows):
    m = importlib.import_module(f"broker.{name}.api.order_api")
    sent = []
    def place(data, auth):
        sent.append({k: data[k] for k in ("symbol", "exchange", "product", "action", "quantity")})
        return SimpleNamespace(status=200), {"status": "success"}, "1"
    monkeypatch.setattr(m, "place_order_api", place)
    monkeypatch.setattr(m, "place_exit", lambda f, d, a, c: f(d, a))
    monkeypatch.setattr(m, "_get_cached_positions", lambda auth: rows)
    if hasattr(m, "get_br_symbol"):
        monkeypatch.setattr(m, "get_br_symbol", lambda s, e: s if s == s.upper() else None)
    if hasattr(m, "get_token"):
        monkeypatch.setattr(m, "get_token", lambda s, e: {"PNB": "10666"}.get(s, "999"))
    return m, sent


def run_flow(node, variables):
    ex = fx.NodeExecutor.__new__(fx.NodeExecutor)
    ctx = fx.WorkflowContext()
    ctx.variables.update(variables)
    ex.context = ctx
    ex.client = fc.FlowOpenAlgoClient("k")
    ex.client.analyze = False
    ex.log = lambda *a, **k: None
    ex.strategy_tag = lambda n: "flow"
    return ex.execute_close_positions(node)


@pytest.mark.parametrize("sym", ["sbin", "{{webhook.symbol}}"])
def test_a_symbol_not_held_is_not_a_successful_close(live, monkeypatch, sym):
    rows = {"status": "success", "data": {"net": [{"tradingsymbol": "SBIN", "exchange": "NSE", "product": "MIS", "quantity": 100}]}}
    m, sent = real_plugin(monkeypatch, "zerodha", rows)
    live(m)
    res = run_flow({"symbol": sym, "exchange": "NSE", "product": "MIS"}, {})
    assert res["status"] != "success" or sent


def test_tradejini_does_not_size_a_close_from_another_product(live, monkeypatch):
    rows = {"status": "success", "data": [{"symbol": "NIFTY30DEC26FUT", "exchange": "NFO", "product": "NRML", "quantity": 75}]}
    m, sent = real_plugin(monkeypatch, "tradejini", rows)
    live(m)
    res = run_flow({"symbol": "NIFTY30DEC26FUT", "exchange": "NFO", "product": "MIS"}, {})
    assert not sent


def test_paytm_does_not_match_a_longer_name(live, monkeypatch):
    rows = {"status": "success", "data": [{"security_id": "18908", "exchange": "NSE", "product": "I", "net_qty": 500, "display_name": "PNB HOUSING", "instrument": "EQUITY"}]}
    m, sent = real_plugin(monkeypatch, "paytm", rows)
    live(m)
    res = run_flow({"symbol": "PNB", "exchange": "NSE", "product": "MIS"}, {})
    assert not sent


def test_paytm_does_not_size_a_close_from_another_product(live, monkeypatch):
    rows = {"status": "success", "data": [{"security_id": "10666", "exchange": "NSE", "product": "C", "net_qty": 500, "display_name": "PNB", "instrument": "EQUITY"}]}
    m, sent = real_plugin(monkeypatch, "paytm", rows)
    live(m)
    res = run_flow({"symbol": "PNB", "exchange": "NSE", "product": "MIS"}, {})
    assert not sent


def test_a_product_only_filter_never_closes_everything(live):
    plugin = SimpleNamespace(n=0)
    def close_all(k, a):
        plugin.n += 1
        return {"status": "success"}, 200
    plugin.close_all_positions = close_all
    live(plugin)
    r = closing.close_position_with_auth({"product": "MIS"}, "t", "zerodha", {"apikey": "k"})
    assert plugin.n == 0


@pytest.mark.parametrize("plugin,row", [
    ("tradejini", {"symbol": "SBIN", "exchange": "NSE", "product": "MIS", "quantity": 75}),
    ("paytm", {"security_id": "999", "exchange": "NSE", "product": "I", "net_qty": 75, "display_name": "SBIN", "instrument": "EQUITY"}),
])
def test_the_held_position_is_still_closed(live, monkeypatch, plugin, row):
    m, sent = real_plugin(monkeypatch, plugin, {"status": "success", "data": [row]})
    live(m)
    res = run_flow({"symbol": "SBIN", "exchange": "NSE", "product": "MIS"}, {})
    assert res["status"] == "success" and [(o["action"], str(o["quantity"])) for o in sent] == [("SELL", "75")]


@pytest.mark.parametrize(("shown", "said"), [(500, "show it open"), (0, "was found")])
def test_a_holding_no_close_can_match_is_said_to_be_open(live, monkeypatch, shown, said):
    """A broker's own holding type (MTF, BTST) reads as CNC in the book and matches no one-symbol close."""
    row = {"symbol": "PNB", "exchange": "NSE", "product": "CNC", "quantity": shown}
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: [row])
    live(SimpleNamespace(place_smartorder_api=lambda data, auth: (
        None, {"status": "success", "message": "No OpenPosition Found. Not placing Exit order."}, None
    )))

    ok, response, status = closing.close_position_with_auth(
        {"symbol": "PNB", "exchange": "NSE", "product": "CNC"}, "tok", "motilal", {"apikey": "k"}
    )

    assert (ok, status) == (False, 409)
    assert said in response["message"]
