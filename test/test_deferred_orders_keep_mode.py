"""Fork (Trade D710): an order held for later (a queue, a waiting run, an approval button) is not
sent once the Sandbox/Live switch has moved since it was asked for."""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (services and restx_api import each other: this side first)

ORDER = {"strategy": "s", "symbol": "SBIN", "exchange": "NSE", "action": "SELL", "quantity": "1",
         "product": "MIS", "pricetype": "MARKET"}


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize("flips", [True, False])
def test_the_chartink_queue(monkeypatch, switch, sandbox, flips):
    import blueprints.chartink as chartink

    sent = []
    monkeypatch.setattr(chartink, "ensure_order_processor", lambda: None)
    monkeypatch.setattr(chartink.runtime, "gthread_active", lambda: True)
    monkeypatch.setattr(chartink, "_place_in_process", lambda e, p: sent.append(p) or (True, ""))

    switch["sandbox"] = sandbox
    chartink.queue_order("placeorder", dict(ORDER))
    chartink.regular_order_queue.put(None)
    switch["sandbox"] = sandbox is not flips
    chartink.process_orders()

    # A paper order also carries the flag the order service refuses a live send by.
    assert sent == ([] if flips else [{**ORDER, **({"require_analyze": True} if sandbox else {})}])


@pytest.mark.parametrize("sandbox", [True, False])
def test_a_flow_run(monkeypatch, switch, sandbox):
    import services.place_order_service as place
    from services.flow_openalgo_client import FlowOpenAlgoClient

    sent = []
    monkeypatch.setattr(
        place, "place_order", lambda *a, **k: sent.append(1) or (True, {"status": "success"}, 200)
    )
    switch["sandbox"] = sandbox
    client = FlowOpenAlgoClient("k")
    assert client.place_order("SBIN", "NSE", "BUY", 1)["status"] == "success"

    switch["sandbox"] = not sandbox  # during a Delay node, say
    exit_ = client.place_order("SBIN", "NSE", "SELL", 1)

    assert exit_["status"] == "error" and "nothing was sent" in exit_["error"] and sent == [1]


@pytest.mark.parametrize("sandbox", [True, False])
def test_an_engine_order_allowed_after_a_switch(switch, sandbox):
    from services.agent.engines import approvals, bridge_host

    ran = []
    session = SimpleNamespace(_context=None, _venue=sandbox, run_call=lambda call: ran.append(call))
    switch["sandbox"] = not sandbox

    import services.agent.builder as builder

    original = builder.effective_tool_switches
    builder.effective_tool_switches = lambda context: SimpleNamespace(trading=True, mcp=True)
    try:
        outcome = bridge_host.BridgeSession.run_allowed(
            session, SimpleNamespace(tool="place_order"),
            SimpleNamespace(kind=approvals.RequestKind.ORDER, args={}),
        )
    finally:
        builder.effective_tool_switches = original

    assert not ran and outcome.is_error and "nothing was sent" in outcome.text


@pytest.mark.parametrize("data", ["confirm_closeall", "confirm_closeall_with_strategies"])
@pytest.mark.parametrize("asked", ["analyze", "live"])
def test_a_telegram_close_all_button(monkeypatch, switch, data, asked):
    import asyncio

    import services.telegram_bot_service as telegram

    said, sent = [], []

    async def answer():
        pass

    async def edit(text, **kwargs):
        said.append(text)

    switch["sandbox"] = asked != "analyze"
    monkeypatch.setattr(telegram, "_linked_owner", lambda user_id: True)
    monkeypatch.setattr(telegram, "get_telegram_user", lambda user_id: {"id": 1})
    bot = telegram.TelegramBotService.__new__(telegram.TelegramBotService)
    bot._get_sdk_client = lambda user_id: sent.append(1)
    query = SimpleNamespace(
        answer=answer, edit_message_text=edit, data=f"{data}:{asked}",
        from_user=SimpleNamespace(id=1), message=SimpleNamespace(chat=SimpleNamespace(id=2)),
    )

    asyncio.run(bot.button_callback(SimpleNamespace(callback_query=query), None))

    assert not sent and "nothing was sent" in said[-1]


def test_a_telegram_close_all_stops_the_strategies_before_it_closes(monkeypatch, switch):
    # A strategy still running when the book reads flat enters again.
    import asyncio

    import services.telegram_bot_service as telegram

    done = []

    async def quiet(*args, **kwargs):
        pass

    async def in_app_world(func, *args, **kwargs):
        if func is telegram._running_python_strategies:
            return [("sid", "name")]
        done.append("stop")
        return True, ""

    monkeypatch.setattr(telegram, "_linked_owner", lambda user_id: True)
    monkeypatch.setattr(telegram, "get_telegram_user", lambda user_id: {"id": 1})
    monkeypatch.setattr(telegram, "log_command", lambda *a: None)
    bot = telegram.TelegramBotService.__new__(telegram.TelegramBotService)
    bot._in_app_world = in_app_world
    bot._get_sdk_client = lambda user_id: SimpleNamespace(
        closeposition=lambda: done.append("close") or {"status": "success"}
    )
    query = SimpleNamespace(
        answer=quiet, edit_message_text=quiet, data="confirm_closeall_with_strategies",
        from_user=SimpleNamespace(id=1), message=SimpleNamespace(chat=SimpleNamespace(id=2)),
    )
    update = SimpleNamespace(callback_query=query)

    asyncio.run(bot.button_callback(update, SimpleNamespace(bot=SimpleNamespace(send_message=quiet))))

    assert done == ["stop", "close"]
