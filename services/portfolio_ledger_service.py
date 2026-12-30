"""
Capital/risk-reward ledger — module 9 of the options-profitability prediction
platform (see .claude/backlog/items/2026-08-22-profit-accumulation-portfolio-ledger.md).

Answers two questions the sandbox's existing per-position/per-strategy P&L
views do not: "how much capital is currently at risk across every open
position" and "how much of my banked profit could I safely take out right
now" (banked profit minus capital currently committed as risk).

Builds entirely on existing sandbox infrastructure rather than a new capital
model: `SandboxFunds` (database/sandbox_db.py) is already the capital
account, and `strategy_book_db.py`'s per-strategy book (plus the new
`StrategyRiskProfile` table it carries) already tracks which strategies are
open and what their max-risk-at-entry was. This module only combines them.
"""

from __future__ import annotations

from typing import Any

from utils.logging import get_logger

logger = get_logger(__name__)


def get_capital_account(user_id: str) -> dict[str, Any] | None:
    """Capital account snapshot: starting capital, available balance, margin
    currently committed, and running realized/unrealized P&L.

    A thin read over the existing `SandboxFunds` row — no new table. Returns
    `None` if the user has no sandbox funds row yet (mirrors
    `FundManager.get_funds()`'s own not-found behavior rather than
    initializing one as a side effect of a read)."""
    from database.sandbox_db import SandboxFunds
    from sandbox.book_day import today_figures

    funds = SandboxFunds.query.filter_by(user_id=user_id).first()
    if funds is None:
        return None
    return {
        "total_capital": float(funds.total_capital or 0),
        "available_balance": float(funds.available_balance or 0),
        "used_margin": float(funds.used_margin or 0),
        "realized_pnl": float(funds.realized_pnl or 0),
        "total_charges": float(funds.total_charges or 0),
        "today_realized_pnl": float(today_figures(funds)[0]),
        "unrealized_pnl": float(funds.unrealized_pnl or 0),
        "total_pnl": float(funds.total_pnl or 0),
    }


def open_strategy_names(user_id: str) -> list[str]:
    """Strategies holding a non-flat leg in either book, live or sandbox: risk counted
    once too often is safer than a withdrawable figure that misses it.

    Reads the strategy book's legs directly rather than
    `strategy_book_db.strategy_figures`, which also marks every open leg to market
    with a live broker call this check does not need.
    """
    from database.strategy_book_db import LIVE, SANDBOX, get_counted_legs

    return sorted(
        {
            leg["strategy"]
            for mode in (LIVE, SANDBOX)
            for leg in get_counted_legs(mode, user_id=user_id)[0]
            if abs(leg.get("quantity") or 0) > 1e-9
        }
    )


def get_portfolio_rollup(user_id: str) -> dict[str, Any]:
    """Portfolio-level rollup: total capital currently at risk (sum of
    max-risk across every currently-open, risk-profiled strategy), total
    profit already banked (realized P&L, all-time), and the "safe to
    withdraw" figure the user asked for directly — banked profit minus
    capital currently committed as risk.

    A strategy with open legs but no recorded risk profile (module 5 has not
    run for it, or it predates this module) is surfaced under
    `unprofiled_open_strategies` rather than silently excluded from
    `capital_at_risk` — treating an unknown risk as zero risk would make the
    "safe to withdraw" figure overstate what is actually safe.
    """
    from database.strategy_book_db import StrategyBookUnavailable, get_strategy_risk_profile

    capital = get_capital_account(user_id)
    if capital is None:
        return {
            "status": "error",
            "message": f"No sandbox funds found for user {user_id}",
        }

    try:
        strategies = open_strategy_names(user_id)
    except StrategyBookUnavailable as exc:
        return {"status": "error", "message": f"Strategy book unavailable: {exc}"}

    capital_at_risk = 0.0
    open_strategies: list[dict[str, Any]] = []
    unprofiled_open_strategies: list[str] = []

    for strategy in strategies:
        profile = get_strategy_risk_profile(user_id, strategy)
        if profile is None:
            unprofiled_open_strategies.append(strategy)
            continue

        capital_at_risk += profile["max_risk"]
        open_strategies.append(profile)

    # Charges come out of the cash, so gross profit is not all there to withdraw.
    banked_pnl = capital["realized_pnl"] - capital["total_charges"]
    # An open strategy with no risk profile has UNKNOWN risk, not zero: a number computed without it overstates
    # what is safe to take out, so the headline is None (unknown) until every open strategy is profiled (R4).
    safe_to_withdraw = None if unprofiled_open_strategies else banked_pnl - capital_at_risk

    return {
        "status": "success",
        "capital": capital,
        "capital_at_risk": round(capital_at_risk, 2),
        "banked_pnl": round(banked_pnl, 2),
        "safe_to_withdraw": None if safe_to_withdraw is None else round(safe_to_withdraw, 2),
        "open_strategies": open_strategies,
        "unprofiled_open_strategies": unprofiled_open_strategies,
    }


