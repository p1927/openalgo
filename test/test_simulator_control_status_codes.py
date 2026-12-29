"""A refusal from the stock_simulator service keeps its HTTP status on the Sandbox routes."""

import pytest
from flask import Flask

from blueprints import simulator_control


class _Refused(Exception):
    status_code = 400


@pytest.mark.parametrize("exc, status", [(_Refused("replay speed must be 1x, 2x or 5x"), 400), (RuntimeError("boom"), 500)])
def test_the_refusal_keeps_its_status(exc, status):
    with Flask(__name__).app_context():
        response, code = simulator_control._failed("config", exc)
    assert code == status
    assert response.get_json() == {"status": "error", "message": str(exc)}
