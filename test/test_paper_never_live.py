"""A send meant for the Sandbox never reaches a broker (Trade's paper/live separation)."""

import ast
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from marshmallow import ValidationError
from sqlalchemy import text

from database import settings_db
from openscript_host import openscript_runner as runner
from restx_api import schemas
from services import (
    basket_order_service,
    cancel_all_order_service,
    cancel_gtt_order_service,
    cancel_order_service,
    close_position_service,
    modify_gtt_order_service,
    modify_order_service,
    place_gtt_order_service,
    place_order_service,
    place_smart_order_service,
    sandbox_service,
    split_order_service,
)
from upgrade import migrate_smtp_simple

ROOT = Path(__file__).resolve().parents[1]

ORDER = {
    "apikey": "k",
    "strategy": "s",
    "symbol": "SBIN",
    "exchange": "NSE",
    "action": "BUY",
    "quantity": "1",
    "pricetype": "MARKET",
    "product": "CNC",
}


def test_every_order_schema_keeps_or_refuses_the_sandbox_assertion() -> None:
    """``require_analyze`` must never be dropped in silence: the send would go live."""
    dropped = []
    for name in dir(schemas):
        cls = getattr(schemas, name)
        if not (isinstance(cls, type) and issubclass(cls, schemas.Schema)):
            continue
        schema = cls()
        if "require_analyze" not in schema.fields and schema.unknown != "raise":
            dropped.append(name)
    # Only the order-sending schemas matter: a read that ignores it sends nothing.
    assert [n for n in dropped if "Order" in n] == []


@pytest.fixture
def live(monkeypatch):
    """The platform switched to Live, with every broker import a failure."""
    monkeypatch.setattr(settings_db, "_settings_cache", settings_db.LockedTTLCache(maxsize=1, ttl=60))
    settings_db.init_db()
    settings_db.set_analyze_mode(False)

    def no_broker(*args, **kwargs):
        raise AssertionError("a broker module was asked for")

    for module, name in (
        (place_order_service, "import_broker_module"),
        (place_smart_order_service, "import_broker_module"),
        (basket_order_service, "import_broker_module"),
        (split_order_service, "import_broker_module"),
        (modify_order_service, "import_broker_module"),
        (cancel_order_service, "import_broker_module"),
        (cancel_all_order_service, "import_broker_module"),
        (place_gtt_order_service, "import_broker_gtt_module"),
        (modify_gtt_order_service, "import_broker_gtt_module"),
        (cancel_gtt_order_service, "import_broker_gtt_module"),
    ):
        monkeypatch.setattr(module, name, no_broker)
    yield
    settings_db.set_analyze_mode(True)


GTT = {**ORDER, "trigger_type": "SINGLE", "triggerprice_sl": 1.0, "price": 1.0, "trigger_id": "T1"}


def test_a_gtt_modify_asserted_as_sandbox_is_refused_in_live_mode(live) -> None:
    data = schemas.ModifyGTTOrderSchema().load(
        {**GTT, "quantity": 1, "require_analyze": True}
    )

    ok, response, status = modify_gtt_order_service.modify_gtt_order_with_auth(
        data, "token", "zerodha", data
    )

    assert (ok, status) == (False, 409)
    assert "Sandbox GTT change was not sent" in response["message"]


@pytest.mark.parametrize(
    "send",
    [
        lambda: place_order_service.place_order_with_auth(dict(ORDER), "t", "zerodha", dict(ORDER)),
        lambda: place_smart_order_service.place_smart_order_with_auth(
            {**ORDER, "position_size": "0"}, "t", "zerodha", dict(ORDER)
        ),
        lambda: split_order_service.split_order_with_auth(
            {**ORDER, "splitsize": "1"}, "t", "zerodha", dict(ORDER)
        ),
        lambda: modify_order_service.modify_order_with_auth(
            {**ORDER, "orderid": "1"}, "t", "zerodha", dict(ORDER)
        ),
        lambda: cancel_order_service.cancel_order_with_auth("1", "t", "zerodha", dict(ORDER)),
        lambda: cancel_all_order_service.cancel_all_orders_with_auth(
            dict(ORDER), "t", "zerodha", dict(ORDER)
        ),
        lambda: place_gtt_order_service.place_gtt_order_with_auth(
            dict(GTT), "t", "zerodha", dict(ORDER)
        ),
        lambda: modify_gtt_order_service.modify_gtt_order_with_auth(
            dict(GTT), "t", "zerodha", dict(ORDER)
        ),
        lambda: cancel_gtt_order_service.cancel_gtt_order_with_auth("T1", "t", "zerodha", dict(ORDER)),
        lambda: close_position_service.close_position_with_auth(
            {"apikey": "k"}, "t", "zerodha", {"apikey": "k"}
        ),
    ],
)
def test_a_paper_context_on_a_live_platform_reaches_only_the_sandbox(live, monkeypatch, send) -> None:
    sent = []
    for name in dir(sandbox_service):
        if name.startswith("sandbox_"):
            monkeypatch.setattr(
                sandbox_service,
                name,
                lambda *a, _n=name, **k: sent.append(_n) or (True, {"status": "success"}, 200),
            )

    with settings_db.paper_trading():
        send()

    assert sent, "nothing reached the sandbox"


