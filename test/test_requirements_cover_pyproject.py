"""requirements.txt (what the stack installs) must carry every dependency pyproject.toml declares."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _name(spec: str) -> str:
    return re.split(r"[=<>!~\[; ]", spec.strip())[0].lower().replace("_", "-")


def test_requirements_cover_pyproject():
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    listed = {_name(line) for line in (ROOT / "requirements.txt").read_text().splitlines()}
    assert sorted(d for d in declared if _name(d) not in listed) == []
