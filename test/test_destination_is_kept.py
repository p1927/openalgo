"""Fork (Trade D710): the Sandbox/Live mode an order was checked or asked in is the one it is sent in,
also when the switch flips between that moment and the send."""

import pytest
from test_pending_order_execution_service import _configure_execution

import database.settings_db as settings_db
import restx_api  # noqa: F401  (services and restx_api import each other: this side first)
import services.pending_order_execution_service as execution
import services.reduce_only_service as reduce_only


@pytest.mark.parametrize("api_type,module,name", [
    ("optionsorder", "services.place_options_order_service", "place_options_order"),
    ("splitorder", "services.split_order_service", "split_order"),
])
@pytest.mark.parametrize("queued", [True, False])
def test_an_approved_order_keeps_its_mode_while_it_is_sent(monkeypatch, switch, api_type, module, name, queued):
    """Resolving an option symbol takes seconds: a switch in that time must not move the order."""
    import importlib

    switch["sandbox"] = queued
    _configure_execution(monkeypatch, api_type, {"queued_analyze": queued}, "zerodha")
    seen = []

    def send(**kwargs):
        switch["sandbox"] = not queued
        seen.append(settings_db.get_analyze_mode())
        return True, {"status": "success"}, 200

    monkeypatch.setattr(importlib.import_module(module), name, send)

    ok, _, _ = execution.execute_approved_order(42)

    assert ok and seen == [queued]


def test_an_approved_exit_is_not_measured_against_the_other_venue(monkeypatch, switch):
    switch["sandbox"] = False
    _configure_execution(monkeypatch, "placeorder", {"queued_analyze": False, "reduce_only": True}, "zerodha")
    real = reduce_only.send_reduce_only

    def late_switch(*args, **kwargs):
        switch["sandbox"] = True  # after the approval's mode check, before the position read
        return real(*args, **kwargs)

    monkeypatch.setattr(reduce_only, "send_reduce_only", late_switch)
    monkeypatch.setattr(reduce_only, "refusal", lambda *a, **k: pytest.fail("measured the sandbox book"))

    ok, response, status = execution.execute_approved_order(42)

    assert not ok and status == 409 and "mode changed" in response["message"]


@pytest.mark.parametrize("sandbox", [True, False])
def test_every_leg_of_a_multiorder_goes_to_one_venue(monkeypatch, switch, sandbox):
    import services.options_multiorder_service as multi

    switch["sandbox"] = sandbox
    seen = []

    def leg(*args, **kwargs):
        seen.append(settings_db.get_analyze_mode())
        switch["sandbox"] = not sandbox
        return {"leg": len(seen), "action": "BUY", "status": "success", "orderid": "1", "exchange": "NSE"}

    monkeypatch.setattr(multi, "resolve_and_place_leg", leg)
    monkeypatch.setattr(multi, "hedge_filled", lambda *a: True)
    legs = [{"offset": "ATM", "option_type": "CE", "action": "BUY", "quantity": 1}] * 2

    multi.place_options_multiorder(
        {"underlying": "NIFTY", "exchange": "NSE_INDEX", "legs": legs}, auth_token="t", broker="zerodha"
    )

    assert seen == [sandbox, sandbox]


@pytest.mark.parametrize("mode,sandbox", [("live", False), ("analyze", True)])
def test_a_stop_exit_goes_to_the_stops_own_venue(monkeypatch, switch, mode, sandbox):
    """The switch flips after the last check and before the order service reads the mode."""
    import blueprints.scalping as scalping
    import services.scalping_exit as scalping_exit

    switch["sandbox"] = sandbox
    seen, asked = [], []

    def exit_(symbol, exchange, product, action, quantity, auth, broker, key, before, may_go_on):
        assert before([quantity])
        switch["sandbox"] = not sandbox
        seen.append(settings_db.get_analyze_mode())
        may_go_on()  # and the check before the next part still sees the switch
        return True, {"status": "success", "orderid": "1"}, 200

    monkeypatch.setattr(scalping, "_reducing_exit", exit_)

    with settings_db.analyze_mode_pinned(mode == "analyze"):  # as the stop monitor sends
        scalping_exit.send_exit(
            scalping_exit.Leg("X", "NSE", "MIS"), "SELL", 1, ("k", "t", "zerodha"),
            may_go_on=lambda: asked.append(settings_db.get_analyze_mode()) or True,
        )

    assert seen == [sandbox] and asked == [not sandbox]
