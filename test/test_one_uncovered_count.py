"""D703 counting is one function (services/reduce_only_service.py), used by the order path and the
strategy hedge holds."""

from services.reduce_only_service import book_cover, option_group, uncovered_increase

GROUP = ("NIFTY", "NFO", "CE")


def _row(symbol, quantity, product="NRML", exchange="NFO"):
    return {"symbol": symbol, "exchange": exchange, "product": product, "quantity": quantity}


def test_longs_cover_shorts_across_expiries_and_strikes_only_within_the_group():
    rows = [
        _row("NIFTY28MAY2626000CE", -150),
        _row("NIFTY25JUN2626500CE", "75"),
        _row("NIFTY28MAY2625500CE", 75, product="MIS"),
        _row("NIFTY28MAY2625000PE", 300),
        _row("BANKNIFTY28MAY2650000CE", 300),
        _row("NIFTY28MAY26FUT", 300),
    ]
    assert option_group("nifty28may2626000ce", "nfo") == GROUP
    assert book_cover(rows, GROUP) == (150, 150)


def test_uncovered_increase():
    assert uncovered_increase(150, 150, sold=75) == 75
    assert uncovered_increase(150, 150, sold=75, bought=75) == 0  # spread closed together
    assert uncovered_increase(75, 150, sold=75) == 0  # a spare long
    assert uncovered_increase(0, 150, sold=150) == 0
    assert uncovered_increase(150, 0, sold=0) == 0  # already naked: not made worse
