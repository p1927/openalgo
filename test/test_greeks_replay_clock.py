"""Under a stock_simulator replay, time to expiry is measured from the simulator's instant."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("API_KEY_PEPPER", "test-pepper-value-at-least-32-chars")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from broker.stock_simulator.api import expiry_reference  # noqa: E402
from services import option_greeks_service  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def test_replayed_contract_has_the_time_left_on_the_simulator_clock(monkeypatch):
    replayed = datetime(2024, 6, 3, 15, 30, tzinfo=IST)  # long past on any wall clock
    monkeypatch.setenv("STOCK_SIMULATOR_MODE", "replay")
    monkeypatch.setattr(expiry_reference, "simulator_now", lambda: replayed)
    monkeypatch.setattr(expiry_reference, "_NOW_CACHE", {})

    years, days = option_greeks_service.calculate_time_to_expiry(datetime(2024, 6, 6, 15, 30))

    assert days == pytest.approx(3.0, abs=1e-3)
    assert years == pytest.approx(3.0 / 365.0, abs=1e-5)
