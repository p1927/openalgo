"""With no current price a tool says so: no invented IV, no zero exposure for open interest it cannot price."""

from services import gamma_density_service, gex_service


def _chain(*args, **kwargs):
    leg = {"symbol": "NIFTY05JAN2724000CE", "oi": 100000, "ltp": 100.0, "stale": True, "lotsize": 65}
    return True, {
        "status": "success", "underlying": "NIFTY", "expiry_date": "05JAN27", "underlying_ltp": 24000.0,
        "atm_strike": 24000, "expiry_ts": None, "chain": [{"strike": 24000, "ce": leg, "pe": dict(leg)}],
    }, 200


def test_gex_of_unpriced_open_interest_is_unknown(monkeypatch):
    monkeypatch.setattr(gex_service, "get_option_chain", _chain)
    monkeypatch.setattr(gex_service, "_get_nearest_futures_price", lambda **kw: None)
    ok, body, _ = gex_service.get_gex_data("NIFTY", "NSE_INDEX", "05JAN27", "k")
    assert ok
    assert body["chain"][0]["ce_gex"] is None and body["total_net_gex"] is None


def test_gamma_density_with_no_prices_is_an_error_not_a_guessed_iv(monkeypatch):
    monkeypatch.setattr(gamma_density_service, "get_option_chain", _chain)
    ok, body, _ = gamma_density_service.calculate_gamma_density("NIFTY", "NSE_INDEX", "05JAN27", "k")
    assert not ok and "implied volatility unknown" in body["message"]
