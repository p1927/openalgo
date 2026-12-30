"""Fork (Trade): the /python kit refuses CNC, which it cannot track past settlement."""

import importlib.util
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent / ".claude/skills/python-strategy"


def _kit():
    spec = importlib.util.spec_from_file_location("strategy_kit_no_cnc", SKILL / "kit.py")
    kit = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = kit
    spec.loader.exec_module(kit)
    return kit


@pytest.mark.parametrize("product", ["CNC", "cnc"])
def test_cnc_is_refused_before_any_order(product):
    kit = _kit()
    kit._S.update(SYMBOL="SBIN", PRODUCT=product)
    with pytest.raises(SystemExit, match="CNC is not supported"):
        kit.load_config()


def test_mis_still_loads():
    kit = _kit()
    kit._S.update(SYMBOL="SBIN", PRODUCT="MIS")
    assert kit.load_config().product == "MIS"
