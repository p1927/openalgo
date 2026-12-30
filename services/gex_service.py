"""
GEX (Gamma Exposure) Service
Computes Gamma Exposure across strikes using live option chain data + Black-76 model.

GEX = gamma * open interest in the units the price is quoted in
Net GEX = Call GEX - Put GEX
"""

from datetime import UTC, datetime
from typing import Any

from services.oi_tracker_service import _get_nearest_futures_price
from services.oi_units import contract_expiry, oi_unit, oi_units, side_oi
from services.option_chain_service import (
    _forward_from_chain,
    chain_warnings,
    get_option_chain,
    priced_ltp,
)
from services.option_greeks_service import calculate_greeks
from utils.logging import get_logger

logger = get_logger(__name__)


def get_gex_data(
    underlying: str, exchange: str, expiry_date: str, api_key: str
) -> tuple[bool, dict[str, Any], int]:
    """
    Get Gamma Exposure data for all strikes.

    Fetches option chain, computes gamma for each CE/PE using Black-76 off the
    chain's forward, then calculates GEX = gamma * open interest in units.

    Returns OI walls (raw CE/PE OI) and Net GEX per strike.

    Args:
        underlying: Underlying symbol (e.g., NIFTY, BANKNIFTY)
        exchange: Exchange (NFO, BFO)
        expiry_date: Expiry in DDMMMYY format
        api_key: OpenAlgo API key

    Returns:
        Tuple of (success, response_data, status_code)
    """
    try:
        # Fetch option chain (45 strikes around ATM)
        success, chain_response, status_code = get_option_chain(
            underlying=underlying,
            exchange=exchange,
            expiry_date=expiry_date,
            strike_count=45,
            api_key=api_key,
        )

        if not success:
            return False, chain_response, status_code

        full_chain = chain_response.get("chain", [])
        atm_strike = chain_response.get("atm_strike")
        spot_price = chain_response.get("underlying_ltp")

        if not spot_price or spot_price <= 0:
            return False, {"status": "error", "message": "Could not determine spot price"}, 500

        # Determine options exchange for symbol parsing
        options_exchange = exchange.upper()
        if options_exchange in ("NSE_INDEX", "NSE"):
            options_exchange = "NFO"
        elif options_exchange in ("BSE_INDEX", "BSE"):
            options_exchange = "BFO"

        forward_price = spot_price
        if atm_strike is not None:
            expiry_ts = chain_response.get("expiry_ts")
            forward_price = _forward_from_chain(
                full_chain,
                atm_strike,
                spot_price,
                expiry_dt=datetime.fromtimestamp(expiry_ts, tz=UTC) if expiry_ts else None,
            )

        chain_underlying = chain_response.get("underlying", underlying)
        chain_expiry = contract_expiry(chain_response.get("expiry_date"))
        lot_size = None
        gex_chain = []

        for item in full_chain:
            strike = item["strike"]
            ce = item.get("ce")
            pe = item.get("pe")

            ce_oi = ce.get("oi") if ce else 0
            pe_oi = pe.get("oi") if pe else 0
            ce_gex: float = 0
            pe_gex: float = 0
            ce_gamma = 0
            pe_gamma = 0
            current_lotsize = 1
            ce_oi_unpriced = pe_oi_unpriced = False

            # Process CE
            if ce and ce.get("symbol"):
                ce_ltp = priced_ltp(ce)
                # open interest with no current price has an exposure nobody can work out, not zero
                if ce_oi and not ce_ltp > 0:
                    ce_oi_unpriced = True
                current_lotsize = ce.get("lotsize", 1) or 1
                if lot_size is None:
                    lot_size = current_lotsize

                if ce_ltp > 0 and ce_oi:
                    try:
                        ok, greeks_resp, _ = calculate_greeks(
                            option_symbol=ce["symbol"],
                            exchange=options_exchange,
                            spot_price=forward_price,
                            option_price=ce_ltp,
                        )
                        if ok and greeks_resp.get("status") == "success":
                            greeks = greeks_resp.get("greeks", {})
                            ce_gamma = greeks.get("gamma", 0) or 0
                            ce_gex = ce_gamma * oi_units(
                                ce_oi,
                                options_exchange,
                                current_lotsize,
                                underlying=chain_underlying,
                                expiry=chain_expiry,
                            )
                    except Exception as e:
                        logger.warning(f"Failed to calculate greeks for CE {ce.get('symbol')}: {e}")

            # Process PE
            if pe and pe.get("symbol"):
                pe_ltp = priced_ltp(pe)
                # open interest with no current price has an exposure nobody can work out, not zero
                if pe_oi and not pe_ltp > 0:
                    pe_oi_unpriced = True
                current_lotsize = pe.get("lotsize", 1) or 1
                if lot_size is None:
                    lot_size = current_lotsize

                if pe_ltp > 0 and pe_oi:
                    try:
                        ok, greeks_resp, _ = calculate_greeks(
                            option_symbol=pe["symbol"],
                            exchange=options_exchange,
                            spot_price=forward_price,
                            option_price=pe_ltp,
                        )
                        if ok and greeks_resp.get("status") == "success":
                            greeks = greeks_resp.get("greeks", {})
                            pe_gamma = greeks.get("gamma", 0) or 0
                            pe_gex = pe_gamma * oi_units(
                                pe_oi,
                                options_exchange,
                                current_lotsize,
                                underlying=chain_underlying,
                                expiry=chain_expiry,
                            )
                    except Exception as e:
                        logger.warning(f"Failed to calculate greeks for PE {pe.get('symbol')}: {e}")

            # Exposure with unknown open interest is unknown, and so is a net missing a side.
            ce_gex = None if ce_oi is None or ce_oi_unpriced else round(ce_gex, 2)
            pe_gex = None if pe_oi is None or pe_oi_unpriced else round(pe_gex, 2)
            net_gex = None if ce_gex is None or pe_gex is None else round(ce_gex - pe_gex, 2)

            gex_chain.append(
                {
                    "strike": strike,
                    "ce_oi": ce_oi,
                    "pe_oi": pe_oi,
                    "ce_gamma": round(ce_gamma, 6),
                    "pe_gamma": round(pe_gamma, 6),
                    "ce_gex": ce_gex,
                    "pe_gex": pe_gex,
                    "net_gex": net_gex,
                }
            )

        # Get futures price
        futures_price = _get_nearest_futures_price(
            underlying=underlying,
            exchange=exchange,
            expiry_date=expiry_date,
            api_key=api_key,
        )

        # Compute totals over the legs that have a figure; missing_oi_legs says how many have none
        total_ce_oi = side_oi(item.get("ce") for item in full_chain)
        total_pe_oi = side_oi(item.get("pe") for item in full_chain)
        missing_oi_legs = sum(item[key] is None for item in gex_chain for key in ("ce_oi", "pe_oi"))

        def _sum_known(key: str) -> float | None:
            known = [item[key] for item in gex_chain if item[key] is not None]
            return round(sum(known), 2) if known else None

        total_ce_gex = _sum_known("ce_gex")
        total_pe_gex = _sum_known("pe_gex")
        total_net_gex = (
            None
            if total_ce_gex is None or total_pe_gex is None
            else round(total_ce_gex - total_pe_gex, 2)
        )
        pcr_oi = (
            round(total_pe_oi / total_ce_oi, 2) if total_ce_oi and total_pe_oi is not None else None
        )

        return (
            True,
            {
                "status": "success",
                "underlying": chain_underlying,
                "spot_price": spot_price,
                "futures_price": futures_price,
                "lot_size": lot_size or 1,
                "oi_unit": oi_unit(options_exchange),
                "atm_strike": atm_strike,
                "expiry_date": expiry_date,
                "pcr_oi": pcr_oi,
                "total_ce_oi": total_ce_oi,
                "total_pe_oi": total_pe_oi,
                "missing_oi_legs": missing_oi_legs,
                "total_ce_gex": total_ce_gex,
                "total_pe_gex": total_pe_gex,
                "total_net_gex": total_net_gex,
                "chain": gex_chain,
                **chain_warnings(chain_response),
            },
            200,
        )

    except Exception as e:
        logger.exception(f"Error in get_gex_data: {e}")
        return (
            False,
            {"status": "error", "message": "Error fetching GEX data"},
            500,
        )
