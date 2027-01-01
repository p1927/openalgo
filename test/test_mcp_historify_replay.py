"""``source='db'`` reads the Historify store, which no replay clock clips, so a replaying caller is refused.

The one check is in the history service, so REST, MCP, Flow and every other caller meet it.
(Trade backlog 2026-12-29-replay-leak-leads-left-unreproduced)
"""

from __future__ import annotations

import sys

import pytest

from broker.stock_simulator.api import expiry_reference
from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path
from services import history_service

ARGS = ("NIFTY", "NSE_INDEX", "D", "2026-07-01", "2026-07-31")


@pytest.mark.parametrize(
    "sim_broker,status,refused",
    [
        (True, {"mode": "replay", "reason": "explicit"}, True),
        (True, {"mode": "replay", "reason": "market_closed"}, True),
        (True, {"mode": "live"}, False),
        (False, {"mode": "replay", "reason": "explicit"}, True),
        # A real broker's own research is not part of the simulator's nightly fallback.
        (False, {"mode": "replay", "reason": "market_closed"}, False),
    ],
)
def test_db_source_is_refused_to_a_replaying_caller(monkeypatch, sim_broker, status, refused):
    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator import integration

    monkeypatch.delattr(integration, "replay_explicitly_armed", raising=False)
    monkeypatch.setattr(
        "trade_integrations.stock_simulator.integration.simulator_status", lambda: status
    )
    monkeypatch.setattr(expiry_reference, "_broker_is_stock_simulator", lambda key: sim_broker)
    reads: list[str] = []
    monkeypatch.setattr(
        history_service,
        "get_history_from_db",
        lambda **kw: reads.append(kw["symbol"]) or (True, {"status": "success", "data": []}, 200),
    )

    success, response, code = history_service.get_history(*ARGS, api_key="k", source="db")

    assert (success, code, reads) == ((False, 409, []) if refused else (True, 200, ["NIFTY"]))
    if refused:
        assert "replay is running" in response["message"]


def test_db_source_is_read_by_openalgo_on_its_own(monkeypatch):
    for name in [n for n in sys.modules if n.split(".")[0] == "trade_integrations"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if not p.endswith("integrations")])
    monkeypatch.setattr(
        "broker.stock_simulator.api._trade_path.ensure_trade_integrations_path", lambda: None
    )

    assert history_service._local_history_refusal("k", None) is None


@pytest.mark.parametrize("sim_broker", [True, False])
def test_db_source_is_refused_when_the_simulator_cannot_say(monkeypatch, sim_broker):
    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.integration import SimulatorModeUnavailable

    def unavailable():
        raise SimulatorModeUnavailable("down")

    monkeypatch.setattr(
        "trade_integrations.stock_simulator.integration.simulator_status", unavailable
    )
    monkeypatch.setattr(expiry_reference, "_broker_is_stock_simulator", lambda key: sim_broker)

    success, _, code = history_service.get_history(*ARGS, api_key="k", source="db")

    assert (success, code) == (False, 503)
