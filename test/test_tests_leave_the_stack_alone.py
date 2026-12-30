"""A test run neither reads the checkout's Trade ``.env`` nor asks a running Trade stack.

Without this the results depend on the machine: a ``.env`` loaded by one test turns the
stock_simulator broker on for every later one, and a simulator that happens to be up
answers with its own control token and replay.
"""

import os


def test_the_checkout_env_and_a_running_simulator_are_out_of_reach():
    assert os.environ["TRADE_NO_DOTENV"] == "1"
    assert os.environ["STOCK_SIMULATOR_URL"] == "http://127.0.0.1:9"
