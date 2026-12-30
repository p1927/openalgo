"""A switch to Analyze over open Live positions is said (Trade D739). Nothing is blocked or rerouted."""

import pytest

from database import sandbox_db, settings_db
from events.agent_events import NeedsYouEvent
from services import analyzer_service, place_order_service, positionbook_service, sandbox_service

OPEN = {"symbol": "NIFTY29DEC2626000CE", "exchange": "NFO", "product": "NRML", "quantity": 75}


@pytest.fixture
def switch(monkeypatch):
    """Switches Live to Analyze over a fake live book. Yields (run, book, heard)."""
    settings_db.Base.metadata.create_all(settings_db.engine)
    book = {"ok": True, "rows": [OPEN]}
    heard = []

    def positionbook(api_key=None, auth_token=None, broker=None):
        assert (api_key, auth_token, broker) == (None, "token", "fake")  # the live book
        if not book["ok"]:
            return False, {"status": "error", "message": "session expired"}, 500
        return True, {"status": "success", "data": book["rows"]}, 200

    monkeypatch.setattr(positionbook_service, "get_positionbook", positionbook)
    monkeypatch.setattr(sandbox_db, "open_paper_book", lambda: ([], []))  # its own test file
    monkeypatch.setattr(analyzer_service, "_live_account", lambda: ("trader", "token", "fake"))
    monkeypatch.setattr(analyzer_service, "_reconcile_sandbox", lambda *a, **k: None)
    monkeypatch.setattr(analyzer_service.bus, "publish", heard.append)
    monkeypatch.setattr(settings_db, "_mode_listeners", [])

    def run(analyze=True):
        warnings = []
        assert analyzer_service.apply_analyze_mode(analyze, warnings=warnings) is analyze
        return warnings

    analyzer_service.apply_analyze_mode(False)
    heard.clear()
    yield run, book, heard
    settings_db.set_analyze_mode(True)


def test_an_exit_after_the_switch_trades_on_paper_and_the_switch_says_so(switch, monkeypatch):
    run, _book, heard = switch
    paper = []
    monkeypatch.setattr(
        sandbox_service,
        "sandbox_place_order",
        lambda data, *a, **k: (paper.append(data), (True, {"status": "success"}, 200))[1],
    )

    (warning,) = run()

    order = {"symbol": OPEN["symbol"], "exchange": "NFO", "action": "SELL", "quantity": "75"}
    place_order_service.place_order_with_auth(order, "token", "fake", {"apikey": "k", **order})
    assert paper, "the exit went to paper, so the live position is still open"
    assert OPEN["symbol"] in warning and "paper" in warning
    (alert,) = [event for event in heard if isinstance(event, NeedsYouEvent)]
    assert (alert.username, alert.text) == ("trader", warning)


def test_an_unreadable_live_book_is_said(switch):
    run, book, heard = switch
    book["ok"] = False
    (warning,) = run()
    assert "could not be read" in warning
    assert len(heard) == 1


def test_a_flat_book_a_repeat_and_a_switch_back_say_nothing(switch):
    run, book, heard = switch
    book["rows"] = [{**OPEN, "quantity": 0}]
    assert run() == []
    book["rows"] = [OPEN]
    assert run() == []  # already in Analyze
    assert run(False) == []
    assert heard == []
