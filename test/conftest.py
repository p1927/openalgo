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
import errno
import ipaddress
import os
import shutil
import socket
import sys
import tempfile

import pytest


def _is_loopback(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in ("", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


def _refuse_the_network():
    """No test reaches a host past this machine: a broker's live API answers a real session.

    Installed for the whole process, before anything is imported, so collection
    and threads a test leaves running are covered too. A proxy would carry a
    request out through a loopback address, so its settings go.

    ponytail: a child process a test starts is not patched, it only loses the
    proxy; a sitecustomize on its path would cover it.
    """
    for name in list(os.environ):
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy"):
            del os.environ[name]
    real_getaddrinfo = socket.getaddrinfo
    real_gethostbyname = socket.gethostbyname
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    own_name = socket.gethostname()

    def allowed(host) -> bool:
        return host == own_name or _is_loopback(host)

    def refused(host) -> socket.gaierror:
        return socket.gaierror(socket.EAI_NONAME, f"tests do not reach the network: {host}")

    def getaddrinfo(host, *args, **kwargs):
        if not allowed(host):
            raise refused(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def gethostbyname(host):
        if not allowed(host):
            raise refused(host)
        return real_gethostbyname(host)

    def connect(sock, address):
        if isinstance(address, tuple) and not allowed(address[0]):
            raise OSError(errno.ENETUNREACH, f"tests do not reach the network: {address[0]}")
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if isinstance(address, tuple) and not allowed(address[0]):
            return errno.ENETUNREACH
        return real_connect_ex(sock, address)

    def install() -> None:
        socket.getaddrinfo = getaddrinfo
        socket.gethostbyname = gethostbyname
        socket.socket.connect = connect
        socket.socket.connect_ex = connect_ex

    install()
    return install


_install_network_refusal = _refuse_the_network()


def _stop_background_threads():
    """A test that saves a paper bot, turns analyzer mode on or starts a strategy run starts
    the real sandbox engine, square-off scheduler or strategy price feed. Left running they
    read and write the database, whose row ids later tests reuse, and log after the run."""
    execution = sys.modules.get("sandbox.execution_thread")
    if execution and execution.is_execution_engine_running():
        execution.stop_execution_engine()
    squareoff = sys.modules.get("sandbox.squareoff_thread")
    if squareoff and squareoff.is_squareoff_scheduler_running():
        squareoff.stop_squareoff_scheduler()
    feeds = sys.modules.get("services.strategy_module.tick_feed")
    if feeds and feeds._feed is not None:
        feeds._feed.stop()
        feeds._feed = None  # it keeps the API key and subscriptions it was given


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown():
    """After each test, once its patches are undone: stop what it left running, and put the
    network refusal back (the pytest-socket plugin, where installed, puts the real calls back).
    """
    _stop_background_threads()
    _install_network_refusal()


os.environ.setdefault("API_KEY_PEPPER", "0" * 64)
os.environ.setdefault("APP_KEY", "test-only-app-key")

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
# Trade's own switch for a checkout's .env files: with it, a test's broker login never
# writes its key into the checkout's .env (trade_integrations sync_openalgo_api_key), and
# nothing reads the operator's into this process or a child of it.
os.environ["TRADE_NO_DOTENV"] = "1"
# The same for a Trade stack that is running on this machine: its stock simulator is on
# loopback, which the network refusal allows, so it would answer the tests with its own
# token and replay. The discard port answers nothing, as on a runner with no stack.
os.environ["STOCK_SIMULATOR_URL"] = "http://127.0.0.1:9"
# Nor the shell's broker: an exported REDIRECT_URL picks the broker a test routes to, and
# the keys beside it are an operator's. Before the imports below, which read them.
for _name in (
    "REDIRECT_URL",
    "BROKER_API_KEY",
    "BROKER_API_SECRET",
    "BROKER_API_KEY_MARKET",
    "BROKER_API_SECRET_MARKET",
):
    os.environ.pop(_name, None)

# This checkout's Trade sidecar ahead of whatever copy the environment has installed, from
# the start: otherwise the first test to ask decided which one every later test got.
from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path  # noqa: E402

ensure_trade_integrations_path()

# One fresh directory per pytest process - concurrent runs never share a file.
_TEST_DB_DIR = tempfile.mkdtemp(prefix="openalgo-test-db-")
os.environ["TEST_DB_DIR"] = _TEST_DB_DIR
atexit.register(shutil.rmtree, _TEST_DB_DIR, ignore_errors=True)
print(f"[conftest] isolated test DB dir: {_TEST_DB_DIR}")
# Bind ``openalgo`` to the installed SDK before pytest sets up the repository
# root. The root carries an ``__init__.py``, so pytest imports it as a package
# named ``openalgo`` during setup and puts its parent directory first on
# sys.path. A module that first imported ``openalgo.ta`` after that point got
# the repository instead of the SDK, and every agent toolkit built on it was
# silently skipped, so whether a test saw the market tools depended on which
# test had happened to import the SDK first. Production never has the parent
# directory on sys.path; this is confined to the test harness.
import openalgo  # noqa: E402,F401

# Assigned unconditionally: test isolation must not be overridable from the
# environment.
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/openalgo-test.db"
os.environ["SANDBOX_DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/sandbox-test.db"
os.environ["LOGS_DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/logs-test.db"
os.environ["LATENCY_DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/latency-test.db"
# Importing database/historify_db creates the file: not in the checkout.
os.environ["HISTORIFY_DATABASE_PATH"] = f"{_TEST_DB_DIR}/historify-test.duckdb"
os.environ["WS_PROXY_STATS_FILE"] = f"{_TEST_DB_DIR}/ws_proxy_stats.json"

# Same isolation reasoning applies to logging: utils/logging.setup_logging()
# always writes ERROR+ entries to `{LOG_DIR}/errors.jsonl`, defaulting to the
# real `log/` directory. Without this, tests that deliberately exercise error
# paths (e.g. a control-route test (e.g. a stop that survives a sandbox DB write failure),
# which raises a synthetic "db unavailable" RuntimeError) log straight into
# the production error file that operators tail for real incidents, making a
# passing test look like a live outage. Scoped into the same per-process tmp
# dir for the same concurrent-session reason as the DB paths above.
os.environ["LOG_DIR"] = os.path.join(_TEST_DB_DIR, "log")
# And the Trade hub (market data, ledgers): never the one the shell or a .env names.
os.environ["TRADE_STACK_HUB_DIR"] = os.path.join(_TEST_DB_DIR, "hub")

# The agent's own key goes to an owner-only file beside the test database,
# never into the developer's Windows Credential Manager or macOS Keychain.
os.environ["AGENT_VAULT_STORE"] = "file"
os.environ.pop("AGENT_VAULT_DIR", None)

# agno posts usage telemetry from a daemon thread through its own httpx client,
# which outlives the test that built the agent and reaches any test that patches
# httpx for the whole process.
os.environ["AGNO_TELEMETRY"] = "false"

# Importing app.py starts the update check, which asks GitHub for the latest
# release. A test that wants it on sets the switch itself.
os.environ["OPENALGO_UPDATE_CHECK"] = "False"

# utils.broker_keys reads the .env file itself to learn which broker .env sets
# (os.environ holds whichever broker was logged in last). Point it at a file
# that does not exist, so no test reads the operator's broker keys and every
# test starts with no .env broker. A test that needs one writes its own file
# and points env_file_path at it.
from pathlib import Path  # noqa: E402

import utils.broker_keys as _broker_keys  # noqa: E402

_broker_keys.env_file_path = lambda: Path(__file__).resolve().parent / "__no_env_file_for_tests__"
_broker_keys._STARTUP_VALUES = dict.fromkeys(_broker_keys.ENV_VARS.values())


def _line_feed_tokenizers() -> None:
    """Point every test's LiteLLM at the LF copies of its tiktoken encodings the app uses.

    LiteLLM's Windows wheel ships them with CRLF line endings; tiktoken 0.14
    deletes each on its hash check and downloads it again, which CI's runners
    reach unreliably. Found without importing LiteLLM, which would read them.
    """
    import importlib.util

    from services.agent import litellm_tokenizers

    spec = importlib.util.find_spec("litellm")
    if spec is None or not spec.submodule_search_locations:
        return
    bundled = Path(spec.submodule_search_locations[0]) / "litellm_core_utils" / "tokenizers"
    litellm_tokenizers.use_line_feed_copies(bundled, litellm_tokenizers.CACHE_DIR)


_line_feed_tokenizers()


def _migration_scripts_leave_the_lock_wait_alone() -> None:
    """Let a migration script imported by a test change no other test's database.

    Importing ``upgrade/_pragmas.py`` makes every SQLite connection of the process
    wait 15 seconds for a lock inside SQLite. A migration is a process of its own
    and the app never loads it, but here every test after the import would get that
    wait, and one that holds a lock on purpose would run into its time limit.
    ``database``, which the imports above load, gives each connection the app's
    pragmas already.
    """
    import sys
    import types

    sys.modules["_pragmas"] = types.ModuleType("_pragmas")


_migration_scripts_leave_the_lock_wait_alone()


@pytest.fixture(autouse=True)
def _device_settings_read_afresh():
    """No test reads the device sign-in settings another test stored or cached.

    They are cached per process (utils/device_auth/settings.py), and a test's
    database is a file of its own, so a copy left by one test would answer the
    next one's read. Only when a test has imported the module.
    """
    import sys

    module = sys.modules.get("utils.device_auth.settings")
    if module is not None:
        module._reset_for_tests()
    yield
    module = sys.modules.get("utils.device_auth.settings")
    if module is not None:
        module._reset_for_tests()


@pytest.fixture(autouse=True)
def _agent_turn_context_read_afresh():
    """No test's chat turn uses a bot context another test's turn held.

    Conversation and bot ids restart in each test's database, so a held copy
    would answer the next test's turn. Only when a test has imported the module.
    """
    import sys

    module = sys.modules.get("services.agent.turn_context")
    if module is not None:
        module._reset_for_tests()
    yield


@pytest.fixture(autouse=True)
def _agent_media_links_forgotten():
    """No test's show_media finds an address another test's connector answered with.

    Conversation ids restart in each test's database, so a recorded address
    would be offered to the next test's chat. Only when a test has imported the module.
    """
    import sys

    module = sys.modules.get("services.agent.media_links")
    if module is not None:
        module._reset_for_tests()
    yield


@pytest.fixture(autouse=True)
def _agent_background_runs_forgotten():
    """No test's background run waits behind, or is spaced from, another test's.

    The run queue keeps its running slots, its waiting runs and its last start
    per process, and every test runs on the same clock. Only when a test has
    imported the module.
    """
    import sys

    module = sys.modules.get("services.agent.run_queue")
    if module is not None:
        module._reset_for_tests()
    yield


@pytest.fixture
def background_starts_not_spaced(monkeypatch):
    """Background runs start with no time between them, for a test that starts
    several at one instant and is not about the spacing."""
    from datetime import timedelta

    from services.agent import run_queue

    monkeypatch.setattr(run_queue, "START_SPACING", timedelta(0))


@pytest.fixture
def offline(monkeypatch):
    """A test that tried a name lookup or connection past loopback fails.

    Every test is refused the network (:func:`_refuse_the_network`); this one also
    fails when the code swallowed the refusal. A broker's real API answered CI's
    runners with a Cloudflare 504 a minute late, long enough for a test's rate
    window to reopen and send an order.
    """
    reached: list[str] = []
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def refuse(host) -> None:
        reached.append(str(host))
        raise OSError(f"tests do not reach the network: {host}")

    def getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def connect(sock, address):
        if isinstance(address, tuple) and not _is_loopback(address[0]):
            refuse(address[0])
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if isinstance(address, tuple) and not _is_loopback(address[0]):
            refuse(address[0])
        return real_connect_ex(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    yield
    assert not reached, f"the test reached the network: {sorted(set(reached))}"


@pytest.fixture
def rollover_half_a_day_away(monkeypatch):
    """The daily session rollover twelve hours from now, so a sign-in stamped
    with the real clock lasts the whole test."""
    from datetime import datetime, timedelta

    import pytz

    later = datetime.now(pytz.timezone("Asia/Kolkata")) + timedelta(hours=12)
    monkeypatch.setenv("SESSION_EXPIRY_TIME", later.strftime("%H:%M"))


@pytest.fixture(autouse=True)
def _free_the_broker_login_slot():
    """A test that stops while a login holds the broker slot must not refuse the next one's.

    Nor may a test's staged or pinned keys (a token read outside a request
    pins for a minute), or the record of what it published, reach the next:
    every test runs in the same thread and context.
    """
    _broker_keys._slot.update(broker=None, holders=set(), until=0.0)
    _broker_keys._staged.set(None)
    _broker_keys._published["state"] = None
    yield
    _broker_keys._staged.set(None)
    _broker_keys._published["state"] = None


# These are manual diagnostics, not pytest modules. test_bot_web.py starts the
# Telegram bot from its module body. The WebSocket scripts require a live proxy,
# operator API key and timed terminal interaction; their ``test_*`` helpers take
# ordinary arguments rather than fixtures. The order scripts place real orders,
# or switch analyzer mode, on the running instance with the operator's
# OPENALGO_API_KEY, and the Telegram chart script writes a linked user, so a
# pytest run must never start them. The others call whatever answers on
# 127.0.0.1:5000 with a placeholder key, often the trader's own app, where it
# can trip the invalid-key IP ban, or a broker's real API;
# test_manual_scripts_not_collected.py finds new ones.
#
# Keep the scripts runnable directly while preventing collection from starting
# external services or misclassifying their function parameters as fixtures.
collect_ignore = [
    "test_all_order_types_execution.py",
    "test_analyzer_toggle_restriction.py",
    "test_bot_web.py",
    "test_broker.py",
    "test_broker_integration.py",
    "test_broker_protocol.py",
    "test_csrf.py",
    "test_flattrade_protocol.py",
    "test_greeks_live.py",
    "test_http_protocol.py",
    "test_mstock.py",
    "test_multi_option_greeks_api.py",
    "test_option_greeks_api.py",
    "test_option_symbol_api.py",
    "test_options_multiorder_api.py",
    "test_options_order_api.py",
    "test_python_editor.py",
    "test_telegram_alert_api.py",
    "test_telegram_charts.py",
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


# The OpenScript state files, kept out of the operator's own.
#
# Three files under strategies/ say what each deployment runs on, which
# deployments a trader means to have running, and what has been asked of a run
# that is still going. They are the same class of thing as the databases and the
# log above: a test that writes one is writing a trader's own state.
#
# This is not hypothetical. The runner blueprint restores schedules and runs at
# import, which reads the running file, and a run recorded there whose process
# has gone is started again or dropped. A suite run on a machine with live
# strategies cleared the record of every one of them, so the next restart of the
# real application brought none of them back.
#
# Reassigned rather than configured, because these are not settings: nothing an
# operator installs should have a knob for where a trader's strategies live.
def _isolate_openscript_state() -> None:
    here = Path(_TEST_DB_DIR) / "strategies"
    here.mkdir(parents=True, exist_ok=True)

    from services import openscript_commands, openscript_run_config, openscript_running

    openscript_run_config.CONFIG_FILE = here / "openscript_run_configs.json"
    openscript_running.STATE_FILE = here / "openscript_running.json"
    openscript_commands.COMMAND_FILE = here / "openscript_commands.json"

    import blueprints.openscript_runner as runner_blueprint

    runner_blueprint.SCHEDULES_FILE = here / "openscript_runner_schedules.json"


_isolate_openscript_state()


#: Other files a run would leave in the checkout, by the module constant that names each.
_CHECKOUT_FILES = (
    ("services.agent.builder", "SESSION_DB_PATH", Path),
    ("blueprints.python_strategy", "CONFIG_FILE", Path),
    ("broker.rmoney.api.auth_api", "_SESSION_FILE", str),
)


@pytest.fixture(autouse=True)
def _state_files_out_of_the_checkout():
    """Point each file above at the test directory once a test has imported its module.

    A test that needs its own file still patches the constant, after this.
    """
    import sys

    for name, attribute, kind in _CHECKOUT_FILES:
        module = sys.modules.get(name)
        current = getattr(module, attribute, None)
        if current is not None:
            checkout = Path(__file__).resolve().parents[1]
            if (checkout / current).is_relative_to(checkout):
                setattr(module, attribute, kind(Path(_TEST_DB_DIR) / Path(current).name))


# A fake sleep for one module, never for the whole interpreter.
#
# ``monkeypatch.setattr(module.time, "sleep", fake)`` looks local but is not:
# ``module.time`` is the one shared ``time`` module, so every thread in the
# process gets the fake. The suite shares one interpreter with threads earlier
# tests left running, and chartink's order loop idles on ``time.sleep(0.1)``.
# Given a recorder, that loop spun at full speed appending 0.1 to the test's
# list, the test's ``assert slept == []`` failed on millions of entries, and
# formatting that failure while the loop held the GIL ran past the 120s timeout
# (gthread-migration on main, run 38561590951).
#
# This swaps the module's own ``time`` name for a proxy instead: the fake
# answers ``sleep`` and everything else is the real module.
class _ModuleTime:
    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        import time

        return getattr(time, name)


@pytest.fixture
def module_sleep(monkeypatch):
    """Return ``patch(module, fake)``, which fakes ``time.sleep`` for that module only."""
    import time

    def patch(module, fake):
        current = getattr(module, "time", None)
        assert current is time or isinstance(current, _ModuleTime), (
            f"{module.__name__} does not reach sleep through 'import time'"
        )
        monkeypatch.setattr(module, "time", _ModuleTime(fake))
        return fake

    return patch


@pytest.fixture(autouse=True)
def _not_the_in_app_mcp():
    """Importing blueprints/mcp_http sets this for the whole process, and a later test that
    registers the Trade tools would find none of them served. A test of that mode sets it.

    Its own MonkeyPatch, as exchange_always_open below: the shared fixture, set up this early,
    would outlive the other fixtures and put their patches back."""
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("OPENALGO_MCP_IN_APP", raising=False)
        yield


@pytest.fixture(autouse=True)
def _rate_limits_start_empty():
    """No test is refused for requests an earlier test made.

    The limiter is one per process: once any test has bound it to an app it
    counts every later test's requests from 127.0.0.1 too.
    """
    import sys

    module = sys.modules.get("limiter")
    if module is None:
        yield
        return
    limiter = module.limiter
    enabled = limiter.enabled
    if limiter.initialized:
        limiter.reset()
    yield
    limiter.enabled = enabled


@pytest.fixture(autouse=True)
def _queued_reports_dropped():
    """No report a test queued is sent into the next test's chat apps or webhooks."""
    yield
    import sys

    module = sys.modules.get("services.agent.report_delivery")
    if module is not None:
        module.forget_waiting()


@pytest.fixture(autouse=True)
def _charges_switch_put_back():
    """The sandbox suites switch charges off (test_gthread_sandbox_support); no later test inherits that."""
    yield
    support = sys.modules.get("test_gthread_sandbox_support")
    if support is not None:
        support.restore_charges()


def pytest_configure(config):
    config.addinivalue_line("markers", "market_clock: paper fills obey the real exchange session")


@pytest.fixture(autouse=True)
def exchange_always_open(request):
    """Paper fills need an open exchange (Trade D686); a test must not depend on the day or hour it runs.
    ``@pytest.mark.market_clock`` keeps the real calendar.

    Its own MonkeyPatch, not the ``monkeypatch`` fixture: an autouse user of that fixture sets it up
    before every test's other fixtures, so a test's patches outlive their teardown."""
    if request.node.get_closest_marker("market_clock"):
        yield
        return
    from sandbox import session_boundary

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_boundary, "market_closed", lambda *a: False, raising=False)
        yield


@pytest.fixture
def switch(monkeypatch):
    """Fork (Trade D710): the platform's Sandbox/Live switch without a database.
    ``switch["sandbox"]`` flips it."""
    import database.settings_db as settings_db
    import utils.stock_simulator_session as session

    state = {"sandbox": True}
    monkeypatch.setattr(
        settings_db, "_settings_cache", type("Cache", (), {"get": lambda *a: state["sandbox"]})()
    )
    monkeypatch.setattr(session, "forces_sandbox_routing", lambda: False)
    return state


def pytest_configure(config):
    """Keep one directory's files together on the command line, in the order each was first named.

    pytest 9 gives a directory's ``conftest.py`` fixtures only to the files named before another
    directory's: ``sandbox/a.py test_b.py sandbox/c.py`` ran ``c`` without them.
    """
    first: dict[str, int] = {}
    folder = {arg: os.path.dirname(os.path.abspath(arg.split("::")[0])) for arg in config.args}
    for arg in config.args:
        first.setdefault(folder[arg], len(first))
    config.args.sort(key=lambda arg: first[folder[arg]])
