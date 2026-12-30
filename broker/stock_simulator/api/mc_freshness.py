"""Master-contract freshness check for the stock_simulator broker.

Why this file exists
---------------------
``utils.auth_utils.should_download_master_contract`` decides whether to
re-download a broker's master contract based on a daily cutoff time —
that rule doesn't apply to stock_simulator, which has no real broker to
poll and instead needs to detect whether its *replay fingerprint*
(replay date, underlying universe, max expiries, recorded equities) has
drifted from what's already cached. Keeping that broker-specific check
here, rather than inline in auth_utils.py, means the shared master
contract logic doesn't accumulate simulator-specific branches.

To remove stock_simulator support: delete this file and the
``if broker == "stock_simulator":`` call site in auth_utils.py.
"""

from datetime import datetime, timedelta

from database.master_contract_status_db import get_status


def next_refresh_at(now: datetime) -> datetime:
    """Just after the next market open or close, ``now`` IST-aware. The open turns the simulator live and
    the close ends it, and only a rebuild then changes which contracts are listed."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from nautilus_openalgo_bridge.market_hours import is_real_nse_market_open
    from trade_integrations.stock_simulator.sim_clock import session_bounds

    margin = timedelta(seconds=30)  # safely past the edge when the mode is read
    for ahead in range(15):
        day = now.date() + timedelta(days=ahead)
        opens, closes = (edge.astimezone(now.tzinfo) for edge in session_bounds(day.isoformat()))
        if not is_real_nse_market_open(now=opens + margin):  # skips holidays and weekends
            continue
        for due in (opens + margin, closes + margin):
            if due > now:
                return due
    raise RuntimeError(f"no NSE session within 15 days of {now.date()}")


def listing_window() -> tuple[str, str, bool]:
    """``(replay_date, window_end, live)`` of what the stock_simulator service lists now.

    The one source for the master contract's days. This process's own ``load_sim_config()`` knows
    nothing of a replay armed on the service, so it listed the latest week whatever was armed.
    """
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.client import StockSimulatorClient

    status = StockSimulatorClient().status()
    window = status["listing_window"]
    return window["replay_date"], window["window_end"], status.get("mode") == "live"


def should_download_stock_simulator_contract() -> tuple[bool, str]:
    """Return (should_download, reason) for the stock_simulator broker.

    Compares the cached master-contract fingerprint (replay date and window end, underlying
    universe, max expiries, recorded equities, stock-option symbols) against ``mc_cache_fingerprint`` for the
    window ``listing_window()`` answers — the exact call ``master_contract_download``
    stores — rather than using a daily-cutoff rule that assumes a real broker feed. The replay
    date is never read from ``NSE_REPLAY_DATE``: under week-rotation that key is unset (a
    hardcoded default here made every check report a changed date and rebuild every time).
    """
    broker_status = get_status("stock_simulator")
    stats = broker_status.get("exchange_stats") or {}
    if broker_status.get("status") == "error":
        return True, "Simulator master contract last download failed"
    from database.token_db import get_symbol_count

    if get_symbol_count() == 0:
        return True, "Simulator symtoken table is empty"

    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.config import load_sim_config
    from trade_integrations.stock_simulator.master_contract import mc_cache_fingerprint

    replay_date, window_end, live = listing_window()
    wanted = mc_cache_fingerprint(
        replay_date=replay_date, data_root=load_sim_config().data_root, window_end=window_end, live=live
    )
    if stats.get("replay_date") != wanted["replay_date"]:
        return True, f"Simulator replay date changed to {wanted['replay_date']}"
    for key, label in (
        ("window_end", "replay window end"),
        ("live", "live contracts"),
        ("underlyings", "underlying universe"),
        ("max_expiries", "max expiries"),
        ("equities", "recorded equities"),
        ("futures", "recorded futures"),
        ("stock_options", "stock-option symbols"),
    ):
        cached = stats.get(key)
        if cached is None:
            return True, f"Simulator {label} not cached"
        if isinstance(cached, list):
            cached = sorted(cached)
        expected = sorted(wanted[key]) if isinstance(wanted[key], list) else wanted[key]
        if cached != expected:
            return True, f"Simulator {label} changed"
    return False, "Simulator master contract matches replay fingerprint"
