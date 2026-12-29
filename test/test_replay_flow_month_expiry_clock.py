"""Under a simulator replay, a flow's month expiry is the replayed month's, not the machine's."""

from datetime import datetime
from zoneinfo import ZoneInfo

from broker.stock_simulator.api import expiry_reference
from services.flow_node_contracts import select_expiry


def test_month_expiry_follows_the_replayed_month(monkeypatch):
    replayed = datetime(2024, 6, 3, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    monkeypatch.setattr(expiry_reference, "replay_now", lambda api_key=None: replayed)
    listed = ["27-JUN-24", "06-JUN-24", "25-JUL-24"]

    assert select_expiry(listed, "current_month") == "27JUN24"
    assert select_expiry(listed, "next_month") == "25JUL24"
