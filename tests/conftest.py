"""Shared pytest configuration for the GA-Hub backend tests.

Living here pins the repo root on sys.path before collection, so a bare
``pytest`` (not ``python -m pytest``) resolves the ``server`` package the
same way from any working directory.

Tiering (Wave 6.1):
- L0 / L1 (default): pure unit, protocol, service, SQLite, and Hub API tests
  runnable with zero external checkouts or frontend build artifacts.
- L2 (`@pytest.mark.requires_ga`): cross-repo GenericAgent bridge tests.
- L3 (`@pytest.mark.requires_webui_dist`): built SPA (`webui/dist`) smoke tests.

In local developer runs, missing `GA_ROOT` or `webui/dist` auto-skips L2/L3 items
so L0+L1 run in seconds. Passing `--strict-external` (or setting
`GA_HUB_STRICT_TEST_DEPS=1`, used by `check.bat`, `check.sh`, and
`scripts/build_all.py --full`) turns missing external dependencies into an
immediate failure so release gates never silently skip coverage.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_SESSION_ADMIN_DIR: Path | None = None
_AUTO_BASETEMP_DIR: Path | None = None
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--strict-external",
        action="store_true",
        default=False,
        help="Fail instead of auto-skipping L2 (requires_ga) and L3 (requires_webui_dist) tests when external deps are absent.",
    )


def _is_strict_external(config: pytest.Config) -> bool:
    from server.constants import ENV_STRICT_TEST_DEPS

    if bool(config.getoption("--strict-external", default=False)):
        return True
    return os.environ.get(ENV_STRICT_TEST_DEPS, "").strip().lower() in _TRUTHY_ENV


def pytest_configure(config: pytest.Config) -> None:
    """Isolate ADMIN_DATA before any test module imports ``server.main``.

    Also shortens pytest's default Windows ``basetemp`` when ``%TEMP%`` is deep
    (e.g. ``C:\\Users\\<user>\\AppData\\Local\\Temp\\pytest-of-<user>``), avoiding
    Windows ``MAX_PATH (260)`` ``FileNotFoundError`` inside nested Agy `.gemini`
    vault/brain directory trees.
    """
    global _SESSION_ADMIN_DIR, _AUTO_BASETEMP_DIR
    from server import _paths

    if os.name == "nt" and getattr(config.option, "basetemp", None) is None:
        short_candidate = (ROOT / "temp" / f"pt-{os.getpid()}").resolve()
        # Default pytest basetemp appends `\pytest-of-<user>\pytest-<num>` (~25-35 chars)
        # onto `%TEMP%`, easily pushing nested Agy `.gemini` paths past MAX_PATH (260).
        estimated_default_len = len(tempfile.gettempdir()) + 24
        if len(str(short_candidate)) < estimated_default_len:
            config.option.basetemp = str(short_candidate)
            factory = getattr(config, "_tmp_path_factory", None)
            if factory is not None and getattr(factory, "_given_basetemp", None) is None:
                factory._given_basetemp = short_candidate
                factory._basetemp = None
            _AUTO_BASETEMP_DIR = short_candidate

    session_dir = Path(tempfile.mkdtemp(prefix="ga_pt_")).resolve()
    _SESSION_ADMIN_DIR = session_dir
    os.environ["GA_ADMIN_DATA"] = str(session_dir)
    _paths.ADMIN_DATA = session_dir
    _paths.CONFIG_FILE = session_dir / "config.json"
    _paths.reset_config_cache()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    from server import _paths

    strict = _is_strict_external(config)
    has_ga = _paths.GA_ROOT is not None
    try:
        has_webui_dist = (_paths.ADMIN_ROOT / "webui" / "dist" / "index.html").is_file()
    except OSError:
        has_webui_dist = False

    needs_ga = [item for item in items if item.get_closest_marker("requires_ga") is not None]
    needs_dist = [item for item in items if item.get_closest_marker("requires_webui_dist") is not None]

    if strict:
        missing_reasons: list[str] = []
        if needs_ga and not has_ga:
            missing_reasons.append(
                f"GA_ROOT (or sibling ../GA) is missing, required by {len(needs_ga)} L2 `requires_ga` test(s)"
            )
        if needs_dist and not has_webui_dist:
            missing_reasons.append(
                f"webui/dist/index.html is missing, required by {len(needs_dist)} L3 `requires_webui_dist` test(s)"
            )
        if missing_reasons:
            raise pytest.UsageError(
                "Strict external test dependency gate failed:\n  - " + "\n  - ".join(missing_reasons)
            )
        return

    if not has_ga and needs_ga:
        skip_ga = pytest.mark.skip(reason="L2 test requires configured GA_ROOT (or ../GA)")
        for item in needs_ga:
            item.add_marker(skip_ga)

    if not has_webui_dist and needs_dist:
        skip_dist = pytest.mark.skip(reason="L3 test requires built frontend assets (webui/dist)")
        for item in needs_dist:
            item.add_marker(skip_dist)


def pytest_unconfigure(config: pytest.Config) -> None:
    global _SESSION_ADMIN_DIR, _AUTO_BASETEMP_DIR
    if _SESSION_ADMIN_DIR is not None:
        shutil.rmtree(_SESSION_ADMIN_DIR, ignore_errors=True)
        _SESSION_ADMIN_DIR = None
    if _AUTO_BASETEMP_DIR is not None:
        shutil.rmtree(_AUTO_BASETEMP_DIR, ignore_errors=True)
        _AUTO_BASETEMP_DIR = None


@pytest.fixture(autouse=True)
def _isolate_admin_data(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Give every test its own ADMIN_DATA/CONFIG_FILE so nothing touches user state.

    Also suppresses AgyRuntimeManager's background GC/model-sync daemon threads so
    an earlier test's unclosed manager cannot wake up 60s later and write
    ``agy_gc_state.json`` into an unrelated test's temp directory.
    """
    from server import _paths
    from server.services.agy_runtime import AgyRuntimeManager

    admin_data = tmp_path_factory.mktemp("ga").resolve()
    config_file = admin_data / "config.json"
    monkeypatch.setenv("GA_ADMIN_DATA", str(admin_data))
    monkeypatch.setattr(_paths, "ADMIN_DATA", admin_data)
    monkeypatch.setattr(_paths, "CONFIG_FILE", config_file)
    monkeypatch.setattr(AgyRuntimeManager, "_ensure_storage_gc_locked", lambda self: None)
    monkeypatch.setattr(AgyRuntimeManager, "_ensure_model_sync_locked", lambda self: None)
    _paths.reset_config_cache()
    yield admin_data
    _paths.reset_config_cache()


@pytest.fixture
def session_domain(tmp_path):
    """A throwaway session domain (store + coordinator + producers).

    The composition root owns this object in production (server.main binds it
    to ``app.state.session_lifecycle``). Tests that mount a route module on a
    bare app bind this one instead, which is also why they no longer patch
    route module globals.
    """
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    return SessionLifecycle(store=SessionMetadataStore(tmp_path))


@pytest.fixture
def bind_session_domain(session_domain):
    """Bind :func:`session_domain` to a test app and hand the domain back."""

    def _bind(app):
        app.state.session_lifecycle = session_domain
        return session_domain

    return _bind
