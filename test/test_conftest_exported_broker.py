"""The shell's broker settings do not reach the suite (test/conftest.py)."""

import os
import subprocess
import sys
from pathlib import Path

from utils.broker_keys import ENV_VARS


def test_an_exported_broker_is_cleared_before_any_test_reads_it():
    root = Path(__file__).resolve().parents[1]
    names = sorted(ENV_VARS.values())
    exported = dict.fromkeys(names, "http://127.0.0.1:5000/stock_simulator/callback")
    script = (
        "import os, runpy; runpy.run_path('test/conftest.py'); "
        f"print('left:', [n for n in {names!r} if n in os.environ])"
    )
    run = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={**os.environ, **exported},
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert run.returncode == 0, run.stderr
    assert "left: []" in run.stdout
