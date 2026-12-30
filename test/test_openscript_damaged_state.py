"""A damaged OpenScript state file is kept aside, never written over."""

import pytest

from blueprints import openscript_runner
from services import openscript_run_config, openscript_running


@pytest.mark.parametrize(
    "module, attr, read",
    [
        (openscript_running, "STATE_FILE", "all_running"),
        (openscript_run_config, "CONFIG_FILE", "all_run_configs"),
        (openscript_runner, "SCHEDULES_FILE", "_load_schedules"),
    ],
)
@pytest.mark.parametrize("body", ['{"a.osc', "[]"])
def test_damaged_file_is_kept(tmp_path, monkeypatch, module, attr, read, body):
    path = tmp_path / "state.json"
    path.write_text(body)
    monkeypatch.setattr(module, attr, path)
    assert getattr(module, read)() == {}
    assert [p.read_text() for p in tmp_path.glob("state.json.corrupt-*")] == [body]
