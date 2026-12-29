"""Safe environment defaults for tests collected outside an installation.

Database URLs are assigned, not defaulted. setdefault() would let an exported
DATABASE_URL or SANDBOX_DATABASE_URL win, so a developer or CI box with the
production values in its environment would run this suite against the real
databases - resetting funds and creating orders in live sandbox state. The
credentials below are still setdefault(), since those are only placeholders.

Test DB/log paths are further scoped to a fresh per-process tmp directory
(not a fixed `db/*-test.db` path) so that two sessions/processes running this
suite concurrently in the same checkout never race on the same physical
files. This module runs once at import time, before pytest fixtures exist and
before any `database/*.py` module reads DATABASE_URL via `os.getenv()` at its
own import time, so the tmp dir has to be created here rather than in a
fixture. The trade-off: `db/openalgo-test.db` etc. on disk are no longer
inspectable directly for debugging a failed run - the actual path is printed
below and also available via the TEST_DB_DIR env var during the run.
"""

import atexit
import os
import shutil
import tempfile

os.environ.setdefault("API_KEY_PEPPER", "0" * 64)
os.environ.setdefault("APP_KEY", "test-only-app-key")
# The paper lock (utils/paper_lock.py) is off for tests of live order paths; its own tests turn it on.
os.environ["OPENALGO_PAPER_MODE"] = "false"

# Neutralise dotenv before anything can call it.
#
# utils/config.py runs load_dotenv(override=True) at import, which re-reads the
# operator's .env and overwrites the assignments below. Whether that happens
# depends purely on which module a given test imports first, so the suite wrote
# to the isolated databases on some runs and to the real ones on others -- the
# Flow QA tests putting seven workflows into the operator's Flow Editor, needing
# manual deletion. Disabling the loader here is confined to the test harness and
# makes the isolation below hold whatever the import order turns out to be.
import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False
dotenv.main.load_dotenv = dotenv.load_dotenv

# One fresh directory per pytest process - concurrent runs never share a file.
_TEST_DB_DIR = tempfile.mkdtemp(prefix="openalgo-test-db-")
os.environ["TEST_DB_DIR"] = _TEST_DB_DIR
atexit.register(shutil.rmtree, _TEST_DB_DIR, ignore_errors=True)
print(f"[conftest] isolated test DB dir: {_TEST_DB_DIR}")

# Assigned unconditionally: test isolation must not be overridable from the
# environment.
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/openalgo-test.db"
os.environ["SANDBOX_DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/sandbox-test.db"
os.environ["LOGS_DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/logs-test.db"
os.environ["LATENCY_DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/latency-test.db"

# Same isolation reasoning applies to logging: utils/logging.setup_logging()
# always writes ERROR+ entries to `{LOG_DIR}/errors.jsonl`, defaulting to the
# real `log/` directory. Without this, tests that deliberately exercise error
# paths (e.g. a control-route test (e.g. a stop that survives a sandbox DB write failure),
# which raises a synthetic "db unavailable" RuntimeError) log straight into
# the production error file that operators tail for real incidents, making a
# passing test look like a live outage. Scoped into the same per-process tmp
# dir for the same concurrent-session reason as the DB paths above.
os.environ["LOG_DIR"] = os.path.join(_TEST_DB_DIR, "log")


# These are manual diagnostics, not pytest modules. test_bot_web.py starts the
# Telegram bot from its module body. The WebSocket scripts require a live proxy,
# operator API key and timed terminal interaction; their ``test_*`` helpers take
# ordinary arguments rather than fixtures.
#
# Keep the scripts runnable directly while preventing collection from starting
# external services or misclassifying their function parameters as fixtures.
collect_ignore = [
    "test_bot_web.py",
    "test_websocket.py",
    "test_websocket_service.py",
    # Upstream scripts that need a running server, a logged-in broker or a live Telegram bot.
    "test_mstock.py",
    "test_rate_limits_mock.py",
    "test_telegram_bot.py",
    "test_telegram_charts.py",
]


# One physical module loaded twice is a silent split-brain. pyproject's
# `pythonpath = ["."]` makes every repo module importable bare (`database.x`),
# and the empty root `__init__.py` makes the same file importable as
# `openalgo.database.x` from the directory above. The two names are two module
# objects with separate engines, Bases and `_initialized` flags, so a table
# created through one is missing through the other - the "no such table"
# family behind the search-API seam fix and the strategy-book flake
# investigation (Trade backlog 2026-09-06-strategy-book-test-order-flake).
# Checked after every test so the failure names the test that caused it.
# Compared by file, not by name: the pinned `openalgo` SDK package legitimately
# owns other `openalgo.*` names.
import sys  # noqa: E402

import pytest  # noqa: E402


def _dual_loaded_modules():
    pairs = []
    for name, module in list(sys.modules.items()):
        if not name.startswith("openalgo.") or module is None:
            continue
        bare = sys.modules.get(name[len("openalgo.") :])
        dotted_file = getattr(module, "__file__", None)
        if bare is None or bare is module or not dotted_file:
            continue
        if getattr(bare, "__file__", None) == dotted_file:
            pairs.append((name, name[len("openalgo.") :]))
    return pairs


@pytest.fixture(autouse=True)
def _no_module_loaded_under_two_names():
    yield
    pairs = _dual_loaded_modules()
    if pairs:
        pytest.fail(
            "same file loaded as two modules (import it by its bare name): "
            + ", ".join(f"{dotted} == {bare}" for dotted, bare in pairs),
            pytrace=False,
        )
