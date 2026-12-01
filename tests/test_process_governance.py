"""Phase 3 full-repo process management governance tests & AST static contract.

Verifies:
1. AST contract: no raw ``subprocess.Popen(...)`` outside the explicit whitelist,
   and no ``subprocess.run(...)`` without ``timeout=`` anywhere under ``server/``.
2. Windows ``CREATE_SUSPENDED`` -> Job assign -> ``ResumeThread`` real spawn
   completes cleanly without hanging or leaking.
3. Cross-process locked unique-temp-file ``child_processes.json`` registry.
4. ``ProcessSupervisor`` / ``ManagedProcess`` + ``GET /api/system/processes``.
5. ``ga_external_worker.shutdown_all()`` and ``AppServices.shutdown_all()`` cleanup.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import _paths
from server.routes import system as system_routes
from server.services import child_job, ga_external_worker, process_supervisor

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_ROOT = REPO_ROOT / "server"

# Explicit, documented whitelist for raw subprocess.Popen calls under server/.
# - child_job.py: the single managed spawn primitive itself.
# - ga_subprocess_patch.py: wraps GA's code_run Popen and immediately calls child_job.adopt_existing().
# - self_update.py: detached CREATE_BREAKAWAY_FROM_JOB update helper (must outlive GA-Hub).
# - file_manager.py / mykey_service.py / upload.py: desktop OS shell/explorer/editor openers.
_RAW_POPEN_WHITELIST = {
    "server/services/child_job.py",
    "server/services/ga_subprocess_patch.py",
    "server/services/self_update.py",
    "server/services/file_manager.py",
    "server/services/mykey_service.py",
    "server/routes/upload.py",
}


def _iter_server_py_files() -> list[Path]:
    return sorted(SERVER_ROOT.rglob("*.py"))


def _call_attr_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return None


def test_ast_contract_no_unmanaged_raw_popen():
    violations: list[str] = []
    for py_file in _iter_server_py_files():
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_attr_name(node.func)
                if name in ("subprocess.Popen", "_sp.Popen") and rel not in _RAW_POPEN_WHITELIST:
                    violations.append(f"{rel}:{node.lineno} calls {name}()")
    assert violations == [], f"Unmanaged subprocess.Popen calls found: {violations}"


def test_ast_contract_all_subprocess_run_have_timeout():
    violations: list[str] = []
    for py_file in _iter_server_py_files():
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_attr_name(node.func)
                if name in ("subprocess.run", "_sp.run"):
                    kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                    if "timeout" not in kw_names:
                        violations.append(f"{rel}:{node.lineno} calls {name}() without timeout=")
    assert violations == [], f"subprocess.run() without timeout found: {violations}"


def test_real_spawn_with_create_suspended_caging_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path)
    child_job.ChildJob.reset_instance()
    try:
        mp = process_supervisor.ProcessSupervisor.spawn(
            [sys.executable, "-c", "import time, sys; print('ready', flush=True); time.sleep(30)"],
            kind="test-probe",
            marker="ready",
            isolated_group=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert mp.proc.stdout is not None
            # If CREATE_SUSPENDED failed to resume, readline() would hang forever.
            line_box: list[str] = []

            def _read() -> None:
                assert mp.proc.stdout is not None
                line_box.append(mp.proc.stdout.readline().strip())

            t = threading.Thread(target=_read, daemon=True)
            t.start()
            t.join(timeout=5.0)
            assert line_box == ["ready"]

            snap = process_supervisor.snapshot_processes()
            assert snap["owner_pid"] == os.getpid()
            if os.name == "nt":
                assert snap["job_cage_active"] is True
            matched = [row for row in snap["managed"] if row["pid"] == mp.pid]
            assert len(matched) == 1
            assert matched[0]["kind"] == "test-probe"
            assert matched[0]["alive"] is True
            assert matched[0]["has_process_group"] is (os.name == "nt")

            # Verify GET /api/system/processes surfaces the same snapshot.
            app = FastAPI()
            app.include_router(system_routes.router)
            with TestClient(app) as client:
                resp = client.get("/api/system/processes")
                assert resp.status_code == 200
                body = resp.json()
                assert any(item["pid"] == mp.pid for item in body["managed"])
        finally:
            assert mp.terminate(timeout=3.0) is True
            mp.proc.wait(timeout=3.0)

        snap_after = process_supervisor.snapshot_processes()
        assert all(item["pid"] != mp.pid for item in snap_after["managed"])
    finally:
        child_job.ChildJob.reset_instance()


def test_registry_concurrent_writes_stay_valid_json(tmp_path, monkeypatch):
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path)
    child_job.ChildJob.reset_instance()
    errors: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            cj = child_job.ChildJob.instance()
            for j in range(10):
                pid = 90000 + idx * 100 + j
                cj._write_row({
                    "kind": "stress",
                    "pid": pid,
                    "parent": os.getpid(),
                    "marker": f"m-{pid}",
                    "started_at": time.time(),
                })
                cj.forget(pid)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    assert child_job._read_registry() == []
    # No leftover *.tmp files after clean atomic os.replace
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []
    child_job.ChildJob.reset_instance()


def test_external_ga_worker_shutdown_all_cleans_up_group(tmp_path, monkeypatch):
    worker = ga_external_worker._ExternalGaWebTools("/tmp/py", tmp_path, timeout=1.0)
    fake_group = mock.Mock()
    fake_proc = mock.Mock()
    fake_proc.pid = 77777
    fake_proc.poll.return_value = None
    worker._proc = fake_proc
    worker._process_group = fake_group

    with mock.patch.object(ga_external_worker.child_job, "terminate_tree"), \
         mock.patch.object(ga_external_worker.child_job, "forget") as mock_forget:
        stopped = ga_external_worker.shutdown_all()

    assert stopped >= 1
    fake_group.terminate.assert_called_once_with(77777, timeout=2.0)
    mock_forget.assert_called_once_with(77777)
    assert worker._proc is None
    assert worker._process_group is None
