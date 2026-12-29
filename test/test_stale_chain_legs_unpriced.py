"""A leg the chain marks `stale` (an earlier session's close, replay) is shown but never computed from."""

from __future__ import annotations

from services import gamma_density_service, gex_service, iv_smile_service
from services.strategy_synthesis import service as synthesis_service


def _leg(symbol: str, ltp: float, **extra) -> dict:
    return {"symbol": symbol, "ltp": ltp, "oi": 100, "lotsize": 75, **extra}


_CHAIN = {
    "status": "success",
    "underlying_ltp": 22700.0,
    "atm_strike": 22700.0,
    "chain": [
        {"strike": 22700.0, "ce": _leg("CE1", 150.0), "pe": _leg("PE1", 137.0)},
        {"strike": 23200.0, "ce": _leg("CE2", 30.0, stale=True), "pe": _leg("PE2", 500.0)},
    ],
}


def _greeks(*, option_symbol, **_):
    priced.append(option_symbol)
    return True, {"status": "success", "implied_volatility": 12.0, "greeks": {"gamma": 0.001}}, 200


priced: list[str] = []


def _fake(monkeypatch, module):
    priced.clear()
    monkeypatch.setattr(module, "get_option_chain", lambda **_: (True, _CHAIN, 200))
    if hasattr(module, "calculate_greeks"):
        monkeypatch.setattr(module, "calculate_greeks", _greeks)


def test_gex_and_iv_smile_compute_nothing_from_a_stale_leg(monkeypatch):
    for module, call in ((gex_service, gex_service.get_gex_data), (iv_smile_service, iv_smile_service.get_iv_smile_data)):
        _fake(monkeypatch, module)
        call(underlying="NIFTY", exchange="NFO", expiry_date="28OCT26", api_key="k")
        assert sorted(priced) == ["CE1", "PE1", "PE2"], module.__name__


def test_strategy_synthesis_never_buys_or_sells_a_stale_leg(monkeypatch):
    _fake(monkeypatch, synthesis_service)
    seen = {}
    monkeypatch.setattr(synthesis_service, "synthesize", lambda **kw: seen.update(kw) or [])
    synthesis_service.synthesize_from_option_chain(
        underlying="NIFTY", exchange="NFO", expiry_date="28OCT26", api_key="k", target_points=[], max_legs=2,
    )
    assert sorted((c.strike, c.option_type) for c in seen["candidates"]) == [
        (22700.0, "CE"), (22700.0, "PE"), (23200.0, "PE"),
    ]
