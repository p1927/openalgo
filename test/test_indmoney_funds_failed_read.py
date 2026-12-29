"""A funds read IndMoney refused (an expired token) is no funds record, never zero funds."""

import httpx
import pytest

from broker.indmoney.api import funds


@pytest.mark.parametrize("status,body", [(401, '{"status": "error"}'), (200, '{"status": "error"}'), (200, "<html>")])
def test_a_failed_funds_read_is_empty(monkeypatch, status, body):
    monkeypatch.setattr(funds, "rate_limited_request", lambda *a, **k: httpx.Response(status, text=body))

    assert funds.get_margin_data("expired") == {}
