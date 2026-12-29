"""Banked profit is net of charges, and paper and live closed trades are not pooled."""

from decimal import Decimal

from database import strategy_book_db  # first: the two modules import each other
from database import strategy_risk_book_db as risk


def test_closed_trades_are_read_one_mode_at_a_time(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import scoped_session, sessionmaker

    engine = create_engine(f"sqlite:///{tmp_path}/book.db")
    session = scoped_session(sessionmaker(bind=engine))
    risk.StrategyClosedTrade.__table__.create(engine)
    strategy_book_db.StrategyPosition.__table__.create(engine)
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
    assert got == [10.0, 1500.0]  # no leg says where the unmarked row was traded

    session.add(
        strategy_book_db.StrategyPosition(
            user_id="u", strategy="s", symbol="X", exchange="NFO", product="NRML", mode="live"
        )
    )
    session.commit()
    books = {
        m: sorted(t["realized_pnl"] for t in risk.get_closed_trades("u", mode=m))
        for m in ("sandbox", "live")
    }
    assert books == {"sandbox": [1500.0], "live": [-4500.0, 10.0]}


def test_banked_profit_is_net_of_charges(monkeypatch):
    from services import portfolio_ledger_service as ledger

    monkeypatch.setattr(
        ledger, "get_capital_account", lambda u: {"realized_pnl": 10000.0, "total_charges": 1200.0}
    )
    monkeypatch.setattr(ledger, "open_strategy_names", lambda u: [])
    got = ledger.get_portfolio_rollup("u")
    assert got["banked_pnl"] == got["safe_to_withdraw"] == 8800.0


def test_a_trade_that_made_less_than_it_cost_is_a_loss(monkeypatch):
    from services import portfolio_ledger_service as ledger

    short = {
        "realized_pnl": 7.5,
        "entry_price": 100.0,
        "exit_price": 99.9,
        "closed_quantity": 75,
        "symbol": "NIFTY30DEC2624500CE",
        "exchange": "NFO",
        "product": "NRML",
    }
    monkeypatch.setattr(strategy_book_db, "get_closed_trades", lambda **kwargs: [short])
    # Charges on, whatever another test left in the shared settings.
    monkeypatch.setattr(
        "sandbox.charge_manager.brokerage_plan", lambda key: (True, Decimal("20"), Decimal("0.03"))
    )
    for mode in ("sandbox", "live"):
        got = ledger.get_strategy_performance("u", mode=mode)
        assert got["loss_count"] == 1 and got["total_charges"] > 7.5
        assert got["net_pnl"] == round(7.5 - got["total_charges"], 2)
