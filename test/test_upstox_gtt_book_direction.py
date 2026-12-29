import pytest

from broker.upstox.mapping.gtt_data import map_gtt_book


@pytest.mark.parametrize(
    "trigger_type,expected", [("ABOVE", "above"), ("BELOW", "below"), ("IMMEDIATE", None)]
)
def test_book_leg_reports_the_side_of_its_trigger(trigger_type, expected):
    rule = {
        "strategy": "ENTRY",
        "status": "SCHEDULED",
        "trigger_type": trigger_type,
        "trigger_price": 800,
    }
    book = map_gtt_book({"data": [{"type": "SINGLE", "rules": [rule]}]})

    assert book[0]["legs"][0].get("direction") == expected
