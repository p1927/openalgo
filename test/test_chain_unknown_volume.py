"""An unknown leg volume makes the OI tracker's volume totals unknown, not a partial sum (D410)."""

from unittest import mock

from services import oi_tracker_service


def _pcr_volume(pe_volume):
    chain = [{"strike": 100, "ce": {"oi": 1, "volume": 10}, "pe": {"oi": 1, "volume": 20}},
             {"strike": 110, "ce": {"oi": 1, "volume": 10}, "pe": {"oi": 1, "volume": pe_volume}}]
    response = (True, {"status": "success", "chain": chain}, 200)
    with mock.patch.object(oi_tracker_service, "get_option_chain", return_value=response), \
         mock.patch.object(oi_tracker_service, "_get_nearest_futures_price", return_value=None):
        ok, data, _ = oi_tracker_service.get_oi_data("NIFTY", "NFO", "30DEC26", "k")
    assert ok, data
    return data["pcr_volume"]


def test_pcr_volume_is_unknown_when_a_leg_volume_is():
    assert _pcr_volume(None) is None
    assert _pcr_volume(0) == 1.0
