import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "check_indmoney_segments",
    pathlib.Path(__file__).resolve().parents[1] / "scripts" / "check_indmoney_segments.py",
)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

POS = "/portfolio/positions"


def test_rows_and_none_are_not_failures():
    assert probe.verdict(POS, [{"symbol": "X"}]) == "OK"
    assert probe.verdict(POS, None) == "EMPTY"
    assert probe.verdict("/trade-book", []) == "EMPTY"


def test_segment_error_body_fails_until_its_phrase_is_known():
    body = {"status": "error", "message": "HTTP 400: segment not enabled"}
    assert probe.verdict(POS, body) == "FAILS"
    assert probe.verdict("/trade-book", body) == "FAILS"


def test_no_position_message_is_empty():
    body = {"status": "error", "message": "No positions found"}
    assert probe.verdict(POS, body) == "EMPTY"
    assert probe.verdict("/trade-book", body) == "EMPTY"
