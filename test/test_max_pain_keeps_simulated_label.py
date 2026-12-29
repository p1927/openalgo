"""Max pain built from a replayed chain stays labelled `simulated`, so it is never filed as today's."""

import pytest

from services import oi_tracker_service as oi


@pytest.mark.unit
@pytest.mark.parametrize("label", [{"simulated": True}, {}])
def test_max_pain_carries_the_chain_label(monkeypatch, label):
    chain = {"status": "success", "underlying": "NIFTY", "underlying_ltp": 23000.0, "atm_strike": 23000.0,
             "chain": [{"strike": 23000.0, "ce": {"oi": 100, "lotsize": 75}, "pe": {"oi": 200, "lotsize": 75}}], **label}
    monkeypatch.setattr(oi, "get_option_chain", lambda **_k: (True, chain, 200))
    monkeypatch.setattr(oi, "_get_nearest_futures_price", lambda **_k: None)

    ok, out, _ = oi.calculate_max_pain("NIFTY", "NSE_INDEX", "07JUL26", "key")

    assert ok and {k: out[k] for k in ("simulated",) if k in out} == label
