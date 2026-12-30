"""A bot config that cannot be read is an error, not the defaults.

The settings pages save what they were shown, so answering 200 with defaults let
Save write them over the stored values (and WhatsApp read as "not paired").
"""

import pytest
from flask import Flask

from blueprints import telegram, whatsapp


@pytest.mark.parametrize(
    ("module", "view"),
    [(telegram, "api_config"), (whatsapp, "get_config")],
)
def test_unread_bot_config_is_refused(monkeypatch, module, view):
    monkeypatch.setattr(module, "get_bot_config", lambda: {})
    with Flask(__name__).test_request_context():
        response = getattr(module, view).__wrapped__()
    assert response[1] == 500
    assert response[0].get_json()["status"] == "error"
