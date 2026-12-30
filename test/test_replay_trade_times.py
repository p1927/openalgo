"""A replayed fill is dated by the market's clock, not the machine's (PnL tracker and CSV exports)."""

from blueprints.orders import generate_orderbook_csv, generate_tradebook_csv
from blueprints.pnltracker import parse_trade_timestamp, trade_time_field

TRADE = {"timestamp": "2026-12-30 22:55:22", "broker_timestamp": "2026-06-30 09:16:24"}


def test_pnl_tracker_dates_a_replayed_fill_by_the_market_clock():
    assert parse_trade_timestamp(trade_time_field(TRADE)).strftime("%Y-%m-%d %H:%M") == "2026-06-30 09:16"
    assert trade_time_field({"fill_time": "09:41:01 17-12-2025"}) == "09:41:01 17-12-2025"


def test_exports_print_the_market_time():
    for make in (generate_orderbook_csv, generate_tradebook_csv):
        out = make([TRADE])
        out = out if isinstance(out, str) else out.getvalue()
        assert "2026-06-30 09:16:24" in out and "2026-12-30" not in out
