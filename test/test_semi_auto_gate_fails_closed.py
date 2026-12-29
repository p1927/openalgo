"""A semi-auto order or mode switch is never let through because the order mode could not be read."""

from unittest.mock import patch

import pytest
from sqlalchemy.exc import SQLAlchemyError

from database import auth_db
from database.order_mode import OrderMode
from services import analyzer_service, order_router_service


class _BrokenQuery:
    def filter_by(self, **_):
        raise SQLAlchemyError("db down")


def test_semi_auto_api_analyzer_toggle_is_blocked():
    with patch.object(
        analyzer_service, "get_auth_token_broker", return_value=("token", "broker")
    ), patch("database.auth_db.verify_api_key", return_value="u1"), patch(
        "database.auth_db.get_order_mode",
        side_effect=lambda user_id: OrderMode.SEMI_AUTO if user_id == "u1" else OrderMode.AUTO,
    ), patch.object(analyzer_service, "toggle_analyzer_mode_with_auth") as toggle, patch.object(
        analyzer_service.log_executor, "submit"
    ):
        ok, _, status = analyzer_service.toggle_analyzer_mode({"mode": False}, api_key="key")
    assert (ok, status) == (False, 403)
    toggle.assert_not_called()


def test_unreadable_order_mode_refuses_the_order_as_not_sent():
    """A 500 reads as "maybe placed" to the client; nothing was sent, so say that with a 4xx."""
    auth_db.order_mode_cache.clear()
    with patch.object(order_router_service, "verify_api_key", return_value="u1"), patch.object(
        auth_db.ApiKeys, "query", _BrokenQuery()
    ):
        ok, body, status = order_router_service.hold_for_approval("key", {"symbol": "X"}, "placeorder")
    assert (ok, status) == (False, 409) and "nothing was sent" in body["message"]


@pytest.mark.parametrize(
    "module, function, args",
    [
        ("cancel_order_service", "cancel_order", ("oid-1",)),
        ("cancel_all_order_service", "cancel_all_orders", ({},)),
        ("close_position_service", "close_position", ({},)),
        ("modify_order_service", "modify_order", ({"orderid": "oid-1"},)),
        ("modify_gtt_order_service", "modify_gtt_order", ({"trigger_id": "t1"},)),
        ("cancel_gtt_order_service", "cancel_gtt_order", ("t1",)),
    ],
)
def test_a_live_change_is_refused_when_the_order_mode_cannot_be_read(module, function, args):
    import importlib

    service = importlib.import_module(f"services.{module}")
    auth_db.order_mode_cache.clear()
    with patch("database.auth_db.verify_api_key", return_value="u1"), patch.object(
        order_router_service, "verify_api_key", return_value="u1"
    ), patch(
        "database.settings_db.get_analyze_mode", return_value=False
    ), patch.object(service, "get_analyze_mode", return_value=False, create=True), patch.object(
        auth_db.ApiKeys, "query", _BrokenQuery()
    ), patch.object(service, "get_auth_token_broker", return_value=("token", "broker"), create=True):
        ok, body, status = getattr(service, function)(*args, api_key="key")
    assert (ok, status) == (False, 409), body
