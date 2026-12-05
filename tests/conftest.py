"""Shared pytest configuration for the GA-Hub backend tests.

Living here pins the repo root on sys.path before collection, so a bare
``pytest`` (not ``python -m pytest``) resolves the ``server`` package the
same way from any working directory.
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


def pytest_configure(config: pytest.Config) -> None:
    """Isolate ADMIN_DATA before any test module imports ``server.main``.

    Importing ``server._paths`` first lets ``GA_ROOT`` resolve normally (read-only)
    so normal-mode tests still see the local GA checkout, while every write,
    SQLite DB, log file, and import-time ``server.main.app`` points at a
    disposable temp directory instead of ``~/.genericagent-admin``.
    """
    global _SESSION_ADMIN_DIR
    from server import _paths

    session_dir = Path(tempfile.mkdtemp(prefix="ga_pytest_")).resolve()
    _SESSION_ADMIN_DIR = session_dir
    os.environ["GA_ADMIN_DATA"] = str(session_dir)
    _paths.ADMIN_DATA = session_dir
    _paths.CONFIG_FILE = session_dir / "config.json"
    _paths.reset_config_cache()


def pytest_unconfigure(config: pytest.Config) -> None:
    global _SESSION_ADMIN_DIR
    if _SESSION_ADMIN_DIR is not None:
        shutil.rmtree(_SESSION_ADMIN_DIR, ignore_errors=True)
        _SESSION_ADMIN_DIR = None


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

