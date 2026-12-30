"""An emptied trading database stops the start; a missing one is a first run."""

import re
from pathlib import Path

import pytest

from utils.empty_store_check import refuse_empty_trading_stores


@pytest.mark.parametrize("variable", ["DATABASE_URL", "SANDBOX_DATABASE_URL"])
def test_empty_store_is_refused(tmp_path, monkeypatch, variable):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/openalgo.db")
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{tmp_path}/sandbox.db")
    refuse_empty_trading_stores()
    name = "openalgo.db" if variable == "DATABASE_URL" else "sandbox.db"
    (tmp_path / name).write_bytes(b"")
    with pytest.raises(RuntimeError, match=variable):
        refuse_empty_trading_stores()
    (tmp_path / name).write_bytes(b"SQLite format 3\x00")
    refuse_empty_trading_stores()


def test_app_runs_the_check_before_any_engine_is_imported():
    """The check only protects if app.py calls it above the first import that creates an engine."""
    source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    call = source.index("\nrefuse_empty_trading_stores()")
    assert not re.search(r"^(from|import) (database|blueprints|sandbox|services|restx_api)\b", source[:call], re.M)
