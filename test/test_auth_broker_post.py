"""POST /auth/broker answers like GET: the view used to return nothing (a 500)."""

import pytest
from flask import Flask


@pytest.mark.parametrize("who,target", [({}, "/login"), ({"user": "trader"}, "/broker")])
@pytest.mark.parametrize("method", ["get", "post"])
def test_broker_page_redirects_for_get_and_post(method, who, target):
    from blueprints.auth import auth_bp
    from limiter import limiter

    app = Flask(__name__)
    app.secret_key = "test"
    app.config["RATELIMIT_ENABLED"] = False
    limiter.init_app(app)
    app.register_blueprint(auth_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(who)

    response = getattr(client, method)("/auth/broker")

    assert (response.status_code, response.headers["Location"]) == (302, target)