def _round_trip_charges(trade: dict[str, Any], mode: str) -> float:
    """What the entry and exit of one closed trade cost, under the saved charge plan.

    A sandbox trade pays nothing with charges switched off; a live one still pays.
    A row keeps no side, so it is read off the sign of its profit.
    """
    from sandbox.charge_manager import charges_for_fill, order_charges

    long = trade["realized_pnl"] * (trade["exit_price"] - trade["entry_price"]) >= 0
    fills = (("BUY", "entry_price"), ("SELL", "exit_price"))
    if not long:
        fills = (("SELL", "entry_price"), ("BUY", "exit_price"))

    total = 0.0
    for action, price in fills:
        order = (
            trade["symbol"],
            trade["exchange"],
            trade["product"],
            action,
            trade["closed_quantity"],
            trade[price],
        )
        if mode == "live":
            estimate = order_charges(*order)
            total += estimate["charges"]["total"] if estimate else 0.0
        else:
            total += float(charges_for_fill(*order).total)
    return total


def _win_rate_evidence(win_rate: float, closed_at: list[str | None]) -> dict[str, Any]:
    """What stands behind a win rate: the days the trades closed on (one day's trades saw one market, so they are one
    observation) and the 95% Wilson interval on that many. Unknown when a close has no time, never the trade count."""
    if not closed_at or not all(closed_at):
        return {"trading_days": None, "win_rate_ci_low": None, "win_rate_ci_high": None}
    n = len({stamp[:10] for stamp in closed_at})
    z = 1.96
    centre = win_rate + z * z / (2 * n)
    margin = z * (win_rate * (1 - win_rate) / n + z * z / (4 * n * n)) ** 0.5
    scale = 1 + z * z / n
    return {
        "trading_days": n,
        "win_rate_ci_low": round(max(0.0, (centre - margin) / scale), 4),
        "win_rate_ci_high": round(min(1.0, (centre + margin) / scale), 4),
    }


def get_strategy_performance(
    user_id: str, strategy: str | None = None, mode: str = "sandbox"
) -> dict[str, Any]:
    """Win-rate/expectancy stats over realized-trade-closure events.

    `strategy=None` aggregates every closed trade across the whole account;
    pass a specific strategy tag to scope to just that one. Each row in
    `strategy_book_db.StrategyClosedTrade` is one realization event (a fill
    that closed some or all of an open leg) — a partial close counts as its
    own event, not a fraction of a "round trip", same as this codebase's
    fill-level P&L accounting elsewhere.

    Every figure is after charges (`_round_trip_charges`, an estimate: a partial
    close is charged its own entry order), so a trade that made less than it
    cost is a loss.

    Expectancy is `win_rate * average_win + loss_rate * average_loss`
    (`average_loss` is negative) — the standard "expected P&L per trade"
    figure, distinct from `get_portfolio_rollup`'s point-in-time risk
    snapshot: this answers "is the system making money over time", that
    answers "how much is at risk right now".
    """
    from database.strategy_book_db import get_closed_trades

    trades = get_closed_trades(user_id=user_id, strategy=strategy, mode=mode)
    if not trades:
        return {
            "status": "success",
            "trade_count": 0,
            "win_count": 0,
            "loss_count": 0,
            "breakeven_count": 0,
            "win_rate": None,
            "breakeven_win_rate": None,
            "trading_days": None,
            "win_rate_ci_low": None,
            "win_rate_ci_high": None,
            "expectancy": None,
            "average_win": None,
            "average_loss": None,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "net_pnl": 0.0,
            "total_charges": 0.0,
        }

    charges = [_round_trip_charges(t, mode) for t in trades]
    pnls = [round(t["realized_pnl"] - c, 2) for t, c in zip(trades, charges, strict=True)]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    trade_count = len(pnls)
    win_rate = len(wins) / trade_count
    loss_rate = len(losses) / trade_count
    average_win = (sum(wins) / len(wins)) if wins else 0.0
    average_loss = (sum(losses) / len(losses)) if losses else 0.0
    expectancy = (win_rate * average_win) + (loss_rate * average_loss)

    return {
        "status": "success",
        "trade_count": trade_count,
        "win_count": len(wins),
        "loss_count": len(losses),
        "breakeven_count": trade_count - len(wins) - len(losses),
        "win_rate": round(win_rate, 4),
        # the rate these average wins and losses need to make nothing: unknown until there is one of each
        "breakeven_win_rate": (
            round(average_loss / (average_loss - average_win), 4) if wins and losses else None
        ),
        **_win_rate_evidence(win_rate, [t.get("closed_at") for t in trades]),
        "expectancy": round(expectancy, 2),
        "average_win": round(average_win, 2),
        "average_loss": round(average_loss, 2),
        "gross_profit": round(sum(wins), 2),
        "gross_loss": round(sum(losses), 2),
        "net_pnl": round(sum(pnls), 2),
        "total_charges": round(sum(charges), 2),
    }
