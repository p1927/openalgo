"""The web UI learns what an API close left resting from the socket event (D696)."""

from unittest.mock import patch

from events import PositionClosedEvent
from subscribers import socketio_subscriber


def _emitted(response_data):
    event = PositionClosedEvent(
        mode="live", api_type="closeposition", message="All Open Positions Squared Off",
        response_data=response_data,
    )
    with patch.object(socketio_subscriber.socketio, "emit") as emit:
        socketio_subscriber.on_position_closed(event)
    name, payload = emit.call_args.args
    assert name == "close_position_event"
    return payload


def test_the_live_close_event_carries_the_warning():
    assert _emitted({"status": "success", "warning": "SL still resting"})["warning"] == "SL still resting"


def test_a_close_that_left_nothing_carries_none():
    assert _emitted({"status": "success"})["warning"] == ""