def test_the_sandbox_engine_imports_no_live_order_path() -> None:
    """A trigger or a scheduled square-off that fires later stays in the sandbox."""
    live_services = {
        "services.place_order_service",
        "services.place_smart_order_service",
        "services.basket_order_service",
        "services.split_order_service",
        "services.place_options_order_service",
        "services.options_multiorder_service",
        "services.close_position_service",
        "services.place_gtt_order_service",
    }
    found = []
    for path in (ROOT / "sandbox").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            found += [
                f"{path.name}: {n}"
                for n in names
                if n in live_services or (n.startswith("broker.") and n.endswith("order_api"))
            ]
    assert found == []


class _Sdk:
    """The strategy SDK in Sandbox mode, keeping what it was asked to send."""

    def __init__(self):
        self.sent = []

    def analyzerstatus(self):
        return {"status": "success", "data": {"analyze_mode": True}}

    def placeorder(self, **kwargs):
        self.sent.append(kwargs)
        return {"status": "error", "message": "refused"}


def _session(monkeypatch, destination, position):
    session = runner.Session.__new__(runner.Session)
    session.client = _Sdk()
    session.options = SimpleNamespace(strategy_name="s", symbol="SBIN", exchange="NSE")
    session.product = "MIS"
    session._destination = destination
    session._queued_close = session._unclear_close = None
    session._position = lambda: position
    session._finish_working_orders = lambda until: True
    session._platform_destination = lambda: destination  # the switch moves after this read
    session._reject = lambda *a: None
    return session


@pytest.mark.parametrize(("destination", "asserted"), [("analyzer", True), ("live", None)])
def test_an_openscript_close_asserts_the_sandbox_its_position_is_in(
    monkeypatch, destination, asserted
) -> None:
    session = _session(monkeypatch, destination, 1.0)

    session.flatten(wait_seconds=0)

    assert session.client.sent[0].get("require_analyze") is asserted


@pytest.mark.parametrize(
    ("destination", "position", "asserted"),
    [("analyzer", 1.0, True), ("live", 1.0, None), ("analyzer", 0, None)],
)
def test_an_openscript_order_on_a_sandbox_position_asserts_it(
    monkeypatch, destination, position, asserted
) -> None:
    session = _session(monkeypatch, destination, position)
    intent = SimpleNamespace(
        kind="entry",
        side="sell",
        qty=1,
        qty_type="units",
        placement=SimpleNamespace(order_type="market", limit=None, trigger=None),
    )

    session._route(intent, quantity=1)

    assert session.client.sent[0].get("require_analyze") is asserted


@pytest.mark.parametrize("stored", ["NULL", "no row"])
def test_a_mode_nobody_chose_reads_as_sandbox(live, stored) -> None:
    with settings_db.engine.begin() as conn:
        conn.execute(
            text("UPDATE settings SET analyze_mode = NULL" if stored == "NULL" else "DELETE FROM settings")
        )
    settings_db._settings_cache.invalidate("analyze_mode")
    settings_db.db_session.remove()

    assert settings_db.get_analyze_mode() is True


def test_a_database_made_by_the_upgrade_scripts_starts_in_sandbox_mode(tmp_path, monkeypatch) -> None:
    """``start.sh`` runs the migrations before the app, so they make the first settings row."""
    path = tmp_path / "fresh.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")

    assert migrate_smtp_simple.add_smtp_columns() is True

    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT analyze_mode FROM settings").fetchall() == [(1,)]
        conn.execute("INSERT INTO settings DEFAULT VALUES")  # and the column's own default
        assert conn.execute("SELECT analyze_mode FROM settings ORDER BY id").fetchall()[-1] == (1,)
