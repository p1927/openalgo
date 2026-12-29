"""Under a stock_simulator replay, the OI profile's history window ends on the simulator's day,
and asking the replay clock repeatedly looks the broker up once."""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("API_KEY_PEPPER", "test-pepper-value-at-least-32-chars")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker.stock_simulator.api import expiry_reference  # noqa: E402
from services import oi_profile_service  # noqa: E402


def test_the_previous_oi_window_ends_on_the_simulator_day(monkeypatch):
    replayed = datetime(2024, 6, 3, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    monkeypatch.setenv("STOCK_SIMULATOR_MODE", "replay")
    monkeypatch.setattr(expiry_reference, "simulator_now", lambda: replayed)
    monkeypatch.setattr(expiry_reference, "_NOW_CACHE", {})
    asked = {}

    def history(**kwargs):
        asked.update(kwargs)
        return True, {"data": [{"oi": 5}, {"oi": 7}]}, 200

    monkeypatch.setattr(oi_profile_service, "get_history", history)

    oi_profile_service._fetch_daily_oi_changes([{"symbol": "X", "oi": 1}], "NFO", "key")

    assert (asked["start_date"], asked["end_date"]) == ("2024-05-20", "2024-06-03")


def test_a_live_broker_is_looked_up_once_per_second(monkeypatch):
    monkeypatch.setattr(expiry_reference, "_NOW_CACHE", {})
    lookups = []

    def is_simulator(api_key):
        lookups.append(api_key)
        return False

    monkeypatch.setattr(expiry_reference, "_broker_is_stock_simulator", is_simulator)

    assert [expiry_reference.replay_now() for _ in range(50)] == [None] * 50
    assert len(lookups) == 1
