"""What OpenAlgo lists of the simulator's master contract at the sim instant (Trade D616).

``symtoken`` holds every contract of the replay window so symbol lookups work on any of its days; a search,
a strike list or a download shows a contract only from its first recorded bar. Only the simulator's own rows
(synthetic ``SIM`` token) are judged, and only during a replay.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


def unlisted_symbols(symbols: list[str]) -> set[str]:
    """Which of these simulator option symbols did not exist yet at the sim instant. Raises when the simulator
    cannot say (D247)."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.config import load_sim_config
    from trade_integrations.stock_simulator.integration import simulator_status
    from trade_integrations.stock_simulator.master_contract import unlisted_option_symbols

    status = simulator_status()  # the one mode call (D248); raises when the service cannot say
    if status["mode"] != "replay":
        return set()
    sim_now = datetime.fromisoformat(status["clock"]["sim_now"])
    return unlisted_option_symbols(load_sim_config().data_root, symbols, sim_now)


def is_simulator_option(symbol: str, token: Any) -> bool:
    return str(token).startswith("SIM") and symbol.endswith(("CE", "PE"))


def only_listed(rows: list) -> list:
    """``rows`` (symtoken rows, cache entries or result dicts) without contracts not listed yet."""

    def field(row: Any, name: str) -> Any:
        return row[name] if isinstance(row, dict) else getattr(row, name)

    own = {field(r, "symbol") for r in rows if is_simulator_option(field(r, "symbol"), field(r, "token"))}
    if not own:
        return rows
    hidden = unlisted_symbols(sorted(own))
    return [r for r in rows if field(r, "symbol") not in hidden or not str(field(r, "token")).startswith("SIM")]


def listed_expiries(expiries: list[str], *, exchange: str | None = None, underlying: str | None = None) -> list[str]:
    """``expiries`` without those whose simulator contracts are all still unlisted at the sim instant."""
    from database.symbol import SymToken

    query = SymToken.query.filter(SymToken.token.like("SIM%"), SymToken.expiry.in_(expiries))
    if exchange:
        query = query.filter(SymToken.exchange == exchange)
    if underlying:
        query = query.filter(SymToken.name.ilike(underlying.strip().upper()))
    rows = query.all()
    gone = {r.expiry for r in rows} - {r.expiry for r in only_listed(rows)}
    return [e for e in expiries if e not in gone]
