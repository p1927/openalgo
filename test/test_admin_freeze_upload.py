"""A freeze-quantity upload never leaves an exchange without limits, and uses its own temp file."""

import io
from pathlib import Path

import pytest
from flask import Flask

import blueprints.admin as admin
import database.qty_freeze_db as db


@pytest.fixture
def nifty_limit():
    db.init_db()
    db.QtyFreeze.query.delete()  # conftest points DATABASE_URL at a per-process tmp dir
    db.db_session.add(db.QtyFreeze(exchange="NFO", symbol="NIFTY", freeze_qty=1800))
    db.db_session.commit()
    db.load_freeze_qty_cache()
    yield
    db.QtyFreeze.query.delete()
    db.db_session.commit()
    db.load_freeze_qty_cache()


@pytest.mark.parametrize("content", [b"", b"NAME,QTY\nNIFTY,1\n", b"\xff\xfe\x00"])
def test_a_file_with_no_readable_row_keeps_the_limits(nifty_limit, tmp_path, content):
    path = tmp_path / "bad.csv"
    path.write_bytes(content)
    assert db.load_freeze_qty_from_csv(str(path), "NFO") is False
    assert db.get_all_freeze_qty("NFO") == {"NIFTY": 1800}
    assert db.QtyFreeze.query.filter_by(exchange="NFO").count() == 1


def test_each_upload_is_saved_to_its_own_file_and_removed(monkeypatch):
    seen = []

    def load(path, exchange):
        with open(path, "rb") as f:
            seen.append((path, f.read()))
        return False

    monkeypatch.setattr(admin, "load_freeze_qty_from_csv", load)
    app = Flask(__name__)
    view = admin.api_freeze_upload.__wrapped__.__wrapped__
    for content in (b"first", b"second"):
        data = {"csv_file": (io.BytesIO(content), "qtyfreeze.csv")}
        with app.test_request_context(method="POST", data=data):
            view()
    assert [content for _, content in seen] == [b"first", b"second"]
    assert seen[0][0] != seen[1][0]
    assert not any(Path(path).exists() for path, _ in seen)
