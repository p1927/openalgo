"""Banked profit is net of charges, and paper and live closed trades are not pooled."""

from database import strategy_book_db  # noqa: F401  first: the two modules import each other
from database import strategy_risk_book_db as risk


def test_closed_trades_are_read_one_mode_at_a_time(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import scoped_session, sessionmaker

    engine = create_engine(f"sqlite:///{tmp_path}/book.db")
    session = scoped_session(sessionmaker(bind=engine))
    risk.StrategyClosedTrade.__table__.create(engine)
    monkeypatch.setattr(risk, "db_session", session)
    for mode, pnl in (("sandbox", 1500.0), ("live", -4500.0), (None, 10.0)):
        risk.record_closed_trade(
            user_id="u",
            strategy="s",
            symbol="X",
            exchange="NFO",
            product="NRML",
            closed_quantity=75,
            entry_price=1,
            exit_price=2,
            realized_pnl=pnl,
            trade_date=None,
            mode=mode,
        )
    session.commit()
    got = sorted(t["realized_pnl"] for t in risk.get_closed_trades(user_id="u", mode="sandbox"))
    assert got == [10.0, 1500.0]  # a row from before the column counts in both


def test_banked_profit_is_net_of_charges(monkeypatch):
    from services import portfolio_ledger_service as ledger

    monkeypatch.setattr(
        ledger, "get_capital_account", lambda u: {"realized_pnl": 10000.0, "total_charges": 1200.0}
    )
    monkeypatch.setattr(ledger, "open_strategy_names", lambda u: [])
    got = ledger.get_portfolio_rollup("u")
    assert got["banked_pnl"] == got["safe_to_withdraw"] == 8800.0
