"""An emptied trading database stops the start; a missing one is a first run."""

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
