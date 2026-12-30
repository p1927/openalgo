"""Open interest a source did not report reads as unknown in OI, PCR, max pain and OI change, never as 0."""

from datetime import date, datetime, timedelta

import pytest
import pytz

from services import oi_profile_service as profile
from services import oi_tracker_service as tracker
from services.oi_units import known_oi, side_oi

IST = pytz.timezone("Asia/Kolkata")


@pytest.mark.unit
def test_only_a_reported_figure_counts():
    assert [known_oi(v) for v in (None, "", float("nan"), -1, 0, 75, "150")] == [
        None,
        None,
        None,
        None,
        0,
        75,
        150,
    ]
    assert side_oi([{"oi": 10}, None, {"oi": 0}]) == 10
    assert side_oi([None, None]) == 0  # no contract listed on this side
    assert side_oi([{"oi": 10}, {"oi": None}]) is None  # a partial sum is not the open interest


def _chain(monkeypatch, module, rows):
    chain = {
        "status": "success",
        "underlying": "NIFTY",
        "underlying_ltp": 23000.0,
        "atm_strike": 23000.0,
        "chain": rows,
    }
    monkeypatch.setattr(module, "get_option_chain", lambda **_k: (True, chain, 200))


def _row(strike, ce_oi, pe_oi):
    return {
        "strike": strike,
        "ce": {"oi": ce_oi, "symbol": f"C{strike}", "lotsize": 75},
        "pe": {"oi": pe_oi, "symbol": f"P{strike}", "lotsize": 75},
    }


@pytest.mark.unit
def test_oi_data_and_max_pain_say_what_is_missing(monkeypatch):
    _chain(monkeypatch, tracker, [_row(22900.0, None, 300), _row(23000.0, 100, 200)])
    monkeypatch.setattr(tracker, "_get_nearest_futures_price", lambda **_k: None)

    _, out, _ = tracker.get_oi_data("NIFTY", "NFO", "07JUL26", "key")
    assert out["chain"][0]["ce_oi"] is None
    assert (out["total_ce_oi"], out["total_pe_oi"], out["pcr_oi"], out["missing_oi_legs"]) == (
        None,
        500,
        None,
        1,
    )

    ok, body, status = tracker.calculate_max_pain("NIFTY", "NFO", "07JUL26", "key")
    assert (ok, status) == (False, 404) and "1 contract(s)" in body["message"]


@pytest.mark.unit
def test_a_chain_with_no_open_interest_has_no_totals_and_no_max_pain(monkeypatch):
    _chain(monkeypatch, tracker, [_row(22900.0, None, None), _row(23000.0, None, None)])
    monkeypatch.setattr(tracker, "_get_nearest_futures_price", lambda **_k: None)

    _, out, _ = tracker.get_oi_data("NIFTY", "NFO", "07JUL26", "key")
    assert (out["total_ce_oi"], out["total_pe_oi"], out["pcr_oi"]) == (None, None, None)
    ok, body, status = tracker.calculate_max_pain("NIFTY", "NFO", "07JUL26", "key")
    assert (ok, status) == (False, 404), body


def _bar(day: date, oi):
    return {
        "timestamp": int(IST.localize(datetime(day.year, day.month, day.day, 9, 15)).timestamp()),
        "oi": oi,
    }


@pytest.mark.unit
def test_the_previous_day_is_the_last_bar_before_today():
    today = date(2026, 7, 7)
    yesterday, before = today - timedelta(days=1), today - timedelta(days=4)
    assert (
        profile._previous_day_oi([_bar(before, 10), _bar(yesterday, 20), _bar(today, 30)], today)
        == 20
    )
    assert (
        profile._previous_day_oi([_bar(before, 10), _bar(yesterday, 20)], today) == 20
    )  # no bar today yet
    assert profile._previous_day_oi([_bar(yesterday, None), _bar(today, 30)], today) is None
    assert profile._previous_day_oi([_bar(today, 30)], today) is None


@pytest.mark.unit
def test_oi_change_is_unknown_without_both_days(monkeypatch):
    _chain(monkeypatch, profile, [_row(22900.0, None, 300), _row(23000.0, 100, 200)])
    monkeypatch.setattr(profile, "_find_futures_symbol", lambda *a: None)

    def history(symbol, **_k):
        if symbol == "C23000.0":
            return (
                False,
                {"status": "error"},
                500,
            )  # no history: the change is not the whole of today's OI
        return True, {"data": [{"timestamp": 0, "oi": 250}]}, 200

    monkeypatch.setattr(profile, "get_history", history)

    _, out, _ = profile.get_oi_profile_data("NIFTY", "NSE_INDEX", "07JUL26", "5m", 3, "key")
    near, atm = out["oi_chain"]
    assert (near["ce_oi"], near["ce_oi_change"], near["pe_oi_change"]) == (None, None, 50)
    assert (atm["ce_oi_change"], atm["pe_oi_change"]) == (None, -50)
    assert out["missing_oi_legs"] == 1
