"""A read cache never serves the previous replay pass's prices (2026-12-30-openalgo-read-caches-ignore-replay-pass)."""

from __future__ import annotations

import pandas as pd
import pytest

from sandbox import replay_pass
from services import indicator_service, sector_rotation_service as srs


@pytest.fixture
def run(monkeypatch):
    state = {"id": "run-1"}
    monkeypatch.setattr(replay_pass, "_current_run_id", lambda: state["id"])
    indicator_service.clear_history_cache()
    srs._CLOSES_CACHE.clear()
    yield state
    indicator_service.clear_history_cache()
    srs._CLOSES_CACHE.clear()


def test_cache_pass_names_the_pass(run):
    assert replay_pass.cache_pass() == "run-1"
    run["id"] = None
    assert replay_pass.cache_pass() == "live"


def test_cache_pass_of_an_unaskable_pass_is_never_shared(monkeypatch):
    def unaskable():
        raise RuntimeError("simulator down")

    monkeypatch.setattr(replay_pass, "_current_run_id", unaskable)
    assert replay_pass.cache_pass() != replay_pass.cache_pass()


def test_flow_history_is_read_again_after_a_new_pass(run):
    calls = []

    class Client:
        api_key = "k"

        def get_history(self, **kwargs):
            calls.append(kwargs)
            return {"data": [{"close": len(calls)}]}

    args = (Client(), "RELIANCE", "NSE", "D", "2026-01-01", "2026-02-01")
    first = indicator_service.fetch_history_cached(*args)
    assert indicator_service.fetch_history_cached(*args) == first
    assert len(calls) == 1
    run["id"] = "run-2"
    assert indicator_service.fetch_history_cached(*args) != first
    assert len(calls) == 2


def test_sector_closes_are_read_again_after_a_new_pass(run, monkeypatch):
    loads = []

    def load(*_a, **_k):
        loads.append(1)
        return type("M", (), {"closes": pd.DataFrame({"X": [float(len(loads))]})})()

    monkeypatch.setattr(srs, "load_prices", load)
    instrument = srs.Instrument("X", "NSE", "X")
    args = (instrument, "2026-01-01", "2026-02-01", "db", {"broker": "b"})
    srs._load_closes(*args)
    srs._load_closes(*args)
    assert len(loads) == 1
    run["id"] = "run-2"
    srs._load_closes(*args)
    assert len(loads) == 2
