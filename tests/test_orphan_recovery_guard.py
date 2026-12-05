"""Regression tests ensuring tests and secondary processes never clobber live Agy runs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from server import _paths
from server.instance_lock import (
    acquire_admin_data_lock,
    admin_data_lock_held_by_other,
    release_admin_data_lock,
)
from server.services import child_job
from server.services.anti_engine import AntiSessions


@contextmanager
def _foreign_lock_holder(admin_dir: Path):
    """Spawn a real child process holding ``admin_dir / 'hub-backend.lock'``."""
    repo_root = Path(__file__).resolve().parents[1]
    script = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(repo_root)!r}); "
        "from server.instance_lock import acquire_admin_data_lock, release_admin_data_lock; "
        f"h = acquire_admin_data_lock(Path({str(admin_dir)!r})); "
        "print('LOCKED', flush=True); "
        "sys.stdin.readline(); "
        "release_admin_data_lock(h)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = proc.stdout.readline().strip() if proc.stdout else ""
        if ready != "LOCKED":
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Foreign lock holder failed to acquire lock: {ready!r} {err!r}")
        yield proc
    finally:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _insert_active_run(
    store: AntiSessions,
    *,
    sid: str,
    rid: str,
    workspace: Path,
    cursor: dict | None = None,
) -> None:
    cursor_json = json.dumps(cursor, ensure_ascii=False) if cursor is not None else None
    with store.connect() as db, db:
        db.execute(
            "INSERT OR IGNORE INTO sessions (id, project, workspace, title, updated_at, profile_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sid, "proj", str(workspace), "Live Session", "2026-12-06T00:00:00+00:00", "default"),
        )
        db.execute(
            "INSERT INTO runs "
            "(id, session_id, operation, prompt, status, model, effort, references_json, "
            "profile_id, attachments_json, mode, permission_mode, started_at, recovery_cursor_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                sid,
                "op-1",
                "hello",
                "running",
                "gemini-4-hydrogen-high",
                "high",
                "[]",
                "default",
                "[]",
                "accept-edits",
                "auto",
                "2026-12-06T00:00:00+00:00",
                cursor_json,
            ),
        )


def test_pytest_isolates_admin_data_away_from_user_home() -> None:
    default_home_admin = (Path.home() / ".genericagent-admin").resolve()
    assert _paths.ADMIN_DATA.resolve() != default_home_admin
    assert Path(os.environ["GA_ADMIN_DATA"]).resolve() == _paths.ADMIN_DATA.resolve()
    assert _paths.CONFIG_FILE.resolve().parent == _paths.ADMIN_DATA.resolve()


def test_admin_data_lock_held_by_other_distinguishes_self_vs_foreign_process(tmp_path: Path) -> None:
    lock_file = tmp_path / "hub-backend.lock"
    assert admin_data_lock_held_by_other(tmp_path) is None
    assert not lock_file.exists(), "read-only probe must not create hub-backend.lock"

    own_handle = acquire_admin_data_lock(tmp_path)
    try:
        assert admin_data_lock_held_by_other(tmp_path) is None
    finally:
        release_admin_data_lock(own_handle)

    with _foreign_lock_holder(tmp_path) as proc:
        assert admin_data_lock_held_by_other(tmp_path) == proc.pid

    assert admin_data_lock_held_by_other(tmp_path) is None


def test_recover_orphaned_runs_and_refresh_skip_when_other_process_holds_admin_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "anti_sessions.sqlite3"
    store = AntiSessions(db=db_path)
    _insert_active_run(store, sid="sess-live", rid="run-live", workspace=tmp_path)

    with _foreign_lock_holder(tmp_path):
        assert store.recover_orphaned_runs() == 0
        refreshed = store.refresh("sess-live", "run-live")
        assert refreshed["status"] == "running"
        assert not refreshed.get("error")

    # Once the foreign process exits and releases the lock, recovery works normally.
    assert store.recover_orphaned_runs() == 1
    recovered = store.run("sess-live", "run-live")
    assert recovered["status"] == "cli_error"
    assert "原 Agy 会话已断开" in str(recovered.get("error") or "")


def test_recover_orphaned_runs_respects_live_owner_pid_without_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "anti_sessions.sqlite3"
    store = AntiSessions(db=db_path)
    live_foreign_pid = os.getpid() + 100_000
    dead_foreign_pid = os.getpid() + 200_000

    _insert_active_run(
        store,
        sid="sess-1",
        rid="run-live-owner",
        workspace=tmp_path,
        cursor={"owner_pid": live_foreign_pid},
    )
    _insert_active_run(
        store,
        sid="sess-2",
        rid="run-dead-owner",
        workspace=tmp_path,
        cursor={"owner_pid": dead_foreign_pid},
    )

    monkeypatch.setattr(child_job, "pid_alive", lambda pid: int(pid) == live_foreign_pid)

    assert store.recover_orphaned_runs() == 1
    assert store.run("sess-1", "run-live-owner")["status"] == "running"
    assert store.refresh("sess-1", "run-live-owner")["status"] == "running"
    assert store.run("sess-2", "run-dead-owner")["status"] == "cli_error"


def test_main_lifespan_skips_agy_maintenance_and_orphan_recovery_when_admin_locked_by_other(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient
    from server import main
    from server.services import core_contract
    from server.services.session_lifecycle import SessionLifecycle

    if _paths.GA_ROOT is None:
        pytest.skip("normal-mode app lifecycle needs an importable GA core")

    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(_paths, "CONFIG_FILE", tmp_path / "config.json")
    _paths.reset_config_cache()

    scheduler_host = mock.Mock()
    scheduler_host.status.return_value = {"runtime": {"running": True}}
    conductor = mock.Mock()

    with (
        _foreign_lock_holder(tmp_path),
        mock.patch("server.services.conductor_service.ConductorService.instance", return_value=conductor),
        mock.patch("server.services.scheduler_host.SchedulerHost", return_value=scheduler_host),
        mock.patch.object(
            core_contract,
            "probe_core_contract",
            return_value=SimpleNamespace(ok=True, core_commit="test", errors=[]),
        ),
        mock.patch.object(SessionLifecycle, "stop_runtimes"),
        mock.patch("server.services.goalhive_service.shutdown_goalhive_service", return_value=True),
        mock.patch("server.services.agy_runtime.runtime.start_background_maintenance") as start_maint,
        mock.patch("server.services.anti_engine.AntiSessions.recover_orphaned_runs") as recover_orphans,
    ):
        app = main.create_app()
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert client.get("/api/status").status_code == 200

    start_maint.assert_not_called()
    recover_orphans.assert_not_called()
