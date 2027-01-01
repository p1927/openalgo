import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("chk", Path(__file__).resolve().parent.parent / "scripts/check_holdings_shape.py")
chk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chk)


def _reply(*rows):
    return {"status": "success", "data": {"holdings": list(rows), "statistics": {}}}


def test_good_rows_pass():
    assert chk.problems(_reply({"symbol": "SBIN", "exchange": "NSE", "quantity": 5})) == []
    assert chk.problems(_reply()) == []


def test_error_reply_fails():
    assert chk.problems({"status": "error", "message": "x"})


def test_missing_field_and_bad_quantity_fail():
    assert chk.problems(_reply({"symbol": "SBIN", "quantity": 5})) == ["row 0: missing exchange"]
    assert "not numeric" in chk.problems(_reply({"symbol": "A", "exchange": "NSE", "quantity": "x"}))[0]
