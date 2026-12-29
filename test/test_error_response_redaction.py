"""The one error-response boundary and the uncaught-exception hook. Every secret here is a fake sentinel."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from flask import Flask, jsonify

from utils.logging import redact_error_response

SENTINEL = "FAKESENTINEL0000abcd"
URL = f"https://vendor.invalid/v1?apikey={SENTINEL}"


def _client():
    app = Flask(__name__)
    app.after_request(redact_error_response)
    app.add_url_rule("/raise", "raise", lambda: (jsonify(status="error", message=URL), 500))
    app.add_url_rule("/echo", "echo", lambda: (jsonify(input={"api_key": SENTINEL}), 422))
    app.add_url_rule("/soft", "soft", lambda: jsonify(status="error", message=URL))
    app.add_url_rule("/text", "text", lambda: (f"failed: {URL}", 502))
    app.add_url_rule("/good", "good", lambda: jsonify(fred_error=URL, next_url=URL))
    return app.test_client()


@pytest.mark.parametrize("path", ["/raise", "/echo", "/soft", "/text"])
def test_error_responses_are_redacted(path):
    response = _client().get(path)
    assert SENTINEL not in response.text
    assert int(response.headers["Content-Length"]) == len(response.data)


def test_only_the_error_fields_of_a_good_answer_change():
    body = _client().get("/good").get_json()
    assert SENTINEL not in body["fred_error"] and body["next_url"] == URL


def test_an_uncaught_exception_is_printed_redacted():
    code = (
        "from utils.logging import redact_uncaught_exceptions\n"
        "redact_uncaught_exceptions()\n"
        f"raise ValueError({URL!r})\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert "ValueError" in out.stderr and SENTINEL not in out.stderr
