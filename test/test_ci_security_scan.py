"""Security scans run weekly in security.yml, not on every push.

The per-push job only cost runner time; the weekly run fails on findings.
These assertions keep the scans in the weekly workflow and out of CI.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _commands(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in job["steps"])


def test_ci_runs_no_security_scan_job():
    ci = _load("ci.yml")
    assert "security-scan" not in ci["jobs"]
    for name, job in ci["jobs"].items():
        assert "security-scan" not in (job.get("needs") or []), name
        commands = _commands(job)
        for scanner in ("bandit", "pip-audit", "npm audit"):
            assert scanner not in commands, (name, scanner)


def test_the_weekly_workflow_runs_every_scanner():
    security = _load("security.yml")
    # YAML 1.1, which PyYAML follows, reads the key `on` as the boolean true.
    triggers = security[True]
    assert triggers["schedule"] == [{"cron": "0 2 * * 1"}]
    assert "workflow_dispatch" in triggers
    (job,) = security["jobs"].values()
    commands = _commands(job)
    assert "uv run bandit -r ." in commands
    assert "uv run pip-audit" in commands
    assert "npm audit --package-lock-only" in commands
    npm = next(step for step in job["steps"] if "npm audit" in str(step.get("run", "")))
    assert npm["working-directory"] == "frontend"


def test_an_audit_that_wrote_no_report_warns():
    (job,) = _load("security.yml")["jobs"].values()
    commands = _commands(job)
    assert "grep -qs '\"dependencies\"' pip-audit.json" in commands
    assert "grep -qs '\"auditReportVersion\"' ../npm-audit.json" in commands
    assert commands.count("::warning::") >= 3


def test_the_weekly_reports_are_kept():
    (job,) = _load("security.yml")["jobs"].values()
    upload = next(
        step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact")
    )
    paths = upload["with"]["path"].split()
    assert {"bandit.sarif", "bandit.json", "pip-audit.json", "npm-audit.json"} <= set(paths)


def test_each_scanner_step_can_fail_and_later_scans_still_run():
    (job,) = _load("security.yml")["jobs"].values()
    steps = job["steps"]
    scans = []
    for scanner, gate in (
        ("bandit", "uv run bandit -q -r ."),
        ("pip-audit", "uv run pip-audit"),
        ("npm audit", "npm audit --package-lock-only"),
    ):
        index, step = next((i, s) for i, s in enumerate(steps) if scanner in str(s.get("run", "")))
        # The gate is the step's last command and its exit code is kept.
        last = step["run"].strip().splitlines()[-1].strip()
        assert last.startswith(gate) and "||" not in last, (scanner, last)
        assert not step.get("continue-on-error"), scanner
        scans.append(index)
    for later in steps[scans[0] + 1 :]:
        assert later.get("if") == "always()", later.get("name") or later.get("uses")


def test_bandit_exclusions_match_the_paths_it_walks():
    """``-r .`` walks ``./name/...``; bandit turns a bare directory ``name`` into ``name/*``."""
    (job,) = _load("security.yml")["jobs"].values()
    commands = _commands(job)
    excluded = re.findall(r'-x "?([^\s"]+)', commands) + re.findall(
        r'EXCLUDE="?([^\s"]+)', commands
    )
    paths = [name for value in excluded for name in value.split(",") if not name.startswith("$")]
    assert {"./.venv", "./test", "./frontend", "./node_modules"} <= set(paths)
    assert all(name.startswith("./") for name in paths), paths
