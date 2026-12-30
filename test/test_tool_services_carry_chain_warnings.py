"""A tool built from the option chain says what the chain said about itself (old spot, unpriced strikes)."""

from __future__ import annotations

import pytest

from services import (
    gamma_density_service,
    gex_service,
    iv_smile_service,
    oi_profile_service,
    oi_tracker_service,
    strike_profile_service,
)

WARNING = "2 leg(s) show an old price (marked stale), not a current one"


def _leg(symbol: str) -> dict:
    return {
        "symbol": symbol,
        "ltp": 100.0,
        "oi": 100,
        "volume": 10,
        "lotsize": 75,
        "gamma": 0.001,
        "delta": 0.5,
        "implied_volatility": 12.0,
    }


_CHAIN = {
    "status": "success",
    "underlying_ltp": 22700.0,
    "atm_strike": 22700.0,
    "expiry_date": "28OCT26",
    "warnings": [WARNING],
    "chain": [{"strike": 22700.0, "ce": _leg("CE1"), "pe": _leg("PE1")}],
}
_ONE = {"underlying": "NIFTY", "exchange": "NFO", "expiry_date": "28OCT26", "api_key": "k"}

CALLS = {
    "gex": (gex_service, lambda: gex_service.get_gex_data(**_ONE)),
    "iv_smile": (iv_smile_service, lambda: iv_smile_service.get_iv_smile_data(**_ONE)),
    "gamma_density": (
        gamma_density_service,
        # a live expiry: an implied volatility needs time left, and none is invented without it
        lambda: gamma_density_service.calculate_gamma_density(**{**_ONE, "expiry_date": "26DEC30"}),
    ),
    "oi_tracker": (oi_tracker_service, lambda: oi_tracker_service.get_oi_data(**_ONE)),
    "max_pain": (oi_tracker_service, lambda: oi_tracker_service.calculate_max_pain(**_ONE)),
    "oi_profile": (
        oi_profile_service,
        lambda: oi_profile_service.get_oi_profile_data(**_ONE, interval="5m", days=1),
    ),
}


@pytest.mark.parametrize("name", CALLS)
def test_tool_answer_carries_the_chain_warnings(monkeypatch, name):
    module, call = CALLS[name]
    monkeypatch.setattr(module, "get_option_chain", lambda **_: (True, _CHAIN, 200))
    ok, body, _ = call()
    assert ok, body
    assert body["warnings"] == [WARNING]


def test_strike_profile_says_which_expiry_each_warning_is_about(monkeypatch):
    monkeypatch.setattr(strike_profile_service, "get_option_chain", lambda **_: (True, _CHAIN, 200))
    ok, body, _ = strike_profile_service.get_strike_profile(
        "NIFTY", "NFO", ["28OCT26", "04NOV26"], "k", None
    )
    assert ok, body
    assert body["warnings"] == [f"28OCT26: {WARNING}", f"04NOV26: {WARNING}"]
