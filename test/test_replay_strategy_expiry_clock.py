"""Under a simulator replay, the strategy expiry pick and the strike-profile DTE use the replayed day."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from broker.stock_simulator.api import expiry_reference
from services import expiry_service
from services.strategy_module import symbol_resolver
from services.strike_profile_service import _calendar_dte

IST = ZoneInfo("Asia/Kolkata")
REPLAY_DAY = date(2024, 6, 3)  # long past on the wall clock


def test_replayed_contracts_are_live(monkeypatch):
    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda api_key=None: REPLAY_DAY)
    monkeypatch.setattr(
        expiry_service,
        "get_expiry_dates",
        lambda **_: (True, {"data": ["06-JUN-24", "13-JUN-24"]}, 200),
    )

    result = symbol_resolver.resolve_expiry_rank("NIFTY", "NFO", "options", "weekly", api_key="k")
    assert result.ok, result.error
    assert result.expiry_symbol.replace("-", "").upper() == "06JUN24"

    assert _calendar_dte(int(datetime(2024, 6, 6, 15, 30, tzinfo=IST).timestamp()), "k") == 3
