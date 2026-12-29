"""Either order service can be the first import of a process.

restx_api imports every REST namespace, and those import the order services, so a
top-level ``from restx_api...`` in a service is a cycle that only shows when the
service is imported first (a test file run alone, a script).
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "module", ["services.place_order_service", "services.options_multiorder_service"]
)
def test_it_imports_in_a_fresh_interpreter(module):
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-3000:]
