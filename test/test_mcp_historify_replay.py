"""The MCP history tools must not read the unclipped Historify store while the simulator replays.

(Trade backlog 2026-12-29-mcp-historify-db-history-unclipped-in-replay)
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from mcp.server.fastmcp.exceptions import ToolError

MCPSERVER = Path(__file__).resolve().parent.parent / "mcp" / "mcpserver.py"


def test_history_db_source_is_refused_in_replay(monkeypatch):
    monkeypatch.setenv("OPENALGO_MCP_HTTP_BOOT", "1")
    spec = importlib.util.spec_from_file_location("_mcpserver_historify_under_test", MCPSERVER)
    server = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, server)
    spec.loader.exec_module(server)
    calls: list[str] = []

    def history(**kwargs):
        calls.append(kwargs["source"])
        return pd.DataFrame({"close": [1.0]})

    server.client = SimpleNamespace(history=history)

    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    session = SimpleNamespace(as_of_utc=lambda: datetime(2026, 7, 10, 5, 0, tzinfo=timezone.utc))
    replaying = [session]
    monkeypatch.setattr(
        "trade_integrations.stock_simulator.replay_session.get_synced_replay_session",
        lambda markets=("IN",): replaying[0],
    )
    args = ("NIFTY", "NSE_INDEX", "D", "2026-07-01", "2026-07-31")

    with pytest.raises(ToolError, match="replay is running"):
        server.get_historical_data(*args, source="db")
    assert calls == []
    server._history_df(*args, source="api")
    replaying[0] = None  # live
    server._history_df(*args, source="db")
    assert calls == ["api", "db"]
