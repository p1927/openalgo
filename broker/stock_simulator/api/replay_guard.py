"""Point-in-time guard for OpenAlgo reads that cannot be clipped to replay time."""


def is_replay_active(*, include_market_closed_fallback: bool = False) -> bool:
    """Use the simulator's mode authority and let an unknown answer reach the caller."""
    from trade_integrations.stock_simulator.integration import simulator_status

    status = simulator_status()
    return status["mode"] == "replay" and (
        include_market_closed_fallback or status.get("reason") == "explicit"
    )
