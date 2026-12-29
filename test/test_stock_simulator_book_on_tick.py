"""The simulator broker's depth and chain books are on the exchange tick.

Backlog (Trade): 2026-12-29-sim-quote-bid-ask-off-tick.
"""

from broker.stock_simulator.api.data import BrokerData


class _Client:
    def get_option_chain(self, symbol, exchange, **kwargs):
        return {"data": {"chain": [{"strike": 24000.0, "ce_ltp": 1234.55, "pe_ltp": None}]}}


def test_depth_and_chain_books_are_on_the_tick():
    broker = BrokerData("token")
    broker._client = _Client()
    broker.get_quotes = lambda symbol, exchange: {"ltp": 1234.55, "mode": "replay"}

    depth = broker.get_depth("NIFTY20OCT2624000CE", "NFO")
    assert (depth["bids"][0]["price"], depth["asks"][0]["price"]) == (1234.4, 1234.7)

    leg = broker.get_option_chain("NIFTY", "NFO")["chain"][0]
    assert (leg["ce_bid"], leg["ce_ask"], leg["pe_bid"], leg["pe_ask"]) == (1234.4, 1234.7, 0.0, 0.0)
