"""scripts/check_orderbook_fill.py: the live probe's PASS/FAIL rules, on fake replies."""

import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "check_orderbook_fill", pathlib.Path(__file__).parent.parent / "scripts" / "check_orderbook_fill.py"
)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def _book(*rows):
    return {"status": "success", "data": {"orders": list(rows)}}


def _row(status="complete", qty=10, **extra):
    return {"order_status": status, "quantity": qty, **extra}


def test_a_complete_row_with_its_full_fill_passes():
    assert probe.problems(_book(_row(filled_quantity=10))) == []


def test_a_complete_row_without_the_field_fails():
    assert "no filled_quantity" in probe.problems(_book(_row()))[0]


def test_a_fill_beyond_the_quantity_fails():
    assert probe.problems(_book(_row(filled_quantity=11)))


def test_a_complete_row_filled_short_fails():
    assert probe.problems(_book(_row(filled_quantity=4)))


def test_a_book_with_no_complete_row_proves_nothing():
    assert probe.problems(_book(_row("open", filled_quantity=0)))


def test_a_failed_call_fails():
    assert probe.problems({"status": "error"})
