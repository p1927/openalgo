"""Adversarial review of D733/D736/D737: shapes that leaked and messages that were masked. Fake secrets only."""

import json

import pytest
from flask import Flask, Response

from utils.logging import redact_error_response, redact_text


def BODY(body):
    with Flask(__name__).test_request_context():
        return redact_error_response(Response(body, 200, mimetype="application/json")).get_data()


S = "Zq7FAKESENTINELx9Kd3m"  # fake

LEAKS = [
    f"{{'Authorization': 'token abcdefgh:{S}'}}",
    f"Authorization: token abcdefgh:{S}",
    f"Authorization: Basic {S}==",
    f"Proxy-Authorization: Basic {S}",
    f"{{'Authorization': 'Apikey {S}'}}",
    json.dumps({"body": json.dumps({"api_key": S})}),
    json.dumps(json.dumps({"b": json.dumps({"password": S})})),
    f"{{'api_key': b'{S}'}}",
    f"{{'api_key': ['{S}']}}",
    f"[('x-api-key', '{S}')]",
    f"[(b'x-api-key', b'{S}')]",
    f"https%3A%2F%2Fh%2Fx%3Fapi_key%3D{S}%26a%3D1",
    f"redirect=https%3A%2F%2Fh%2F%3Faccess_token%3D{S}%26a%3D1",
    f'password="my pass {S}"',
    f"password: 'abc,{S}'",
    f'{{"password": "ab\\"cd{S}"}}',
    f'"privateKey":"{S}"',
    f'"totp":"{S}"',
    f"{{'pin': '{S}'}}",
    f'"mpin": "{S}"',
    f"mpin={S}&a=1",
    f'"sid":"{S}"',
    f"checksum={S}",
    f"BROKER_API_KEY_MARKET={S}",
    f"BROKER_API_SECRET_MARKET={S}",
    f"API_KEY_PEPPER={S}",
    f"APP_KEY={S}",
    f"{{'Cookie': 'a=1; session={S}'}}",
    f"We have detected your API key as {S} and our standard API rate limit is 25 requests per day.",
    f"Incorrect API key provided: {S}.",
    f"access_token {S} is invalid",
    f"Invalid api key '{S}'",
    "password=80417263",
    '{"password": "80417263"}',
]

# What the owner has to be able to read: nothing here is a credential.
KEPT = [
    "access_token: expired",
    "Token: expired. Login again",
    "api_key: missing",
    "password: required",
    "Authorization: required",
    "Invalid token: please login again",
    "Secret: not configured",
    "token: NIFTY30DEC2624500CE not found in master contract",
    "symbol_token=NIFTY30DEC26FUT",
    "Token: NSE_INDEX|Nifty 50",
    "token=99926000|NIFTY",
    "instrument_token: 12345678 not subscribed",
    "Invalid symbol token: 53001",
    "https://h/api?key=NSE:RELIANCE&interval=1m",
    "Order 250101000012345 rejected: insufficient funds",
    "{'password': 'Password is required'}",
    '{"token_type": "bearer"}',
    "This model's maximum context length is 8192 tokens",
    "the api key for order 250101000012345 was not found",
]


@pytest.mark.parametrize("text", LEAKS)
def test_secret_is_masked(text):
    out = redact_text(text)
    assert S not in out and "80417263" not in out, out
    assert redact_text(out) == out


@pytest.mark.parametrize("text", KEPT)
def test_message_stays_readable(text):
    if text == "{'password': 'Password is required'}":
        assert "is required" in redact_text(text)
    else:
        assert redact_text(text) == text


@pytest.mark.parametrize("payload", [
    {"status": "failed", "message": f"api_key={S}"},
    {"lastError": f"api_key={S}"},
    {"Error": f"api_key={S}"},
])
def test_2xx_body_that_says_it_failed_is_masked(payload):
    assert S.encode() not in BODY(json.dumps(payload).encode())


def test_redaction_of_a_large_body_is_fast():
    import time

    text = ('{"symbol": "NIFTY30DEC2624500CE", "ltp": 101.5, "note": "x=1&y=2 token bucket ok"}\n' * 12000) + "a" * 200_000 + " " + "a-" * 100_000
    started = time.perf_counter()
    redact_text(text)
    assert time.perf_counter() - started < 5
