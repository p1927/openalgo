"""With no master contract, the lot comes from the exchange circular table or is refused: never a typed number."""

from unittest.mock import MagicMock

import pytest
from trade_integrations.stock_simulator.lot_sizes import lot_size

from services.flow_executor_service import NodeExecutor


def _unseeded(monkeypatch):
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr("database.symbol.db_session", session)
    executor = NodeExecutor.__new__(NodeExecutor)
    executor.log = lambda *a, **k: None
    return executor


def test_unseeded_index_takes_the_dated_lot(monkeypatch):
    executor = _unseeded(monkeypatch)
    assert executor._resolve_lot_size("BANKEX", "BFO") == lot_size("BANKEX")


def test_unseeded_underlying_without_a_dated_lot_is_refused(monkeypatch):
    executor = _unseeded(monkeypatch)
    with pytest.raises(NodeExecutor.LotSizeUnavailable):
        executor._resolve_lot_size("NIFTYNXT50", "NFO")
