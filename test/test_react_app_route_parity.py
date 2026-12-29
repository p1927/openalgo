"""Every fixed page in App.tsx is a known server route.

An unregistered one is served only by the 404 fallback: a reload answers 404 and a
signed-out visit counts towards Error404Tracker (IP ban). Parameterised paths are
registered with their own validation and are not listed here.
"""

import re
from pathlib import Path

from flask import Flask

from blueprints import react_app
from blueprints.apikey import api_key_bp

APP_TSX = Path(__file__).parent.parent / "frontend" / "src" / "App.tsx"


def test_every_fixed_app_route_is_registered():
    app = Flask(__name__)
    app.register_blueprint(react_app.react_bp)
    app.register_blueprint(api_key_bp)  # owns GET /apikey itself
    adapter = app.url_map.bind("localhost")
    paths = sorted(
        p for p in set(re.findall(r'path="(/[^"]*)"', APP_TSX.read_text(encoding="utf-8")))
        if ":" not in p and "*" not in p
    )
    assert "/dashboard" in paths  # the parse still finds App.tsx's routes
    missing = [p for p in paths if not adapter.test(p, "GET")]
    assert missing == []
