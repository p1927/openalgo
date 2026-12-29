"""Per-broker API keys from the environment (fork sidecar).

A broker can be given its keys as ALPACA_API_KEY, INDMONEY_API_KEY, ... beside
upstream's ``.env`` broker and the keys saved in OpenAlgo. ``utils.broker_keys``
reads them through ``env_alias_keys`` as its third source, so they reach the
process the same way every other broker's keys do.
"""

from __future__ import annotations

import os

# (api_key env vars, api_secret env vars) -- first non-empty wins per side.
BROKER_CREDENTIAL_ALIASES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "alpaca": (("ALPACA_API_KEY",), ("ALPACA_API_SECRET", "ALPACA_SECRET_KEY")),
    # INDMONEY_ACCESS_TOKEN is retired (D358): the token lives in one file
    "indmoney": (("INDMONEY_API_KEY",), ("INDMONEY_API_SECRET",)),
    "zerodha": (("ZERODHA_API_KEY",), ("ZERODHA_API_SECRET",)),
    "dhan": (("DHAN_API_KEY",), ("DHAN_API_SECRET",)),
    "dhan_sandbox": (
        ("DHAN_SANDBOX_API_KEY", "DHAN_API_KEY"),
        ("DHAN_SANDBOX_API_SECRET", "DHAN_API_SECRET"),
    ),
    "angel": (("ANGEL_API_KEY",), ("ANGEL_API_SECRET",)),
    "fyers": (("FYERS_API_KEY", "FYERS_APP_ID"), ("FYERS_API_SECRET", "FYERS_SECRET_KEY")),
    "shoonya": (("SHOONYA_API_KEY",), ("SHOONYA_API_SECRET",)),
    "upstox": (("UPSTOX_API_KEY",), ("UPSTOX_API_SECRET",)),
    "groww": (("GROWW_API_KEY",), ("GROWW_API_SECRET", "GROWW_ACCESS_TOKEN")),
    "deltaexchange": (("DELTAEXCHANGE_API_KEY",), ("DELTAEXCHANGE_API_SECRET",)),
}

#: The simulated market signs in with no key. Upstream treats a broker without an
#: API key as not set up, so it is given this placeholder; its plugin reads none.
KEYLESS_BROKERS = frozenset({"stock_simulator"})
KEYLESS_PLACEHOLDER = "no-key-needed"


def _first_env(*names: str) -> str:
    from utils.broker_env_sync import read_env_key_from_file

    for name in names:
        val = (os.getenv(name) or read_env_key_from_file(name) or "").strip()
        if val and not val.startswith("YOUR_"):
            return val
    return ""


def env_alias_keys(broker: str) -> tuple[str, str]:
    """(api_key, api_secret) from the broker's own variables, never the shared BROKER_* ones."""
    broker = str(broker or "").strip().lower()
    if broker in KEYLESS_BROKERS:
        return KEYLESS_PLACEHOLDER, ""
    if not broker:
        return "", ""
    prefix = broker.upper().replace("-", "_")
    key_vars, secret_vars = BROKER_CREDENTIAL_ALIASES.get(
        broker, ((f"{prefix}_API_KEY",), (f"{prefix}_API_SECRET", f"{prefix}_ACCESS_TOKEN"))
    )
    return _first_env(*key_vars), _first_env(*secret_vars)


def resolve_broker_credentials(broker: str) -> tuple[str, str]:
    """(api_key, api_secret) for a broker: its own variables, BROKER_* for the configured one."""
    from utils.broker_env_sync import get_configured_broker

    broker = str(broker or "").strip().lower()
    api_key, api_secret = env_alias_keys(broker)
    if broker in KEYLESS_BROKERS:
        api_key = ""
    if not broker or broker in KEYLESS_BROKERS or broker == get_configured_broker():
        # Process env only: .env holds the .env broker's keys, not the applied one's.
        api_key = api_key or os.getenv("BROKER_API_KEY", "").strip()
        api_secret = api_secret or os.getenv("BROKER_API_SECRET", "").strip()
    return api_key, api_secret
