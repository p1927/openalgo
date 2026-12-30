"""Files of one directory named apart on the command line still get its conftest fixtures.

pytest 9 gave the later ones none of ``test/sandbox/conftest.py``'s, so sandbox tests
ran with charges on and no symbol master, and failed only in a combined run.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_a_directory_split_by_another_file_keeps_its_fixtures():
    plan = subprocess.run(
        [sys.executable, "-m", "pytest", "--setup-plan", "-q", "-o", "addopts=", "-p", "no:randomly",
         "-p", "no:cacheprovider", "test/sandbox/test_triggered_sl_limit.py",
         "test/test_gthread_sandbox_fills.py", "test/sandbox/test_fill_margin.py"],
        cwd=ROOT, capture_output=True, text=True, timeout=50,
    )
    assert plan.returncode == 0, plan.stdout + plan.stderr
    used = [line for line in plan.stdout.splitlines() if "test_fill_margin.py::" in line]
    assert used and all("clean_scoped_sessions" in line for line in used), used
