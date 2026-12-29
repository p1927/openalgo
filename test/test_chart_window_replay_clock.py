"""Under a stock_simulator replay, option charts count days from the simulator's day."""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("API_KEY_PEPPER", "test-pepper-value-at-least-32-chars")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
import pytz  # noqa: E402

from broker.stock_simulator.api import expiry_reference  # noqa: E402
from services import straddle_chart_service, strategy_chart_service  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def replaying_june_2024(monkeypatch):
    monkeypatch.setenv("STOCK_SIMULATOR_MODE", "replay")
    monkeypatch.setattr(expiry_reference, "simulator_now", lambda: datetime(2024, 6, 3, 10, 0, tzinfo=IST))
    monkeypatch.setattr(expiry_reference, "_NOW_CACHE", {})


def test_the_history_window_ends_on_the_simulator_day():
    tz = pytz.timezone("Asia/Kolkata")

    assert strategy_chart_service._resolve_trading_window(1, tz) == ("2024-05-29", "2024-06-03")
    assert strategy_chart_service._resolve_explicit_window("2024-05-01", None, tz) == (
        "2024-05-01",
        "2024-06-03",
    )


def test_straddle_days_to_expiry_count_from_the_simulator_day():
    assert straddle_chart_service._calculate_days_to_expiry("06JUN24", "NFO", "NIFTY") == 3
