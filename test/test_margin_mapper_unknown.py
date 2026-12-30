"""A broker margin mapper reads a total in full or not at all: never 0, never the sum of what arrived."""

from types import SimpleNamespace

import pytest

import broker.angel.api.margin_api as angel_api
import broker.arrow.mapping.margin_data as arrow
import broker.dhan_sandbox.mapping.margin_data as dhan_sandbox
import broker.hdfcsky.mapping.margin_data as hdfcsky
import broker.iiflcapital.mapping.margin_data as iiflcapital
import broker.mstock.mapping.margin_data as mstock
import broker.nubra.mapping.margin_data as nubra
import broker.pocketful.mapping.margin_data as pocketful
import broker.samco.mapping.margin_data as samco
from utils.margin_amounts import known_sum


def _total(result):
    """The total a consumer would read: None for an error or an unknown figure."""
    return None if result["status"] == "error" else result["data"]["total_margin_required"]


@pytest.mark.parametrize(
    "result",
    [
        arrow.parse_margin_response([{"requiredMargin": "100"}, {}]),
        arrow.parse_basket_margin_response({}),
        dhan_sandbox.parse_margin_response({"spanMargin": 1}),
        dhan_sandbox.parse_multi_margin_response({"total_margin": ""}),
        dhan_sandbox.parse_batch_margin_response(
            [{"status": "success", "data": {"total_margin_required": 5.0}}, {"status": "error"}]
        ),
        hdfcsky.parse_margin_response({}),
        hdfcsky.parse_margin_response({"combined_margin": {"span": 100}}),
        hdfcsky.parse_margin_response(
            {"individual_margin_values": [{"span": 1, "exposure_margin": 1}, {"span": 1}]}
        ),
        pocketful.parse_margin_response({"combinedMargin": {"span": 100, "exposureMargin": "n/a"}}),
        iiflcapital.parse_margin_response({"result": {"span": "100"}}),
        mstock.parse_margin_response({"status": "true", "data": {"summary": {}}}),
        nubra.parse_margin_response({"code": 1, "marginInfo": {}}),
        samco.parse_margin_response({"status": "Success", "spanDetails": {"marginRequired": "5"}}),
        samco.parse_margin_response({"status": "Success", "marginRequired": "5"}),
    ],
)
def test_a_missing_figure_is_unknown(result):
    assert _total(result) is None


def test_complete_answers_are_summed():
    block = {"span": 100, "exposure_margin": 20}
    result = hdfcsky.parse_margin_response({"individual_margin_values": [block, block]})
    assert _total(result) == 240
    assert _total(arrow.parse_margin_response([{"requiredMargin": "1,000"}])) == 1000
    assert known_sum([]) is None and known_sum([1, float("nan")]) is None


def test_a_leg_the_plugin_cannot_map_refuses_the_basket(monkeypatch):
    monkeypatch.setattr(angel_api, "transform_margin_positions", lambda positions: [{}])
    monkeypatch.setattr(angel_api, "get_httpx_client", lambda: pytest.fail("part basket sent"))
    response, body = angel_api.calculate_margin_api([SimpleNamespace(), SimpleNamespace()], "t")
    assert response.status_code == 400 and body["status"] == "error"
