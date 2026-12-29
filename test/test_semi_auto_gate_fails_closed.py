"""A semi-auto order or mode switch is never let through because the order mode could not be read."""

from unittest.mock import patch

import pytest

from database import auth_db
from services import analyzer_service, order_router_service


class _BrokenQuery:
    def filter_by(self, **_):
        raise RuntimeError("db down")


def test_unreadable_order_mode_refuses_the_order():
    auth_db.order_mode_cache.clear()
    with patch.object(order_router_service, "verify_api_key", return_value="u1"), patch.object(
        auth_db.ApiKeys, "query", _BrokenQuery()
    ):
        with pytest.raises(RuntimeError):
            order_router_service.should_route_to_pending("key", "placeorder")


def test_semi_auto_api_analyzer_toggle_is_blocked():
    with patch.object(
        analyzer_service, "get_auth_token_broker", return_value=("token", "broker")
    ), patch("database.auth_db.verify_api_key", return_value="u1"), patch(
        "database.auth_db.get_order_mode",
        side_effect=lambda user_id: "semi_auto" if user_id == "u1" else "auto",
    ), patch.object(analyzer_service, "toggle_analyzer_mode_with_auth") as toggle, patch.object(
        analyzer_service.log_executor, "submit"
    ):
        ok, _, status = analyzer_service.toggle_analyzer_mode({"mode": False}, api_key="key")
    assert (ok, status) == (False, 403)
    toggle.assert_not_called()
