"""Standalone Agy runtime, profile isolation, login, and CloudCode usage ledger tests."""
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routes import anti
from server.services import agy_profile, agy_runtime, agy_usage
from server.services import anti_engine


def make_client(monkeypatch):
    monkeypatch.setattr(anti, "daemon", agy_runtime.AgyRuntimeManager())
    app = FastAPI()
    app.include_router(anti.router)
    return TestClient(app)


def test_runtime_status_start_stop_restart_without_external_daemon(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_profile, "has_local_credentials", lambda pid: pid == "default")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda self, exe: "1.5.14")
    client = make_client(monkeypatch)

    st = client.get("/api/anti/status", headers={"X-GA-Hub-Action": "verify-anti-auth"}).json()
    assert st["state"] == "ready"
    assert st["agy_available"] is True
    assert st["auth_state"] == "authenticated"
    assert st["version"] == "1.5.14"

    assert client.post("/api/anti/stop").status_code == 403
    stopped = client.post("/api/anti/stop", headers={"X-GA-Hub-Action": "stop-anti"}).json()
    assert stopped["state"] == "stopped"

    started = client.post("/api/anti/start", headers={"X-GA-Hub-Action": "start-anti"}).json()
    assert started["state"] == "ready" and started["auth_state"] == "authenticated"

    restarted = client.post("/api/anti/restart", headers={"X-GA-Hub-Action": "restart-anti"}).json()
    assert restarted["state"] == "ready"


def test_first_status_version_probe_uses_create_no_window_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="1.5.16\n", stderr="")

    monkeypatch.setattr(agy_runtime.subprocess, "run", fake_run)
    client = make_client(monkeypatch)
    for _ in range(2):
        response = client.get("/api/anti/status")
        assert response.json()["version"] == "1.5.16"
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["C:/fake/agy.exe", "--version"]
    assert kwargs["capture_output"] and kwargs["stdin"] == subprocess.DEVNULL
    if sys.platform == "win32":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert not (kwargs["creationflags"] & subprocess.DETACHED_PROCESS)
    else:
        assert "creationflags" not in kwargs


def test_missing_agy_binary_surfaces_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: None)
    client = make_client(monkeypatch)

    st = client.get("/api/anti/status").json()
    assert st["state"] == "unavailable"
    assert st["agy_available"] is False
    assert client.post("/api/anti/start", headers={"X-GA-Hub-Action": "start-anti"}).status_code == 503


def test_t3_profile_env_isolation_strips_keys_and_forces_file_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    pid = "a" * 32
    base = {
        "PATH": "C:/bin",
        "GEMINI_API_KEY": "leaked",
        "GOOGLE_API_KEY": "leaked2",
        "ELECTRON_RUN_AS_NODE": "1",
    }
    env = agy_profile.clean_agy_env(pid, base, temp_dir=tmp_path / "run-tmp")
    assert "GEMINI_API_KEY" not in env
    assert "GOOGLE_API_KEY" not in env
    assert "ELECTRON_RUN_AS_NODE" not in env
    assert env["AGY_ACP_FORCE_FILE_STORAGE"] == "1"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["SSH_CONNECTION"] == "127.0.0.1 0 127.0.0.1 0"
    assert env["GEMINI_HOME"] == str(tmp_path / "agy-profiles" / "workspace" / "home" / ".gemini")

    vault_env = agy_profile.clean_agy_env(pid, base, vault_only=True)
    assert vault_env["GEMINI_HOME"] == str(tmp_path / "agy-profiles" / pid / "home" / ".gemini")

    ws_cmd = agy_profile.acp_spawn_command("C:/fake/agy.exe", pid)
    assert ws_cmd == [
        "C:/fake/agy.exe",
        "acp",
        "--gemini-dir",
        str(tmp_path / "agy-profiles" / "workspace" / "home" / ".gemini"),
        "--app-data-dir",
        "antigravity-cli",
    ]

    login_cmd = agy_profile.acp_spawn_command("C:/fake/agy.exe", pid, login=True)
    assert login_cmd == [
        "C:/fake/agy.exe",
        "acp",
        "--gemini-dir",
        str(tmp_path / "agy-profiles" / pid / "home" / ".gemini"),
        "--app-data-dir",
        "antigravity-cli",
        "--login",
    ]


def test_profile_rename_switch_capture_and_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    fake_home = tmp_path / "home"
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(anti_engine, "project", lambda name: (tmp_path, tmp_path / "artifacts"))

    client = make_client(monkeypatch)
    headers = {"X-GA-Hub-Action": "manage-agy-profiles"}

    work = client.post("/api/anti/profiles", headers=headers, json={"name": "Work"}).json()
    renamed = client.patch(f"/api/anti/profiles/{work['id']}", headers=headers, json={"name": "Office"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Office"

    switched = client.post(f"/api/anti/profiles/{work['id']}/switch", headers=headers)
    assert switched.status_code == 200 and switched.json()["active"] == work["id"]
    assert client.post("/api/anti/profiles/default/switch", headers=headers).json()["active"] == "default"

    # Capture host credentials into isolated profile
    src_cli = fake_home / ".gemini" / "antigravity-cli"
    src_cli.mkdir(parents=True)
    (src_cli / "antigravity-oauth-token").write_text('{"token":{"access_token":"tok"}}', encoding="utf-8")
    captured = client.post("/api/anti/profiles/capture", headers=headers, json={"name": "Cloned"})
    assert captured.status_code == 200
    assert (tmp_path / "agy-profiles" / captured.json()["id"] / "home" / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_file()

    assert client.delete(f"/api/anti/profiles/{captured.json()['id']}", headers=headers).status_code == 204


def test_delete_profile_preserves_usage_ledger_and_clears_quota_state(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(anti_engine, "project", lambda name: (tmp_path, tmp_path / "artifacts"))

    db_path = tmp_path / "anti_sessions.sqlite3"
    sessions_svc = anti_engine.AntiSessions(db_path, agy_runtime.AgyRuntimeManager())
    monkeypatch.setattr(anti, "_get_sessions", lambda: sessions_svc)

    client = make_client(monkeypatch)
    headers = {"X-GA-Hub-Action": "manage-agy-profiles"}
    prof = client.post("/api/anti/profiles", headers=headers, json={"name": "Temp"}).json()
    pid = prof["id"]

    sessions_svc.ledger.record_run(
        "run-del-keep",
        model="gemini-helium-high",
        status="success",
        profile_id=pid,
        input_tokens=100_000,
        output_tokens=1_000,
        model_calls=2,
        estimated_cost_usd=0.1575,
        cooldown_seconds=300,
    )
    assert pid in sessions_svc.ledger.active_cooldown_by_profile()
    assert sessions_svc.ledger.stats(window_hours=24, profile_id=pid)["total_runs"] == 1

    assert client.delete(f"/api/anti/profiles/{pid}", headers=headers).status_code == 204
    assert pid not in sessions_svc.ledger.active_cooldown_by_profile()
    stats = sessions_svc.ledger.stats(window_hours=24, profile_id=pid)
    assert stats["total_runs"] == 1
    assert stats["estimated_cost_usd"] == pytest.approx(0.1575)
    assert len(stats["by_model"]) == 1
    assert stats["by_model"][0]["model"] == "gemini-helium"

    # Second profile + all_profiles=true aggregates across active and deleted profiles
    sessions_svc.ledger.record_run(
        "run-other-profile",
        model="gemini-4-neon-high",
        status="success",
        profile_id="other-profile",
        input_tokens=200_000,
        output_tokens=2_000,
        model_calls=1,
        estimated_cost_usd=0.63,
    )
    all_stats = client.get("/api/anti/stats?today=true&all_profiles=true").json()
    assert all_stats["total_runs"] == 2
    assert all_stats["estimated_cost_usd"] == pytest.approx(0.7875)
    assert {m["model"] for m in all_stats["by_model"]} == {"gemini-helium", "gemini-4-neon"}

    all_window0 = client.get("/api/anti/stats?window_hours=0&all_profiles=true").json()
    assert all_window0["total_runs"] == 2
    assert all_window0["estimated_cost_usd"] == pytest.approx(0.7875)



def test_windows_proxy_env_injection(tmp_path, monkeypatch):
    import winreg

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(agy_profile._paths, "_config_cache", None)

    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    reg_values = {"AutoConfigURL": None, "ProxyEnable": 1, "ProxyServer": "127.0.0.1:7890"}
    monkeypatch.setattr(winreg, "OpenKey", lambda *a: FakeKey())
    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name: (reg_values[name], 1))
    monkeypatch.setattr(agy_profile.os, "name", "nt")

    env = agy_profile.system_proxy_env({"PATH": ""})
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"


def test_direct_usage_probe_and_builtin_sqlite_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    client = make_client(monkeypatch)

    # Mock CloudCode probe directly without external AntiCLI
    monkeypatch.setattr(
        agy_usage,
        "probe_account_usage",
        lambda pid: {
            "state": "authenticated",
            "rows": [
                {"model": "Gemini", "limit": "Weekly Limit Remaining", "remaining_pct": 72.0, "resets_at": "2026-11-25T08:00:00Z"}
            ],
        },
    )
    usage = client.post("/api/anti/account-usage", headers={"X-GA-Hub-Action": "check-anti-usage"})
    assert usage.status_code == 200 and usage.json()["rows"][0]["remaining_pct"] == 72.0

    ledger = agy_usage.AgyLedger()
    ledger.record_run("r1", "gemini-4-hydrogen-high", "rate_limited", input_tokens=1000, output_tokens=500, cache_read_tokens=200, cooldown_seconds=30)
    pools = client.get("/api/anti/quota").json()
    g4 = next(p for p in pools if p["model_group"] == "gemini-4")
    assert g4["status"] == "cooling_down" and g4["cooldown_remaining_seconds"] > 0

    assert client.post("/api/anti/breaker/reset", json={"model_group": "gemini-4"}, headers={"X-GA-Hub-Action": "manage-anti-gateway"}).status_code == 204
    stats = client.get("/api/anti/stats?window_hours=24").json()
    assert stats["total_runs"] == 1 and stats["total_tokens"] == 1500


@pytest.fixture(autouse=True)
def _stub_ready_agy_proxy(monkeypatch):
    """Default proxy pre-flight check to ready so fake-agy unit tests focus on runtime behavior."""
    ready = {
        "ok": True,
        "mode": "system",
        "source": "test_fixture",
        "display": "http://127.0.0.1:7890",
        "message": "proxy ready in fixture",
        "proxies": {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
    }
    monkeypatch.setattr(agy_profile, "agy_proxy_status", lambda **kw: dict(ready))
    monkeypatch.setattr(agy_profile, "require_agy_proxy", lambda **kw: dict(ready))


def test_ledger_profile_isolation_migration_and_safety_guard(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(anti_engine, "project", lambda name: (tmp_path, tmp_path / "artifacts"))

    # Legacy DB without profile_id columns must migrate cleanly under 'default'.
    db = tmp_path / "anti_sessions.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE usage_ledger (
                run_id TEXT PRIMARY KEY, model TEXT NOT NULL, model_group TEXT NOT NULL,
                status TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                thinking_tokens INTEGER NOT NULL DEFAULT 0, estimated_cost_usd REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE quota_state (
                model_group TEXT PRIMARY KEY, cooldown_until TEXT,
                calibrated_remaining_pct REAL, calibrated_at TEXT, calibrated_note TEXT
            );
            INSERT INTO usage_ledger VALUES ('old', 'gemini-4-hydrogen-high', 'gemini-4', 'success', 400, 100, 0, 0, 0.01, '2026-11-21T00:00:00+00:00');
            INSERT INTO quota_state VALUES ('gemini-4', NULL, 77.0, '2026-11-21T00:00:00+00:00', 'legacy');
        """)

    ledger = agy_usage.AgyLedger(db)
    migrated = next(p for p in ledger.quota_pools(profile_id="default") if p["model_group"] == "gemini-4")
    assert migrated["status"] == "normal"

    # Cooling down default profile isolates and does NOT leak to work profile.
    work = agy_profile.add("Work")
    ledger.record_run("r_def", "gemini-4-hydrogen-high", "rate_limited", profile_id="default", input_tokens=500, cooldown_seconds=120)
    ok_def, reason_def = ledger.check_run_allowed("gemini-4-hydrogen-high", profile_id="default")
    ok_work, _ = ledger.check_run_allowed("gemini-4-hydrogen-high", profile_id=work.id)
    assert ok_def is False and "冷却期" in (reason_def or "")
    assert ok_work is True

    client = make_client(monkeypatch)
    headers = {"X-GA-Hub-Action": "manage-agy-profiles"}
    client.post(f"/api/anti/profiles/{work.id}/switch", headers=headers)
    work_stats = client.get("/api/anti/stats?window_hours=24").json()
    assert work_stats["total_runs"] == 0


def test_sync_user_customizations_preserves_isolated_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    fake_home = tmp_path / "host_home"
    (fake_home / ".gemini").mkdir(parents=True)
    (fake_home / ".gemini" / "AGENTS.md").write_text("host rules", encoding="utf-8")
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: fake_home))

    prof = agy_profile.add("Isolated")
    agy_profile.prepare_profile(prof.id)
    dst = agy_profile.profile_gemini_dir(prof.id) / "AGENTS.md"
    assert dst.read_text(encoding="utf-8") == "host rules"

    dst.write_text("custom isolated rules", encoding="utf-8")
    agy_profile.prepare_profile(prof.id)
    assert dst.read_text(encoding="utf-8") == "custom isolated rules"

    agy_profile.ensure_workspace_ready()
    ws_agents = agy_profile.workspace_gemini_dir() / "AGENTS.md"
    assert ws_agents.read_text(encoding="utf-8") == "host rules"
    ws_agents.write_text("custom workspace rules", encoding="utf-8")
    agy_profile.ensure_workspace_ready()
    assert ws_agents.read_text(encoding="utf-8") == "custom workspace rules"


def test_worker_holds_profile_lock_until_child_exits(tmp_path, monkeypatch):
    from threading import Event

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    profile = agy_profile.add("Isolated")
    exited, released = Event(), Event()
    release = agy_profile.release_profile_lock

    def release_and_signal(profile_id):
        release(profile_id)
        released.set()

    monkeypatch.setattr(agy_profile, "release_profile_lock", release_and_signal)
    monkeypatch.setattr(agy_runtime.child_job, "terminate_tree", lambda pid: False)
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)
    worker = agy_runtime.AgySessionWorker(
        profile_id=profile.id, session_id="s1", workspace=tmp_path,
        executable="agy", version=None,
    )
    agy_profile.claim_profile_lock(profile.id)
    worker._profile_lock_held = True
    worker.proc = SimpleNamespace(
        pid=123, stdin=None, stdout=None,
        poll=lambda: 0 if exited.is_set() else None,
        wait=exited.wait,
    )
    temp_dir = worker.temp_dir = agy_profile.make_runtime_temp_dir(profile.id)
    try:
        worker.close()
        assert not released.is_set()
        assert temp_dir.is_dir()
    finally:
        exited.set()
    assert released.wait(3)
    assert not temp_dir.exists()


def test_idle_session_reaper_closes_stale_workers(tmp_path, monkeypatch):
    import time as pytime

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0.05, reaper_interval=0.02)
    try:
        worker = mgr.get_worker("db", "default", "s1", tmp_path)
        worker.last_used = pytime.monotonic() - 1.0
        assert mgr.reap_idle_workers() == 1
        assert worker._closed is True
        assert mgr.session_connected("db", "s1") is False
    finally:
        mgr.shutdown()


@pytest.mark.parametrize("operation", ["stop", "restart"])
def test_worker_drain_allows_manager_reads_but_rejects_new_work(tmp_path, monkeypatch, operation):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout="1.2.3", stderr="",
    ))
    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    monkeypatch.setattr(mgr, "status", lambda **kw: None)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "session", tmp_path)
    mgr.register_turn(db, "queued", worker)
    with pytest.raises(agy_profile.AgyProfileError) as busy:
        getattr(mgr, operation)()
    assert busy.value.status == 409
    mgr.unregister_turn(db, "queued")

    entered = threading.Event()
    release = threading.Event()
    original_close = worker.close

    def slow_close():
        entered.set()
        assert release.wait(5)
        original_close()

    def check_concurrent_calls():
        assert not mgr.session_connected(str(db), "session")
        with pytest.raises(agy_profile.AgyProfileError) as blocked:
            mgr.get_worker(str(db), "default", "session", tmp_path)
        assert blocked.value.status == 409

    monkeypatch.setattr(worker, "close", slow_close)
    with ThreadPoolExecutor(max_workers=2) as pool:
        draining = pool.submit(getattr(mgr, operation))
        try:
            assert entered.wait(2)
            pool.submit(check_concurrent_calls).result(timeout=2)
        finally:
            release.set()
        draining.result(timeout=5)
    if operation == "restart":
        replacement = mgr.get_worker(str(db), "default", "session", tmp_path)
        assert replacement is not worker
        with pytest.raises(agy_profile.AgyProfileError) as detached:
            mgr.register_turn(db, "old", worker)
        assert detached.value.status == 409
    mgr.shutdown()


@pytest.fixture
def runtime_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.2.3")
    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=60, reaper_interval=3600)
    try:
        yield mgr
    finally:
        mgr.shutdown()


@pytest.mark.parametrize("operation", ["close_session", "replace", "reap", "switch", "clear", "delete", "shutdown"])
def test_slow_worker_close_does_not_hold_manager_lock(runtime_manager, tmp_path, monkeypatch, operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    mgr = runtime_manager
    profile = agy_profile.DEFAULT
    secondary = "secondary"
    monkeypatch.setattr(agy_profile, "snapshot", lambda: (
        profile, [SimpleNamespace(id=profile), SimpleNamespace(id=secondary)],
    ))

    def select(profile_id):
        nonlocal profile
        profile = profile_id

    monkeypatch.setattr(agy_profile, "select", select)
    changed = []
    activated = []
    monkeypatch.setattr(agy_profile, "clear_credentials", lambda pid: changed.append(pid))
    monkeypatch.setattr(agy_profile, "delete", lambda pid: changed.append(pid))
    monkeypatch.setattr(agy_profile, "sync_workspace_credentials_to_vault", lambda pid: None)
    monkeypatch.setattr(agy_profile, "activate_profile_in_workspace", lambda pid: activated.append(pid))
    db = str(tmp_path / "sessions.db")
    worker_profile = secondary if operation in {"clear", "delete"} else profile
    worker = mgr.get_worker(db, worker_profile, "same", tmp_path)
    new_workspace = tmp_path / "new"
    started, release = Event(), Event()
    close = worker.close

    def slow_close():
        started.set()
        assert release.wait(5)
        close()

    def probe():
        assert mgr.panel_status().active_count == 0
        assert not mgr.session_connected(db, "same")
        assert not changed
        assert not activated
        with pytest.raises(agy_profile.AgyProfileError) as blocked:
            mgr.get_worker(db, profile if operation == "switch" else worker_profile, "same", tmp_path)
        assert blocked.value.status == 409
        if operation == "shutdown" or operation == "switch":
            with pytest.raises(agy_profile.AgyProfileError) as blocked:
                mgr.get_worker(db, profile, "unrelated", tmp_path)
            assert blocked.value.status == 409
        else:
            if operation in {"clear", "delete"}:
                with pytest.raises(agy_profile.AgyProfileError) as blocked:
                    mgr.get_worker(db, worker_profile, "other-session", tmp_path)
                assert blocked.value.status == 409
            assert mgr.get_worker(db, profile, "unrelated", tmp_path) is not worker

    monkeypatch.setattr(worker, "close", slow_close)
    operations = {
        "close_session": lambda: mgr.close_session(db, "same"),
        "replace": lambda: mgr.get_worker(db, worker_profile, "same", new_workspace),
        "reap": lambda: mgr.reap_idle_workers(now=worker.last_used + 61),
        "switch": lambda: mgr.switch_profile(secondary),
        "clear": lambda: mgr.clear_profile_credentials(worker_profile),
        "delete": lambda: mgr.delete_profile(worker_profile),
        "shutdown": mgr.shutdown,
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        closing = pool.submit(operations[operation])
        try:
            assert started.wait(2)
            pool.submit(probe).result(timeout=2)
        finally:
            release.set()
        result = closing.result(timeout=5)

    with pytest.raises(agy_profile.AgyProfileError) as retired:
        worker.ensure_started(resume_conversation=None, add_dirs=[])
    assert retired.value.status == 409
    if operation in {"clear", "delete"}:
        assert changed == [worker_profile]
    if operation == "switch":
        assert activated == [secondary]
    if operation not in {"delete", "shutdown"}:
        replacement = mgr.get_worker(db, profile, "same", new_workspace)
        assert replacement is not worker
        if operation == "replace":
            assert result is replacement


def test_detached_session_stays_reserved_until_child_actually_exits(runtime_manager, tmp_path, monkeypatch):
    from threading import Event

    mgr = runtime_manager
    profile = agy_profile.DEFAULT
    worker = mgr.get_worker("db", profile, "same", tmp_path)
    allow_exit = Event()
    cleaned = Event()

    class SlowProcess:
        pid = 123
        stdin = stdout = None

        def poll(self):
            return 0 if allow_exit.is_set() else None

        def wait(self):
            return 0 if allow_exit.wait(5) else pytest.fail("fake child did not exit")

    worker.proc = SlowProcess()
    monkeypatch.setattr(agy_runtime.child_job, "terminate_tree", lambda pid: None)
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)
    original_waiter = agy_runtime.threading.Thread

    def capture_waiter(*args, **kwargs):
        if kwargs.get("name") == "agy-acp-exit":
            target = kwargs["target"]

            def notify():
                try:
                    target()
                finally:
                    cleaned.set()

            kwargs["target"] = notify
        return original_waiter(*args, **kwargs)

    monkeypatch.setattr(agy_runtime.threading, "Thread", capture_waiter)
    try:
        mgr.close_session("db", "same")
        assert worker.exit_pending()
        assert mgr.get_worker("db", profile, "unrelated", tmp_path) is not worker
        with pytest.raises(agy_profile.AgyProfileError) as blocked:
            mgr.get_worker("db", profile, "same", tmp_path)
        assert blocked.value.status == 409
    finally:
        allow_exit.set()
        assert cleaned.wait(2)
    assert mgr.get_worker("db", profile, "same", tmp_path) is not worker


def test_models_endpoint_works_even_when_runtime_manually_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    mgr = agy_runtime.AgyRuntimeManager()
    monkeypatch.setattr(
        mgr,
        "_fetch_acp_models",
        lambda pid: [{"id": "gemini-4-hydrogen-high", "display_name": "Gemini 4 Hydrogen (High)"}],
    )
    monkeypatch.setattr(anti, "daemon", mgr)
    monkeypatch.setattr(anti, "AntiSessions", lambda: anti_engine.AntiSessions(tmp_path / "anti.sqlite", mgr))
    app = FastAPI()
    app.include_router(anti.router)
    client = TestClient(app)
    assert client.post("/api/anti/stop", headers={"X-GA-Hub-Action": "stop-anti"}).json()["state"] == "stopped"
    res = client.get("/api/anti/models")
    assert res.status_code == 200
    assert res.json()["items"][0]["id"] == "gemini-4-hydrogen-high"


def test_clean_agy_env_sets_workspace_and_vault_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_profile, "_read_windows_keyring_safely", lambda: None)

    default_env = agy_profile.clean_agy_env("default", {"PATH": "C:/bin", "WSL_INTEROP": "1", "ANTIGRAVITY_AGENT": "1"})
    assert default_env["AGY_ACP_FORCE_FILE_STORAGE"] == "1"
    assert default_env["GEMINI_HOME"] == str(tmp_path / "agy-profiles" / "workspace" / "home" / ".gemini")
    assert "WSL_INTEROP" not in default_env
    assert "ANTIGRAVITY_AGENT" not in default_env

    vault_env = agy_profile.clean_agy_env("default", {"PATH": "C:/bin"}, vault_only=True)
    assert vault_env["GEMINI_HOME"] == str(tmp_path / "agy-profiles" / "default" / "home" / ".gemini")


def test_isolated_profile_lock_and_clear_credentials_temp_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    p = agy_profile.add("isolated-work")
    temp_dir = agy_profile.make_runtime_temp_dir(p.id)
    (temp_dir / "unpack.tmp").write_text("junk", encoding="utf-8")
    cred_dir = agy_profile.profile_app_data_dir(p.id)
    cred_dir.mkdir(parents=True, exist_ok=True)
    (cred_dir / "antigravity-oauth-token").write_text("tok", encoding="utf-8")

    # Simulate an active external live PID holding the isolated profile lock
    lock_file = agy_profile._profile_lock_file(p.id)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text('{"pid": 999999}', encoding="utf-8")
    monkeypatch.setattr(agy_profile, "_is_pid_alive", lambda pid: pid == 999999)
    with pytest.raises(agy_profile.AgyProfileError) as blocked:
        agy_profile.claim_profile_lock(p.id)
    assert blocked.value.status == 409
    with pytest.raises(agy_profile.AgyProfileError):
        agy_profile.clear_credentials(p.id)

    # Once the external PID exits, claiming/clearing works and removes temp artifacts
    monkeypatch.setattr(agy_profile, "_is_pid_alive", lambda pid: False)
    agy_profile.claim_profile_lock(p.id)
    assert lock_file.is_file()
    agy_profile.release_profile_lock(p.id)
    res = agy_profile.clear_credentials(p.id)
    assert res["has_credentials"] is False
    assert not temp_dir.exists()
    assert not lock_file.exists()


def test_isolated_profile_lock_contention_between_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    profile = agy_profile.add("isolated-contention")
    child_code = """
import sys
from pathlib import Path
from server.services import agy_profile as p
p._paths.ADMIN_DATA = Path(sys.argv[1])
try:
    p.claim_profile_lock(sys.argv[2])
except p.AgyProfileError as exc:
    print(exc.status, flush=True)
    sys.exit(0)
print('acquired', flush=True)
sys.stdin.readline()
p.release_profile_lock(sys.argv[2])
"""
    cmd = [sys.executable, "-c", child_code, str(tmp_path), profile.id]
    child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "acquired"
        # Remove only the test's compatibility marker: the kernel alone must
        # still reject both a new process and a conflicting profile mutation.
        agy_profile._profile_lock_file(profile.id).unlink()
        peer = subprocess.run(cmd, input="stop\n", capture_output=True, text=True, timeout=10, check=True)
        assert peer.stdout.strip() == "409"
        with pytest.raises(agy_profile.AgyProfileError) as blocked:
            agy_profile.clear_credentials(profile.id)
        assert blocked.value.status == 409
    finally:
        if child.poll() is None:
            child.terminate()
        child.communicate(timeout=10)
    # Process termination must release the OS lock even without Python cleanup.
    with agy_profile.profile_lock(profile.id):
        with agy_profile.profile_lock(profile.id):
            pass
        peer = subprocess.run(cmd, input="stop\n", capture_output=True, text=True, timeout=10, check=True)
        assert peer.stdout.strip() == "409"
    peer = subprocess.run(cmd, input="stop\n", capture_output=True, text=True, timeout=10, check=True)
    assert peer.stdout.strip() == "acquired"


def test_active_cooldown_by_profile_exposed_in_profiles_endpoint(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.routes import anti as anti_routes
    from server.services.agy_usage import AgyLedger

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(anti_routes, "agy_profile", agy_profile)
    p = agy_profile.add("cooldown-acc")
    ledger = AgyLedger(db=tmp_path / "anti_sessions.sqlite3")
    ledger.record_run("r1", "gemini-4-hydrogen-high", "rate_limited", profile_id=p.id, cooldown_seconds=90)

    cooldowns = ledger.active_cooldown_by_profile()
    assert 1 <= cooldowns[p.id] <= 90

    monkeypatch.setattr(anti_routes, "AntiSessions", lambda: type("S", (), {"ledger": ledger})())
    monkeypatch.setattr(anti_routes.daemon, "active_login_profile", lambda: None)
    app = FastAPI()
    app.include_router(anti_routes.router)
    with TestClient(app) as client:
        resp = client.get("/api/anti/profiles")
        assert resp.status_code == 200
        rows = {row["id"]: row for row in resp.json()["profiles"]}
        assert rows[p.id]["cooldown_seconds"] >= 1
        assert "cooldown_seconds" not in rows["default"]


@pytest.mark.parametrize("active", [False, True])
def test_session_worker_records_each_available_commands_snapshot_once(tmp_path, active):
    runtime = agy_runtime.AgyRuntimeManager()
    captured = []

    def on_commands(cmds):
        captured.append(cmds)
        runtime._record_commands("default", cmds)

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-cmd",
        workspace=tmp_path,
        executable="agy",
        version=None,
        on_commands=on_commands,
    )
    if active:
        worker.active_turn = SimpleNamespace(
            touch=lambda: None,
            read_repair=SimpleNamespace(track_update=lambda update: update),
            normalizer=agy_runtime.SessionUpdateNormalizer(),
            on_event=lambda event: None,
        )

    def publish(items):
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "available_commands_update",
                "availableCommands": items,
            }
        })

    fallback = runtime.commands("default")
    assert fallback
    items = [
        {"name": "compact", "description": "Compact context"},
        {"name": "workflow-x", "description": "Run custom workflow"},
    ]
    publish(items)
    assert captured == [items]
    assert runtime.commands("default") == items

    publish(None)  # Ignore a malformed update, not an explicit empty snapshot.
    assert captured == [items]
    assert runtime.commands("default") == items

    publish([])
    assert captured == [items, []]
    assert runtime.commands("default") == []
    assert runtime.commands("other-profile") == fallback


def test_code_login_expiration_explicit_cancel_and_reaper_restart(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: sys.executable)

    # 1. Explicit cancel route terminates active code login and clears login_profile.
    mgr = agy_runtime.AgyRuntimeManager()
    monkeypatch.setattr(anti, "daemon", mgr)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; print('https://accounts.google.com/o/oauth2/auth', flush=True); time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    try:
        agy_profile.claim_profile_lock("default")
        flow = agy_profile.CodeLoginFlow(flow_id="flow-cancel", profile_id="default", process=proc)
        mgr._watch_login_process("default", proc, flow)
        mgr._code_login = flow
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and flow.public_state()["phase"] != "waiting_code":
            time.sleep(0.05)
        assert mgr.active_login_profile() == "default"

        app = FastAPI()
        app.include_router(anti.router)
        client = TestClient(app)
        resp = client.post(
            "/api/anti/profiles/login/cancel/flow-cancel",
            headers={"X-GA-Hub-Action": "manage-agy-profiles"},
        )
        assert resp.status_code == 200
        assert resp.json()["phase"] == "cancelled"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (tmp_path / "agy-profiles" / "default" / ".profile.lock").exists():
            time.sleep(0.05)
        assert mgr.active_login_profile() is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # 2. Expired code login self-cancels via watchdog and releases profile lock without polling.
    proc2 = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    try:
        agy_profile.claim_profile_lock("default")
        expired_flow = agy_profile.CodeLoginFlow(
            flow_id="flow-exp",
            profile_id="default",
            process=proc2,
            expires_at=time.monotonic() + 0.15,
        )
        mgr._watch_login_process("default", proc2, expired_flow)
        mgr._code_login = expired_flow
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and expired_flow.phase not in ("cancelled", "failed"):
            time.sleep(0.05)
        assert expired_flow.public_state()["phase"] == "cancelled"
        assert mgr.active_login_profile() is None
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=5)

    # 3. restart() after shutdown() clears _shutdown_event so _ensure_reaper_locked resumes.
    mgr.shutdown()
    assert mgr._shutdown_event.is_set()
    mgr.restart()
    assert not mgr._shutdown_event.is_set()


def test_cancel_during_pending_permission_replies_cancelled_outcome(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    sent_frames: list[dict] = []
    sent_lock = threading.Lock()
    prompt_seen = threading.Event()
    perm_replied = threading.Event()
    finish_prompt = threading.Event()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-perm-cancel",
        workspace=tmp_path,
        executable="agy",
        version=None,
    )
    worker.acp_session_id = "acp-s1"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-s1"}
    worker.proc = SimpleNamespace(pid=999, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-s1")

    def fake_send_frame(frame):
        with sent_lock:
            sent_frames.append(frame)
        method = frame.get("method")
        if method == "session/prompt":
            prompt_seen.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()
        elif "result" in frame and "outcome" in frame["result"]:
            perm_replied.set()
        elif method == "session/cancel":
            finish_prompt.set()

    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)

    box: dict = {}

    def run_worker():
        box["result"] = worker.run_turn(
            run_id="r-perm",
            prompt_text="edit file",
            model="gemini-4-hydrogen-high",
            effort="high",
            mode="accept-edits",
            permission_mode="approval-required",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda evt: None,
        )

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    try:
        assert prompt_seen.wait(2.0)
        perm_thread = threading.Thread(
            target=worker._handle_incoming_request,
            args=(
                77,
                "session/request_permission",
                {
                    "toolCall": {"toolCallId": "tc1", "kind": "edit", "title": "Edit note", "locations": [{"path": "a.txt"}]},
                    "options": [
                        {"optionId": "allow_1", "kind": "allow_once", "name": "Allow"},
                        {"optionId": "reject_1", "kind": "reject_once", "name": "Reject"},
                    ],
                },
            ),
            daemon=True,
        )
        perm_thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (worker.active_turn is None or worker.active_turn.current_approval() is None):
            time.sleep(0.01)
        assert worker.active_turn is not None and worker.active_turn.current_approval() is not None

        worker.cancel_turn()
        assert perm_replied.wait(2.0)
        assert finish_prompt.wait(2.0)
        # Complete the prompt RPC after cancel arrives.
        with worker._rpc_lock:
            for req_id, (ev, rpc_box, *_rest) in list(worker._pending_rpcs.items()):
                rpc_box["result"] = {"stopReason": "cancelled"}
                ev.set()
                worker._pending_rpcs.pop(req_id, None)
        if worker.active_turn is not None:
            worker.active_turn.wake_event.set()
        thread.join(timeout=3.0)
        perm_thread.join(timeout=2.0)
    finally:
        worker.close(force=True)

    assert box["result"]["status"] == "cancelled"
    perm_reply = next(f for f in sent_frames if f.get("id") == 77)
    assert perm_reply["result"] == {"outcome": {"outcome": "cancelled"}}
    assert any(f.get("method") == "session/cancel" for f in sent_frames)


def test_soft_cancel_grace_timeout_auto_retires_dirty_worker(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "CANCEL_GRACE_TIMEOUT", 0.12)
    monkeypatch.setattr(agy_runtime.child_job, "terminate_tree", lambda pid: False)
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-grace", tmp_path)
    worker.acp_session_id = "acp-grace"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-grace"}
    exited = threading.Event()
    worker.proc = SimpleNamespace(
        pid=5151, stdin=None, stdout=None,
        poll=lambda: 0 if exited.is_set() else None,
        wait=exited.wait,
    )
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-grace")
    prompt_sent = threading.Event()
    closed_calls: list[bool] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    orig_close = worker.close

    def tracked_close(*, force=False):
        closed_calls.append(force)
        exited.set()
        return orig_close(force=force)

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    monkeypatch.setattr(worker, "close", tracked_close)

    box: dict = {}
    mgr.register_turn(db, "r-grace", worker)
    thread = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-grace", prompt_text="hang", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    try:
        thread.start()
        assert prompt_sent.wait(2.0)
        assert mgr.cancel_turn(db, "r-grace") is True
        thread.join(timeout=3.0)
        assert not thread.is_alive()
    finally:
        exited.set()
        mgr.unregister_turn(db, "r-grace")

    assert box["result"]["status"] == "cancelled"
    assert worker._dirty is True
    assert True in closed_calls
    replacement = mgr.get_worker(str(db), "default", "s-grace", tmp_path)
    assert replacement is not worker
    mgr.shutdown()


def test_get_worker_waits_for_retiring_session_before_raising_409(tmp_path, monkeypatch):
    import threading
    import time

    assert agy_runtime.CANCEL_GRACE_TIMEOUT <= 2.5

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    old_worker = mgr.get_worker(str(db), "default", "s-retire-wait", tmp_path)
    key = (str(db), "default", "s-retire-wait")
    closed_ev = threading.Event()
    with mgr._lock:
        mgr._workers.pop(key, None)
        old_worker._retired = True
        old_worker._dirty = True
        mgr._retiring[key] = (old_worker, closed_ev)

    def _finish_retire():
        time.sleep(0.06)
        closed_ev.set()

    threading.Thread(target=_finish_retire, daemon=True).start()
    replacement = mgr.get_worker(str(db), "default", "s-retire-wait", tmp_path)
    assert replacement is not old_worker

    # If retiring genuinely hangs beyond _retire_wait_timeout, 409 is still raised.
    mgr._retire_wait_timeout = 0.05
    stuck_closed = threading.Event()
    with mgr._lock:
        mgr._workers.pop(key, None)
        replacement._retired = True
        replacement._dirty = True
        mgr._retiring[key] = (replacement, stuck_closed)
    with pytest.raises(agy_profile.AgyProfileError) as exc_info:
        mgr.get_worker(str(db), "default", "s-retire-wait", tmp_path)
    assert exc_info.value.status == 409
    stuck_closed.set()
    mgr.shutdown()


def test_cancel_turn_aborts_hung_handshake_without_deadlock(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: sys.executable)
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_profile, "acp_spawn_command", lambda exe, pid, **kw: [exe, "-u", "-c", "import sys; sys.stdin.read()"])
    monkeypatch.setattr(agy_profile, "clean_agy_env", lambda pid, **kw: None)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-init-hang", tmp_path)
    mgr.register_turn(db, "r-init", worker)

    box: dict = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-init", prompt_text="hello", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    try:
        thread.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and worker.proc is None:
            time.sleep(0.02)
        assert worker.proc is not None

        t0 = time.monotonic()
        assert mgr.cancel_turn(db, "r-init") is True
        assert time.monotonic() - t0 < 2.0
        thread.join(timeout=4.0)
        assert not thread.is_alive()
    finally:
        mgr.unregister_turn(db, "r-init")
        mgr.shutdown()

    assert box["result"]["status"] == "cancelled"
    assert mgr.session_connected(str(db), "s-init-hang") is False


def test_inactivity_timeout_retires_worker_and_resets_process(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.12)
    monkeypatch.setattr(agy_runtime.child_job, "terminate_tree", lambda pid: False)
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-inact", tmp_path)
    worker.acp_session_id = "acp-inact"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-inact"}
    worker.proc = SimpleNamespace(pid=6161, stdin=None, stdout=None, poll=lambda: 0)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-inact")
    def fake_send(frame):
        method = frame.get("method")
        if method != "session/prompt" and "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    mgr.register_turn(db, "r-inact", worker)
    try:
        res = worker.run_turn(
            run_id="r-inact", prompt_text="silent", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )
    finally:
        mgr.unregister_turn(db, "r-inact")

    assert res["status"] == "timeout"
    assert "已重置后台进程" in res["error"]
    assert worker._closed is True
    replacement = mgr.get_worker(str(db), "default", "s-inact", tmp_path)
    assert replacement is not worker
    mgr.shutdown()


def test_manager_force_stop_and_restart_override_409(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    monkeypatch.setattr(mgr, "status", lambda **kw: agy_runtime.AntiDaemonStatus(state="ready"))
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-force", tmp_path)
    aborted: list[str] = []
    orig_abort = worker.force_abort
    monkeypatch.setattr(worker, "force_abort", lambda reason="": aborted.append(reason) or orig_abort(reason))
    mgr.register_turn(db, "r-force", worker)

    with pytest.raises(agy_profile.AgyProfileError) as blocked_stop:
        mgr.stop()
    assert blocked_stop.value.status == 409
    with pytest.raises(agy_profile.AgyProfileError) as blocked_restart:
        mgr.restart()
    assert blocked_restart.value.status == 409

    mgr.restart(force=True)
    assert aborted
    assert mgr._stopped_manually is False
    mgr.unregister_turn(db, "r-force")

    worker2 = mgr.get_worker(str(db), "default", "s-force", tmp_path)
    mgr.register_turn(db, "r-force-2", worker2)
    mgr.stop(force=True)
    assert mgr._stopped_manually is True
    mgr.unregister_turn(db, "r-force-2")
    mgr.shutdown()


def test_steer_turn_carries_prompt_across_end_turn_and_rejects_legacy_agy(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"

    # Legacy agy < 1.5.0 must reject steering cleanly with 409.
    legacy = mgr.get_worker(str(db), "default", "s-legacy", tmp_path)
    legacy.acp_session_id = "acp-legacy"
    legacy.version = "1.4.9"
    legacy.init_result = {"agentInfo": {"version": "1.4.9"}}
    legacy.setup_result = {"sessionId": "acp-legacy"}
    legacy.proc = SimpleNamespace(pid=7101, stdin=None, stdout=None, poll=lambda: None)
    legacy.active_turn = agy_runtime._ActiveTurn("r-leg", "plan", "approval-required", tmp_path, [tmp_path], lambda e: None)
    legacy.active_turn.prompt_queued.set()
    with pytest.raises(agy_profile.AgyProfileError) as legacy_err:
        legacy.steer_turn(prompt_text="steer", staged_paths=[], attachments=[], allowed_roots=[tmp_path])
    assert legacy_err.value.status == 409
    legacy.active_turn = None
    legacy.close(force=True)

    # agy >= 1.5.0 keeps turn alive while prompt1 ends with end_turn and prompt2 completes.
    worker = mgr.get_worker(str(db), "default", "s-steer", tmp_path)
    worker.acp_session_id = "acp-steer"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-steer"}
    worker.proc = SimpleNamespace(pid=7102, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-steer")

    prompt_ids: list[int] = []
    prompt1_seen = threading.Event()
    prompt2_seen = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        rid = frame.get("id")
        if method == "session/prompt":
            prompt_ids.append(rid)
            if len(prompt_ids) == 1:
                prompt1_seen.set()
            elif len(prompt_ids) == 2:
                prompt2_seen.set()
        elif rid is not None and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-steer", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-steer", prompt_text="initial prompt", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt1_seen.wait(2.0)
        worker._handle_session_update({"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "阶段输出A"}}})
        steer_res = mgr.steer_turn(db, "r-steer", prompt_text="请补充单测", staged_paths=[], attachments=[], allowed_roots=[tmp_path])
        assert steer_res["steered"] is True
        assert prompt2_seen.wait(2.0)

        # Resolve prompt 1 (superseded) and verify turn keeps waiting for prompt 2.
        with worker._rpc_lock:
            e1 = worker._pending_rpcs.pop(prompt_ids[0], None)
        assert e1 is not None
        e1[1]["result"] = {"stopReason": "end_turn", "usage": {"inputTokens": 40, "outputTokens": 10}}
        e1[0].set()
        if len(e1) > 2 and e1[2] is not None:
            e1[2].set()

        t.join(timeout=0.08)
        assert t.is_alive()

        worker._handle_session_update({"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "最终补充完成"}}})
        with worker._rpc_lock:
            e2 = worker._pending_rpcs.pop(prompt_ids[1], None)
        assert e2 is not None
        e2[1]["result"] = {"stopReason": "end_turn", "usage": {"inputTokens": 60, "outputTokens": 20}}
        e2[0].set()
        if len(e2) > 2 and e2[2] is not None:
            e2[2].set()

        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-steer")

    res = box["result"]
    assert res["status"] == "success"
    assert res["progress_messages"] == ["阶段输出A"]
    assert res["answer"] == "最终补充完成"
    assert res["usage"]["input_tokens"] == 100
    assert res["usage"]["output_tokens"] == 30
    assert res["usage"]["estimated_cost_usd"] == pytest.approx(0.000375)
    assert len(res["usage"]["model_breakdown"]) == 1
    assert any(e.get("step", {}).get("kind") == "user_steer" and e.get("step", {}).get("detail") == "请补充单测" for e in events)
    mgr.shutdown()


def test_inactivity_paused_during_active_tool_and_ignores_metadata(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.12)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.6)
    monkeypatch.setattr(agy_runtime.child_job, "terminate_tree", lambda pid: True)
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-pause", tmp_path)
    worker.acp_session_id = "acp-pause"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-pause"}
    worker.proc = SimpleNamespace(pid=7201, stdin=None, stdout=None, poll=lambda: 0)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-pause")

    prompt_sent = threading.Event()

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-pause", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-pause", prompt_text="long tool", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        # Open long-running tool pauses 0.12s INACTIVITY_TIMEOUT.
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call", "toolCallId": "tool-long", "kind": "execute", "title": "run_command", "status": "in_progress"}
        })
        time.sleep(0.18)
        assert t.is_alive()

        # Completing the tool resumes INACTIVITY_TIMEOUT; metadata update must NOT reset it.
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tool-long", "status": "completed"}
        })
        worker._handle_session_update({"update": {"sessionUpdate": "available_commands_update", "availableCommands": []}})
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-pause")

    assert box["result"]["status"] == "timeout"
    mgr.shutdown()


def test_post_settle_continuation_and_terminal_stream_wait(tmp_path, monkeypatch):
    import base64
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.08)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 0.5)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 0.5)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-post", tmp_path)
    worker.acp_session_id = "acp-post"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-post"}
    worker.proc = SimpleNamespace(pid=7301, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-post")

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-post", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-post", prompt_text="bg work", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        worker._handle_session_update({"update": {"sessionUpdate": "terminal_update", "terminalId": "term-bg", "command": "pytest"}})
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-bg",
                "kind": "execute",
                "title": "run_command",
                "status": "in_progress",
                "rawInput": {"CommandLine": "pytest", "IsDaemon": True},
                "content": [{"type": "terminal", "terminalId": "term-bg"}],
            }
        })
        # Prompt settles on wire while background command is still active.
        with worker._rpc_lock:
            e = worker._pending_rpcs.pop(prompt_req[0], None)
        assert e is not None
        e[1]["result"] = {"stopReason": "end_turn"}
        e[0].set()
        if len(e) > 2 and e[2] is not None:
            e[2].set()

        time.sleep(0.06)
        assert t.is_alive()

        # Late terminal output chunk and post-settle agent wake reply.
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "terminal_output_chunk",
                "terminalId": "term-bg",
                "data": base64.b64encode(b"build ok\n").decode("ascii"),
            }
        })
        worker._handle_session_update({"update": {"sessionUpdate": "terminal_update", "terminalId": "term-bg", "exitStatus": {"exitCode": 0}}})
        worker._handle_session_update({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-bg", "status": "completed"}})
        worker._handle_session_update({"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "后台任务已完成"}}})
        worker._handle_session_update({"update": {"sessionUpdate": "usage_update", "inputTokens": 88, "outputTokens": 19}})

        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-post")

    res = box["result"]
    assert res["status"] == "success"
    assert res["answer"] == "后台任务已完成"
    assert res["usage"]["input_tokens"] == 88
    assert res["usage"]["output_tokens"] == 19
    assert res["usage"]["estimated_cost_usd"] == pytest.approx(0.000275)
    assert len(res["usage"]["model_breakdown"]) == 1
    assert any(e.get("step", {}).get("output") == "build ok\n" for e in events)
    mgr.shutdown()


def test_manager_list_workers_and_supports_steering_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=120)
    assert mgr.status(verify_auth=False).supports_steering is True

    db = tmp_path / "sessions.db"
    w_idle = mgr.get_worker(str(db), "default", "s-idle", tmp_path)
    w_idle.acp_session_id = "acp-idle"
    w_idle.proc = SimpleNamespace(pid=8001, stdin=None, stdout=None, poll=lambda: None)

    w_busy = mgr.get_worker(str(db), "default", "s-busy", tmp_path)
    w_busy.acp_session_id = "acp-busy"
    w_busy.proc = SimpleNamespace(pid=8002, stdin=None, stdout=None, poll=lambda: None)
    w_busy.active_turn = agy_runtime._ActiveTurn("r-busy", "plan", "approval-required", tmp_path, [tmp_path], lambda e: None)

    listed = mgr.list_workers(str(db))
    assert [item["session_id"] for item in listed] == ["s-busy", "s-idle"]
    assert listed[0]["state"] == "running" and listed[0]["pid"] == 8002 and listed[0]["active_run_id"] == "r-busy"
    assert listed[1]["state"] == "idle" and listed[1]["pid"] == 8001 and listed[1]["idle_ttl"] == 120

    w_busy.active_turn = None
    mgr.shutdown()


def test_rejected_model_keeps_acp_worker_alive_and_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-reject", tmp_path)
    close_calls = []

    worker.setup_result = {"models": {"availableModels": [{"modelId": "gemini-4-hydrogen-low"}]}}
    monkeypatch.setattr(worker, "ensure_started", lambda **kwargs: "conv-reject")
    monkeypatch.setattr(worker, "_rpc", lambda method, params, **kwargs: {})
    monkeypatch.setattr(worker, "is_alive", lambda: True)
    monkeypatch.setattr(worker, "close", lambda **kwargs: close_calls.append(kwargs))

    try:
        res1 = worker.run_turn(
            run_id="r-rej-catalog",
            prompt_text="hello",
            model="nonexistent-model",
            effort="high",
            mode="plan",
            permission_mode="approval-required",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda e: None,
            allow_auto_fallback=False,
        )
        assert res1["status"] == "rejected"
        assert worker._dirty is False
        assert worker._closed is False
        assert worker.active_turn is None
        assert close_calls == []

        def fail_set_model(method, params, **kwargs):
            if method == "session/set_model":
                raise agy_profile.AgyProfileError(400, "model rejected by runtime")
            return {}

        monkeypatch.setattr(worker, "_rpc", fail_set_model)
        res2 = worker.run_turn(
            run_id="r-rej-rpc",
            prompt_text="hello",
            model="gemini-4-hydrogen-low",
            effort="low",
            mode="plan",
            permission_mode="approval-required",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda e: None,
            allow_auto_fallback=False,
        )
        assert res2["status"] == "rejected"
        assert worker._dirty is False
        assert worker._closed is False
        assert worker.active_turn is None
        assert close_calls == []
    finally:
        mgr.shutdown()


def test_switch_profile_decoupled_from_active_turns_and_grant_controls(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_profile, "has_local_credentials", lambda pid: True)

    secondary = agy_profile.add("备用账号")
    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"

    w_busy = mgr.get_worker(str(db), "default", "s-busy", tmp_path)
    w_busy.proc = SimpleNamespace(pid=9101, poll=lambda: None, stdin=None, stdout=None)
    w_busy.active_turn = SimpleNamespace(run_id="r-busy")
    w_busy.grants.allow_all_kinds.update({"read", "edit"})
    mgr.register_turn(db, "r-busy", w_busy)

    w_idle = mgr.get_worker(str(db), "default", "s-idle", tmp_path)
    idle_closed = []
    monkeypatch.setattr(w_idle, "close", lambda **kwargs: idle_closed.append(kwargs))

    try:
        assert mgr.session_grants(str(db), "s-busy") == ["edit", "read"]

        # Account switch is safely blocked with 409 while a turn is running in the shared workspace.
        with pytest.raises(agy_profile.AgyProfileError) as busy_err:
            mgr.switch_profile(secondary.id)
        assert busy_err.value.status == 409
        assert agy_profile.snapshot()[0] == "default"

        # Once active turn ends, switch succeeds, closes idle workers, activates workspace, and preserves grants!
        mgr.unregister_turn(db, "r-busy")
        w_busy.active_turn = None
        w_busy.proc = None
        busy_closed = []
        monkeypatch.setattr(w_busy, "close", lambda **kwargs: busy_closed.append(kwargs))

        mgr.switch_profile(secondary.id)
        assert agy_profile.snapshot()[0] == secondary.id
        assert agy_profile.active_workspace_profile() == secondary.id
        assert len(idle_closed) == 1 and len(busy_closed) == 1
        assert mgr.session_grants(str(db), "s-busy") == ["edit", "read"]

        with mgr.submission() as active_pid:
            assert active_pid == secondary.id

        assert mgr.clear_session_grants(str(db), "s-busy", kind="read") == ["edit"]
        assert mgr.session_grants(str(db), "s-busy") == ["edit"]
        assert mgr.clear_session_grants(str(db), "s-busy") == []
        assert mgr.session_grants(str(db), "s-busy") == []
    finally:
        mgr.unregister_turn(db, "r-busy")
        w_busy.active_turn = None
        w_busy.proc = None
        mgr.shutdown()


def test_orchestrator_neon_switches_without_spurious_thought_level_notice(tmp_path, monkeypatch):
    import threading
    from server.services import agy_models

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    agy_models.reset_cache()
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.16")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-orch", tmp_path)
    worker.init_result = {"agentCapabilities": {"promptCapabilities": {}}}
    worker.setup_result = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "type": "select",
                "currentValue": "gemini-4-neon",
                "options": [
                    {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                    {"value": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
                ],
            },
            {
                "id": "thought_level",
                "category": "thought_level",
                "type": "select",
                "currentValue": "high",
                "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}],
            },
        ],
    }

    rpc_calls = []
    events = []

    def fake_rpc(method, params, **kwargs):
        rpc_calls.append((method, params))
        if method == "session/set_config_option" and params.get("configId") == "model":
            return {
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gemini-pro-orchestrator-neon",
                        "options": [
                            {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                            {"value": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
                        ],
                    }
                ]
            }
        return {}

    def fake_send_frame(frame):
        if frame.get("method") == "session/prompt":
            req_id = frame["id"]
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(req_id, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "ensure_started", lambda **kwargs: "conv-orch")
    monkeypatch.setattr(worker, "_rpc", fake_rpc)
    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)

    try:
        res = worker.run_turn(
            run_id="r-orch",
            prompt_text="run orchestrator",
            model="gemini-pro-orchestrator-neon",
            effort="high",
            mode="accept-edits",
            permission_mode="auto",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=events.append,
        )
    finally:
        mgr.shutdown()

    assert res["status"] == "success"
    assert res["effective_model"] == "gemini-pro-orchestrator-neon"
    assert res["fallback_notice"] is None
    assert not any(
        m == "session/set_config_option" and p.get("configId") == "thought_level"
        for m, p in rpc_calls
    )
    assert not any((e.get("step") or {}).get("tool") == "runtime_notice" for e in events)


def test_auto_fallback_to_default_model_and_local_config_hot_reload(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone
    from server.services import agy_models

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    agy_models.reset_cache()
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.16")

    # Verify 6-hour clock boundary math (00/06/12/18 local clock)
    sample = datetime(2026, 11, 25, 11, 45, 0).astimezone()
    assert agy_models.latest_scheduled_slot(sample).hour == 6
    assert agy_models.next_scheduled_slot(sample).hour == 12
    early = datetime(2026, 11, 25, 4, 15, 0).astimezone()
    assert agy_models.latest_scheduled_slot(early).hour == 0
    assert agy_models.next_scheduled_slot(early).hour == 6

    # Write local config directly and confirm hot-reload without restarting
    agy_models.patch_user_config(
        default_model="gemini-4-hydrogen-high",
        aliases={"old-hybrid": "gemini-4-hydrogen-high"},
        quota_rules=[{"pattern": "custom-hybrid", "group": "claude-3p"}],
        allow_auto_fallback=True,
    )
    assert agy_usage._model_group("custom-hybrid-v2") == "claude-3p"
    raw = json.loads(agy_models.config_path().read_text(encoding="utf-8"))
    assert raw["defaults"]["model"] == "gemini-4-hydrogen-high"

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-fb", tmp_path)
    worker.init_result = {"agentCapabilities": {"promptCapabilities": {}}}
    worker.setup_result = {
        "models": {
            "currentModelId": "gemini-4-hydrogen-high",
            "availableModels": [{"modelId": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"}],
        }
    }

    events = []
    rpc_models = []

    def fake_rpc(method, params, **kwargs):
        if method == "session/set_model":
            rpc_models.append(params.get("modelId"))
        return {}

    def fake_send_frame(frame):
        if frame.get("method") == "session/prompt":
            req_id = frame["id"]
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(req_id, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "ensure_started", lambda **kwargs: "conv-fb")
    monkeypatch.setattr(worker, "_rpc", fake_rpc)
    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)

    try:
        res = worker.run_turn(
            run_id="r-fb",
            prompt_text="run fallback",
            model="retired-model-x",
            effort="high",
            mode="plan",
            permission_mode="approval-required",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=events.append,
        )
    finally:
        mgr.shutdown()

    assert res["status"] == "success"
    assert res["effective_model"] == "gemini-4-hydrogen-high"
    assert rpc_models == ["gemini-4-hydrogen-high"]
    assert res["fallback_notice"] and "retired-model-x" in res["fallback_notice"] and "gemini-4-hydrogen-high" in res["fallback_notice"]
    assert any(
        (e.get("step") or {}).get("tool") == "runtime_notice" and "gemini-4-hydrogen-high" in ((e.get("step") or {}).get("detail") or "")
        for e in events
    )


def test_models_sync_cloudcode_merge_and_orchestrator_settings_endpoints(tmp_path, monkeypatch):
    import json
    from server.services import agy_models

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    agy_models.reset_cache()
    fake_home = tmp_path / "home"
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(
        agy_runtime.AgyRuntimeManager,
        "_fetch_acp_models",
        lambda self, pid: [
            {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            {"id": "gemini-4-hydrogen-high", "display_name": "Gemini 4 Hydrogen (High)"},
            {"id": "gemini-pro-orchestrator-neon", "display_name": "Orchestrator (Neon)", "is_orchestrator": True},
        ],
    )

    client = make_client(monkeypatch)
    synced = client.post("/api/anti/models/sync")
    assert synced.status_code == 200
    body = synced.json()
    ids = [m["id"] for m in body["items"]]
    assert "gemini-4-neon-high" in ids and "gemini-4-hydrogen-high" in ids and "gemini-pro-orchestrator-neon" in ids
    assert body["synced_at"] and body["next_sync_at"]
    assert agy_models.config_path().is_file()

    cfg_patch = client.patch(
        "/api/anti/models/config",
        json={"schedule_hours": [0, 6, 12, 18], "default_model": "gemini-4-hydrogen-high", "aliases": {"neon": "gemini-4-neon-high"}},
        headers={"X-GA-Hub-Action": "manage-anti-gateway"},
    )
    assert cfg_patch.status_code == 200 and cfg_patch.json()["aliases"] == {"neon": "gemini-4-neon-high"}

    # Preserve unrelated keys in shared workspace settings.json while editing flat orchestrator keys
    alt = agy_profile.add("Second")
    ws_settings = agy_profile.workspace_app_data_dir() / "settings.json"
    ws_settings.parent.mkdir(parents=True, exist_ok=True)
    ws_settings.write_text(json.dumps({"colorScheme": "tokyo night"}), encoding="utf-8")

    headers = {"X-GA-Hub-Action": "manage-agy-profiles"}
    assert client.get("/api/anti/profiles/default/orchestrator").json() == {"profile_id": "default", "planner": None, "executor": None}

    updated = client.patch(
        "/api/anti/profiles/default/orchestrator",
        json={"planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-high"},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json() == {"profile_id": "default", "planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-high"}
    saved_json = json.loads(ws_settings.read_text(encoding="utf-8"))
    assert saved_json["colorScheme"] == "tokyo night"
    assert saved_json["orchestrator"] == {"planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-high"}
    # Orchestrator settings are globally shared across accounts
    assert client.get(f"/api/anti/profiles/{alt.id}/orchestrator").json() == {
        "profile_id": alt.id,
        "planner": "gemini-4-neon-xhigh",
        "executor": "gemini-4-hydrogen-high",
    }

    cleared = client.patch(
        "/api/anti/profiles/default/orchestrator",
        json={"planner": None, "executor": None},
        headers=headers,
    )
    assert cleared.status_code == 200
    cleared_json = json.loads(ws_settings.read_text(encoding="utf-8"))
    assert "orchestrator" not in cleared_json and cleared_json["colorScheme"] == "tokyo night"

    # Models config also persists fixed-2 orchestrator presets & hidden model filters
    preset_patch = client.patch(
        "/api/anti/models/config",
        json={
            "orchestrator_presets": [
                {"id": "preset-1", "name": "  架构主力  ", "planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-medium"},
                {"id": "preset-2", "name": "", "planner": "gemini-4-carbon-high", "executor": "claude-sonnet-5-5-high"},
            ],
            "hidden_models": ["gpt-oss-120b", "gemini-3.8-flash", "gpt-oss-120b"],
        },
        headers={"X-GA-Hub-Action": "manage-anti-gateway"},
    )
    assert preset_patch.status_code == 422  # empty preset name rejected cleanly

    preset_patch_ok = client.patch(
        "/api/anti/models/config",
        json={
            "orchestrator_presets": [
                {"id": "preset-1", "name": "架构主力", "planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-medium"},
                {"id": "preset-2", "name": "稳健备份", "planner": "gemini-4-carbon-high", "executor": "claude-sonnet-5-5-high"},
                {"id": "preset-extra", "name": "忽略第三套", "planner": "gemini-4-argon-high", "executor": "gemini-4-hydrogen-high"},
            ],
            "hidden_models": ["gpt-oss-120b", "gemini-3.8-flash", "gpt-oss-120b"],
        },
        headers={"X-GA-Hub-Action": "manage-anti-gateway"},
    )
    assert preset_patch_ok.status_code == 200
    preset_data = preset_patch_ok.json()
    assert len(preset_data["orchestrator_presets"]) == 2
    assert preset_data["orchestrator_presets"][0] == {
        "id": "preset-1",
        "name": "架构主力",
        "planner": "gemini-4-neon-xhigh",
        "executor": "gemini-4-hydrogen-medium",
    }
    assert preset_data["hidden_models"] == ["gpt-oss-120b", "gemini-3.8-flash"]


def test_ensure_orchestrator_roles_recycles_mismatched_idle_workers_only(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    agy_profile.prepare_workspace("default")
    ws_settings = agy_profile.workspace_app_data_dir() / "settings.json"
    ws_settings.write_text(json.dumps({"orchestrator": {"planner": "gemini-4-carbon-high", "executor": "gemini-4-hydrogen-high"}}), encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    try:
        closed_workers: list[str] = []

        class StubWorker:
            def __init__(self, label: str, loaded: tuple[str | None, str | None], *, active_turn=None, has_proc=True):
                self.label = label
                self.loaded_orchestrator = loaded
                self.active_turn = active_turn
                self.proc = object() if has_proc else None

            def exit_pending(self) -> bool:
                return False

            def close(self, *, force: bool = True) -> None:
                closed_workers.append(self.label)

        w_idle_mismatch = StubWorker("idle-mismatch", ("gemini-4-carbon-high", "gemini-4-hydrogen-high"))
        w_idle_same = StubWorker("idle-same", ("gemini-4-neon-xhigh", "gemini-4-hydrogen-medium"))
        w_active_mismatch = StubWorker("active-mismatch", ("gemini-4-carbon-high", "gemini-4-hydrogen-high"), active_turn=object())

        with mgr._lock:
            mgr._workers[("db1", "default", "s-target")] = w_idle_mismatch  # type: ignore[assignment]
            mgr._workers[("db1", "default", "s-same")] = w_idle_same  # type: ignore[assignment]
            mgr._workers[("db1", "default", "s-busy")] = w_active_mismatch  # type: ignore[assignment]
            mgr._active_turns[("db1", "r-busy")] = w_active_mismatch  # type: ignore[assignment]

        mgr.ensure_orchestrator_roles(
            "db1",
            "default",
            "s-target",
            planner="gemini-4-neon-xhigh",
            executor="gemini-4-hydrogen-medium",
        )

        assert closed_workers == ["idle-mismatch"]
        saved = json.loads(ws_settings.read_text(encoding="utf-8"))
        assert saved["orchestrator"] == {"planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-medium"}
        assert ("db1", "default", "s-same") in mgr._workers
        assert ("db1", "default", "s-busy") in mgr._workers
    finally:
        mgr.shutdown()


def test_usage_probe_uses_official_cli_json_and_suppresses_untouched_reset(tmp_path, monkeypatch):
    import io
    import json
    from datetime import datetime, timedelta, timezone

    assert not hasattr(agy_usage, "probe_available_models")
    assert not hasattr(agy_usage, "DAILY_ENDPOINT")
    assert not hasattr(agy_usage, "PROD_ENDPOINT")

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    work = agy_profile.add("Business Work")
    app_dir = agy_profile.profile_app_data_dir(work.id)
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "settings.json").write_text(json.dumps({"auth": {"type": "oauth-business"}}), encoding="utf-8")
    (app_dir / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "valid-business-token", "refresh_token": "rtok"}}),
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc)
    spawned: list[tuple[list[str], dict]] = []
    cli_payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini models",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1.0,
                                "reset_time": (now + timedelta(hours=5)).isoformat().replace("+00:00", "Z"),
                            },
                            {
                                "id": "gemini-argon-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.55,
                                "reset_time": "2026-11-29T00:00:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude & GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.72,
                                "reset_time": "2026-11-30T08:00:00Z",
                            },
                        ],
                    },
                ],
            },
        },
    }

    class FakeGroup:
        def terminate(self, pid):
            return True

        def close(self):
            pass

    def fake_spawn(cmd, **kwargs):
        spawned.append((cmd, kwargs))
        assert cmd == ["C:/fake/agy.exe", "usage", "--json"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["env"]["GEMINI_HOME"] == str(agy_profile.profile_vault_gemini_dir(work.id))
        return SimpleNamespace(
            pid=8801,
            returncode=0,
            stdout=io.StringIO(json.dumps(cli_payload)),
            stderr=io.StringIO(""),
            wait=lambda timeout=None: 0,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", fake_spawn)
    monkeypatch.setattr(agy_usage.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_usage.child_job, "forget", lambda pid: None)

    client = make_client(monkeypatch)
    resp = client.post(
        f"/api/anti/account-usage?profile_id={work.id}",
        headers={"X-GA-Hub-Action": "check-anti-usage"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "authenticated"
    assert body.get("account_tier") == "enterprise"
    assert len(spawned) == 1
    by_model = {(r["model"], r["limit"]): r for r in body["rows"]}
    assert by_model[("Gemini", "Five Hour Limit Remaining")]["remaining_pct"] == 100.0
    assert by_model[("Gemini", "Five Hour Limit Remaining")].get("resets_at") is None
    assert by_model[("Claude & GPT (shared)", "Weekly Limit Remaining")]["remaining_pct"] == 72.0
    assert by_model[("Gemini Argon", "Weekly Limit Remaining")]["remaining_pct"] == 55.0

    # Usage snapshot & tier persisted strictly under `work.id`
    profiles_resp = client.get("/api/anti/profiles").json()
    work_entry = next(p for p in profiles_resp["profiles"] if p["id"] == work.id)
    def_entry = next(p for p in profiles_resp["profiles"] if p["id"] == "default")
    assert work_entry["usage"]["min_remaining_pct"] == 55.0
    assert work_entry["account_tier"] == "enterprise"
    assert "usage" not in def_entry


def test_usage_probe_aborts_immediately_on_auth_required_and_timeout(tmp_path, monkeypatch):
    import io
    import json

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    # 1. Profile with no local credentials short-circuits without spawning `agy`
    no_cred = agy_profile.add("Unauthenticated")
    spawn_count = 0

    def forbid_spawn(*args, **kwargs):
        nonlocal spawn_count
        spawn_count += 1
        raise AssertionError("Should not spawn agy when local credentials are missing")

    monkeypatch.setattr(agy_usage.child_job, "spawn", forbid_spawn)
    missing_report = agy_usage.probe_account_usage(no_cred.id)
    assert missing_report["state"] == "login_required"
    assert missing_report["rows"] == []
    assert spawn_count == 0

    # 2. Profile whose CLI prints `Authentication required` on stderr terminates immediately
    prof = agy_profile.add("Revoked Token")
    app_dir = agy_profile.profile_app_data_dir(prof.id)
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "revoked", "refresh_token": "rtok"}}),
        encoding="utf-8",
    )

    terminated: list[int] = []

    class FakeGroup:
        def terminate(self, pid):
            terminated.append(pid)
            return True

        def close(self):
            pass

    def spawn_auth_prompt(cmd, **kwargs):
        return SimpleNamespace(
            pid=8811,
            returncode=1,
            stdout=io.StringIO(""),
            stderr=io.StringIO("Authentication required. Please visit the URL to log in:\nWaiting for authentication (timeout 60s)...\n"),
            wait=lambda timeout=None: 1,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_auth_prompt)
    monkeypatch.setattr(agy_usage.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_usage.child_job, "forget", lambda pid: None)

    auth_report = agy_usage.probe_account_usage(prof.id)
    assert auth_report["state"] == "login_required"
    assert auth_report["rows"] == []
    assert 8811 in terminated

    # 3. Timeout kills process tree and returns `unverified`
    terminated.clear()

    def spawn_timeout(cmd, **kwargs):
        def wait_timeout(timeout=None):
            raise subprocess.TimeoutExpired(cmd, timeout or 18)

        return SimpleNamespace(
            pid=8822,
            returncode=None,
            stdout=io.StringIO(""),
            stderr=io.StringIO(""),
            wait=wait_timeout,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_timeout)
    timeout_report = agy_usage.probe_account_usage(prof.id)
    assert timeout_report["state"] == "unverified"
    assert timeout_report["rows"] == []
    assert "超时" in (timeout_report.get("detail") or "")
    assert terminated == [8822]


def test_refresh_profile_token_uses_official_agy_models_only(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    prof = agy_profile.add("Expiring CLI")
    tok_path = agy_profile.profile_app_data_dir(prof.id) / "antigravity-oauth-token"
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text(
        json.dumps({
            "token": {
                "access_token": "expired-token",
                "refresh_token": "rtok",
                "expiry": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
            }
        }),
        encoding="utf-8",
    )

    spawn_calls = []
    terminated = []

    class FakeGroup:
        def terminate(self, pid):
            terminated.append(pid)
            return True

        def close(self):
            pass

    def spawn_refresh_success(cmd, **kwargs):
        spawn_calls.append((cmd, kwargs))
        assert cmd == ["C:/fake/agy.exe", "models"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        if sys.platform == "win32":
            assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
            assert not (kwargs["creationflags"] & subprocess.DETACHED_PROCESS)
        tok_path.write_text(
            json.dumps({
                "token": {
                    "access_token": "fresh-token",
                    "refresh_token": "rtok",
                    "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                }
            }),
            encoding="utf-8",
        )
        return SimpleNamespace(pid=7711, returncode=0, wait=lambda timeout=None: 0)

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_refresh_success)
    monkeypatch.setattr(agy_usage.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_usage.child_job, "forget", lambda pid: None)

    assert agy_usage.refresh_profile_token(prof.id) == "ok"
    assert len(spawn_calls) == 1 and terminated == []

    # Timeout during `agy models` terminates Job Object tree and classifies as transient_error
    def spawn_refresh_timeout(cmd, **kwargs):
        def wait_timeout(timeout=None):
            raise subprocess.TimeoutExpired(cmd, timeout or 8)

        return SimpleNamespace(pid=7722, returncode=None, wait=wait_timeout)

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_refresh_timeout)
    assert agy_usage.refresh_profile_token(prof.id) == "transient_error"
    assert terminated == [7722]

    # Missing refresh token on nonzero exit classifies as login_required
    tok_path.write_text(json.dumps({"token": {"access_token": "expired-only"}}), encoding="utf-8")
    monkeypatch.setattr(
        agy_usage.child_job,
        "spawn",
        lambda cmd, **kw: SimpleNamespace(pid=7733, returncode=1, wait=lambda timeout=None: 1),
    )
    assert agy_usage.refresh_profile_token(prof.id) == "login_required"


def test_ledger_exclusive_and_legacy_rows_keep_cache_ratio_bounded(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    db = tmp_path / "ledger_cache.sqlite3"
    ledger = agy_usage.AgyLedger(db)

    # Record a run with exclusive-like input (cached > input)
    ledger.record_run(
        "r-excl",
        "gemini-pro-orchestrator-neon",
        "success",
        input_tokens=778_033,
        output_tokens=90_537,
        cache_read_tokens=4_683_759,
        thinking_tokens=29_726,
    )
    # Also inject a legacy pre-fix SQLite row where input_tokens < cache_read_tokens
    with sqlite3.connect(db) as conn, conn:
        conn.execute(
            "INSERT INTO usage_ledger (run_id, profile_id, model, model_group, status, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, thinking_tokens, estimated_cost_usd, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-legacy", "default", "claude-4-sonnet", "claude-3p", "success", 1000, 100, 4000, 0, 0, 0.02, "2099-01-01T00:00:00+00:00"),
        )

    stats = ledger.stats(window_hours=0)
    assert 0.0 <= stats["cache_hit_ratio"] <= 1.0
    # Total input = (778033 + 4683759) + (1000 + 4000) = 5,466,792; cached = 4,687,759 -> ~0.8575
    assert abs(stats["cache_hit_ratio"] - (4_687_759 / 5_466_792)) < 0.001
    # output_tokens already includes thinking_tokens (90,537 + 100), not 90,537 + 29,726 + 100
    assert stats["total_tokens"] == 5_466_792 + 90_537 + 100
    # Cost of r-excl must include both non_cached (778,033) and cached (4,683,759) tokens (> $1.50)
    assert stats["estimated_cost_usd"] > 1.5

    # Low-cache ACP turn without totalTokens (cachedReadTokens <= inputTokens) must still fold cached into input
    low_cache_norm = agy_runtime.normalize_usage_payload({
        "inputTokens": 100_000,
        "cachedReadTokens": 40_000,
        "outputTokens": 5_000,
        "thoughtTokens": 1_000,
    })
    assert low_cache_norm == {
        "input_tokens": 140_000,
        "output_tokens": 5_000,
        "cache_read_tokens": 40_000,
        "thinking_tokens": 1_000,
    }
    ledger_low = agy_usage.AgyLedger(tmp_path / "ledger_low_cache.sqlite3")
    ledger_low.record_run(
        "r-low",
        "gemini-4-hydrogen-high",
        "success",
        input_tokens=low_cache_norm["input_tokens"],
        output_tokens=low_cache_norm["output_tokens"],
        cache_read_tokens=low_cache_norm["cache_read_tokens"],
        thinking_tokens=low_cache_norm["thinking_tokens"],
    )
    low_stats = ledger_low.stats(window_hours=0)
    assert low_stats["total_tokens"] == 145_000
    assert abs(low_stats["cache_hit_ratio"] - (40_000 / 140_000)) < 0.0005


def test_runtime_prompt_usage_replaces_stale_usage_update_and_normalizes_steer(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=60)
    db = str(tmp_path / "sessions.db")
    worker = mgr.get_worker(db, "default", "s-usage", tmp_path)
    worker.acp_session_id = "acp-usage"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-usage"}
    worker.proc = SimpleNamespace(pid=7103, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-usage")

    prompt_ids: list[int] = []
    prompt1_seen = threading.Event()
    prompt2_seen = threading.Event()

    def fake_send_frame(frame):
        method = frame.get("method")
        rid = frame.get("id")
        if method == "session/prompt":
            prompt_ids.append(rid)
            if len(prompt_ids) == 1:
                prompt1_seen.set()
            elif len(prompt_ids) == 2:
                prompt2_seen.set()
        elif rid is not None and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)

    events: list[dict] = []
    box: dict = {}
    mgr.register_turn(db, "r-usage", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-usage", prompt_text="first", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt1_seen.wait(2.0)
        # Mid-turn usage_update carries stale cache_read_tokens that must NOT leak into final PromptResponse.usage
        worker._handle_session_update({
            "update": {"sessionUpdate": "usage_update", "inputTokens": 999, "cachedReadTokens": 888, "outputTokens": 5}
        })
        assert mgr.steer_turn(db, "r-usage", prompt_text="second", staged_paths=[], attachments=[], allowed_roots=[tmp_path])["steered"]
        assert prompt2_seen.wait(2.0)

        with worker._rpc_lock:
            e1 = worker._pending_rpcs.pop(prompt_ids[0], None)
        assert e1 is not None
        e1[1]["result"] = {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 100, "cachedReadTokens": 400, "outputTokens": 20},
        }
        e1[0].set()
        if len(e1) > 2 and e1[2] is not None:
            e1[2].set()

        with worker._rpc_lock:
            e2 = worker._pending_rpcs.pop(prompt_ids[1], None)
        assert e2 is not None
        e2[1]["result"] = {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 200, "outputTokens": 30},
        }
        e2[0].set()
        if len(e2) > 2 and e2[2] is not None:
            e2[2].set()

        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-usage")

    res = box["result"]
    # Prompt 1 normalized to 500 input / 400 cached / 20 out; Prompt 2 = 200 input / 30 out; stale 999/888 replaced!
    assert res["usage"]["input_tokens"] == 700
    assert res["usage"]["output_tokens"] == 50
    assert res["usage"]["cache_read_tokens"] == 400
    assert res["usage"]["estimated_cost_usd"] == pytest.approx(0.000855)
    assert len(res["usage"]["model_breakdown"]) == 1
    mgr.shutdown()


def test_workspace_credential_sync_back_and_hot_swap(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: tmp_path / "empty_host"))
    monkeypatch.setattr(agy_profile, "_read_windows_keyring_safely", lambda: None)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.16")

    alt = agy_profile.add("Business")
    def_app = agy_profile.profile_vault_app_data_dir("default")
    alt_app = agy_profile.profile_vault_app_data_dir(alt.id)
    def_app.mkdir(parents=True, exist_ok=True)
    alt_app.mkdir(parents=True, exist_ok=True)
    (def_app / "antigravity-oauth-token").write_text('{"token":{"access_token":"def-v1"}}', encoding="utf-8")
    (def_app / "jetski_state.pbtxt").write_bytes(b"def-jetski")
    (def_app / "settings.json").write_text(json.dumps({"auth": {"type": "oauth-personal"}}), encoding="utf-8")
    (alt_app / "antigravity-oauth-token").write_text('{"token":{"access_token":"alt-v1"}}', encoding="utf-8")
    (alt_app / "jetski_state.pbtxt").write_bytes(b"alt-jetski")
    (alt_app / "settings.json").write_text(json.dumps({"auth": {"type": "oauth-business"}}), encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    try:
        agy_profile.activate_profile_in_workspace("default")
        ws_app = agy_profile.workspace_app_data_dir()
        (ws_app / "conversations").mkdir(parents=True, exist_ok=True)
        (ws_app / "conversations" / "shared-c1.db").write_bytes(b"shared-conv-bytes")
        mgr.set_profile_orchestrator("default", planner="gemini-4-neon-xhigh", executor="gemini-4-hydrogen-high")

        # Simulate agy acp refreshing default's access_token inside the shared workspace
        (ws_app / "antigravity-oauth-token").write_text('{"token":{"access_token":"def-refreshed"}}', encoding="utf-8")

        mgr.switch_profile(alt.id)
        assert json.loads((def_app / "antigravity-oauth-token").read_text(encoding="utf-8"))["token"]["access_token"] == "def-refreshed"
        assert json.loads((ws_app / "antigravity-oauth-token").read_text(encoding="utf-8"))["token"]["access_token"] == "alt-v1"
        assert (ws_app / "jetski_state.pbtxt").read_bytes() == b"alt-jetski"
        ws_settings = json.loads((ws_app / "settings.json").read_text(encoding="utf-8"))
        assert ws_settings["auth"]["type"] == "oauth-business"
        assert ws_settings["orchestrator"] == {"planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-high"}
        assert (ws_app / "conversations" / "shared-c1.db").read_bytes() == b"shared-conv-bytes"

        # Switching back restores the refreshed default token while preserving shared conversations & orchestrator
        mgr.switch_profile("default")
        assert json.loads((ws_app / "antigravity-oauth-token").read_text(encoding="utf-8"))["token"]["access_token"] == "def-refreshed"
        assert (ws_app / "jetski_state.pbtxt").read_bytes() == b"def-jetski"
        ws_settings2 = json.loads((ws_app / "settings.json").read_text(encoding="utf-8"))
        assert ws_settings2["auth"]["type"] == "oauth-personal"
        assert ws_settings2["orchestrator"] == {"planner": "gemini-4-neon-xhigh", "executor": "gemini-4-hydrogen-high"}
        assert (ws_app / "conversations" / "shared-c1.db").read_bytes() == b"shared-conv-bytes"
    finally:
        mgr.shutdown()


def test_quota_stats_breaker_follow_profile_id_and_active_account(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: tmp_path / "empty_host"))
    monkeypatch.setattr(agy_profile, "_read_windows_keyring_safely", lambda: None)

    alt = agy_profile.add("Backup")
    db = tmp_path / "anti_sessions.sqlite3"
    ledger = agy_usage.AgyLedger(db)
    ledger.record_run("r-d1", "gemini-4-hydrogen-high", "rate_limited", profile_id="default", input_tokens=2000, cooldown_seconds=120)
    ledger.record_run("r-a1", "gemini-4-hydrogen-high", "success", profile_id=alt.id, input_tokens=500, output_tokens=100)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    monkeypatch.setattr(anti, "daemon", mgr)
    monkeypatch.setattr(anti, "agy_profile", agy_profile)
    monkeypatch.setattr(anti, "AntiSessions", lambda: anti_engine.AntiSessions(db, mgr))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        # Active == default: stats/quota default to 'default', explicit ?profile_id queries alt
        assert client.get("/api/anti/stats?window_hours=24").json()["total_tokens"] == 2000
        assert client.get(f"/api/anti/stats?window_hours=24&profile_id={alt.id}").json()["total_tokens"] == 600
        assert client.get("/api/anti/quota?profile_id=nonexistent").status_code == 404

        alt_pools = client.get(f"/api/anti/quota?profile_id={alt.id}").json()
        assert next(p for p in alt_pools if p["model_group"] == "gemini-4")["status"] == "normal"

        def_pools = client.get("/api/anti/quota").json()
        def_g4 = next(p for p in def_pools if p["model_group"] == "gemini-4")
        assert def_g4["status"] == "cooling_down"

        # Switch active account to alt -> default endpoints now target alt uniformly
        assert client.post(f"/api/anti/profiles/{alt.id}/switch", headers={"X-GA-Hub-Action": "manage-agy-profiles"}).status_code == 200
        assert client.get("/api/anti/stats?window_hours=24").json()["total_tokens"] == 600
        assert next(p for p in client.get("/api/anti/quota").json() if p["model_group"] == "gemini-4")["status"] == "normal"

        assert client.post(
            "/api/anti/breaker/reset?profile_id=default",
            json={"model_group": "gemini-4"},
            headers={"X-GA-Hub-Action": "manage-anti-gateway"},
        ).status_code == 204
        assert next(p for p in client.get("/api/anti/quota?profile_id=default").json() if p["model_group"] == "gemini-4")["status"] == "normal"
    mgr.shutdown()


def test_resume_fallback_injects_handoff_summary_and_401_transient_recovery(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.16")

    def_app = agy_profile.profile_vault_app_data_dir("default")
    def_app.mkdir(parents=True, exist_ok=True)
    (def_app / "antigravity-oauth-token").write_text('{"token":{"access_token":"tok-1"}}', encoding="utf-8")

    # 1. Resume failure prepends fallback_handoff_context to prompt and emits fallback_notice
    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-handoff",
        workspace=tmp_path,
        executable="fake-agy",
        version="1.5.16",
    )
    worker.init_result = {"agentInfo": {"version": "1.5.16"}, "agentCapabilities": {"promptCapabilities": {}}}
    worker.setup_result = {"sessionId": "acp-new-fb", "models": {"currentModelId": "gemini-4-hydrogen-high"}}

    def fake_ensure_with_fallback(*, resume_conversation, add_dirs):
        if resume_conversation:
            worker.resumed_fallback = True
            worker._resume_fallback_reason = "resume failed"
        worker.acp_session_id = "acp-new-fb"
        return "acp-new-fb"

    dispatched_prompts: list[str] = []

    def fake_send_frame(frame):
        method = frame.get("method")
        rid = frame.get("id")
        if method == "session/prompt":
            blocks = frame["params"]["prompt"]
            dispatched_prompts.append(blocks[0]["text"])
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn", "usage": {}}
                entry[0].set()
        elif rid is not None and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "ensure_started", fake_ensure_with_fallback)
    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)
    worker.proc = SimpleNamespace(pid=7199, stdin=None, stdout=None, poll=lambda: None)

    events: list[dict] = []
    res = worker.run_turn(
        run_id="r-fb",
        prompt_text="继续完成重构",
        model="gemini-4-hydrogen-high",
        effort="high",
        mode="plan",
        permission_mode="approval-required",
        resume_conversation="old-conv-id",
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=events.append,
        fallback_handoff_context="[前文对话交接摘要]\n1. 用户: 先做梳理\n   助手: 已梳理完毕",
    )
    assert res["status"] == "success"
    assert "[前文对话交接摘要]" in dispatched_prompts[0]
    assert "继续完成重构" in dispatched_prompts[0]
    assert "原生上下文续接失败，已自动附带前文摘要继续对话" in (res.get("fallback_notice") or "")

    # 2. Transient 401 when refresh succeeds returns auth_transient=True & does not mark login_required
    agy_profile.activate_profile_in_workspace("default")
    monkeypatch.setattr(agy_usage, "refresh_profile_token", lambda pid: "ok")
    worker2 = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-401",
        workspace=tmp_path,
        executable="fake-agy",
        version="1.5.16",
    )
    worker2.acp_session_id = "acp-401"
    worker2.init_result = {"agentInfo": {"version": "1.5.16"}}
    worker2.setup_result = {"sessionId": "acp-401"}
    worker2.proc = SimpleNamespace(pid=7200, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker2, "ensure_started", lambda **kw: "acp-401")

    def fake_send_401(frame):
        method = frame.get("method")
        rid = frame.get("id")
        if method == "session/prompt":
            with worker2._rpc_lock:
                entry = worker2._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["error"] = {"code": -32000, "message": "401 UNAUTHENTICATED"}
                entry[0].set()
        elif rid is not None and method is not None:
            with worker2._rpc_lock:
                entry = worker2._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker2, "_send_frame", fake_send_401)
    res_401 = worker2.run_turn(
        run_id="r-401",
        prompt_text="hi",
        model="gemini-4-hydrogen-high",
        effort="high",
        mode="plan",
        permission_mode="approval-required",
        resume_conversation=None,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res_401["status"] == "cli_error"
    assert res_401.get("auth_transient") is True
    assert "瞬态 401" in (res_401.get("error") or "")
    assert worker2._dirty is True
    assert agy_profile.effective_auth_state("default") == "authenticated"


def test_default_clear_credentials_uses_vault_without_touching_host(tmp_path, monkeypatch):
    admin = tmp_path / "admin"
    fake_home = tmp_path / "host"
    host_tok = fake_home / ".gemini" / agy_profile.APP_DATA_DIR_NAME / "antigravity-oauth-token"
    host_tok.parent.mkdir(parents=True, exist_ok=True)
    host_tok.write_text('{"token":{"access_token":"host-tok"}}', encoding="utf-8")

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", admin)
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(agy_profile, "_read_windows_keyring_safely", lambda: None)

    agy_profile.activate_profile_in_workspace("default")
    assert agy_profile.has_local_credentials("default") is True
    assert (agy_profile.workspace_app_data_dir() / "antigravity-oauth-token").is_file()

    cleared = agy_profile.clear_credentials("default")
    assert cleared["has_credentials"] is False
    assert agy_profile.has_local_credentials("default") is False
    assert not (agy_profile.profile_vault_app_data_dir("default") / "antigravity-oauth-token").exists()
    assert not (agy_profile.workspace_app_data_dir() / "antigravity-oauth-token").exists()
    assert agy_profile._default_host_import_disabled().is_file()
    # Host ~/.gemini credential file remains completely untouched!
    assert host_tok.read_text(encoding="utf-8") == '{"token":{"access_token":"host-tok"}}'


def test_stats_today_filters_from_local_midnight(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)

    ledger = agy_usage.AgyLedger(tmp_path / "anti_sessions.sqlite3")
    local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    before_midnight_utc = (local_midnight - timedelta(minutes=10)).astimezone(timezone.utc).isoformat()
    after_midnight_utc = (local_midnight + timedelta(minutes=1)).astimezone(timezone.utc).isoformat()

    with ledger._connect() as db, db:
        db.execute(
            "INSERT INTO usage_ledger (run_id, profile_id, model, model_group, status, input_tokens, output_tokens, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("run-yesterday", "default", "gemini-4-hydrogen", "gemini-4", "success", 1000, 100, before_midnight_utc),
        )
        db.execute(
            "INSERT INTO usage_ledger (run_id, profile_id, model, model_group, status, input_tokens, output_tokens, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("run-today", "default", "gemini-4-hydrogen", "gemini-4", "success", 250, 50, after_midnight_utc),
        )

    rolling_24h = ledger.stats(window_hours=24, profile_id="default", today=False)
    assert rolling_24h["total_runs"] == 2
    assert rolling_24h["total_tokens"] == 1400

    today_only = ledger.stats(window_hours=24, profile_id="default", today=True)
    assert today_only["window_hours"] == 0
    assert today_only["total_runs"] == 1
    assert today_only["success_runs"] == 1
    assert today_only["total_tokens"] == 300

    client = make_client(monkeypatch)
    monkeypatch.setattr(anti_engine, "AntiSessions", lambda: SimpleNamespace(ledger=ledger))
    resp = client.get("/api/anti/stats?today=true")
    assert resp.status_code == 200
    assert resp.json()["total_runs"] == 1
    assert resp.json()["total_tokens"] == 300

    # Verify record_run persists model_calls and generation_ms -> aggregated weighted tok/s.
    ledger.record_run(
        "run-metrics-today",
        "gemini-4-hydrogen",
        "success",
        profile_id="default",
        input_tokens=500,
        output_tokens=400,
        thinking_tokens=150,
        model_calls=4,
        generation_ms=5_000,
    )
    with_speed = client.get("/api/anti/stats?today=true").json()
    assert with_speed["total_runs"] == 2
    assert with_speed["model_calls"] == 4
    assert with_speed["tokens_per_sec"] == 80.0


def test_sync_user_customizations_refreshes_unmodified_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    fake_home = tmp_path / "host_home"
    (fake_home / ".gemini").mkdir(parents=True)
    host_agents = fake_home / ".gemini" / "AGENTS.md"
    host_agents.write_text("host rules v1", encoding="utf-8")
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: fake_home))

    prof = agy_profile.add("Synced")
    agy_profile.prepare_profile(prof.id)
    dst = agy_profile.profile_gemini_dir(prof.id) / "AGENTS.md"
    assert dst.read_text(encoding="utf-8") == "host rules v1"

    # When host file updates and profile copy wasn't edited manually, sync refreshes it.
    host_agents.write_text("host rules v2", encoding="utf-8")
    agy_profile.prepare_profile(prof.id)
    assert dst.read_text(encoding="utf-8") == "host rules v2"

    # Once user customizes profile copy, later host updates do not clobber local edit.
    dst.write_text("local override", encoding="utf-8")
    host_agents.write_text("host rules v3", encoding="utf-8")
    agy_profile.prepare_profile(prof.id)
    assert dst.read_text(encoding="utf-8") == "local override"


def test_code_login_oauth_url_and_response_validation():
    good_url = (
        "https://accounts.google.com/o/oauth2/auth"
        "?response_type=code&client_id=abc&state=st-123"
        "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
    )
    parsed = agy_profile._parse_oauth_authorization_url(good_url)
    assert parsed == (good_url, "https://antigravity.google/oauth-callback", "st-123")

    assert agy_profile._parse_oauth_authorization_url("https://evil.example/o/oauth2/auth?response_type=code&state=s&redirect_uri=https://antigravity.google/oauth-callback") is None
    assert agy_profile._parse_oauth_authorization_url("https://accounts.google.com/o/oauth2/auth?response_type=code&state=s&redirect_uri=https://evil.example/") is None

    # Raw auth code and matching callback URL succeed; state mismatch is rejected.
    assert agy_profile._validate_code_login_response("4/0AeanS0_abc-123", parsed[1], parsed[2]) == "4/0AeanS0_abc-123"
    cb_ok = "https://antigravity.google/oauth-callback?state=st-123&code=xyz"
    assert agy_profile._validate_code_login_response(cb_ok, parsed[1], parsed[2]) == cb_ok
    assert agy_profile._validate_code_login_response("https://antigravity.google/oauth-callback?state=wrong&code=xyz", parsed[1], parsed[2]) is None


def test_worker_session_load_fallback_and_broken_thread_run_turn(tmp_path, monkeypatch):
    import json
    import sqlite3

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    (app_dir / "conversations").mkdir(parents=True, exist_ok=True)
    conv_db = app_dir / "conversations" / "conv-load-1.db"
    c = sqlite3.connect(conv_db)
    c.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    c.execute("INSERT INTO steps VALUES (0, 15, ?)", (b"prior",))
    c.commit()
    c.close()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-load",
        workspace=tmp_path,
        executable="agy",
        version="1.5.2",
    )
    methods_seen: list[str] = []

    class DummyProc:
        pid = 999
        stdin = None
        stdout = None

        def poll(self):
            return None

    def fake_rpc(method, params=None, *, timeout=60.0, cancel_event=None):
        methods_seen.append(method)
        if method == "initialize":
            return {"agentInfo": {"version": "1.5.2"}, "agentCapabilities": {"loadSession": True}}
        if method == "session/resume":
            raise agy_profile.AgyProfileError(502, "resume unsupported")
        if method == "session/load":
            return {
                "sessionId": "conv-load-1",
                "models": {"currentModelId": "gemini-4-hydrogen-high", "availableModels": [{"modelId": "gemini-4-hydrogen-high"}]},
            }
        return {}

    rt_tmp = tmp_path / "rt"
    rt_tmp.mkdir()
    monkeypatch.setattr(worker, "_rpc", fake_rpc)
    monkeypatch.setattr(agy_runtime.agy_profile, "activate_profile_in_workspace", lambda pid: None)
    monkeypatch.setattr(agy_runtime.agy_profile, "acp_spawn_command", lambda *a, **kw: ["agy"])
    monkeypatch.setattr(agy_runtime.agy_profile, "clean_agy_env", lambda *a, **kw: {})
    monkeypatch.setattr(agy_runtime.agy_profile, "make_runtime_temp_dir", lambda pid: rt_tmp)
    monkeypatch.setattr(agy_runtime.agy_profile, "claim_workspace_lock", lambda: None)
    monkeypatch.setattr(agy_runtime.agy_profile, "release_workspace_lock", lambda: None)
    monkeypatch.setattr(agy_runtime.child_job, "spawn", lambda *a, **kw: DummyProc())
    real_thread_cls = threading.Thread
    monkeypatch.setattr(agy_runtime.threading, "Thread", lambda *a, **kw: SimpleNamespace(start=lambda: None))

    sid = worker.ensure_started(resume_conversation="conv-load-1", add_dirs=())
    assert sid == "conv-load-1"
    assert "session/resume" in methods_seen and "session/load" in methods_seen
    assert "session/new" not in methods_seen
    assert worker.resumed_fallback is False

    # Now drive run_turn where upstream returns end_turn but logs INVALID_THINKING_SIGNATURE.
    def fake_send_broken(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            conn = sqlite3.connect(conv_db)
            conn.execute(
                "INSERT INTO steps VALUES (1, 17, ?)",
                (b"INVALID_ARGUMENT (code 400): messages.1.content.0.thinking.signature: Field required",),
            )
            conn.commit()
            conn.close()
        if rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn"}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send_broken)
    worker._closed = False
    res = worker.run_turn(
        run_id="run-broken",
        prompt_text="continue",
        model="gemini-4-hydrogen-high",
        effort="high",
        mode="plan",
        permission_mode="approval-required",
        resume_conversation="conv-load-1",
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res["status"] == "cli_error"
    assert res["thread_broken"] is True
    assert res["error_code"] == "INVALID_THINKING_SIGNATURE"
    assert worker._dirty is True

    # Also verify direct RPC error payload with Unsupported mime type triggers thread_broken reset.
    worker2 = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="sess-mime-rpc",
        workspace=tmp_path,
        executable="agy",
        version="1.5.14",
    )
    worker2.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker2.setup_result = {"sessionId": "conv-mime-1"}
    worker2.acp_session_id = "conv-mime-1"
    worker2.proc = DummyProc()
    monkeypatch.setattr(worker2, "ensure_started", lambda **kw: "conv-mime-1")

    def fake_send_mime(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            with worker2._rpc_lock:
                entry = worker2._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["error"] = {
                    "code": -32000,
                    "message": "Unsupported mime type: image/x-icon in contents.function_response.inline_data.",
                }
                entry[0].set()
                if len(entry) > 2 and entry[2] is not None:
                    entry[2].set()
        elif rid is not None:
            with worker2._rpc_lock:
                entry = worker2._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()
                if len(entry) > 2 and entry[2] is not None:
                    entry[2].set()

    monkeypatch.setattr(worker2, "_send_frame", fake_send_mime)
    res_mime = worker2.run_turn(
        run_id="r-mime-1",
        prompt_text="hi",
        model="gemini-4-hydrogen-high",
        effort="high",
        mode="plan",
        permission_mode="approval-required",
        resume_conversation="conv-mime-1",
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res_mime["status"] == "cli_error"
    assert res_mime["thread_broken"] is True
    assert res_mime["error_code"] == "UNSUPPORTED_FUNCTION_MIME"
    assert "image/x-icon" in res_mime["error"]
    assert worker2._dirty is True


def test_worker_run_turn_prefers_db_generation_ms_over_partial_stream(tmp_path, monkeypatch):
    import sqlite3

    from server.services import agy_protocol

    def _enc_varint(v: int) -> bytes:
        out = bytearray()
        while v >= 0x80:
            out.append((v & 0x7F) | 0x80)
            v >>= 7
        out.append(v)
        return bytes(out)

    def _enc_len(field_num: int, payload: bytes) -> bytes:
        return _enc_varint((field_num << 3) | 2) + _enc_varint(len(payload)) + payload

    def _enc_ts(sec: int, nanos: int = 0) -> bytes:
        body = bytearray(_enc_varint((1 << 3) | 0) + _enc_varint(sec))
        if nanos:
            body.extend(_enc_varint((2 << 3) | 0) + _enc_varint(nanos))
        return bytes(body)

    def _enc_step(sec_start: int, sec_end: int) -> bytes:
        meta = _enc_len(1, _enc_ts(sec_start)) + _enc_len(8, _enc_ts(sec_end))
        return _enc_len(5, meta)

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    (app_dir / "conversations").mkdir(parents=True, exist_ok=True)
    conv_db = app_dir / "conversations" / "conv-speed.db"
    c = sqlite3.connect(conv_db)
    c.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    c.execute("INSERT INTO steps VALUES (0, 15, ?)", (_enc_step(1_764_000_000, 1_764_000_050),))
    c.commit()
    c.close()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-speed",
        workspace=tmp_path,
        executable="agy",
        version="1.5.2",
    )

    class DummyProc:
        pid = 998
        stdin = None
        stdout = None

        def poll(self):
            return None

    def fake_rpc(method, params=None, *, timeout=60.0, cancel_event=None):
        if method == "initialize":
            return {"agentInfo": {"version": "1.5.2"}, "agentCapabilities": {"loadSession": True}}
        if method == "session/resume":
            raise agy_profile.AgyProfileError(502, "resume unsupported")
        if method == "session/load":
            return {
                "sessionId": "conv-speed",
                "models": {"currentModelId": "gemini-4-hydrogen-high", "availableModels": [{"modelId": "gemini-4-hydrogen-high"}]},
            }
        return {}

    rt_tmp = tmp_path / "rt-speed"
    rt_tmp.mkdir()
    monkeypatch.setattr(worker, "_rpc", fake_rpc)
    monkeypatch.setattr(agy_runtime.agy_profile, "activate_profile_in_workspace", lambda pid: None)
    monkeypatch.setattr(agy_runtime.agy_profile, "acp_spawn_command", lambda *a, **kw: ["agy"])
    monkeypatch.setattr(agy_runtime.agy_profile, "clean_agy_env", lambda *a, **kw: {})
    monkeypatch.setattr(agy_runtime.agy_profile, "make_runtime_temp_dir", lambda pid: rt_tmp)
    monkeypatch.setattr(agy_runtime.agy_profile, "claim_workspace_lock", lambda: None)
    monkeypatch.setattr(agy_runtime.agy_profile, "release_workspace_lock", lambda: None)
    monkeypatch.setattr(agy_runtime.child_job, "spawn", lambda *a, **kw: DummyProc())
    real_thread_cls = threading.Thread
    monkeypatch.setattr(agy_runtime.threading, "Thread", lambda *a, **kw: SimpleNamespace(start=lambda: None))

    mono = [1000.0]
    monkeypatch.setattr(agy_protocol.time, "monotonic", lambda: mono[0])

    sid = worker.ensure_started(resume_conversation="conv-speed", add_dirs=())
    assert sid == "conv-speed"

    pending_steps: list[tuple[int, int, bytes]] = []

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            worker._handle_session_update({
                "sessionId": "conv-speed",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello "}},
            })
            mono[0] += 0.8
            worker._handle_session_update({
                "sessionId": "conv-speed",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "world"}},
            })
            conn = sqlite3.connect(conv_db)
            conn.executemany("INSERT INTO steps VALUES (?, ?, ?)", pending_steps)
            conn.commit()
            conn.close()
        if rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 1000, "outputTokens": 500},
                }
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    def _run(run_id: str, steps: list[tuple[int, int, bytes]]) -> dict:
        pending_steps[:] = steps
        worker._closed = False
        return worker.run_turn(
            run_id=run_id,
            prompt_text="go",
            model="gemini-4-hydrogen-high",
            effort="high",
            mode="plan",
            permission_mode="approval-required",
            resume_conversation="conv-speed",
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda e: None,
        )

    # Case 1: Multi-call DB timestamps beat partial 800ms stream burst.
    res_timed = _run("run-timed", [
        (1, 15, _enc_step(1_764_000_100, 1_764_000_106)),
        (2, 132, _enc_step(1_764_000_106, 1_764_000_166)),
        (3, 15, _enc_step(1_764_000_167, 1_764_000_171)),
    ])
    assert res_timed["status"] == "success"
    assert res_timed["usage"]["model_calls"] == 2
    assert res_timed["usage"]["generation_ms"] == 10_000

    # Case 2: Multi-call untimed DB omits generation_ms instead of falling back to partial stream burst.
    res_untimed_multi = _run("run-untimed-multi", [
        (4, 15, b"dummy-call-1"),
        (5, 15, b"dummy-call-2"),
    ])
    assert res_untimed_multi["status"] == "success"
    assert res_untimed_multi["usage"]["model_calls"] == 2
    assert "generation_ms" not in res_untimed_multi["usage"]

    # Case 3: Single-call untimed DB safely falls back to normalizer streaming duration (800ms).
    res_untimed_single = _run("run-untimed-single", [
        (6, 15, b"dummy-single"),
    ])
    assert res_untimed_single["status"] == "success"
    assert res_untimed_single["usage"]["model_calls"] == 1
    assert res_untimed_single["usage"]["generation_ms"] == 800


def test_refresh_all_usage_endpoint_and_hourly_quota_sync_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    runtime = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    try:
        assert not hasattr(runtime, "refresh_all_profiles_usage")
        assert not hasattr(runtime, "_quota_sync_thread")
        assert not hasattr(agy_runtime, "next_hourly_quota_slot")
        monkeypatch.setattr(anti, "daemon", runtime)
        app = FastAPI()
        app.include_router(anti.router)
        client = TestClient(app)
        resp = client.post(
            "/api/anti/account-usage/refresh-all",
            headers={"X-GA-Hub-Action": "check-anti-usage"},
        )
        assert resp.status_code == 404
    finally:
        runtime.shutdown()


def test_usage_probe_stable_order_dedup_and_preserves_cache_on_empty(tmp_path, monkeypatch):
    import io
    import json
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    prof = agy_profile.add("Stable Quota")
    app_dir = agy_profile.profile_app_data_dir(prof.id)
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "valid-token", "refresh_token": "rtok"}}),
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc)
    # Reversed buckets + two Gemini 5h buckets that collapse to same display label + 180s skewed 100% resetTime
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "buckets": [
                    {
                        "id": "3p-weekly",
                        "window": "weekly",
                        "remaining_fraction": 0.65,
                        "reset_time": "2026-12-01T00:00:00Z",
                    },
                    {
                        "id": "gemini-argon-weekly",
                        "window": "weekly",
                        "remaining_fraction": 1.0,
                        "reset_time": (now + timedelta(days=7, seconds=180)).isoformat().replace("+00:00", "Z"),
                    },
                    {
                        "id": "gemini-5h-a",
                        "window": "5h",
                        "remaining_fraction": 0.8,
                        "reset_time": "2026-11-26T15:00:00Z",
                    },
                    {
                        "id": "gemini-5h-b",
                        "window": "5h",
                        "remaining_fraction": 0.4,
                        "reset_time": "2026-11-26T14:00:00Z",
                    },
                ],
            },
        },
    }
    return_empty = {"flag": False}

    class FakeGroup:
        def terminate(self, pid):
            return True

        def close(self):
            pass

    def fake_spawn(cmd, **kwargs):
        out = json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}) if return_empty["flag"] else json.dumps(payload)
        return SimpleNamespace(
            pid=8833,
            returncode=0,
            stdout=io.StringIO(out),
            stderr=io.StringIO(""),
            wait=lambda timeout=None: 0,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", fake_spawn)
    monkeypatch.setattr(agy_usage.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_usage.child_job, "forget", lambda pid: None)
    client = make_client(monkeypatch)

    resp = client.post(
        f"/api/anti/account-usage?profile_id={prof.id}",
        headers={"X-GA-Hub-Action": "check-anti-usage"},
    )
    assert resp.status_code == 200
    rows = resp.json()["rows"]
    assert [(r["model"], r["limit"], r["remaining_pct"]) for r in rows] == [
        ("Gemini", "Five Hour Limit Remaining", 40.0),
        ("Gemini Argon", "Weekly Limit Remaining", 100.0),
        ("Claude & GPT (shared)", "Weekly Limit Remaining", 65.0),
    ]
    assert rows[1].get("resets_at") is None

    # Transient empty probe must preserve existing cached quota rows on the profile.
    return_empty["flag"] = True
    empty_resp = client.post(
        f"/api/anti/account-usage?profile_id={prof.id}",
        headers={"X-GA-Hub-Action": "check-anti-usage"},
    )
    assert empty_resp.status_code == 200
    assert empty_resp.json()["rows"] == []

    listed = client.get("/api/anti/profiles").json()
    prof_entry = next(p for p in listed["profiles"] if p["id"] == prof.id)
    assert [(r["model"], r["remaining_pct"]) for r in prof_entry["usage"]["rows"]] == [
        ("Gemini", 40.0),
        ("Gemini Argon", 100.0),
        ("Claude & GPT (shared)", 65.0),
    ]










def test_ledger_split_models_quota_pools_and_legacy_backfill(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)

    ledger = agy_usage.AgyLedger(tmp_path / "split_ledger.sqlite3")
    # Simulate a legacy pre-upgrade row in usage_ledger without usage_ledger_models
    now_iso = datetime.now(timezone.utc).isoformat()
    with ledger._connect() as db, db:
        db.execute(
            "INSERT INTO usage_ledger (run_id, profile_id, model, model_group, status, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, thinking_tokens, model_calls, generation_ms, estimated_cost_usd, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run-legacy", "default", "gemini-3-pro-high", "gemini-3", "success", 1200, 100, 600, 0, 0, 1, 500, 0.0025, now_iso),
        )

    # Record a cross-family orchestrator split run (Gemini planner + Claude executor)
    ledger.record_run(
        "run-orch-split",
        "gemini-pro-orchestrator-neon",
        "success",
        profile_id="default",
        input_tokens=600_000,
        output_tokens=30_000,
        cache_read_tokens=200_000,
        cache_write_tokens=50_000,
        model_calls=3,
        generation_ms=1200,
        model_breakdown=[
            {
                "model": "gemini-4-neon",
                "display_name": "Gemini 4 Neon",
                "role": "planner",
                "calls": 1,
                "input_tokens": 200_000,
                "output_tokens": 10_000,
                "cache_read_tokens": 100_000,
                "cache_write_tokens": 0,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.465,
                "pricing_source": "catalog",
            },
            {
                "model": "claude-sonnet-5-5",
                "display_name": "Claude Sonnet 5.5",
                "role": "executor",
                "calls": 2,
                "input_tokens": 400_000,
                "output_tokens": 20_000,
                "cache_read_tokens": 100_000,
                "cache_write_tokens": 50_000,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.835,
                "pricing_source": "catalog",
            },
        ],
    )

    stats = ledger.stats(window_hours=24, profile_id="default")
    assert stats["total_runs"] == 2
    assert stats["estimated_cost_usd"] == pytest.approx(1.3025)
    by_model = {item["model"]: item for item in stats["by_model"]}
    assert set(by_model) == {"claude-sonnet-5-5", "gemini-4-neon", "gemini-3.1-pro"}
    assert by_model["claude-sonnet-5-5"]["roles"] == ["executor"]
    assert by_model["claude-sonnet-5-5"]["calls"] == 2
    assert by_model["gemini-4-neon"]["roles"] == ["planner"]
    assert by_model["gemini-3.1-pro"]["estimated_cost_usd"] == pytest.approx(0.0025)

    pools = {p["model_group"]: p for p in ledger.quota_pools("default")}
    assert pools["gemini-4"]["estimated_cost_7d_usd"] == pytest.approx(0.465)
    assert pools["claude-3p"]["estimated_cost_7d_usd"] == pytest.approx(0.835)
    assert pools["gemini-3"]["estimated_cost_7d_usd"] == pytest.approx(0.0025)

    ledger.delete_profile("default")
    after = ledger.stats(window_hours=24, profile_id="default")
    assert after["total_runs"] == 0
    assert after["by_model"] == []


def test_profile_manual_account_tier_patch_and_passive_protection(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    prof = agy_profile.add("工作号")
    client = make_client(monkeypatch)
    headers = {"X-GA-Hub-Action": "manage-agy-profiles"}

    # Empty patch payload is rejected with 422
    empty_resp = client.patch(f"/api/anti/profiles/{prof.id}", json={}, headers=headers)
    assert empty_resp.status_code == 422

    # Manually mark account tier as Ultra via PATCH
    patched = client.patch(
        f"/api/anti/profiles/{prof.id}",
        json={"account_tier": "ultra"},
        headers=headers,
    )
    assert patched.status_code == 200
    entry = patched.json()
    assert entry["id"] == prof.id
    assert entry["account_tier"] == "ultra"
    assert entry.get("account_tier_name") is None

    # Passive record_usage must NOT overwrite manually tagged tier
    agy_profile.record_usage(
        prof.id,
        "authenticated",
        [{"model": "Gemini", "limit": "Five Hour Limit Remaining", "remaining_pct": 88.0}],
        account_tier="free",
        account_tier_name="Free",
    )
    listed = client.get("/api/anti/profiles").json()
    entry_after_usage = next(p for p in listed["profiles"] if p["id"] == prof.id)
    assert entry_after_usage["account_tier"] == "ultra"
    assert entry_after_usage.get("account_tier_name") is None

    # Clearing tier with empty string removes manual override and allows passive extraction again
    cleared = client.patch(
        f"/api/anti/profiles/{prof.id}",
        json={"account_tier": ""},
        headers=headers,
    )
    assert cleared.status_code == 200
    entry_cleared = cleared.json()
    assert entry_cleared["id"] == prof.id
    assert entry_cleared.get("account_tier") is None
    assert entry_cleared.get("account_tier_name") is None

    agy_profile.record_usage(
        prof.id,
        "authenticated",
        [{"model": "Gemini", "limit": "Five Hour Limit Remaining", "remaining_pct": 85.0}],
        account_tier="pro",
        account_tier_name="Google AI Pro",
    )
    listed_again = client.get("/api/anti/profiles").json()
    entry_passive = next(p for p in listed_again["profiles"] if p["id"] == prof.id)
    assert entry_passive["account_tier"] == "pro"
    assert entry_passive["account_tier_name"] == "Google AI Pro"


def test_merge_subagent_usage_and_ledger_role_ordering(tmp_path, monkeypatch):
    from server.services import agy_models, agy_pricing

    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_pricing._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_models._paths, "ADMIN_DATA", tmp_path)

    # Parent ACP reported exclusive input (500 uncached, 1000 cached_read); subagent includes pure thinking step.
    merged = agy_runtime._merge_subagent_usage(
        {
            "input_tokens": 500,
            "cache_read_tokens": 1000,
            "cache_write_tokens": 0,
            "output_tokens": 100,
            "thinking_tokens": 20,
            "model_calls": 1,
            "generation_ms": 2500,
        },
        [
            {
                "role": "subagent",
                "model": "gemini-3.8-flash",
                "input_tokens": 2000,
                "cache_read_tokens": 3000,
                "cache_write_tokens": 100,
                "output_tokens": 250,
                "thinking_tokens": 50,
            },
            {
                "role": "subagent",
                "model": "gemini-3.8-flash",
                "input_tokens": 400,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 300,
            },
        ],
    )
    # Parent normalized inclusive input = 1500; subagent total input = 5100 + 400 = 5500 -> 7000
    assert merged["input_tokens"] == 7000
    assert merged["cache_read_tokens"] == 4000
    assert merged["cache_write_tokens"] == 100
    assert merged["output_tokens"] == 650
    assert merged["thinking_tokens"] == 370
    assert merged["model_calls"] == 3
    assert "generation_ms" not in merged

    ledger = agy_usage.AgyLedger(tmp_path / "usage.sqlite3")
    cost_info = agy_pricing.calculate_run_cost(
        model="gemini-4-neon",
        usage=merged,
        step_usages=[
            {
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-4-neon",
                "input_tokens": 500,
                "cache_read_tokens": 1000,
                "output_tokens": 100,
                "thinking_tokens": 20,
            },
            {
                "role": "subagent",
                "kind": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-3.8-flash",
                "input_tokens": 2000,
                "cache_read_tokens": 3000,
                "cache_write_tokens": 100,
                "output_tokens": 250,
                "thinking_tokens": 50,
            },
            {
                "role": "subagent",
                "kind": "PLANNER_RESPONSE",
                "step_index": 2,
                "model": "gemini-3.8-flash",
                "input_tokens": 400,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 300,
            },
        ],
    )
    ledger.record_run(
        "run-subagent-1",
        "gemini-4-neon",
        "success",
        profile_id="default",
        input_tokens=merged["input_tokens"],
        output_tokens=merged["output_tokens"],
        cache_read_tokens=merged["cache_read_tokens"],
        cache_write_tokens=merged["cache_write_tokens"],
        thinking_tokens=merged["thinking_tokens"],
        model_calls=merged["model_calls"],
        generation_ms=merged.get("generation_ms", 0),
        estimated_cost_usd=cost_info["estimated_cost_usd"],
        model_breakdown=cost_info["model_breakdown"],
    )
    # Record a second same-model run where gemini-3.8-flash acts as compaction to verify role ordering.
    ledger.record_run(
        "run-subagent-2",
        "gemini-3.8-flash",
        "success",
        profile_id="default",
        input_tokens=1000,
        output_tokens=50,
        model_calls=1,
        model_breakdown=[
            {
                "model": "gemini-3.8-flash",
                "display_name": "Gemini 3.8 Flash",
                "role": "compaction",
                "calls": 1,
                "input_tokens": 1000,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.0001,
                "pricing_source": "catalog",
            }
        ],
    )
    stats = ledger.stats(window_hours=24, profile_id="default")
    assert stats["model_calls"] == 4
    assert stats["tokens_per_sec"] == 0.0
    by_model = {item["model"]: item for item in stats["by_model"]}
    assert by_model["gemini-3.8-flash"]["roles"] == ["subagent", "compaction"]
    assert by_model["gemini-3.8-flash"]["calls"] == 3
    assert by_model["gemini-4-neon"]["calls"] == 1


def test_backfill_usage_from_step_usages_covers_cancelled_and_stale_updates():
    steps = [
        {
            "kind": "PLANNER_RESPONSE",
            "step_index": 1,
            "model": "gemini-4-neon",
            "input_tokens": 500,
            "cache_read_tokens": 1_500,
            "cache_write_tokens": 200,
            "output_tokens": 120,
            "thinking_tokens": 40,
        },
        {
            "kind": "PLANNER_RESPONSE",
            "step_index": 2,
            "model": "gemini-4-neon",
            "input_tokens": 300,
            "cache_read_tokens": 2_000,
            "cache_write_tokens": 0,
            "output_tokens": 80,
            "thinking_tokens": 20,
        },
    ]

    # 1. Empty ACP usage (e.g., cancelled before session/prompt responds) backfills inclusive totals + calls.
    from_empty = agy_runtime._backfill_usage_from_step_usages({}, steps, has_prompt_result_usage=False)
    assert from_empty["input_tokens"] == 4_500
    assert from_empty["cache_read_tokens"] == 3_500
    assert from_empty["cache_write_tokens"] == 200
    assert from_empty["output_tokens"] == 200
    assert from_empty["thinking_tokens"] == 60
    assert from_empty["model_calls"] == 2

    # 2. Stale mid-turn usage_update (< step totals) is upgraded when no final prompt result arrived.
    from_stale = agy_runtime._backfill_usage_from_step_usages(
        {"input_tokens": 2_200, "cache_read_tokens": 1_500, "output_tokens": 120},
        steps,
        has_prompt_result_usage=False,
    )
    assert from_stale["input_tokens"] == 4_500
    assert from_stale["output_tokens"] == 200
    assert from_stale["model_calls"] == 2

    # 3. Canonical final prompt result usage is preserved verbatim even if step sums differ.
    preserved = agy_runtime._backfill_usage_from_step_usages(
        {"input_tokens": 2_000, "cache_read_tokens": 1_000, "output_tokens": 150, "model_calls": 2},
        steps,
        has_prompt_result_usage=True,
    )
    assert preserved["input_tokens"] == 2_000
    assert preserved["output_tokens"] == 150
    assert preserved["model_calls"] == 2


def test_cancelled_turn_backfills_usage_calls_ttft_and_cost_when_acp_omits_usage(tmp_path, monkeypatch):
    import json
    from server.services import agy_protocol

    conv_id = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    log_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    transcript = log_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-cancel-usage",
        workspace=tmp_path,
        executable="agy",
        version="1.5.2",
    )

    class DummyProc:
        pid = 999
        stdin = None
        stdout = None

        def poll(self):
            return None

    def fake_rpc(method, params=None, *, timeout=60.0, cancel_event=None):
        if method == "initialize":
            return {"agentInfo": {"version": "1.5.2"}, "agentCapabilities": {"loadSession": True}}
        if method == "session/resume":
            raise agy_profile.AgyProfileError(502, "resume unsupported")
        if method == "session/load":
            return {
                "sessionId": conv_id,
                "models": {"currentModelId": "gemini-4-neon-high", "availableModels": [{"modelId": "gemini-4-neon-high"}]},
            }
        return {}

    rt_tmp = tmp_path / "rt-cancel-usage"
    rt_tmp.mkdir()
    monkeypatch.setattr(worker, "_rpc", fake_rpc)
    monkeypatch.setattr(agy_runtime.agy_profile, "activate_profile_in_workspace", lambda pid: None)
    monkeypatch.setattr(agy_runtime.agy_profile, "acp_spawn_command", lambda *a, **kw: ["agy"])
    monkeypatch.setattr(agy_runtime.agy_profile, "clean_agy_env", lambda *a, **kw: {})
    monkeypatch.setattr(agy_runtime.agy_profile, "make_runtime_temp_dir", lambda pid: rt_tmp)
    monkeypatch.setattr(agy_runtime.agy_profile, "claim_workspace_lock", lambda: None)
    monkeypatch.setattr(agy_runtime.agy_profile, "release_workspace_lock", lambda: None)
    monkeypatch.setattr(agy_runtime.child_job, "spawn", lambda *a, **kw: DummyProc())
    real_thread_cls = threading.Thread
    monkeypatch.setattr(agy_runtime.threading, "Thread", lambda *a, **kw: SimpleNamespace(start=lambda: None))

    mono = [2000.0]
    monkeypatch.setattr(agy_protocol.time, "monotonic", lambda: mono[0])

    assert worker.ensure_started(resume_conversation=conv_id, add_dirs=()) == conv_id

    prompt_sent = threading.Event()

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            mono[0] += 0.75
            worker._handle_session_update({
                "sessionId": conv_id,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial "}},
            })
            # Write incremental transcript steps before abrupt cancel without ever resolving session/prompt.
            transcript.write_text(
                "\n".join([
                    json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "model": "gemini-4-neon",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 20_000,
                        "output_tokens": 300,
                        "thinking_tokens": 50,
                    }),
                    json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "step_index": 2,
                        "model": "gemini-4-neon",
                        "input_tokens": 5_000,
                        "cache_read_tokens": 10_000,
                        "output_tokens": 200,
                        "thinking_tokens": 0,
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            prompt_sent.set()
        elif method == "session/cancel":
            # Force-cancel does not wait for prompt RPC reply; normal path can also leave RPC unresolved.
            pass

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    prepared_cursors: list[dict] = []
    box: dict = {}
    t = real_thread_cls(
        target=lambda: box.setdefault("res", worker.run_turn(
            run_id="run-cancel-usage",
            prompt_text="work then cancel",
            model="gemini-4-neon-high",
            effort="high",
            mode="accept-edits",
            permission_mode="auto",
            resume_conversation=conv_id,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda e: None,
            on_turn_prepared=prepared_cursors.append,
        )),
        daemon=True,
    )
    t.start()
    assert prompt_sent.wait(2.0)
    assert len(prepared_cursors) == 1
    assert prepared_cursors[0]["conversation_id"] == conv_id
    assert prepared_cursors[0]["effective_model"] == "gemini-4-neon-high"
    assert prepared_cursors[0]["transcript_offset"] == 0
    worker.cancel_turn(force=True)
    t.join(timeout=2.0)
    assert not t.is_alive()

    res = box["res"]
    assert res["status"] == "cancelled"
    usage = res["usage"]
    assert usage["input_tokens"] == 45_000
    assert usage["cache_read_tokens"] == 30_000
    assert usage["output_tokens"] == 500
    assert usage["thinking_tokens"] == 50
    assert usage["model_calls"] == 2
    assert usage["avg_ttft_ms"] == 750
    assert usage["ttft_samples"] == 1
    assert usage["estimated_cost_usd"] > 0
    assert usage["model_breakdown"][0]["calls"] == 2


def test_models_sync_prunes_stale_prefers_acp_and_filters_legacy_safely(tmp_path, monkeypatch):
    from server.services import agy_models

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    agy_models.reset_cache()
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    # Seed agy_models.json with stale retired models and an active model that already has ACP efforts.
    agy_models.save_profile_catalog(
        "default",
        [
            {"id": "retired-model-old", "display_name": "Retired Old"},
            {"id": "gemini-2.5-pro", "display_name": "Gemini 2.5 Pro"},
            {"id": "gemini-4-hydrogen", "display_name": "Gemini 4 Hydrogen", "efforts": ["low", "high"]},
        ],
        source="cli",
    )

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    monkeypatch.setattr(
        mgr,
        "_fetch_acp_models",
        lambda pid: [
            {"id": "gemini-4-neon", "display_name": "Gemini 4 Neon", "efforts": ["low", "high", "xhigh"]},
            {"id": "gemini-4-hydrogen", "display_name": "Gemini 4 Hydrogen", "efforts": ["low", "medium", "high"], "is_default": True},
            {"id": "gemini-3.8-flash", "display_name": "Gemini 3.8 Flash"},
            {"id": "gemini-pro-orchestrator-neon", "display_name": "Orchestrator (Neon)", "is_orchestrator": True},
        ],
    )

    synced = mgr.sync_models("default")
    assert synced["source"] == "acp"
    assert synced["filtered_legacy_count"] == 1
    assert [m["id"] for m in synced["items"]] == [
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-pro-orchestrator-neon",
    ]
    # Persisted snapshot pruned retired-model-old & gemini-2.5-pro completely.
    raw_items, raw_meta = agy_models.profile_catalog("default", apply_legacy_filter=False)
    assert [m["id"] for m in raw_items] == [
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-pro-orchestrator-neon",
    ]
    assert raw_meta["source"] == "acp"

    # Toggling hide_legacy_models=False reveals gemini-3.8-flash immediately without upstream sync.
    agy_models.patch_user_config(hide_legacy_models=False)
    unfiltered = mgr.models_catalog_info("default", force_refresh=False)
    assert unfiltered["filtered_legacy_count"] == 0
    assert "gemini-3.8-flash" in [m["id"] for m in unfiltered["items"]]

    # Re-enabling filter keeps protected preset/default models visible even if legacy.
    agy_models.patch_user_config(
        hide_legacy_models=True,
        orchestrator_presets=[{"id": "preset-1", "name": "Legacy Test", "planner": "gemini-3.8-flash-high", "executor": "gemini-4-hydrogen-high"}],
    )
    protected_view = mgr.models_catalog_info("default", force_refresh=False)
    assert "gemini-3.8-flash" in [m["id"] for m in protected_view["items"]]

    # When ACP probe fails during non-forced read, fall back to cached disk catalog; forced sync raises.
    agy_models.patch_user_config(
        orchestrator_presets=[dict(p) for p in agy_models.DEFAULT_ORCHESTRATOR_PRESETS],
    )
    monkeypatch.setattr(
        mgr,
        "_fetch_acp_models",
        lambda pid: (_ for _ in ()).throw(agy_runtime.AgyProfileError(503, "acp unavailable")),
    )
    with pytest.raises(agy_runtime.AgyProfileError) as exc_info:
        mgr.sync_models("default")
    assert exc_info.value.status == 503

    # _record_models from an ACP session also replaces stale entries instead of merging forever.
    mgr._record_models("default", [{"id": "gemini-4-carbon", "display_name": "Gemini 4 Carbon"}])
    after_record, _ = agy_models.profile_catalog("default", apply_legacy_filter=False)
    assert [m["id"] for m in after_record] == ["gemini-4-carbon"]


def test_fetch_acp_models_reads_curated_session_new_catalog(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")

    written_methods: list[str] = []

    class FakeStdin(io.StringIO):
        def __init__(self, out_q):
            super().__init__()
            self._out_q = out_q

        def write(self, s):
            import json as _json

            for line in s.splitlines():
                if not line.strip():
                    continue
                req = _json.loads(line)
                written_methods.append(req["method"])
                if req["method"] == "initialize":
                    self._out_q.append(_json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": 1}}) + "\n")
                elif req["method"] == "authenticate":
                    self._out_q.append(_json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {}}) + "\n")
                elif req["method"] == "session/new":
                    self._out_q.append(_json.dumps({
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {
                            "sessionId": "probe-s1",
                            "configOptions": [
                                {
                                    "id": "model",
                                    "category": "model",
                                    "currentValue": "gemini-4-neon",
                                    "options": [
                                        {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                                        {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
                                    ],
                                }
                            ],
                            "models": {
                                "currentModelId": "gemini-4-neon-high",
                                "availableModels": [
                                    {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
                                    {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                                    {"modelId": "gemini-2.5-pro-high", "name": "Gemini 2.5 Pro (High)"},
                                ],
                            },
                        },
                    }) + "\n")
            return len(s)

    class FakeStdout:
        def __init__(self, buf: list[str]):
            self._buf = buf

        def __iter__(self):
            import time as _time

            while True:
                if self._buf:
                    yield self._buf.pop(0)
                    if len(written_methods) >= 3 and not self._buf:
                        break
                else:
                    _time.sleep(0.005)

        def close(self):
            pass

    class FakeProc:
        def __init__(self):
            self.pid = 42424
            buf: list[str] = []
            self.stdin = FakeStdin(buf)
            self.stdout = FakeStdout(buf)
            self.stderr = io.StringIO("")

    class FakeGroup:
        def terminate(self, pid):
            pass

        def close(self):
            pass

    monkeypatch.setattr(agy_runtime.child_job, "spawn", lambda *a, **kw: FakeProc())
    monkeypatch.setattr(agy_runtime.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    items = mgr._fetch_acp_models("default")
    assert written_methods == ["initialize", "authenticate", "session/new"]
    assert [m["id"] for m in items] == ["gemini-4-neon", "gemini-4-hydrogen"]
    assert items[0]["efforts"] == ["low", "high"]
    assert items[0].get("is_default") is True


def test_schedule_wait_survives_inactivity_and_holds_post_settle(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.12)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.18)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.06)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 0.12)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 0.18)
    monkeypatch.setattr(agy_runtime, "SCHEDULE_WAIT_GRACE", 0.25)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.04)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 0.08)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-sched", tmp_path)
    worker.acp_session_id = "acp-sched"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-sched"}
    worker.proc = SimpleNamespace(pid=7401, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-sched")

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-sched", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-sched", prompt_text="wait on build", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        # Schedule immediately finishes as `completed`, followed by status prose and prompt end_turn.
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-sched",
                "kind": "other",
                "title": "Run schedule",
                "status": "in_progress",
                "rawInput": {"DurationSeconds": "0.5", "TimerCondition": "any", "Prompt": "check"},
            }
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-sched", "status": "completed"}
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "正在等待后台检查"}}
        })
        with worker._rpc_lock:
            entry = worker._pending_rpcs.pop(prompt_req[-1], None)
        assert entry is not None
        entry[1]["result"] = {"stopReason": "end_turn"}
        entry[0].set()
        if entry[2] is not None:
            entry[2].set()

        # Wait past INACTIVITY_TIMEOUT (0.12s), POST_SETTLE_DEBOUNCE (0.06s), and ACTIVE_TOOL_SILENT_TIMEOUT (0.18s).
        time.sleep(0.24)
        assert t.is_alive()

        # Timer wakes up -> agent inspects task and emits final conclusion.
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-manage",
                "kind": "other",
                "title": "Run manage_task",
                "status": "completed",
                "rawInput": {"Action": "status", "TaskId": "task-1"},
            }
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "全部校验已通过"}}
        })
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-sched")

    assert box["result"]["status"] == "success"
    assert box["result"]["answer"] == "全部校验已通过"
    assert any(e.get("type") == "step.update" and e.get("step", {}).get("tool") == "agy_wait" and e["step"]["state"] == "ACTIVE" for e in events)
    assert any(e.get("type") == "step.update" and e.get("step", {}).get("tool") == "agy_wait" and e["step"]["state"] == "DONE" for e in events)
    mgr.shutdown()


def test_disk_task_log_growth_prevents_silent_tool_timeout(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.12)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.18)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.04)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 10.0)

    tasks_dir = tmp_path / "agy-profiles" / "workspace" / "home" / ".gemini" / "antigravity-cli" / "brain" / "acp-disk-log" / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-disk", tmp_path)
    worker.acp_session_id = "acp-disk-log"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-disk-log"}
    worker.proc = SimpleNamespace(pid=7501, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-disk-log")

    prompt_req: list[int] = []
    prompt_sent = threading.Event()

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-disk", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-disk", prompt_text="long cmd", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-cmd-disk",
                "kind": "execute",
                "title": "run_command",
                "status": "in_progress",
            }
        })
        task_log = tasks_dir / "task-99.log"
        # Appending log chunks on disk across 0.35s (> 0.18s ACTIVE_TOOL_SILENT_TIMEOUT) prevents timeout.
        for idx in range(5):
            time.sleep(0.07)
            with task_log.open("a", encoding="utf-8") as fh:
                fh.write(f"tick {idx}\n")
        assert t.is_alive()

        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-cmd-disk", "status": "completed"}
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "命令完成"}}
        })
        with worker._rpc_lock:
            entry = worker._pending_rpcs.pop(prompt_req[-1], None)
        assert entry is not None
        entry[1]["result"] = {"stopReason": "end_turn"}
        entry[0].set()
        if entry[2] is not None:
            entry[2].set()
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-disk")

    assert box["result"]["status"] == "success"
    assert box["result"]["answer"] == "命令完成"
    mgr.shutdown()


def test_wait_heartbeat_fast_initial_delay_and_immediate_close(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.15)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.15)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 0.08)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 0.22)
    monkeypatch.setattr(agy_runtime, "SCHEDULE_WAIT_GRACE", 0.25)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 10.0)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-fast-hb", tmp_path)
    worker.acp_session_id = "acp-fast-hb"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-fast-hb"}
    worker.proc = SimpleNamespace(pid=7601, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-fast-hb")

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-fast-hb", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-fast-hb", prompt_text="schedule timer", model="gemini-4-hydrogen-high",
            effort="high", mode="plan", permission_mode="approval-required",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-sched-fast",
                "kind": "other",
                "title": "Run schedule",
                "status": "in_progress",
                "rawInput": {"DurationSeconds": "0.5", "TimerCondition": "any", "Prompt": "check"},
            }
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-sched-fast", "status": "completed"}
        })
        with worker._rpc_lock:
            entry = worker._pending_rpcs.pop(prompt_req[-1], None)
        assert entry is not None
        entry[1]["result"] = {"stopReason": "end_turn"}
        entry[0].set()
        if entry[2] is not None:
            entry[2].set()

        # Wait past WAIT_HEARTBEAT_INITIAL_DELAY (0.05s) while well below WAIT_HEARTBEAT_INTERVAL (10.0s).
        time.sleep(0.16)
        assert t.is_alive()
        active_hbs = [
            e["step"] for e in events
            if e.get("type") == "step.update" and e.get("step", {}).get("tool") == "agy_wait" and e["step"].get("state") == "ACTIVE"
        ]
        assert active_hbs
        assert active_hbs[-1].get("wait_kind") == "schedule"
        assert isinstance(active_hbs[-1].get("wait_until"), float)

        # Emitting message text while completing must close the heartbeat immediately.
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "继续回复"}}
        })
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-fast-hb")

    done_hbs = [
        e["step"] for e in events
        if e.get("type") == "step.update" and e.get("step", {}).get("tool") == "agy_wait" and e["step"].get("state") == "DONE"
    ]
    assert done_hbs
    mgr.shutdown()


def test_wait_heartbeat_tiered_thresholds_long_schedule_vs_short_wait(tmp_path):
    from server.services import agy_protocol

    assert agy_runtime.WAIT_HEARTBEAT_INITIAL_DELAY == 60.0
    assert agy_runtime.WAIT_HEARTBEAT_LONG_SCHEDULE_THRESHOLD == 60.0
    assert agy_runtime.WAIT_HEARTBEAT_SCHEDULE_EARLY_DELAY == 3.0
    assert agy_runtime.WAIT_HEARTBEAT_INTERVAL == 30.0

    assert agy_runtime._format_elapsed_cn(15) == "15s"
    assert agy_runtime._format_elapsed_cn(60) == "1 分钟"
    assert agy_runtime._format_elapsed_cn(75) == "1 分 15 秒"
    assert agy_runtime._format_elapsed_cn(3600) == "1 小时"
    assert agy_runtime._format_elapsed_cn(3900) == "1 小时 5 分"

    events: list[dict] = []
    turn = agy_runtime._ActiveTurn("r-tier", "accept-edits", "auto", tmp_path, [tmp_path], events.append)
    clock = [1000.0]
    turn.normalizer = agy_protocol.SessionUpdateNormalizer(clock=lambda: clock[0])
    turn.last_activity = 1000.0
    turn.last_acp_activity = 1000.0
    turn.last_progress_at = 1000.0
    empty_disk = agy_protocol.DiskActivitySnapshot(progressed=False, has_running_tasks=False)

    # 1. Normal command (even with NotificationTimeoutSeconds=300) stays quiet below 60s and emits at 60s.
    turn.normalizer.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-cmd",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": "npm run build", "NotificationTimeoutSeconds": 300},
    })
    assert agy_runtime._wait_heartbeat_initial_delay(turn, empty_disk, 1005.0) == (60.0, False)
    assert agy_runtime._wait_heartbeat_wake_step(turn, empty_disk, 1010.0) == pytest.approx(50.0)
    last_hb = agy_runtime._emit_wait_heartbeat_if_due(turn, empty_disk, 1059.0, 1000.0)
    assert last_hb == 1000.0
    assert events == []

    # 2. Boundary explicit schedule == 60s does NOT promote early (strictly > 60s required).
    clock[0] = 1010.0
    turn.last_progress_at = 1010.0
    turn.last_acp_activity = 1010.0
    turn.normalizer.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-60",
        "kind": "other",
        "title": "Run schedule",
        "status": "in_progress",
        "rawInput": {"DurationSeconds": "60"},
    })
    turn.normalizer.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-sched-60",
        "status": "completed",
    })
    assert agy_runtime._wait_heartbeat_initial_delay(turn, empty_disk, 1015.0) == (60.0, False)
    last_hb = agy_runtime._emit_wait_heartbeat_if_due(turn, empty_disk, 1015.0, 1010.0)
    assert events == []

    # Clear boundary schedule via manage_task, advance normal command past 60s -> emits with minute text.
    turn.normalizer.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-manage-clear",
        "kind": "other",
        "title": "Run manage_task",
        "status": "completed",
        "rawInput": {"Action": "status", "TaskId": "t-1"},
    })
    events.clear()
    clock[0] = 1070.0
    turn.normalizer._scheduled_waits.clear()
    last_hb = agy_runtime._emit_wait_heartbeat_if_due(turn, empty_disk, 1070.0, 1010.0)
    assert last_hb == 1070.0
    assert len(events) == 1
    assert events[0]["step"]["tool"] == "agy_wait"
    assert "1 分钟" in events[0]["step"]["detail"]

    # 3. Explicit long schedule (> 60s) emits after 3s of ACP quiet even when disk logs bump last_progress_at.
    events2: list[dict] = []
    turn2 = agy_runtime._ActiveTurn("r-tier-long", "accept-edits", "auto", tmp_path, [tmp_path], events2.append)
    clock2 = [2000.0]
    turn2.normalizer = agy_protocol.SessionUpdateNormalizer(clock=lambda: clock2[0])
    turn2.last_activity = 2000.0
    turn2.last_acp_activity = 2000.0
    turn2.last_progress_at = 2002.5  # Recent disk log activity
    turn2.normalizer.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-long",
        "kind": "other",
        "title": "Run schedule",
        "status": "in_progress",
        "rawInput": {"DurationSeconds": "120"},
    })
    turn2.normalizer.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-sched-long",
        "status": "completed",
    })
    disk_timer = agy_protocol.DiskActivitySnapshot(
        progressed=True,
        has_running_tasks=True,
        wait_remaining_seconds=117.0,
        running_task_count=1,
        wait_duration_seconds=120.0,
    )
    assert agy_runtime._wait_heartbeat_initial_delay(turn2, disk_timer, 2002.9) == (3.0, True)
    assert agy_runtime._emit_wait_heartbeat_if_due(turn2, disk_timer, 2002.9, 2000.0) == 2000.0
    assert events2 == []

    clock2[0] = 2003.1
    assert agy_runtime._emit_wait_heartbeat_if_due(turn2, disk_timer, 2003.1, 2000.0) == 2003.1
    assert len(events2) == 1
    assert events2[0]["step"]["tool"] == "agy_wait"
    assert events2[0]["step"]["wait_kind"] == "schedule"


def test_run_turn_emits_periodic_usage_snapshots_across_wait_and_post_settle(tmp_path, monkeypatch):
    import json
    import sqlite3
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 2.0)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 2.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 2.0)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "USAGE_SNAPSHOT_INTERVAL", 0.05)
    monkeypatch.setattr(agy_runtime, "USAGE_SNAPSHOT_FALLBACK_INTERVAL", 0.05)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    acp_sid = "33333333-3333-3333-3333-333333333333"
    sub_sid = "44444444-4444-4444-4444-444444444444"

    (app_dir / "conversations").mkdir(parents=True, exist_ok=True)
    db_conv = sqlite3.connect(app_dir / "conversations" / f"{acp_sid}.db")
    db_conv.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    db_conv.commit()

    parent_log = app_dir / "brain" / acp_sid / ".system_generated" / "logs" / "transcript.jsonl"
    parent_log.parent.mkdir(parents=True, exist_ok=True)
    parent_log.write_text("", encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-snap", tmp_path)
    worker.acp_session_id = acp_sid
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": acp_sid}
    worker.proc = SimpleNamespace(pid=7602, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    snapshots: list[dict] = []
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-snap", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-snap",
            prompt_text="long task",
            model="gemini-4-hydrogen-high",
            effort="high",
            mode="accept-edits",
            permission_mode="auto",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=events.append,
            on_usage_snapshot=snapshots.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)

        # Write first step while Loop 1 is waiting (including brief approval state).
        db_conv.execute("INSERT INTO steps VALUES (1, 15, ?)", (b"s1",))
        db_conv.commit()
        with parent_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "step_index": 1,
                "model": "gemini-4-hydrogen",
                "input_tokens": 1000,
                "output_tokens": 100,
                "created_at": "2026-11-30T00:05:00Z",
            }) + "\n")

        deadline = time.monotonic() + 2.0
        while not snapshots and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(snapshots) == 1
        assert snapshots[0]["input_tokens"] == 1000
        assert snapshots[0]["model_calls"] == 1

        # Same transcript without changes must NOT emit duplicate snapshot.
        time.sleep(0.12)
        assert len(snapshots) == 1

        # Spawn detached subagent & settle main prompt -> enters Loop 2 (post-settle hold).
        sub_meta = app_dir / "brain" / acp_sid / ".system_generated" / "subagents" / f"{sub_sid}.json"
        sub_meta.parent.mkdir(parents=True, exist_ok=True)
        sub_meta.write_text(json.dumps({"conversationId": sub_sid, "state": "SUBAGENT_STATE_RUNNING"}), encoding="utf-8")
        sub_inbox = app_dir / "brain" / sub_sid / ".system_generated" / "messages" / "m1.json"
        sub_inbox.parent.mkdir(parents=True, exist_ok=True)
        sub_inbox.write_text(json.dumps({
            "sender": acp_sid,
            "sourceMetadata": {"tool": {"conversationId": acp_sid, "toolCall": {"id": "tc-sub-1", "name": "invoke_subagent"}}},
        }), encoding="utf-8")
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call", "toolCallId": "tc-sub-1", "kind": "other", "title": "invoke_subagent", "status": "completed"}
        })
        with worker._rpc_lock:
            entry = worker._pending_rpcs.pop(prompt_req[-1], None)
        assert entry is not None
        entry[1]["result"] = {"stopReason": "end_turn"}
        entry[0].set()
        if entry[2] is not None:
            entry[2].set()

        sub_log = app_dir / "brain" / sub_sid / ".system_generated" / "logs" / "transcript.jsonl"
        sub_log.parent.mkdir(parents=True, exist_ok=True)
        sub_log.write_text(json.dumps({
            "type": "PLANNER_RESPONSE",
            "step_index": 1,
            "model": "gemini-3.8-flash",
            "input_tokens": 500,
            "output_tokens": 50,
            "created_at": "2026-11-30T00:06:00Z",
        }) + "\n", encoding="utf-8")

        deadline = time.monotonic() + 2.0
        while len(snapshots) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(snapshots) >= 2
        assert snapshots[-1]["input_tokens"] == 1500
        assert snapshots[-1]["model_calls"] == 2
        assert len(snapshots[-1].get("_usage_slices") or []) == 2

        # Mark child killed and finish cleanly.
        sub_meta.write_text(json.dumps({"conversationId": sub_sid, "state": "SUBAGENT_STATE_KILLED"}), encoding="utf-8")
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        db_conv.close()
        mgr.unregister_turn(db, "r-snap")
        mgr.shutdown()


def test_ledger_legacy_migration_time_slices_cross_midnight_option_a_and_zero_wipe(tmp_path, monkeypatch):
    import sqlite3
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)

    # 1. Simulate legacy DB where usage_ledger_models lacks bucket_at column.
    db_path = tmp_path / "legacy_migrate.sqlite3"
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    local_now = datetime.now().astimezone()
    yesterday_dt = (local_now.replace(hour=23, minute=50, second=0, microsecond=0) - timedelta(days=1)).astimezone(timezone.utc)
    today_dt = local_now.replace(hour=0, minute=15, second=0, microsecond=0).astimezone(timezone.utc)
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE usage_ledger (
                run_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL DEFAULT 'default',
                model TEXT NOT NULL, model_group TEXT NOT NULL, status TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0, cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                thinking_tokens INTEGER NOT NULL DEFAULT 0, model_calls INTEGER NOT NULL DEFAULT 0,
                generation_ms INTEGER NOT NULL DEFAULT 0, estimated_cost_usd REAL NOT NULL DEFAULT 0,
                model_breakdown_json TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE usage_ledger_models (
                run_id TEXT NOT NULL, profile_id TEXT NOT NULL DEFAULT 'default',
                model TEXT NOT NULL, display_name TEXT NOT NULL DEFAULT '',
                model_group TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'model',
                calls INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0, thinking_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL NOT NULL DEFAULT 0, pricing_source TEXT NOT NULL DEFAULT 'catalog',
                created_at TEXT NOT NULL, PRIMARY KEY (run_id, model, role)
            );
            CREATE TABLE quota_state (
                profile_id TEXT NOT NULL DEFAULT 'default', model_group TEXT NOT NULL,
                cooldown_until TEXT, calibrated_remaining_pct REAL, calibrated_at TEXT, calibrated_note TEXT,
                PRIMARY KEY (profile_id, model_group)
            );
        """)
        conn.execute(
            "INSERT INTO usage_ledger VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("old-run", "default", "gemini-4-hydrogen", "gemini-4", "success", 200, 50, 0, 0, 0, 1, 0, 0.01, None, today_dt.isoformat()),
        )
        conn.execute(
            "INSERT INTO usage_ledger_models VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("old-run", "default", "gemini-4-hydrogen", "Gemini 4 Hydrogen", "gemini-4", "model", 1, 200, 50, 0, 0, 0, 0.01, "catalog", today_dt.isoformat()),
        )
        conn.commit()

    ledger = agy_usage.AgyLedger(db_path)
    s0 = ledger.stats(today=True)
    assert s0["total_runs"] == 1
    assert s0["total_tokens"] == 250

    # 2. Cross-midnight active run split across yesterday + today slices (Option A).
    # Record run under yesterday's usage_ledger.created_at by patching datetime once on first insert,
    # or writing slices spanning yesterday_dt and today_dt.
    ledger.record_run(
        "cross-run",
        "gemini-4-hydrogen",
        "running",
        profile_id="default",
        input_tokens=1_500,
        output_tokens=300,
        model_calls=3,
        estimated_cost_usd=0.06,
        model_slices=[
            {
                "bucket_at": yesterday_dt.replace(minute=45).isoformat(),
                "created_at": yesterday_dt.isoformat(),
                "model": "gemini-4-hydrogen",
                "display_name": "Gemini 4 Hydrogen",
                "role": "model",
                "calls": 1,
                "input_tokens": 500,
                "output_tokens": 100,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.02,
                "pricing_source": "catalog",
            },
            {
                "bucket_at": today_dt.replace(minute=15).isoformat(),
                "created_at": today_dt.isoformat(),
                "model": "gemini-4-hydrogen",
                "display_name": "Gemini 4 Hydrogen",
                "role": "subagent",
                "calls": 2,
                "input_tokens": 1_000,
                "output_tokens": 200,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.04,
                "pricing_source": "catalog",
            },
        ],
    )
    # Force usage_ledger.created_at to yesterday to simulate a run started before midnight.
    with ledger._connect() as db, db:
        db.execute("UPDATE usage_ledger SET created_at=? WHERE run_id='cross-run'", (yesterday_dt.isoformat(),))

    today_stats = ledger.stats(today=True)
    # Option A: cross-run has a slice today, so today counts BOTH old-run and cross-run!
    assert today_stats["total_runs"] == 2
    assert today_stats["success_runs"] == 1
    assert today_stats["active_runs"] == 1
    assert today_stats["failed_runs"] == 0
    # Today token/call/cost exclude yesterday's 500 in + 100 out (only 250 from old-run + 1200 from cross-run's today slice).
    assert today_stats["total_tokens"] == 1450
    assert today_stats["model_calls"] == 3
    assert today_stats["estimated_cost_usd"] == pytest.approx(0.05)

    # 3. Zero-wipe protection: passing empty metrics on error keeps metrics/slices and only updates status.
    ledger.record_run("cross-run", "gemini-4-hydrogen", "cli_error", profile_id="default")
    after_err = ledger.stats(today=True)
    assert after_err["active_runs"] == 0
    assert after_err["failed_runs"] == 1
    assert after_err["total_tokens"] == 1450

    # 4. Snapshot-delta fallback when model_slices is omitted across two snapshot timestamps.
    ledger2 = agy_usage.AgyLedger(tmp_path / "delta_fallback.sqlite3")
    real_dt = datetime
    t_bucket1 = real_dt(2026, 11, 30, 1, 5, tzinfo=timezone.utc)
    t_bucket2 = real_dt(2026, 11, 30, 1, 20, tzinfo=timezone.utc)

    class FakeDt:
        cur = t_bucket1

        @classmethod
        def now(cls, tz=None):
            return cls.cur

        @classmethod
        def fromisoformat(cls, s):
            return real_dt.fromisoformat(s)

    monkeypatch.setattr(agy_usage, "datetime", FakeDt)
    ledger2.record_run("r-delta", "gemini-4-hydrogen", "running", input_tokens=400, output_tokens=50, model_calls=1)
    FakeDt.cur = t_bucket2
    ledger2.record_run("r-delta", "gemini-4-hydrogen", "running", input_tokens=1000, output_tokens=150, model_calls=3)

    with ledger2._connect() as db:
        rows = db.execute(
            "SELECT bucket_at, calls, input_tokens, output_tokens FROM usage_ledger_models WHERE run_id='r-delta' ORDER BY bucket_at"
        ).fetchall()
    assert [(r["bucket_at"], r["calls"], r["input_tokens"], r["output_tokens"]) for r in rows] == [
        ("2026-11-30T01:00:00+00:00", 1, 400, 50),
        ("2026-11-30T01:15:00+00:00", 2, 600, 100),
    ]


def test_post_settle_terminal_reply_without_usage_update_and_daemon_logs_exit_fast(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 5.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 5.0)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 10.0)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    acp_sid = "55555555-5555-5555-5555-555555555555"
    transcript = app_dir / "brain" / acp_sid / ".system_generated" / "logs" / "transcript.jsonl"
    tasks_dir = app_dir / "brain" / acp_sid / ".system_generated" / "tasks"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    transcript.write_text("", encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-fast-exit", tmp_path)
    worker.acp_session_id = acp_sid
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": acp_sid}
    worker.proc = SimpleNamespace(pid=7701, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    stop_daemon_log = threading.Event()

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-fast-exit", worker)

    def _spam_daemon_log():
        log_file = tasks_dir / "task-1.log"
        while not stop_daemon_log.is_set():
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write("daemon tick\n")
            time.sleep(0.02)

    spammer = threading.Thread(target=_spam_daemon_log, daemon=True)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-fast-exit", prompt_text="start daemon and reply", model="gemini-4-hydrogen-high",
            effort="high", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        # Write daemon run_command + running task + terminal PLANNER_RESPONSE(DONE) + prose with NO usage_update.
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "npm run dev", "IsDaemon": True}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {acp_sid}/task-1\nTask Description: npm run dev",
            }) + "\n")
        spammer.start()
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "先等后台"}}
        })
        # Arm a long timer that settles on wire, then immediately gets woken early by SYSTEM_MESSAGE.
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-sched-wake",
                "kind": "other",
                "title": "schedule",
                "status": "completed",
                "rawInput": {"DurationSeconds": "600", "TimerCondition": "any"},
            }
        })
        with worker._rpc_lock:
            e = worker._pending_rpcs.pop(prompt_req[0], None)
        assert e is not None
        e[1]["result"] = {"stopReason": "end_turn"}
        e[0].set()
        if len(e) > 2 and e[2] is not None:
            e[2].set()

        time.sleep(0.06)
        assert t.is_alive()

        # Timer wakes early on disk & agent streams final reply WITHOUT sending usage_update.
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 3,
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] priority=MESSAGE_PRIORITY_HIGH content=Timer expired early",
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "全部已完成。",
            }) + "\n")
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "全部已完成。"}}
        })

        t0 = time.monotonic()
        t.join(timeout=1.5)
        assert not t.is_alive(), f"run_turn hung past 1.5s (elapsed={time.monotonic() - t0:.2f}s)"
    finally:
        stop_daemon_log.set()
        mgr.unregister_turn(db, "r-fast-exit")
        spammer.join(timeout=1.0)

    assert box["result"]["status"] == "success"
    assert box["result"]["answer"] == "全部已完成。"
    mgr.shutdown()


def test_loop1_disk_settled_fallback_and_boost_subagent_hold_safety(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 5.0)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 5.0)
    monkeypatch.setattr(agy_runtime, "LOOP1_DISK_SETTLE_GRACE", 0.15)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 5.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 5.0)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 10.0)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    # Case A: Loop 1 drops prompt RPC response, yet disk + final answer settled -> exits as success and sets _dirty.
    sid_a = "66666666-6666-6666-6666-666666666666"
    t_a = app_dir / "brain" / sid_a / ".system_generated" / "logs" / "transcript.jsonl"
    t_a.parent.mkdir(parents=True, exist_ok=True)
    t_a.write_text("", encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker_a = mgr.get_worker(str(db), "default", "s-loop1-drop", tmp_path)
    worker_a.acp_session_id = sid_a
    worker_a.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker_a.setup_result = {"sessionId": sid_a}
    worker_a.proc = SimpleNamespace(pid=7801, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker_a, "ensure_started", lambda **kw: sid_a)

    def _make_fake_send(worker_obj, reqs_list, sent_ev):
        def _send(frame):
            method = frame.get("method")
            if method == "session/prompt":
                reqs_list.append(frame["id"])
                sent_ev.set()
            elif "id" in frame and method is not None:
                with worker_obj._rpc_lock:
                    entry = worker_obj._pending_rpcs.pop(frame["id"], None)
                if entry is not None:
                    entry[1]["result"] = {}
                    entry[0].set()
        return _send

    reqs_a: list[int] = []
    sent_a = threading.Event()
    monkeypatch.setattr(worker_a, "_send_frame", _make_fake_send(worker_a, reqs_a, sent_a))
    box_a: dict = {}
    mgr.register_turn(db, "r-loop1-drop", worker_a)
    th_a = threading.Thread(
        target=lambda: box_a.setdefault("result", worker_a.run_turn(
            run_id="r-loop1-drop", prompt_text="hi", model="gemini-4-hydrogen-high",
            effort="high", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    th_a.start()
    try:
        assert sent_a.wait(2.0)
        worker_a._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "最终结果"}}
        })
        with t_a.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "最终结果",
            }) + "\n")
        # Intentionally never set prompt RPC response -> Loop 1 disk fallback must settle promptly.
        th_a.join(timeout=1.5)
        assert not th_a.is_alive()
    finally:
        mgr.unregister_turn(db, "r-loop1-drop")
    assert box_a["result"]["status"] == "success"
    assert box_a["result"]["answer"] == "最终结果"
    assert worker_a._dirty is True

    # Case B: /boost subagent still SUBAGENT_STATE_ALIVE -> MUST keep holding after parent emits intro DONE prose.
    sid_b = "77777777-7777-7777-7777-777777777777"
    child_cid = "88888888-8888-8888-8888-888888888888"
    t_b = app_dir / "brain" / sid_b / ".system_generated" / "logs" / "transcript.jsonl"
    sub_meta = app_dir / "brain" / sid_b / ".system_generated" / "subagents" / f"{child_cid}.json"
    p_msg_dir = app_dir / "brain" / sid_b / ".system_generated" / "messages"
    c_msg_dir = app_dir / "brain" / child_cid / ".system_generated" / "messages"
    for d in (t_b.parent, sub_meta.parent, p_msg_dir, c_msg_dir):
        d.mkdir(parents=True, exist_ok=True)
    t_b.write_text("", encoding="utf-8")
    sub_meta.write_text(json.dumps({"conversationId": child_cid, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1}), encoding="utf-8")
    (c_msg_dir / "launch.json").write_text(json.dumps({
        "sender": sid_b,
        "sourceMetadata": {"tool": {"conversationId": sid_b, "toolCall": {"id": "tc-sub-boost", "name": "invoke_subagent"}}},
    }), encoding="utf-8")

    worker_b = mgr.get_worker(str(db), "default", "s-boost-hold", tmp_path)
    worker_b.acp_session_id = sid_b
    worker_b.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker_b.setup_result = {"sessionId": sid_b}
    worker_b.proc = SimpleNamespace(pid=7802, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker_b, "ensure_started", lambda **kw: sid_b)

    reqs_b: list[int] = []
    sent_b = threading.Event()
    monkeypatch.setattr(worker_b, "_send_frame", _make_fake_send(worker_b, reqs_b, sent_b))
    box_b: dict = {}
    mgr.register_turn(db, "r-boost-hold", worker_b)
    th_b = threading.Thread(
        target=lambda: box_b.setdefault("result", worker_b.run_turn(
            run_id="r-boost-hold", prompt_text="/boost research", model="gemini-4-hydrogen-high",
            effort="high", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    th_b.start()
    try:
        assert sent_b.wait(2.0)
        worker_b._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-sub-boost",
                "kind": "other",
                "title": "invoke_subagent",
                "status": "completed",
                "rawInput": {"TypeName": "DeepInvestigator"},
            }
        })
        worker_b._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已启动调研子代理"}}
        })
        with t_b.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "已启动调研子代理",
            }) + "\n")
        with worker_b._rpc_lock:
            e = worker_b._pending_rpcs.pop(reqs_b[0], None)
        assert e is not None
        e[1]["result"] = {"stopReason": "end_turn"}
        e[0].set()
        if len(e) > 2 and e[2] is not None:
            e[2].set()

        # Must stay alive across debounce/grace while subagent is SUBAGENT_STATE_ALIVE and unreported.
        time.sleep(0.25)
        assert th_b.is_alive()

        # Subagent finishes & reports to parent -> parent thinks, emits final answer, and finishes cleanly.
        (p_msg_dir / "reply.json").write_text(json.dumps({"sender": child_cid, "content": "done"}), encoding="utf-8")
        with t_b.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "调研完成"}) + "\n")
        worker_b._handle_session_update({
            "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "汇总子代理反馈"}}
        })
        worker_b._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "调研完成"}}
        })
        th_b.join(timeout=1.5)
        assert not th_b.is_alive()
    finally:
        mgr.unregister_turn(db, "r-boost-hold")

    assert box_b["result"]["status"] == "success"
    assert box_b["result"]["answer"] == "调研完成"
    mgr.shutdown()


def test_send_message_awakened_subagent_holds_loop1_and_preserves_last_activity(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.25)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 1.5)
    monkeypatch.setattr(agy_runtime, "LOOP1_DISK_SETTLE_GRACE", 0.12)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 5.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 5.0)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 10.0)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    def _make_fake_send(worker_obj, reqs_list, sent_ev):
        def _send(frame):
            method = frame.get("method")
            if method == "session/prompt":
                reqs_list.append(frame["id"])
                sent_ev.set()
            elif "id" in frame and method is not None:
                with worker_obj._rpc_lock:
                    entry = worker_obj._pending_rpcs.pop(frame["id"], None)
                if entry is not None:
                    entry[1]["result"] = {}
                    entry[0].set()
        return _send

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"

    # Case 1: send_message wakes an existing SUBAGENT_STATE_ALIVE child from an earlier turn;
    # parent emits DONE text with no prompt response yet -> Loop 1 MUST hold past LOOP1_DISK_SETTLE_GRACE.
    sid_1 = "99999999-9999-9999-9999-999999999999"
    child_1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    t_1 = app_dir / "brain" / sid_1 / ".system_generated" / "logs" / "transcript.jsonl"
    sub_1 = app_dir / "brain" / sid_1 / ".system_generated" / "subagents" / f"{child_1}.json"
    p_msg_1 = app_dir / "brain" / sid_1 / ".system_generated" / "messages"
    c_msg_1 = app_dir / "brain" / child_1 / ".system_generated" / "messages"
    c_t_1 = app_dir / "brain" / child_1 / ".system_generated" / "logs" / "transcript.jsonl"
    for d in (t_1.parent, sub_1.parent, p_msg_1, c_msg_1, c_t_1.parent):
        d.mkdir(parents=True, exist_ok=True)
    t_1.write_text("", encoding="utf-8")
    c_t_1.write_text("", encoding="utf-8")
    sub_1.write_text(json.dumps({"conversationId": child_1, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1}), encoding="utf-8")
    (p_msg_1 / "old_reply.json").write_text(json.dumps({"sender": child_1, "content": "old"}), encoding="utf-8")
    (c_msg_1 / "launch.json").write_text(json.dumps({
        "sender": sid_1,
        "sourceMetadata": {"tool": {"conversationId": sid_1, "toolCall": {"id": "tc-old-launch", "name": "invoke_subagent"}}},
    }), encoding="utf-8")

    w1 = mgr.get_worker(str(db), "default", "s-wake-sub", tmp_path)
    w1.acp_session_id = sid_1
    w1.init_result = {"agentInfo": {"version": "1.5.14"}}
    w1.setup_result = {"sessionId": sid_1}
    w1.proc = SimpleNamespace(pid=7901, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(w1, "ensure_started", lambda **kw: sid_1)
    reqs_1: list[int] = []
    sent_1 = threading.Event()
    monkeypatch.setattr(w1, "_send_frame", _make_fake_send(w1, reqs_1, sent_1))
    box_1: dict = {}
    mgr.register_turn(db, "r-wake-1", w1)
    th_1 = threading.Thread(
        target=lambda: box_1.setdefault("result", w1.run_turn(
            run_id="r-wake-1", prompt_text="continue subagent", model="gemini-4-hydrogen-high",
            effort="high", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    th_1.start()
    try:
        assert sent_1.wait(2.0)
        w1._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-send-1",
                "kind": "other",
                "title": "send_message",
                "status": "completed",
                "rawInput": {"Recipient": child_1, "Message": "keep going"},
            }
        })
        w1._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已通知子代理继续"}}
        })
        with t_1.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "已通知子代理继续",
            }) + "\n")
        # Child runs silently across 2.5x LOOP1_DISK_SETTLE_GRACE & >1.4x INACTIVITY_TIMEOUT while writing progress ticks.
        for step in range(8):
            time.sleep(0.05)
            with c_t_1.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": step + 1, "type": "GENERIC"}) + "\n")
            assert th_1.is_alive(), f"Loop 1 prematurely killed turn at tick {step}"

        # Child reports back -> parent emits final reply and settles cleanly.
        (p_msg_1 / "new_reply.json").write_text(json.dumps({"sender": child_1, "content": "phase 2 done"}), encoding="utf-8")
        w1._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "子代理续跑完成"}}
        })
        with w1._rpc_lock:
            e1 = w1._pending_rpcs.pop(reqs_1[0], None)
        assert e1 is not None
        e1[1]["result"] = {"stopReason": "end_turn"}
        e1[0].set()
        if len(e1) > 2 and e1[2] is not None:
            e1[2].set()
        th_1.join(timeout=1.5)
        assert not th_1.is_alive()
    finally:
        mgr.unregister_turn(db, "r-wake-1")

    assert box_1["result"]["status"] == "success"
    assert "子代理续跑完成" in box_1["result"]["answer"]
    assert w1._dirty is False
    mgr.shutdown()


def test_runtime_temp_dir_protection_across_sibling_workers(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    agy_profile.ensure_workspace_ready()
    temp_a = agy_profile.make_runtime_temp_dir(agy_profile.WORKSPACE_LOCK_ID)
    agy_profile.register_runtime_temp_dir(temp_a)
    cert_a = temp_a / "exebox-cert-test.crt"
    cert_a.write_text("cert", encoding="utf-8")

    stale_dead = agy_profile.workspace_runtime_temp_root() / "run-deadbeef"
    stale_dead.mkdir(parents=True, exist_ok=True)
    (stale_dead / "old.txt").write_text("stale", encoding="utf-8")

    try:
        # Sibling session prepares workspace -> dead leftover disappears, active temp_a stays intact!
        agy_profile.prepare_workspace("default")
        assert not stale_dead.exists()
        assert cert_a.is_file()
    finally:
        agy_profile.retire_runtime_temp_dir(temp_a)
    assert not temp_a.exists()


def test_idle_reaper_skips_workers_with_live_subagents_and_loop2_exits_on_eof(tmp_path, monkeypatch):
    import io
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    # Worker with active unreported subagent MUST NOT be reaped or evicted.
    sid_busy = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    child_busy = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    (app_dir / "brain" / sid_busy / ".system_generated" / "subagents").mkdir(parents=True, exist_ok=True)
    (app_dir / "brain" / sid_busy / ".system_generated" / "subagents" / f"{child_busy}.json").write_text(
        json.dumps({"conversationId": child_busy, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1}),
        encoding="utf-8",
    )

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0.05, max_idle_workers=1, reaper_interval=3600)
    try:
        w_busy = mgr.get_worker("db", "default", "s-busy", tmp_path)
        w_busy.acp_session_id = sid_busy
        w_busy.last_used = time.monotonic() - 10.0

        w_plain1 = mgr.get_worker("db", "default", "s-plain1", tmp_path)
        w_plain1.last_used = time.monotonic() - 10.0

        w_plain2 = mgr.get_worker("db", "default", "s-plain2", tmp_path)
        w_plain2.last_used = time.monotonic()

        reaped = mgr.reap_idle_workers()
        assert reaped == 1
        assert w_busy._closed is False
        assert w_plain1._closed is True
        assert w_plain2._closed is False
    finally:
        mgr.shutdown()

    # Loop 2 waiting on live unreported subagent exits promptly when _read_loop hits EOF.
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 30.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 10.0)

    sid_eof = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    child_eof = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    t_eof = app_dir / "brain" / sid_eof / ".system_generated" / "logs" / "transcript.jsonl"
    sub_eof = app_dir / "brain" / sid_eof / ".system_generated" / "subagents" / f"{child_eof}.json"
    p_msg_eof = app_dir / "brain" / sid_eof / ".system_generated" / "messages"
    c_msg_eof = app_dir / "brain" / child_eof / ".system_generated" / "messages"
    for d in (t_eof.parent, sub_eof.parent, p_msg_eof, c_msg_eof):
        d.mkdir(parents=True, exist_ok=True)
    t_eof.write_text("", encoding="utf-8")
    sub_eof.write_text(json.dumps({"conversationId": child_eof, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1}), encoding="utf-8")
    (c_msg_eof / "launch.json").write_text(json.dumps({
        "sender": sid_eof,
        "sourceMetadata": {"tool": {"conversationId": sid_eof, "toolCall": {"id": "tc-eof-sub", "name": "invoke_subagent"}}},
    }), encoding="utf-8")

    mgr2 = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db2 = tmp_path / "sessions2.db"
    w_eof = mgr2.get_worker(str(db2), "default", "s-eof", tmp_path)
    w_eof.acp_session_id = sid_eof
    w_eof.init_result = {"agentInfo": {"version": "1.5.14"}}
    w_eof.setup_result = {"sessionId": sid_eof}
    w_eof.proc = SimpleNamespace(pid=7902, stdin=None, stdout=io.StringIO(""), poll=lambda: 1)
    monkeypatch.setattr(w_eof, "ensure_started", lambda **kw: sid_eof)

    reqs_eof: list[int] = []
    sent_eof = threading.Event()

    def fake_send_eof(frame):
        method = frame.get("method")
        if method == "session/prompt":
            reqs_eof.append(frame["id"])
            sent_eof.set()
        elif "id" in frame and method is not None:
            with w_eof._rpc_lock:
                entry = w_eof._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(w_eof, "_send_frame", fake_send_eof)
    box_eof: dict = {}
    mgr2.register_turn(db2, "r-eof", w_eof)
    th_eof = threading.Thread(
        target=lambda: box_eof.setdefault("result", w_eof.run_turn(
            run_id="r-eof", prompt_text="spawn", model="gemini-4-hydrogen-high",
            effort="high", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    th_eof.start()
    try:
        assert sent_eof.wait(2.0)
        w_eof._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-eof-sub",
                "kind": "other",
                "title": "invoke_subagent",
                "status": "completed",
                "rawInput": {"TypeName": "research"},
            }
        })
        w_eof._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已派发子代理"}}
        })
        with t_eof.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "已派发子代理"}) + "\n")
        with w_eof._rpc_lock:
            e_eof = w_eof._pending_rpcs.pop(reqs_eof[0], None)
        assert e_eof is not None
        e_eof[1]["result"] = {"stopReason": "end_turn"}
        e_eof[0].set()
        if len(e_eof) > 2 and e_eof[2] is not None:
            e_eof[2].set()

        time.sleep(0.1)
        assert th_eof.is_alive()
        # Simulate underlying agy acp stdout closing unexpectedly -> _read_loop exits on EOF.
        w_eof._read_loop(w_eof.proc)
        th_eof.join(timeout=1.5)
        assert not th_eof.is_alive()
    finally:
        mgr2.unregister_turn(db2, "r-eof")

    assert w_eof._dirty is True
    assert "断开连接" in (box_eof["result"].get("fallback_notice") or "")
    mgr2.shutdown()


def test_worker_snapshot_session_summary_and_blocked_subagent_heartbeat(tmp_path, monkeypatch):
    import json
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    root_sid = "12121212-1212-1212-1212-121212121212"
    child_cid = "34343434-3434-3434-3434-343434343434"
    sub_dir = app_dir / "brain" / root_sid / ".system_generated" / "subagents"
    child_logs = app_dir / "brain" / child_cid / ".system_generated" / "logs"
    sub_dir.mkdir(parents=True, exist_ok=True)
    child_logs.mkdir(parents=True, exist_ok=True)
    (sub_dir / f"{child_cid}.json").write_text(
        json.dumps({
            "conversationId": child_cid,
            "subagentDescriptor": {"typeName": "research", "role": "Code Auditor"},
            "state": "SUBAGENT_STATE_ALIVE",
            "spawnStepIndex": 1,
        }),
        encoding="utf-8",
    )
    (child_logs / "transcript.jsonl").write_text(
        json.dumps({"step_index": 2, "type": "RUN_COMMAND", "status": "WAITING_FOR_USER"}) + "\n",
        encoding="utf-8",
    )

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=60, reaper_interval=3600)
    try:
        worker = mgr.get_worker("db-sub", "default", "s-sub", tmp_path)
        worker.acp_session_id = root_sid
        worker.proc = SimpleNamespace(pid=8101, stdin=None, stdout=None, poll=lambda: None)

        snap = worker.snapshot()
        assert snap["subagent_state"] == "blocked"
        assert snap["subagent_count"] == 1
        assert snap["pinned_reason"] == "subagent_blocked"
        assert snap["active_subagents"][0]["role"] == "Code Auditor"

        sess_sum = mgr.session_subagent_summary("db-sub", "s-sub")
        assert sess_sum["subagent_state"] == "blocked"
        assert sess_sum["subagent_count"] == 1
        assert mgr.list_workers("db-sub")[0]["subagent_state"] == "blocked"

        # Blocked subagent emits immediate heartbeat even before WAIT_HEARTBEAT_INITIAL_DELAY.
        emitted: list[dict] = []
        turn = agy_runtime._ActiveTurn(
            run_id="r-hb",
            mode="accept-edits",
            permission_mode="auto",
            workspace=tmp_path,
            allowed_roots=[tmp_path],
            on_event=emitted.append,
        )
        now_mono = time.monotonic()
        turn.last_progress_at = now_mono
        turn.last_acp_activity = now_mono
        summary = agy_runtime.summarize_session_subagents_on_disk(app_dir, root_sid)
        disk_snap = agy_runtime.DiskActivitySnapshot(progressed=False, has_running_tasks=False)
        agy_runtime._emit_wait_heartbeat_if_due(
            turn,
            disk_snap,
            now_mono + 0.1,
            now_mono,
            subagent_summary=summary,
        )
        assert len(emitted) == 1
        step = emitted[0]["step"]
        assert step["tool"] == "agy_wait"
        assert step["wait_kind"] == "subagent_blocked"
        assert "Code Auditor" in step["detail"]
    finally:
        mgr.shutdown()


def test_async_background_watch_handoff_wakeup_continuation_and_queue_pause(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.14")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_INLINE_SUBAGENT_GRACE", 0.08)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 5.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 10.0)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 10.0)
    monkeypatch.setattr(agy_profile, "sync_workspace_credentials_to_vault", lambda *a, **kw: False)

    ws = tmp_path / "proj"
    ws.mkdir()
    art = tmp_path / "art"
    art.mkdir()
    monkeypatch.setattr(anti_engine, "project", lambda name: (ws, art))

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    acp_sid = "13131313-1313-1313-1313-131313131313"
    child_cid = "14141414-1414-1414-1414-141414141414"
    t_root = app_dir / "brain" / acp_sid / ".system_generated" / "logs" / "transcript.jsonl"
    sub_meta = app_dir / "brain" / acp_sid / ".system_generated" / "subagents" / f"{child_cid}.json"
    p_msg = app_dir / "brain" / acp_sid / ".system_generated" / "messages"
    c_msg = app_dir / "brain" / child_cid / ".system_generated" / "messages"
    for d in (t_root.parent, sub_meta.parent, p_msg, c_msg):
        d.mkdir(parents=True, exist_ok=True)
    t_root.write_text("", encoding="utf-8")
    sub_meta.write_text(
        json.dumps({
            "conversationId": child_cid,
            "subagentDescriptor": {"typeName": "research", "role": "Deep Scout"},
            "state": "SUBAGENT_STATE_ALIVE",
            "spawnStepIndex": 1,
        }),
        encoding="utf-8",
    )
    (c_msg / "launch.json").write_text(
        json.dumps({
            "sender": acp_sid,
            "sourceMetadata": {"tool": {"conversationId": acp_sid, "toolCall": {"id": "tc-sub-async", "name": "invoke_subagent"}}},
        }),
        encoding="utf-8",
    )

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0.05, max_idle_workers=1, reaper_interval=3600)
    db = tmp_path / "anti_async.db"
    engine = anti_engine.AntiSessions(db=db, runtime=mgr)
    sess = engine.create("demo", "Async Subagent")
    sid = sess["id"]

    worker = mgr.get_worker(str(db.resolve()), "default", sid, ws, skip_permissions=True)
    worker.acp_session_id = acp_sid
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": acp_sid}
    worker.proc = SimpleNamespace(pid=8201, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)

    prompt_reqs: list[int] = []
    prompt_sent = threading.Event()
    second_prompt_sent = threading.Event()

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_reqs.append(frame["id"])
            if len(prompt_reqs) == 1:
                prompt_sent.set()
            else:
                second_prompt_sent.set()
                with worker._rpc_lock:
                    entry = worker._pending_rpcs.pop(frame["id"], None)
                if entry is not None:
                    worker._handle_session_update({
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "排队消息已完成"}}
                    })
                    entry[1]["result"] = {"stopReason": "end_turn"}
                    entry[0].set()
                    if len(entry) > 2 and entry[2] is not None:
                        entry[2].set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    try:
        run1 = engine.submit(sid, "op-async-1", "启动长子代理", model="gemini-4-hydrogen-high", effort="high")
        assert prompt_sent.wait(2.0)

        # Enqueue a follow-up prompt while run1 is active.
        engine.enqueue(sid, "紧接着处理下一项", model="gemini-4-hydrogen-high", effort="high")

        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-sub-async",
                "kind": "other",
                "title": "invoke_subagent",
                "status": "completed",
                "rawInput": {"TypeName": "research"},
            }
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已派发子代理，稍后自动汇总"}}
        })
        with t_root.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "已派发子代理，稍后自动汇总"}) + "\n")
        with worker._rpc_lock:
            e1 = worker._pending_rpcs.pop(prompt_reqs[0], None)
        assert e1 is not None
        e1[1]["result"] = {"stopReason": "end_turn"}
        e1[0].set()
        if len(e1) > 2 and e1[2] is not None:
            e1[2].set()

        # Run 1 hands off to background watch mode after POST_SETTLE_INLINE_SUBAGENT_GRACE.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            r1 = engine.run(sid, run1["id"])
            if r1["status"] == "success":
                break
            time.sleep(0.03)
        assert engine.run(sid, run1["id"])["status"] == "success"
        assert worker._dirty is False
        assert worker.is_background_watching() is True
        listed = {row["id"]: row for row in engine.list()}
        assert listed[sid]["background_watching"] is True
        assert listed[sid]["subagent_state"] == "working"

        # Watching worker must not be reaped, and queued follow-up must stay paused until wakeup completes.
        worker.last_used = time.monotonic() - 10.0
        assert mgr.reap_idle_workers() == 0
        q_state = engine.queue_state(sid)
        assert len(q_state["items"]) == 1
        assert q_state["paused"] is True
        assert "子代理" in (q_state["pause_reason"] or "")

        # Subagent finishes & agy pushes async wakeup update while worker.active_turn is None.
        (p_msg / "reply.json").write_text(json.dumps({"sender": child_cid, "content": "done"}), encoding="utf-8")
        with t_root.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "子代理完整汇总结果"}) + "\n")
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "子代理完整汇总结果"}}
        })

        # Continuation run should be created, receive buffered text without loss, finish cleanly, and then auto-dispatch queued prompt!
        deadline2 = time.monotonic() + 4.0
        cont_run = None
        while time.monotonic() < deadline2:
            runs = engine.history(sid)
            cont_candidates = [r for r in runs if str(r.get("operation") or "").startswith("subagent_wakeup:")]
            if cont_candidates and cont_candidates[0]["status"] == "success":
                cont_run = cont_candidates[0]
                break
            time.sleep(0.03)
        assert cont_run is not None
        assert cont_run["prompt"] == ""
        assert cont_run["answer"] == "子代理完整汇总结果"
        assert worker._dirty is False
        assert second_prompt_sent.wait(2.0)
    finally:
        mgr.shutdown()




def test_phase1_skip_permissions_isolation_concurrent_approvals_and_settings_persistence(tmp_path, monkeypatch):
    import json
    import threading
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.20")
    agy_profile.ensure_workspace_ready()

    # 1. acp_spawn_command passes --dangerously-skip-permissions iff skip_permissions=True and not login
    cmd_norm = agy_profile.acp_spawn_command("fake-agy", "default", skip_permissions=False)
    cmd_skip = agy_profile.acp_spawn_command("fake-agy", "default", skip_permissions=True)
    cmd_login = agy_profile.acp_spawn_command("fake-agy", "default", skip_permissions=True, login=True)
    assert "--dangerously-skip-permissions" not in cmd_norm
    assert "--dangerously-skip-permissions" in cmd_skip
    assert "--dangerously-skip-permissions" not in cmd_login

    # 2. Workspace trustedWorkspaces & settings.json permissions.allow persistence
    ws = tmp_path / "proj"
    ws.mkdir()
    assert agy_profile.ensure_workspace_trusted_dir(ws) is True
    assert agy_profile.ensure_workspace_trusted_dir(ws) is False  # idempotent
    assert agy_profile.append_workspace_permission_allow("command(git status)") is True
    assert agy_profile.append_workspace_permission_allow("command(git status)") is False
    settings = json.loads((agy_profile.workspace_app_data_dir() / "settings.json").read_text(encoding="utf-8"))
    assert str(ws.resolve()) in settings["trustedWorkspaces"]
    assert "command(git status)" in settings["permissions"]["allow"]

    # 3. Worker skip_permissions isolation on AgyRuntimeManager.get_worker
    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    w_restricted = mgr.get_worker(str(db), "default", "s-iso", ws, skip_permissions=False)
    assert w_restricted.skip_permissions is False
    assert mgr.get_worker(str(db), "default", "s-iso", ws, skip_permissions=False) is w_restricted

    # When idle, switching to skip_permissions=True replaces the worker cleanly
    w_full = mgr.get_worker(str(db), "default", "s-iso", ws, skip_permissions=True)
    assert w_full is not w_restricted
    assert w_full.skip_permissions is True

    # 4. Concurrent parent + subagent permission requests during BACKGROUND_WATCH (active_turn is None)
    w_perm = mgr.get_worker(str(db), "default", "s-perm", ws, skip_permissions=False)
    w_perm.acp_session_id = "11111111-1111-1111-1111-111111111111"
    w_perm._policy_mode = "accept-edits"
    w_perm._policy_permission_mode = "auto-accept-edits"
    w_perm._policy_allowed_roots = [ws]
    w_perm.proc = SimpleNamespace(pid=9991, stdin=None, stdout=None, poll=lambda: None)

    replies: dict[str, dict] = {}
    reply_lock = threading.Lock()

    def fake_reply(req_id, result=None, error=None):
        with reply_lock:
            replies[str(req_id)] = {"result": result, "error": error}

    monkeypatch.setattr(w_perm, "_reply", fake_reply)

    # First: auto-allowed edit inside workspace succeeds immediately even with active_turn=None & only allow_always option!
    edit_params = {
        "sessionId": w_perm.acp_session_id,
        "toolCall": {
            "toolCallId": "call-edit-1",
            "kind": "edit",
            "title": "Edit app.py",
            "locations": [{"path": str(ws / "app.py")}],
        },
        "options": [{"optionId": "always_allow", "kind": "allow_always"}],
    }
    w_perm._handle_incoming_request("edit-1", "session/request_permission", edit_params)
    assert replies["edit-1"]["result"] == {"outcome": {"outcome": "selected", "optionId": "always_allow"}}

    # Catastrophic command in Auto mode is immediately auto-denied without queueing an approval prompt!
    catastrophic_params = {
        "sessionId": w_perm.acp_session_id,
        "toolCall": {
            "toolCallId": "call-catastrophic-1",
            "kind": "execute",
            "title": r"Remove-Item -Recurse -Force C:\Windows",
            "rawInput": {"CommandLine": r"Remove-Item -Recurse -Force C:\Windows"},
        },
        "options": [
            {"optionId": "allow_once", "kind": "allow_once"},
            {"optionId": "deny_once", "kind": "reject_once"},
        ],
    }
    w_perm._handle_incoming_request("cat-1", "session/request_permission", catastrophic_params)
    assert replies["cat-1"]["result"] == {"outcome": {"outcome": "selected", "optionId": "deny_once"}}
    assert mgr.session_pending_approvals(str(db), "s-perm") == []

    # Second: two concurrent execute requests (parent + subagent) queue cleanly without overwriting each other!
    # Switch worker to approval-required so non-destructive test commands (`pytest -q`, `cargo test`) prompt & test rule persistence.
    w_perm._policy_permission_mode = "approval-required"
    child_cid = "535ad909-1f69-46ab-8c96-0eaf54280a0d"
    sub_dir = agy_profile.workspace_app_data_dir() / "brain" / w_perm.acp_session_id / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / f"{child_cid}.json").write_text(
        json.dumps({"conversationId": child_cid, "subagentDescriptor": {"role": "SubWorker"}}),
        encoding="utf-8",
    )

    req_parent = {
        "sessionId": w_perm.acp_session_id,
        "toolCall": {
            "toolCallId": "call-parent",
            "kind": "execute",
            "title": "pytest -q",
            "rawInput": {"CommandLine": "pytest -q"},
        },
        "options": [
            {"optionId": "yes", "kind": "allow_once"},
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "no", "kind": "reject_once"},
        ],
    }
    req_sub = {
        "sessionId": w_perm.acp_session_id,
        "toolCall": {
            "toolCallId": f"{child_cid}:call-sub",
            "kind": "execute",
            "title": "cargo test",
            "rawInput": {"CommandLine": "cargo test"},
        },
        "options": [
            {"optionId": "allow", "kind": "allow_once"},
            {"optionId": "deny", "kind": "reject_once"},
        ],
    }

    t1 = threading.Thread(target=w_perm._handle_incoming_request, args=("p1", "session/request_permission", req_parent), daemon=True)
    t2 = threading.Thread(target=w_perm._handle_incoming_request, args=("s1", "session/request_permission", req_sub), daemon=True)
    t1.start()
    t2.start()

    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if len(mgr.session_pending_approvals(str(db), "s-perm")) == 2:
                break
            time.sleep(0.02)

        pending_views = mgr.session_pending_approvals(str(db), "s-perm")
        assert len(pending_views) == 2
        by_title = {v["title"]: v for v in pending_views}
        assert by_title["cargo test"]["source_subagent_label"] == "SubWorker"
        assert by_title["cargo test"]["allow_always"] is True
        assert by_title["cargo test"]["persistable_rule"] == "command(cargo test)"

        # Downgrading a protected full-access worker (`skip_permissions=True -> False`) is rejected with 409
        w_full._watch_state = "watching"
        with pytest.raises(agy_profile.AgyProfileError) as exc_info:
            mgr.get_worker(str(db), "default", "s-iso", ws, skip_permissions=False)
        assert exc_info.value.status == 409
        w_full._watch_state = "none"

        # Approve subagent with allow_always + persist=True -> persists rule to settings.json and replies allow_once
        assert mgr.approve_session(str(db), "s-perm", by_title["cargo test"]["id"], "allow_always", persist=True) is True
        assert mgr.approve_session(str(db), "s-perm", by_title["pytest -q"]["id"], "allow") is True
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        assert replies["s1"]["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}
        assert replies["p1"]["result"] == {"outcome": {"outcome": "selected", "optionId": "yes"}}
        settings_after = json.loads((agy_profile.workspace_app_data_dir() / "settings.json").read_text(encoding="utf-8"))
        assert "command(cargo test)" in settings_after["permissions"]["allow"]
    finally:
        w_perm.approvals.cancel_all()
        t1.join(timeout=1.0)
        t2.join(timeout=1.0)

    # 5. Asymmetric live permission hot-upgrade (`skip_permissions=False -> full-access`) while a subagent
    #    approval AND an interactive question are pending: reuses worker without 409 deadlock, auto-approves
    #    the waiting subagent approval, and keeps the interactive question pending for the user.
    w_up = mgr.get_worker(str(db), "default", "s-upgrade", ws, skip_permissions=False)
    w_up.acp_session_id = "22222222-2222-2222-2222-222222222222"
    w_up._policy_mode = "accept-edits"
    w_up._policy_permission_mode = "auto-accept-edits"
    w_up._policy_allowed_roots = [ws]
    w_up._watch_state = "watching"
    w_up._watch_context = {"mode": "accept-edits", "permission_mode": "auto-accept-edits"}
    w_up.proc = SimpleNamespace(pid=9992, stdin=None, stdout=None, poll=lambda: None)

    up_replies: dict[str, dict] = {}

    def fake_up_reply(req_id, result=None, error=None):
        with reply_lock:
            up_replies[str(req_id)] = {"result": result, "error": error}

    monkeypatch.setattr(w_up, "_reply", fake_up_reply)

    req_sub_exec = {
        "sessionId": w_up.acp_session_id,
        "toolCall": {
            "toolCallId": f"{child_cid}:call-build",
            "kind": "execute",
            "title": "rm -rf target",
            "rawInput": {"CommandLine": "rm -rf target"},
        },
        "options": [
            {"optionId": "allow_once_id", "kind": "allow_once"},
            {"optionId": "deny_id", "kind": "reject_once"},
        ],
    }
    req_sub_question = {
        "sessionId": w_up.acp_session_id,
        "toolCall": {
            "toolCallId": f"{child_cid}:interaction_q1",
            "kind": "other",
            "title": "Choose branch",
            "rawInput": {"question": "Choose target branch?"},
        },
        "options": [
            {"optionId": "main", "name": "main"},
            {"optionId": "dev", "name": "dev"},
        ],
    }

    tq_exec = threading.Thread(target=w_up._handle_incoming_request, args=("u1", "session/request_permission", req_sub_exec), daemon=True)
    tq_q = threading.Thread(target=w_up._handle_incoming_request, args=("u2", "session/request_permission", req_sub_question), daemon=True)
    tq_exec.start()
    tq_q.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if len(mgr.session_pending_approvals(str(db), "s-upgrade")) == 2:
                break
            time.sleep(0.02)
        assert len(mgr.session_pending_approvals(str(db), "s-upgrade")) == 2

        # Hot-upgrading via get_worker(..., skip_permissions=True) reuses the live worker instead of 409!
        reused = mgr.get_worker(str(db), "default", "s-upgrade", ws, skip_permissions=True)
        assert reused is w_up
        assert w_up._policy_permission_mode == "full-access"
        assert w_up._watch_context["permission_mode"] == "full-access"

        tq_exec.join(timeout=3.0)
        assert up_replies["u1"]["result"] == {"outcome": {"outcome": "selected", "optionId": "allow_once_id"}}
        # Interactive question must NOT be auto-approved!
        remaining = mgr.session_pending_approvals(str(db), "s-upgrade")
        assert len(remaining) == 1
        assert remaining[0]["prompt_type"] == "question"
    finally:
        w_up.approvals.cancel_all()
        tq_exec.join(timeout=1.0)
        tq_q.join(timeout=1.0)


def test_phase2_native_1_5_20_subagent_hold_version_check():
    assert agy_runtime._supports_native_subagent_prompt_hold({}, "1.5.20") is True
    assert agy_runtime._supports_native_subagent_prompt_hold({}, "1.5.15") is True
    assert agy_runtime._supports_native_subagent_prompt_hold({}, "1.5.14") is False
    assert agy_runtime._supports_native_subagent_prompt_hold({"agentInfo": {"version": "1.5.20"}}, None) is True
    assert agy_runtime._supports_native_subagent_prompt_hold({}, None) is False


def test_phase2_multi_subagent_continuation_and_two_phase_handoff(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.20")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_INLINE_SUBAGENT_GRACE", 0.05)
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    ws = tmp_path / "ws"
    ws.mkdir()
    root_sid = "aaaa1111-1111-1111-1111-111111111111"
    child_b = "bbbb2222-2222-2222-2222-222222222222"

    # Subagent B is still actively working on disk while subagent A wakes up continuation turn.
    sub_dir = app_dir / "brain" / root_sid / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / f"{child_b}.json").write_text(
        json.dumps({"conversationId": child_b, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1, "subagentDescriptor": {"role": "WorkerB"}}),
        encoding="utf-8",
    )

    wakeups: list[tuple[str, dict]] = []
    wakeup_ev = threading.Event()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-multi",
        workspace=ws,
        executable="C:/fake/agy.exe",
        version="1.5.20",
        on_async_wakeup=lambda w, ctx: (wakeups.append((w.session_id, ctx)), wakeup_ev.set()),
    )
    worker.acp_session_id = root_sid
    worker.proc = type("AliveProc", (), {"poll": lambda self: None})()

    # Seed watch state with a frame from Subagent A waking up parent.
    with worker._watch_lock:
        worker._watch_state = "waking"
        worker._watch_buffer = [
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Subagent A completed."},
            }
        ]

    events: list[dict] = []
    res = worker.run_continuation_turn(
        run_id="r-cont-a",
        model="gemini-3-flash",
        effort="medium",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        allowed_roots=[ws],
        on_event=events.append,
        defer_watch_arm=True,
    )
    assert res["status"] == "success"
    assert res["handoff_to_background"] is True
    assert "Subagent A completed." in (res.get("answer") or "")
    # Two-phase handoff: worker must be in handoff_pending (buffering, not waking prematurely).
    assert worker._watch_state == "handoff_pending"
    assert wakeups == []

    # Subagent B frame arrives during SQLite commit gap -> buffered, NOT dropped or aborted!
    worker._handle_session_update({
        "sessionId": root_sid,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Subagent B completed."},
        },
    })
    assert wakeups == []
    assert len(worker._watch_buffer) == 1

    # Once SQLite commits and caller invokes arm_watch_wakeup(), wakeup fires immediately with buffered frame intact!
    assert worker.arm_watch_wakeup() is True
    assert wakeup_ev.wait(2.0)
    assert len(wakeups) == 1
    assert wakeups[0][0] == "s-multi"
    assert len(worker._watch_buffer) == 1


def test_phase2_protection_guards_and_patrol_background_watchers(tmp_path, monkeypatch):
    import json
    import time
    from server.services import agy_storage_gc

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.20")
    agy_profile.ensure_workspace_ready()
    alt = agy_profile.add("Second Account")
    app_dir = agy_profile.workspace_app_data_dir()

    ws = tmp_path / "ws"
    ws.mkdir()

    class StubProc:
        def __init__(self, *, alive: bool = True):
            self.pid = 0
            self.stdin = None
            self.stdout = None
            self._alive = alive

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            self._alive = False
            return 0

    monkeypatch.setattr(agy_runtime.child_job, "terminate_tree", lambda pid: None)
    monkeypatch.setattr(agy_runtime.child_job, "forget", lambda pid: None)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    try:
        w_watch = mgr.get_worker("db1", "default", "s-watch", ws)
        w_watch.acp_session_id = "cccc3333-3333-3333-3333-333333333333"
        w_watch.proc = StubProc(alive=True)
        w_watch.loaded_orchestrator = ("old-p", "old-e")
        with w_watch._watch_lock:
            w_watch._watch_state = "watching"
            w_watch._watch_entered_at = time.monotonic()
            w_watch._last_watch_reported_state = "working"

        w_other = mgr.get_worker("db1", "default", "s-other", ws)
        w_other.proc = StubProc(alive=False)
        w_other.loaded_orchestrator = ("old-p", "old-e")

        # 1. All protected management operations must reject with 409 while w_watch is watching
        with pytest.raises(agy_profile.AgyProfileError) as e_stop:
            mgr.stop(force=False)
        assert e_stop.value.status == 409

        with pytest.raises(agy_profile.AgyProfileError) as e_close:
            mgr.close_session("db1", "s-watch", force=False)
        assert e_close.value.status == 409

        with pytest.raises(agy_profile.AgyProfileError) as e_switch:
            mgr.switch_profile(alt.id)
        assert e_switch.value.status == 409

        with pytest.raises(agy_profile.AgyProfileError) as e_clear:
            mgr.clear_profile_credentials("default")
        assert e_clear.value.status == 409

        with pytest.raises(agy_profile.AgyProfileError) as e_code:
            mgr.start_code_login("default")
        assert e_code.value.status == 409

        # 2. Storage GC must see protected watching worker as active_turns > 0
        _, _, active_turns = agy_storage_gc._runtime_active_info(mgr)
        assert active_turns >= 1

        # 3. ensure_orchestrator_roles for s-other MUST NOT kill s-watch or unrelated workers
        mgr.ensure_orchestrator_roles("db1", "default", "s-other", planner="new-p", executor="new-e")
        assert ("db1", "default", "s-watch") in mgr._workers
        assert ("db1", "default", "s-other") not in mgr._workers

        # 4. patrol_background_watchers surfaces working -> blocked transition
        watch_events: list[tuple[str, dict]] = []
        mgr.set_watch_state_handler("db1", lambda w, info: watch_events.append((w.session_id, info)))

        sub_dir = app_dir / "brain" / w_watch.acp_session_id / ".system_generated" / "subagents"
        sub_dir.mkdir(parents=True, exist_ok=True)
        child_cid = "dddd4444-4444-4444-4444-444444444444"
        (sub_dir / f"{child_cid}.json").write_text(
            json.dumps({"conversationId": child_cid, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1, "subagentDescriptor": {"role": "Approver"}}),
            encoding="utf-8",
        )
        c_logs = app_dir / "brain" / child_cid / ".system_generated" / "logs"
        c_logs.mkdir(parents=True, exist_ok=True)
        (c_logs / "transcript.jsonl").write_text(
            json.dumps({"step_index": 1, "type": "RUN_COMMAND", "status": "WAITING_FOR_USER"}) + "\n",
            encoding="utf-8",
        )

        assert mgr.patrol_background_watchers() == 1
        assert watch_events[-1][0] == "s-watch"
        assert watch_events[-1][1]["subagent_state"] == "blocked"
        assert watch_events[-1][1]["background_watching"] is True

        # 5. Once child exits and grace elapses, patrol exits orphaned watch mode cleanly
        (sub_dir / f"{child_cid}.json").write_text(
            json.dumps({"conversationId": child_cid, "state": "SUBAGENT_STATE_COMPLETED", "spawnStepIndex": 1}),
            encoding="utf-8",
        )
        w_watch._watch_entered_at = time.monotonic() - (agy_runtime.WATCH_ORPHAN_EXIT_GRACE + 5.0)
        assert mgr.patrol_background_watchers() == 1
        assert w_watch.is_background_watching() is False
        assert watch_events[-1][1]["background_watching"] is False
        assert watch_events[-1][1]["orphan_exited"] is True
    finally:
        mgr.shutdown()


def test_pending_approval_does_not_busy_spin_and_preserves_acp_activity(tmp_path, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    sent_frames: list[dict] = []
    sent_lock = threading.Lock()
    prompt_seen = threading.Event()
    perm_replied = threading.Event()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-perm-no-spin",
        workspace=tmp_path,
        executable="agy",
        version=None,
    )
    worker.acp_session_id = "acp-no-spin"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-no-spin"}
    worker.proc = SimpleNamespace(pid=999, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-no-spin")

    def fake_send_frame(frame):
        with sent_lock:
            sent_frames.append(frame)
        method = frame.get("method")
        if method == "session/prompt":
            prompt_seen.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()
        elif "result" in frame and "outcome" in frame["result"]:
            perm_replied.set()

    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)

    box: dict = {}

    def run_worker():
        box["result"] = worker.run_turn(
            run_id="r-no-spin",
            prompt_text="run command",
            model="gemini-4-hydrogen-high",
            effort="high",
            mode="accept-edits",
            permission_mode="approval-required",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda evt: None,
        )

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    try:
        assert prompt_seen.wait(2.0)
        perm_thread = threading.Thread(
            target=worker._handle_incoming_request,
            args=(
                88,
                "session/request_permission",
                {
                    "toolCall": {"toolCallId": "tc-cmd", "kind": "execute", "title": "Run git commit"},
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once", "name": "Allow"},
                        {"optionId": "reject_once", "kind": "reject_once", "name": "Reject"},
                    ],
                },
            ),
            daemon=True,
        )
        perm_thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (worker.active_turn is None or not worker.approvals.has_pending()):
            time.sleep(0.01)
        assert worker.active_turn is not None and worker.approvals.has_pending()

        turn = worker.active_turn
        # Let any initial wake from approval.requested settle into wake_event.wait().
        time.sleep(0.03)
        acp_before = turn.last_acp_activity
        has_pending_calls = 0
        orig_has_pending = turn.approvals.has_pending

        def counted_has_pending():
            nonlocal has_pending_calls
            has_pending_calls += 1
            return orig_has_pending()

        monkeypatch.setattr(turn.approvals, "has_pending", counted_has_pending)
        time.sleep(0.25)
        monkeypatch.setattr(turn.approvals, "has_pending", orig_has_pending)

        # Must block on wake_event.wait rather than busy-spinning (was ~100,000 calls in 0.25s).
        assert has_pending_calls <= 5, f"run_turn busy-spun while waiting for approval: {has_pending_calls} checks"
        assert turn.last_acp_activity == acp_before

        # Resolving approval wakes immediately and finishes cleanly.
        pending = worker.approvals.first_view()
        assert pending is not None
        assert worker.approvals.decide(pending["id"], "allow") is True
        assert perm_replied.wait(2.0)
        with worker._rpc_lock:
            for req_id, (ev, rpc_box, *_rest) in list(worker._pending_rpcs.items()):
                rpc_box["result"] = {"stopReason": "end_turn"}
                ev.set()
                worker._pending_rpcs.pop(req_id, None)
        turn.wake_event.set()
        thread.join(timeout=3.0)
        perm_thread.join(timeout=2.0)
    finally:
        worker.close(force=True)

    assert box["result"]["status"] == "success"
    perm_reply = next(f for f in sent_frames if f.get("id") == 88)
    assert perm_reply["result"] == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}


def test_approval_timeout_auto_cancels_with_explicit_runtime_notice(tmp_path, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_runtime, "APPROVAL_TIMEOUT", 0.08)

    sent_frames: list[dict] = []
    sent_lock = threading.Lock()
    events: list[dict] = []
    prompt_seen = threading.Event()
    perm_replied = threading.Event()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-perm-timeout",
        workspace=tmp_path,
        executable="agy",
        version=None,
    )
    worker.acp_session_id = "acp-timeout"
    worker.init_result = {"agentInfo": {"version": "1.5.14"}}
    worker.setup_result = {"sessionId": "acp-timeout"}
    worker.proc = SimpleNamespace(pid=999, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-timeout")

    def fake_send_frame(frame):
        with sent_lock:
            sent_frames.append(frame)
        method = frame.get("method")
        if method == "session/prompt":
            prompt_seen.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()
        elif "result" in frame and "outcome" in frame["result"]:
            perm_replied.set()

    monkeypatch.setattr(worker, "_send_frame", fake_send_frame)

    box: dict = {}

    def run_worker():
        box["result"] = worker.run_turn(
            run_id="r-timeout",
            prompt_text="commit changes",
            model="gemini-4-hydrogen-high",
            effort="high",
            mode="accept-edits",
            permission_mode="approval-required",
            resume_conversation=None,
            add_dirs=(),
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
            on_event=lambda evt: events.append(evt),
        )

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    try:
        assert prompt_seen.wait(2.0)
        # 1. Timeout without user action -> auto-cancel + explicit runtime_notice
        perm_thread = threading.Thread(
            target=worker._handle_incoming_request,
            args=(
                91,
                "session/request_permission",
                {
                    "toolCall": {"toolCallId": "tc-to", "kind": "execute", "title": "git commit -m test"},
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once", "name": "Allow"},
                        {"optionId": "reject_once", "kind": "reject_once", "name": "Reject"},
                    ],
                },
            ),
            daemon=True,
        )
        perm_thread.start()
        assert perm_replied.wait(2.0)
        perm_thread.join(timeout=2.0)

        # 2. Explicit user cancel -> cancelled WITHOUT emitting a timeout notice
        perm_replied.clear()
        notice_count_after_timeout = sum(
            1 for e in events if e.get("type") == "step.update" and (e.get("step") or {}).get("tool") == "runtime_notice"
        )
        monkeypatch.setattr(agy_runtime, "APPROVAL_TIMEOUT", 5.0)
        perm_thread2 = threading.Thread(
            target=worker._handle_incoming_request,
            args=(
                92,
                "session/request_permission",
                {
                    "toolCall": {"toolCallId": "tc-cancel", "kind": "execute", "title": "manual cancel cmd"},
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once", "name": "Allow"},
                        {"optionId": "reject_once", "kind": "reject_once", "name": "Reject"},
                    ],
                },
            ),
            daemon=True,
        )
        perm_thread2.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not worker.approvals.has_pending():
            time.sleep(0.01)
        pending2 = worker.approvals.first_view()
        assert pending2 is not None
        assert worker.approvals.decide(pending2["id"], "cancel") is True
        assert perm_replied.wait(2.0)
        perm_thread2.join(timeout=2.0)

        # 3. Interactive question timeout -> still replies cancelled (never auto-selects an answer)
        perm_replied.clear()
        monkeypatch.setattr(agy_runtime, "APPROVAL_TIMEOUT", 0.08)
        perm_thread3 = threading.Thread(
            target=worker._handle_incoming_request,
            args=(
                93,
                "session/request_permission",
                {
                    "toolCall": {
                        "toolCallId": "tc-question",
                        "kind": "other",
                        "title": "ask_question",
                        "rawInput": {"questions": [{"question": "Continue?", "options": ["Yes", "No"]}]},
                    },
                    "options": [
                        {"optionId": "opt_yes", "kind": "allow_once", "name": "Yes"},
                        {"optionId": "opt_no", "kind": "allow_once", "name": "No"},
                    ],
                },
            ),
            daemon=True,
        )
        perm_thread3.start()
        assert perm_replied.wait(2.0)
        perm_thread3.join(timeout=2.0)

        with worker._rpc_lock:
            for req_id, (ev, rpc_box, *_rest) in list(worker._pending_rpcs.items()):
                rpc_box["result"] = {"stopReason": "end_turn"}
                ev.set()
                worker._pending_rpcs.pop(req_id, None)
        if worker.active_turn is not None:
            worker.active_turn.wake_event.set()
        thread.join(timeout=3.0)
    finally:
        worker.close(force=True)

    reply_timeout = next(f for f in sent_frames if f.get("id") == 91)
    assert reply_timeout["result"] == {"outcome": {"outcome": "selected", "optionId": "reject_once"}}
    reply_cancel = next(f for f in sent_frames if f.get("id") == 92)
    assert reply_cancel["result"] == {"outcome": {"outcome": "cancelled"}}
    reply_question_timeout = next(f for f in sent_frames if f.get("id") == 93)
    assert reply_question_timeout["result"] == {"outcome": {"outcome": "cancelled"}}

    notices = [
        (e.get("step") or {}).get("detail", "")
        for e in events
        if e.get("type") == "step.update" and (e.get("step") or {}).get("tool") == "runtime_notice"
    ]
    assert notice_count_after_timeout == 1
    assert len(notices) == 2
    assert "审批等待超过" in notices[0]
    assert "已自动取消该操作" in notices[0]
    assert "git commit -m test" in notices[0]
    assert "问题回答等待超过" in notices[1]


def test_run_turn_does_not_leak_loaded_orchestrator_into_non_orchestrator_compact(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    conv_id = "12121212-3434-5656-7878-909090909090"
    transcript = app_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("", encoding="utf-8")

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-compact-leak",
        workspace=tmp_path,
        executable="agy",
        version="1.5.2",
    )
    worker.loaded_orchestrator = ("gemini-4-carbon-high", "gemini-4-hydrogen-high")

    class DummyProc:
        pid = 997
        stdin = None
        stdout = None

        def poll(self):
            return None

    worker.proc = DummyProc()
    worker.acp_session_id = conv_id
    worker.init_result = {"agentInfo": {"version": "1.5.2"}, "agentCapabilities": {"loadSession": True}}
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: conv_id)
    monkeypatch.setattr(
        worker,
        "_apply_model_and_effort",
        lambda turn, acp_sid, model, effort, allow_auto_fallback, notices: (model, None),
    )

    step_counter = [0]

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            step_counter[0] += 1
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "CHECKPOINT",
                    "step_index": step_counter[0],
                    "input_tokens": 100_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 2_000,
                }) + "\n")
        if rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 100_000, "outputTokens": 2_000},
                }
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    # 1. Non-orchestrator /compact must ignore loaded_orchestrator in cursor and usage breakdown
    cursors_non_orch: list[dict] = []
    res_non_orch = worker.run_turn(
        run_id="run-compact-non-orch",
        prompt_text="/compact",
        model="gemini-4-hydrogen-medium",
        effort="medium",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
        on_turn_prepared=cursors_non_orch.append,
    )
    assert res_non_orch["status"] == "success"
    assert len(cursors_non_orch) == 1
    assert "orchestrator_planner" not in cursors_non_orch[0]
    assert "orchestrator_executor" not in cursors_non_orch[0]
    assert res_non_orch["usage"]["model_breakdown"][0]["model"] == "gemini-4-hydrogen"
    assert res_non_orch["usage"]["model_breakdown"][0]["role"] == "compaction"

    # 2. Orchestrator /compact still inherits loaded_orchestrator when model is an orchestrator
    cursors_orch: list[dict] = []
    res_orch = worker.run_turn(
        run_id="run-compact-orch",
        prompt_text="/compact",
        model="gemini-pro-orchestrator",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
        on_turn_prepared=cursors_orch.append,
    )
    assert res_orch["status"] == "success"
    assert len(cursors_orch) == 1
    assert cursors_orch[0]["orchestrator_planner"] == "gemini-4-carbon-high"
    assert cursors_orch[0]["orchestrator_executor"] == "gemini-4-hydrogen-high"
    assert res_orch["usage"]["model_breakdown"][0]["model"] == "gemini-4-carbon"
    assert res_orch["usage"]["model_breakdown"][0]["role"] == "compaction"


def _make_stub_worker(tmp_path, monkeypatch, conv_id: str, session_id: str):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript_full = logs_dir / "transcript_full.jsonl"
    transcript.write_text("", encoding="utf-8")
    transcript_full.write_text("", encoding="utf-8")

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id=session_id,
        workspace=tmp_path,
        executable="agy",
        version="1.5.22",
    )

    class DummyProc:
        pid = 998
        stdin = None
        stdout = None

        def poll(self):
            return None

    worker.proc = DummyProc()
    worker.acp_session_id = conv_id
    worker.init_result = {"agentInfo": {"version": "1.5.22"}, "agentCapabilities": {"loadSession": True}}
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: conv_id)
    monkeypatch.setattr(
        worker,
        "_apply_model_and_effort",
        lambda turn, acp_sid, model, effort, allow_auto_fallback, notices: (model, None),
    )
    return worker, transcript, transcript_full


def test_run_turn_blank_newline_reply_auto_steers_once_and_recovers(tmp_path, monkeypatch):
    conv_id = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
    worker, _, _ = _make_stub_worker(tmp_path, monkeypatch, conv_id, "s-blank-recover")
    sent_prompts: list[str] = []
    events: list[dict] = []

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            blocks = frame["params"]["prompt"]
            prompt_str = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
            sent_prompts.append(prompt_str)
            turn = worker.active_turn
            assert turn is not None
            if len(sent_prompts) == 1:
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "Deep analysis of all components...\n\n"},
                })
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "\n"},
                })
                usage = {"inputTokens": 2000, "outputTokens": 1800}
            else:
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "完整结论：组件排序合理性如下。"},
                })
                usage = {"inputTokens": 2500, "outputTokens": 400}
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn", "usage": usage}
                entry[0].set()
        elif rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    res = worker.run_turn(
        run_id="run-blank-recover",
        prompt_text="梳理一下组件顺序与合理性",
        model="gemini-4-hydrogen",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=events.append,
    )

    assert res["status"] == "success"
    assert len(sent_prompts) == 2
    assert sent_prompts[1] == agy_runtime.BLANK_REPLY_RECOVERY_PROMPT
    assert res["answer"] == "完整结论：组件排序合理性如下。"
    assert res["progress_messages"] == []
    assert res["fallback_notice"] is None
    assert res["usage"]["output_tokens"] == 2200
    assert any(
        e.get("type") == "step.update"
        and (e.get("step") or {}).get("tool") == "runtime_notice"
        and "空白正文" in str((e.get("step") or {}).get("detail") or "")
        for e in events
    )


def test_run_turn_blank_newline_reply_twice_falls_back_with_clear_notice(tmp_path, monkeypatch):
    conv_id = "cccccccc-1111-2222-3333-dddddddddddd"
    worker, _, _ = _make_stub_worker(tmp_path, monkeypatch, conv_id, "s-blank-twice")
    prompt_calls = [0]

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            prompt_calls[0] += 1
            turn = worker.active_turn
            assert turn is not None
            worker._deliver_update_to_turn(turn, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "Thinking...\n\n"},
            })
            worker._deliver_update_to_turn(turn, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "\n"},
            })
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn"}
                entry[0].set()
        elif rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    res = worker.run_turn(
        run_id="run-blank-twice",
        prompt_text="分析问题",
        model="gemini-4-neon",
        effort="xhigh",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )

    assert res["status"] == "success"
    assert prompt_calls[0] == 2  # strictly at most 1 auto-steer retry
    assert res["answer"] == ""
    assert res["fallback_notice"] == agy_runtime.BLANK_REPLY_UNRESOLVED_NOTICE


def test_run_turn_does_not_auto_steer_on_permission_denied_or_compact(tmp_path, monkeypatch):
    conv_id = "eeeeeeee-1111-2222-3333-ffffffffffff"
    worker, _, _ = _make_stub_worker(tmp_path, monkeypatch, conv_id, "s-no-steer")
    prompt_calls = [0]
    scenario = ["denied"]

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            prompt_calls[0] += 1
            turn = worker.active_turn
            assert turn is not None
            if scenario[0] == "denied":
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-deny-1",
                    "title": "Run rg",
                    "status": "failed",
                    "content": [{"type": "text", "text": "permission check failed for unsandboxed \"rg\": user denied permission to run command"}],
                })
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "User denied permission; stopping."},
                })
            else:
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "compaction_update",
                    "status": "completed",
                })
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn"}
                entry[0].set()
        elif rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    res_denied = worker.run_turn(
        run_id="run-denied",
        prompt_text="查代码",
        model="gemini-4-hydrogen",
        effort="high",
        mode="plan",
        permission_mode="approval-required",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res_denied["status"] == "success"
    assert prompt_calls[0] == 1
    assert res_denied["fallback_notice"] is None

    scenario[0] = "compact"
    res_compact = worker.run_turn(
        run_id="run-compact-blank",
        prompt_text="/compact",
        model="gemini-4-hydrogen",
        effort="medium",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res_compact["status"] == "success"
    assert prompt_calls[0] == 2
    assert res_compact["fallback_notice"] is None


def test_run_turn_backfills_silent_post_subagent_wakeup_reply_from_disk(tmp_path, monkeypatch):
    import json

    conv_id = "99999999-1111-2222-3333-888888888888"
    worker, transcript, transcript_full = _make_stub_worker(tmp_path, monkeypatch, conv_id, "s-disk-backfill")
    events: list[dict] = []
    full_conclusion = "已完成对 NOVA 的全仓代码级审计，完整优化路线图如下：" + ("分模块结论。" * 500)
    placeholder_text = "DeepInvestigator 正在并行审计，尚未返回，请稍等片刻。"

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            turn = worker.active_turn
            assert turn is not None
            # 1. ACP streams only the initial placeholder before subagent returns.
            worker._deliver_update_to_turn(turn, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": placeholder_text},
            })
            # 2. Subagent wakes up main session on disk and writes the real conclusion,
            #    while ACP emits NO further session/update frames before returning end_turn.
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "SYSTEM_MESSAGE",
                    "step_index": 20,
                    "status": "DONE",
                    "content": "The following is a <SYSTEM_MESSAGE>\n[Message] sender=sub-1 priority=MESSAGE_PRIORITY_HIGH content=Subagent report",
                }) + "\n")
                fh.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "step_index": 21,
                    "status": "DONE",
                    "content": full_conclusion[:180] + "...",
                    "truncated_fields": ["content"],
                }) + "\n")
            with transcript_full.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "step_index": 21,
                    "status": "DONE",
                    "content": full_conclusion,
                }) + "\n")
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn"}
                entry[0].set()
        elif rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    res = worker.run_turn(
        run_id="run-disk-backfill",
        prompt_text="继续",
        model="gemini-4-neon",
        effort="xhigh",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=events.append,
    )

    assert res["status"] == "success"
    assert res["answer"] == full_conclusion
    assert res["progress_messages"] == [placeholder_text]
    assert res["fallback_notice"] is None
    assert any(e.get("type") == "message.delta" and e.get("text") == full_conclusion for e in events)


def test_run_turn_releases_background_wait_after_schedule_cancel_and_manage_task_list(tmp_path, monkeypatch):
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.20")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.05)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 5.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 10.0)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 0.08)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    acp_sid = "12121212-3434-5656-7878-909090909090"
    child_cid = "abababab-cdcd-efef-1212-343434343434"
    transcript = app_dir / "brain" / acp_sid / ".system_generated" / "logs" / "transcript.jsonl"
    msg_dir = app_dir / "brain" / acp_sid / ".system_generated" / "messages"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    msg_dir.mkdir(parents=True, exist_ok=True)
    transcript.write_text("", encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-release-bg", tmp_path)
    worker.acp_session_id = acp_sid
    worker.init_result = {"agentInfo": {"version": "1.5.20"}}
    worker.setup_result = {"sessionId": acp_sid}
    worker.proc = SimpleNamespace(pid=7901, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-release-bg", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-release-bg", prompt_text="generate preview", model="gemini-4-neon",
            effort="xhigh", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        # 1. Agent arms schedule(DurationSeconds=60, TimerCondition=child_cid), whose disk GENERIC
        #    line omits "Task Description: Timer: 60s" (matching live antigravity-cli output).
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-sched-76",
                "kind": "other",
                "title": "schedule",
                "status": "completed",
                "rawInput": {"DurationSeconds": 60, "TimerCondition": child_cid, "Prompt": "check"},
                "rawOutput": {
                    "output": f"Tool is running as a background task with task id: {acp_sid}/task-76\nTask logs are available at: file:///tmp/task-76.log",
                },
            }
        })
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {acp_sid}/task-76\nTask logs are available at: file:///tmp/task-76.log",
            }) + "\n")
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "等待生成结果"}}
        })
        with worker._rpc_lock:
            e = worker._pending_rpcs.pop(prompt_req[0], None)
        assert e is not None
        e[1]["result"] = {"stopReason": "end_turn"}
        e[0].set()
        if len(e) > 2 and e[2] is not None:
            e[2].set()

        # Post-settle hold is active while timer waits.
        time.sleep(0.08)
        assert t.is_alive()

        # 2. Subagent finishes, cancels task-76 with a low-priority inbox message, agent runs
        #    manage_task(list) -> "No background tasks are currently running." and emits final answer.
        (msg_dir / "cancel-76.json").write_text(
            json.dumps({
                "id": "cancel-76",
                "sender": f"{acp_sid}/task-76",
                "priority": "MESSAGE_PRIORITY_LOW",
                "content": f'Task id "{acp_sid}/task-76" was canceled',
            }),
            encoding="utf-8",
        )
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-list-0",
                "kind": "other",
                "title": "manage_task",
                "status": "completed",
                "rawInput": {"Action": "list"},
                "rawOutput": {"output": "No background tasks are currently running."},
            }
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "模拟图已生成完成。"}}
        })
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "模拟图已生成完成。",
            }) + "\n")

        t0 = time.monotonic()
        t.join(timeout=1.5)
        assert not t.is_alive(), f"background wait did not release (elapsed={time.monotonic() - t0:.2f}s)"
    finally:
        mgr.unregister_turn(db, "r-release-bg")

    assert box["result"]["status"] == "success"
    assert box["result"]["answer"] == "模拟图已生成完成。"
    # Verify no trailing ACTIVE agy_wait remains at turn completion.
    wait_states = [
        ev["step"]["state"]
        for ev in events
        if ev.get("type") == "step.update" and (ev.get("step") or {}).get("tool") == "agy_wait"
    ]
    assert not wait_states or wait_states[-1] == "DONE"
    mgr.shutdown()


def test_usage_probe_suppresses_epoch_zero_reset_time():
    from datetime import datetime, timezone

    req_at = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
    payload = {
        "groups": [
            {
                "name": "Gemini",
                "buckets": [
                    {
                        "id": "gemini-5h",
                        "window": "5h",
                        "remaining_fraction": 0.85,
                        "reset_time": "2026-12-07T14:30:00Z",
                    },
                    {
                        "id": "gemini-weekly",
                        "window": "weekly",
                        "remaining_fraction": 1.0,
                        "reset_time": "2026-12-14T10:00:00Z",
                    },
                ],
            },
            {
                "name": "Claude & GPT",
                "buckets": [
                    {
                        "id": "3p-5h",
                        "window": "5h",
                        "remaining_fraction": 1.0,
                        "reset_time": "1970-01-01T00:00:00Z",
                    },
                    {
                        "id": "3p-weekly",
                        "window": "weekly",
                        "remaining_fraction": 1.0,
                        "reset_time": "0001-01-01T00:00:00Z",
                    },
                ],
            },
        ]
    }
    rows = agy_usage._parse_cli_usage_buckets(payload, requested_at=req_at)
    by_key = {(r["model"], r["limit"]): r for r in rows}
    assert by_key[("Gemini", "Five Hour Limit Remaining")]["resets_at"] == "2026-12-07T14:30:00Z"
    assert by_key[("Gemini", "Weekly Limit Remaining")]["resets_at"] is None
    assert by_key[("Claude & GPT (shared)", "Five Hour Limit Remaining")]["resets_at"] is None
    assert by_key[("Claude & GPT (shared)", "Weekly Limit Remaining")]["resets_at"] is None
    # Timezone-shifted epoch zero is also suppressed safely on Windows without OSError.
    assert (
        agy_usage._summary_reset_time(
            {"remaining_fraction": 1.0, "reset_time": "1970-01-01T08:00:00+08:00"},
            "weekly",
            req_at,
        )
        is None
    )


def test_usage_probe_cli_version_dispatch_and_subcommand_fallback(tmp_path, monkeypatch):
    import io
    import json

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_profile, "require_agy_proxy", lambda **kw: None)

    prof = agy_profile.add("Version Dispatch")
    app_dir = agy_profile.profile_app_data_dir(prof.id)
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "tok", "refresh_token": "rtok"}}),
        encoding="utf-8",
    )

    ok_payload = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.9,
                                "reset_time": "2026-12-07T15:00:00Z",
                            }
                        ],
                    }
                ]
            },
        },
    })

    seen_cmds: list[list[str]] = []

    class FakeGroup:
        def terminate(self, pid):
            return True

        def close(self):
            pass

    monkeypatch.setattr(agy_usage.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_usage.child_job, "forget", lambda pid: None)

    # 1. CLI >= 1.5.22 uses `agy usage --json`.
    monkeypatch.setattr(
        agy_profile,
        "probe_agy_executable",
        lambda path, **kw: {"valid": True, "version": "1.5.25"},
    )

    def spawn_ok(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(
            pid=9101,
            returncode=0,
            stdout=io.StringIO(ok_payload),
            stderr=io.StringIO(""),
            wait=lambda timeout=None: 0,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_ok)
    rep_new = agy_usage.probe_account_usage(prof.id)
    assert rep_new["state"] == "authenticated"
    assert len(rep_new["rows"]) == 1
    assert seen_cmds == [["C:/fake/agy.exe", "usage", "--json"]]


def test_usage_probe_singleflight_and_network_timeout_logging(tmp_path, monkeypatch, caplog):
    import io
    import json
    import logging

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_profile, "require_agy_proxy", lambda **kw: None)
    monkeypatch.setattr(
        agy_profile,
        "probe_agy_executable",
        lambda path, **kw: {"valid": True, "version": "1.5.25"},
    )

    prof = agy_profile.add("Singleflight Account")
    app_dir = agy_profile.profile_app_data_dir(prof.id)
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "tok", "refresh_token": "rtok"}}),
        encoding="utf-8",
    )

    class FakeGroup:
        def terminate(self, pid):
            return True

        def close(self):
            pass

    monkeypatch.setattr(agy_usage.child_job, "create_process_group", lambda proc: FakeGroup())
    monkeypatch.setattr(agy_usage.child_job, "forget", lambda pid: None)

    started_ev = threading.Event()
    release_ev = threading.Event()
    spawn_calls = 0

    ok_payload = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.75, "reset_time": "2026-12-07T16:00:00Z"}
                        ],
                    }
                ]
            },
        },
    })

    def spawn_slow(cmd, **kwargs):
        nonlocal spawn_calls
        spawn_calls += 1

        def wait_slow(timeout=None):
            started_ev.set()
            release_ev.wait(timeout=3.0)
            return 0

        return SimpleNamespace(
            pid=9201,
            returncode=0,
            stdout=io.StringIO(ok_payload),
            stderr=io.StringIO(""),
            wait=wait_slow,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_slow)

    results: list[dict] = []

    def worker():
        results.append(agy_usage.probe_account_usage(prof.id))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert started_ev.wait(timeout=2.0)
    t2.start()
    # Allow t2 to join the in-flight waiter before releasing t1.
    threading.Event().wait(0.05)
    release_ev.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert spawn_calls == 1
    assert len(results) == 2
    assert results[0]["state"] == "authenticated"
    assert results[1]["state"] == "authenticated"
    # Mutating one caller's result must not mutate the other caller's copy.
    results[0]["rows"].clear()
    assert len(results[1]["rows"]) == 1

    # Timeout with TLS handshake error emits a WARNING log and descriptive Chinese detail.
    def spawn_tls_timeout(cmd, **kwargs):
        def wait_timeout(timeout=None):
            raise subprocess.TimeoutExpired(cmd, timeout or 32)

        return SimpleNamespace(
            pid=9202,
            returncode=None,
            stdout=io.StringIO(""),
            stderr=io.StringIO("Post https://cloudcode-pa.googleapis.com: net/http: TLS handshake timeout\n"),
            wait=wait_timeout,
        )

    monkeypatch.setattr(agy_usage.child_job, "spawn", spawn_tls_timeout)
    with caplog.at_level(logging.WARNING, logger=agy_usage.__name__):
        timeout_res = agy_usage.probe_account_usage(prof.id)
    assert timeout_res["state"] == "unverified"
    assert "超时" in (timeout_res.get("detail") or "")
    assert "TLS" in (timeout_res.get("detail") or "")
    assert any("agy usage probe timeout" in rec.message and "TLS handshake timeout" in rec.message for rec in caplog.records)


def test_acp_setup_tier_extraction_and_manual_override_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)

    prof = agy_profile.add("Ultra Account")
    setup_result = {
        "sessionId": "sid-tier-1",
        "_meta": {
            "antigravity": {
                "tier": {
                    "name": "Google AI Ultra",
                    "id": "g1-ultra-tier",
                    "upgradeUri": "",
                }
            }
        },
    }
    assert agy_usage.extract_acp_account_tier(setup_result) == ("ultra", "Google AI Ultra")

    agy_runtime._sync_profile_tier_from_setup(prof.id, setup_result)
    _, details = agy_profile.snapshot_details()
    entry = next(p for p in details if p["id"] == prof.id)
    assert entry["account_tier"] == "ultra"
    assert entry["account_tier_name"] == "Google AI Ultra"

    # Repeating the identical tier is a no-op returning False.
    assert agy_profile.record_account_tier(prof.id, "ultra", account_tier_name="Google AI Ultra") is False

    # Manual override must NOT be overwritten by subsequent ACP setup metadata.
    agy_profile.set_account_tier(prof.id, "pro")
    agy_runtime._sync_profile_tier_from_setup(prof.id, setup_result)
    _, details_after = agy_profile.snapshot_details()
    entry_after = next(p for p in details_after if p["id"] == prof.id)
    assert entry_after["account_tier"] == "pro"
    assert "account_tier_name" not in entry_after
    _, _, raw_meta = agy_profile._load_raw()
    assert raw_meta[prof.id].get("account_tier_manual") is True


def test_idle_usage_update_updates_session_context_without_clobbering_nonzero(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_usage._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.25")
    ws = tmp_path / "proj"
    ws.mkdir()
    art = tmp_path / "art"
    art.mkdir()
    monkeypatch.setattr(anti_engine, "project", lambda name: (ws, art))

    db = tmp_path / "anti.sqlite"
    mgr = agy_runtime.AgyRuntimeManager(reaper_interval=3600)
    engine = anti_engine.AntiSessions(db=db, runtime=mgr)
    published: list[dict] = []
    monkeypatch.setattr(engine, "_publish_anti_runtime", lambda payload: published.append(dict(payload)))

    sess = engine.create("demo", "Idle Context Session")
    sid = sess["id"]

    worker = mgr.get_worker(str(db.resolve()), "default", sid, ws, skip_permissions=True)

    # 1. Initial idle `usage_update` after session/new persists (0, 1048576) and deduplicates repeats.
    worker._handle_session_update({"update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576}})
    worker._handle_session_update({"update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576}})
    assert len(published) == 1
    row1 = engine.session(sid)
    assert row1["context_used"] == 0
    assert row1["context_size"] == 1048576
    assert published[-1]["context_used"] == 0
    assert published[-1]["context_size"] == 1048576

    # 2. Non-zero idle `usage_update` (e.g. after session/resume) updates DB and publishes patch.
    worker._handle_session_update({"update": {"sessionUpdate": "usage_update", "used": 45000, "size": 1048576}})
    row2 = engine.session(sid)
    assert row2["context_used"] == 45000
    assert row2["context_size"] == 1048576

    # 3. Transient zero frame without resumed_fallback does NOT clobber non-zero context_used.
    worker._handle_session_update({"update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576}})
    row3 = engine.session(sid)
    assert row3["context_used"] == 45000
    assert row3["context_size"] == 1048576

    # 4. Explicit resumed_fallback=True allows resetting context_used back to 0 for the fresh session.
    worker.resumed_fallback = True
    worker.last_context = None
    worker._handle_session_update({"update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576}})
    row4 = engine.session(sid)
    assert row4["context_used"] == 0
    assert row4["context_size"] == 1048576
    mgr.shutdown()


def test_run_turn_survives_still_running_notification_with_log_growth_and_logs_timeout_diag(tmp_path, monkeypatch):
    import json
    import threading
    import time
    from server.services import agy_protocol

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.25")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.15)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.22)
    monkeypatch.setattr(agy_runtime, "SCHEDULE_WAIT_GRACE", 0.04)
    monkeypatch.setattr(agy_protocol, "_SCHEDULE_WAIT_GRACE_SECONDS", 0.04)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.04)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 0.5)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 0.05)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    acp_sid = "13131313-2424-3535-4646-575757575757"
    logs_dir = app_dir / "brain" / acp_sid / ".system_generated" / "logs"
    tasks_dir = app_dir / "brain" / acp_sid / ".system_generated" / "tasks"
    msg_dir = app_dir / "brain" / acp_sid / ".system_generated" / "messages"
    for d in (logs_dir, tasks_dir, msg_dir):
        d.mkdir(parents=True, exist_ok=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-still-running", tmp_path)
    worker.acp_session_id = acp_sid
    worker.init_result = {"agentInfo": {"version": "1.5.25"}}
    worker.setup_result = {"sessionId": acp_sid}
    worker.proc = SimpleNamespace(pid=7921, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-still-running", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-still-running", prompt_text="run long training", model="gemini-4-neon",
            effort="xhigh", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-train",
                "kind": "execute",
                "title": "run_command",
                "status": "in_progress",
                "rawInput": {"CommandLine": "python -u train.py", "NotificationTimeoutSeconds": 0.05},
            }
        })
        task_log = tasks_dir / "task-1169.log"
        task_log.write_text("start\n", encoding="utf-8")
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {acp_sid}/task-1169\nTask Description: train.py",
            }) + "\n")
        time.sleep(0.05)

        # Deliver the interim "still running" notification via BOTH messages/*.json and transcript SYSTEM_MESSAGE.
        (msg_dir / "hb.json").write_text(
            json.dumps({
                "sender": f"{acp_sid}/task-1169",
                "priority": "MESSAGE_PRIORITY_HIGH",
                "content": "Background command is still running after 900s: python -u train.py",
            }),
            encoding="utf-8",
        )
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    f"[Message] sender={acp_sid}/task-1169 priority=MESSAGE_PRIORITY_HIGH "
                    "content=Background command is still running after 900s: python -u train.py"
                ),
            }) + "\n")

        # Keep growing task-1169.log across ~0.54s (> 2x ACTIVE_TOOL_SILENT_TIMEOUT = 0.22s),
        # with gaps > WAIT_HEARTBEAT_INITIAL_DELAY (0.05s) so task wait heartbeats also fire.
        for step in range(6):
            time.sleep(0.09)
            with task_log.open("a", encoding="utf-8") as fh:
                fh.write(f"update {step}\n")
        assert t.is_alive()

        # Finish the task and settle the turn cleanly.
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 3,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    f'[Message] sender={acp_sid}/task-1169 priority=MESSAGE_PRIORITY_HIGH '
                    f'content=Task id "{acp_sid}/task-1169" finished with result:\nCommand exited with code 0.'
                ),
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "训练已完成",
            }) + "\n")
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-train", "status": "completed"}
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "训练已完成"}}
        })
        with worker._rpc_lock:
            entry = worker._pending_rpcs.pop(prompt_req[-1], None)
        assert entry is not None
        entry[1]["result"] = {"stopReason": "end_turn"}
        entry[0].set()
        if entry[2] is not None:
            entry[2].set()
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-still-running")

    assert box["result"]["status"] == "success"
    assert box["result"]["answer"] == "训练已完成"
    assert any(
        e.get("type") == "step.update"
        and e.get("step", {}).get("tool") == "agy_wait"
        and e.get("step", {}).get("wait_kind") == "task"
        for e in events
    )

    # Part 2: When a background task genuinely stalls with zero log writes past ACTIVE_TOOL_SILENT_TIMEOUT,
    # timeout retirement logs structured diagnostics to agy-acp.log.
    log_lines: list[str] = []
    monkeypatch.setattr(agy_runtime, "_append_log", log_lines.append)
    worker2 = mgr.get_worker(str(db), "default", "s-stall-diag", tmp_path)
    worker2.acp_session_id = acp_sid
    worker2.init_result = {"agentInfo": {"version": "1.5.25"}}
    worker2.setup_result = {"sessionId": acp_sid}
    worker2.proc = SimpleNamespace(pid=7922, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker2, "ensure_started", lambda **kw: acp_sid)
    prompt_sent2 = threading.Event()

    def fake_send2(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_sent2.set()
        elif "id" in frame and method is not None:
            with worker2._rpc_lock:
                entry = worker2._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker2, "_send_frame", fake_send2)
    monkeypatch.setattr(worker2, "_retire", lambda force=True: None)
    box2: dict = {}
    mgr.register_turn(db, "r-stall-diag", worker2)
    t2 = threading.Thread(
        target=lambda: box2.setdefault("result", worker2.run_turn(
            run_id="r-stall-diag", prompt_text="hung test", model="gemini-4-neon",
            effort="xhigh", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=lambda e: None,
        )),
        daemon=True,
    )
    t2.start()
    try:
        assert prompt_sent2.wait(2.0)
        worker2._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-hung",
                "kind": "execute",
                "title": "run_command",
                "status": "in_progress",
            }
        })
        t2.join(timeout=3.0)
        assert not t2.is_alive()
    finally:
        mgr.unregister_turn(db, "r-stall-diag")

    assert box2["result"]["status"] == "timeout"
    assert any(
        "turn timeout" in line and "kind=bg_wait" in line and "run_id=r-stall-diag" in line
        for line in log_lines
    )
    mgr.shutdown()


def test_record_usage_excludes_hidden_claude_5h_from_min_remaining_pct(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    prof = agy_profile.add("Quota Filter")
    rows = [
        {"model": "Gemini", "limit": "Five Hour Limit Remaining", "remaining_pct": 99.0, "resets_at": "2026-12-09T05:56:49Z"},
        {"model": "Gemini", "limit": "Weekly Limit Remaining", "remaining_pct": 49.0, "resets_at": "2026-12-12T21:56:49Z"},
        {"model": "Claude & GPT (shared)", "limit": "Five Hour Limit Remaining", "remaining_pct": 6.4, "resets_at": "2026-12-09T03:25:31Z"},
        {"model": "Claude & GPT (shared)", "limit": "Weekly Limit Remaining", "remaining_pct": 23.8, "resets_at": "2026-12-15T15:26:21Z"},
    ]
    agy_profile.record_usage(prof.id, "authenticated", rows)
    meta = agy_profile.profile_meta(prof.id)
    assert meta["usage"]["min_remaining_pct"] == 23.8
    assert len(meta["usage"]["rows"]) == 4


def test_silent_live_background_command_survives_past_active_tool_timeout_and_gracefully_exits(tmp_path, monkeypatch):
    """Silent remote-blocking commands (e.g. Modal fc.get() writing 0 stdout for >30m) must not be killed while child OS processes are alive."""
    import json
    import threading
    import time
    from server.services import agy_protocol

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.25")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.12)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.16)
    monkeypatch.setattr(agy_runtime, "LIVE_COMMAND_SILENT_TIMEOUT", 1.5)
    monkeypatch.setattr(agy_runtime, "LIVE_COMMAND_PROBE_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "SCHEDULE_WAIT_GRACE", 0.03)
    monkeypatch.setattr(agy_protocol, "_SCHEDULE_WAIT_GRACE_SECONDS", 0.03)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.04)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 0.5)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 0.06)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    acp_sid = "33543354-1212-3434-5656-787878787878"
    logs_dir = app_dir / "brain" / acp_sid / ".system_generated" / "logs"
    tasks_dir = app_dir / "brain" / acp_sid / ".system_generated" / "tasks"
    msg_dir = app_dir / "brain" / acp_sid / ".system_generated" / "messages"
    for d in (logs_dir, tasks_dir, msg_dir):
        d.mkdir(parents=True, exist_ok=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-silent-live", tmp_path)
    worker.acp_session_id = acp_sid
    worker.init_result = {"agentInfo": {"version": "1.5.25"}}
    worker.setup_result = {"sessionId": acp_sid}
    worker.proc = SimpleNamespace(pid=7950, stdin=None, stdout=None, poll=lambda: None)
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)

    child_alive = {"value": True}
    monkeypatch.setattr(worker, "_probe_live_command_children", lambda: child_alive["value"])

    prompt_req: list[int] = []
    prompt_sent = threading.Event()
    events: list[dict] = []

    def fake_send(frame):
        method = frame.get("method")
        if method == "session/prompt":
            prompt_req.append(frame["id"])
            prompt_sent.set()
        elif "id" in frame and method is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(frame["id"], None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)
    box: dict = {}
    mgr.register_turn(db, "r-silent-live", worker)
    t = threading.Thread(
        target=lambda: box.setdefault("result", worker.run_turn(
            run_id="r-silent-live", prompt_text="modal fc.get", model="gemini-4-neon",
            effort="xhigh", mode="accept-edits", permission_mode="auto",
            resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
            allowed_roots=[tmp_path], on_event=events.append,
        )),
        daemon=True,
    )
    t.start()
    try:
        assert prompt_sent.wait(2.0)
        worker._handle_session_update({
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-modal",
                "kind": "execute",
                "title": "run_command",
                "status": "in_progress",
                "rawInput": {"CommandLine": "python -u -c 'fc.get()'", "NotificationTimeoutSeconds": 0.04},
            }
        })
        (tasks_dir / "task-3354.log").write_text("SPAWNED_FC_ID= fc-123\n", encoding="utf-8")
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {acp_sid}/task-3354\nTask Description: modal",
            }) + "\n")
        time.sleep(0.05)

        # Deliver the one-shot "still running" notice, then produce ZERO log growth for >2.5x ACTIVE_TOOL_SILENT_TIMEOUT.
        (msg_dir / "hb.json").write_text(
            json.dumps({
                "sender": f"{acp_sid}/task-3354",
                "priority": "MESSAGE_PRIORITY_HIGH",
                "content": "Background command is still running after 480s: python -u -c 'fc.get()'",
            }),
            encoding="utf-8",
        )
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    f"[Message] sender={acp_sid}/task-3354 priority=MESSAGE_PRIORITY_HIGH "
                    "content=Background command is still running after 480s: python -u -c 'fc.get()'"
                ),
            }) + "\n")

        time.sleep(0.42)
        assert t.is_alive(), "live silent command must not be timed out at ACTIVE_TOOL_SILENT_TIMEOUT"

        # Simulate the real completion race: OS child process exits BEFORE agy flushes completion message.
        # Must NOT instantaneously false-timeout on the True -> False transition!
        child_alive["value"] = False
        time.sleep(0.09)
        assert t.is_alive(), "exit transition must grant grace for agy to deliver completion"

        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 3,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    f'[Message] sender={acp_sid}/task-3354 priority=MESSAGE_PRIORITY_HIGH '
                    f'content=Task id "{acp_sid}/task-3354" finished with result:\nCommand exited with code 0.'
                ),
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "Modal 云端训练全部完成",
            }) + "\n")
        worker._handle_session_update({
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-modal", "status": "completed"}
        })
        worker._handle_session_update({
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Modal 云端训练全部完成"}}
        })
        with worker._rpc_lock:
            entry = worker._pending_rpcs.pop(prompt_req[-1], None)
        assert entry is not None
        entry[1]["result"] = {"stopReason": "end_turn"}
        entry[0].set()
        if entry[2] is not None:
            entry[2].set()
        t.join(timeout=2.0)
        assert not t.is_alive()
    finally:
        mgr.unregister_turn(db, "r-silent-live")

    assert box["result"]["status"] == "success"
    assert box["result"]["answer"] == "Modal 云端训练全部完成"
    assert any(
        e.get("type") == "step.update"
        and e.get("step", {}).get("tool") == "agy_wait"
        and "子进程活跃" in str(e.get("step", {}).get("detail") or "")
        for e in events
    )
    mgr.shutdown()


def test_silent_command_bounds_dead_child_deadlocked_child_and_non_command_tools(tmp_path, monkeypatch):
    """Verify timeout safety rails: dead child recovers at ACTIVE_TOOL_SILENT_TIMEOUT; deadlocked child respects LIVE_COMMAND_SILENT_TIMEOUT; non-command tools are never extended."""
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.25")
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 0.10)
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.14)
    monkeypatch.setattr(agy_runtime, "LIVE_COMMAND_SILENT_TIMEOUT", 0.35)
    monkeypatch.setattr(agy_runtime, "LIVE_COMMAND_PROBE_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "DISK_PROGRESS_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 10.0)

    log_lines: list[str] = []
    monkeypatch.setattr(agy_runtime, "_append_log", log_lines.append)

    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"

    def _run_case(sid: str, run_id: str, update_payload: dict, probe_val: bool | None) -> tuple[dict, float]:
        worker = mgr.get_worker(str(db), "default", sid, tmp_path)
        worker.acp_session_id = f"acp-{sid}"
        worker.init_result = {"agentInfo": {"version": "1.5.25"}}
        worker.setup_result = {"sessionId": f"acp-{sid}"}
        worker.proc = SimpleNamespace(pid=7960, stdin=None, stdout=None, poll=lambda: None)
        monkeypatch.setattr(worker, "ensure_started", lambda **kw: f"acp-{sid}")
        monkeypatch.setattr(worker, "_retire", lambda force=True: None)
        monkeypatch.setattr(worker, "_probe_live_command_children", lambda: probe_val)
        prompt_sent = threading.Event()

        def fake_send(frame):
            method = frame.get("method")
            if method == "session/prompt":
                prompt_sent.set()
            elif "id" in frame and method is not None:
                with worker._rpc_lock:
                    entry = worker._pending_rpcs.pop(frame["id"], None)
                if entry is not None:
                    entry[1]["result"] = {}
                    entry[0].set()

        monkeypatch.setattr(worker, "_send_frame", fake_send)
        box: dict = {}
        mgr.register_turn(db, run_id, worker)
        t0 = time.monotonic()
        th = threading.Thread(
            target=lambda: box.setdefault("result", worker.run_turn(
                run_id=run_id, prompt_text="test", model="gemini-4-neon",
                effort="xhigh", mode="accept-edits", permission_mode="auto",
                resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
                allowed_roots=[tmp_path], on_event=lambda e: None,
            )),
            daemon=True,
        )
        th.start()
        try:
            assert prompt_sent.wait(2.0)
            worker._handle_session_update({"update": update_payload})
            th.join(timeout=3.0)
            assert not th.is_alive()
            dt = time.monotonic() - t0
        finally:
            mgr.unregister_turn(db, run_id)
        return box["result"], dt

    # 1. Dead command child (probe=False) -> recovers at ACTIVE_TOOL_SILENT_TIMEOUT (~0.14s), not 0.35s
    res_dead, dt_dead = _run_case(
        "s-dead-cmd",
        "r-dead-cmd",
        {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "kind": "execute", "title": "run_command", "status": "in_progress"},
        False,
    )
    assert res_dead["status"] == "timeout"
    assert dt_dead < 0.30
    assert any("run_id=r-dead-cmd" in line and "live_cmd_children=False" in line for line in log_lines)

    # 2. Genuinely deadlocked live command child (probe=True forever) -> respects finite LIVE_COMMAND_SILENT_TIMEOUT (~0.35s)
    res_deadlock, dt_deadlock = _run_case(
        "s-deadlock-cmd",
        "r-deadlock-cmd",
        {"sessionUpdate": "tool_call", "toolCallId": "tc-2", "kind": "execute", "title": "run_command", "status": "in_progress"},
        True,
    )
    assert res_deadlock["status"] == "timeout"
    assert dt_deadlock >= 0.32
    assert any("run_id=r-deadlock-cmd" in line and "live_cmd_children=True" in line for line in log_lines)

    # 3. Non-command tool (read_file) -> NOT extended even if probe would return True
    res_read, dt_read = _run_case(
        "s-read-hung",
        "r-read-hung",
        {"sessionUpdate": "tool_call", "toolCallId": "tc-3", "kind": "read", "title": "read_file", "status": "in_progress"},
        True,
    )
    assert res_read["status"] == "timeout"
    assert dt_read < 0.30
    assert any("run_id=r-read-hung" in line and "has_cmd_wait=False" in line for line in log_lines)

    mgr.shutdown()


def test_worker_probe_live_command_children_on_real_subprocess_tree(tmp_path, monkeypatch):
    """End-to-end OS probe test using a real Popen worker and real child subprocess."""
    import subprocess
    import sys
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"
    worker = mgr.get_worker(str(db), "default", "s-real-probe", tmp_path)

    parent_code = (
        "import subprocess, sys, time; "
        "print('READY', flush=True); "
        "cmd = sys.stdin.readline().strip(); "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)']); "
        "print(f'CHILD {c.pid}', flush=True); "
        "sys.stdin.readline(); "
        "c.terminate(); c.wait(timeout=5); "
        "print('CHILD_GONE', flush=True); "
        "sys.stdin.readline()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    group = agy_runtime.child_job.create_process_group(proc)
    try:
        assert proc.stdout and proc.stdin
        assert proc.stdout.readline().strip() == "READY"
        worker.proc = proc
        worker._process_group = group
        worker._snapshot_baseline_children()
        assert worker._probe_live_command_children() is False

        # Spawn real silent child process inside worker subtree
        proc.stdin.write("spawn\n")
        proc.stdin.flush()
        child_line = proc.stdout.readline().strip()
        assert child_line.startswith("CHILD ")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if worker._probe_live_command_children() is True:
                break
            time.sleep(0.02)
        assert worker._probe_live_command_children() is True

        # Terminate child -> probe returns False
        proc.stdin.write("stop\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "CHILD_GONE"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if worker._probe_live_command_children() is False:
                break
            time.sleep(0.02)
        assert worker._probe_live_command_children() is False
    finally:
        worker.proc = None
        worker._process_group = None
        group.terminate(proc.pid, timeout=2.0)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        mgr.shutdown()


def test_upstream_cancelled_stop_reason_skips_post_settle_hold_and_reports_cancelled(tmp_path, monkeypatch):
    import json
    import time

    conv_id = "abababab-1111-2222-3333-cdcdcdcdcdcd"
    worker, _transcript, _transcript_full = _make_stub_worker(tmp_path, monkeypatch, conv_id, "s-upstream-cancel")
    app_dir = agy_profile.workspace_app_data_dir()
    msg_dir = app_dir / "brain" / conv_id / ".system_generated" / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    # Unread high-priority message in inbox would previously trap Loop 2 for POST_SETTLE_REPLY_QUIET_LIMIT (120s).
    (msg_dir / "bg-done.json").write_text(
        json.dumps({
            "id": "bg-done",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "sender": f"{conv_id}/task-428",
            "content": "Background evaluation finished with code 0.",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 10.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 5.0)

    def fake_send(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "cancelled"}
                entry[0].set()
        elif rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send)

    t0 = time.monotonic()
    res = worker.run_turn(
        run_id="run-upstream-cancel",
        prompt_text="实施修复",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, f"Should not sit in Loop 2 post-settle hold on upstream cancelled (took {elapsed:.2f}s)"
    assert res["status"] == "cancelled"
    assert res["answer"] is None
    assert "cancelled" in (res.get("fallback_notice") or "").lower() or "中止" in (res.get("fallback_notice") or "")


def test_mid_turn_compaction_keeps_post_settle_alive_and_allows_disk_backfill_and_steer_reset(tmp_path, monkeypatch):
    import json
    import threading
    import time

    conv_id = "fefefefe-1111-2222-3333-121212121212"
    worker, transcript, _transcript_full = _make_stub_worker(tmp_path, monkeypatch, conv_id, "s-mid-compact")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.08)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 2.0)

    # Scenario 1: Normal prompt triggers mid-turn compaction while settled; Loop 2 must stay alive
    # during compaction (> POST_SETTLE_DEBOUNCE) and still allow disk backfill afterwards.
    def fake_send_mid(frame):
        rid = frame.get("id")
        if frame.get("method") == "session/prompt":
            turn = worker.active_turn
            assert turn is not None
            worker._deliver_update_to_turn(turn, {
                "sessionUpdate": "compaction_update",
                "status": "in_progress",
                "detail": "正在压缩上下文",
            })
            assert turn.inactivity_paused() is True
            assert turn.has_post_settle_work() is True

            def _finish_compaction_later():
                time.sleep(0.18)  # > POST_SETTLE_DEBOUNCE (0.08s)
                worker._deliver_update_to_turn(turn, {
                    "sessionUpdate": "compaction_update",
                    "status": "completed",
                })
                transcript.write_text(
                    json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "step_index": 20,
                        "status": "DONE",
                        "content": "中轮自动压缩后补全的最终实施汇总。",
                    }) + "\n",
                    encoding="utf-8",
                )

            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn"}
                entry[0].set()
            threading.Thread(target=_finish_compaction_later, daemon=True).start()
        elif rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", fake_send_mid)

    res = worker.run_turn(
        run_id="run-mid-compact",
        prompt_text="审查并汇总 Stage 29",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        resume_conversation=conv_id,
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res["status"] == "success"
    assert "中轮自动压缩后补全的最终实施汇总" in (res["answer"] or "")

    # Scenario 2: Steering a running /compact turn with a normal prompt resets turn.is_compact_prompt.
    worker.init_result = {"agentInfo": {"version": "1.5.20"}}
    turn = agy_runtime._ActiveTurn(
        run_id="run-steer-compact",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        workspace=tmp_path,
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    turn.is_compact_prompt = True
    turn.prompt_queued.set()
    worker.active_turn = turn
    worker.acp_session_id = conv_id
    monkeypatch.setattr(worker, "_send_frame", lambda _f: None)
    try:
        worker.steer_turn(
            prompt_text="继续完成剩余步骤",
            staged_paths=[],
            attachments=[],
            allowed_roots=[tmp_path],
        )
        assert turn.is_compact_prompt is False
    finally:
        worker.active_turn = None


def test_audit_batch1_deny_and_user_reject_never_select_allow_and_disconnect_returns_cli_error(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    agy_profile.ensure_workspace_ready()

    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b1-perm",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
    )
    replies: list[tuple[int, dict]] = []
    monkeypatch.setattr(worker, "_reply", lambda rid, result=None, error=None: replies.append((rid, result)))
    worker._policy_mode = "accept-edits"
    worker._policy_permission_mode = "auto-accept-edits"

    # 1. Catastrophic command with [reject_always, allow_always] selects reject_always
    params_ra = {
        "toolCall": {"kind": "execute", "title": "rm -rf /", "rawInput": {"CommandLine": "rm -rf /"}},
        "options": [
            {"optionId": "opt-reject-always", "name": "Reject Always", "kind": "reject_always"},
            {"optionId": "opt-allow-always", "name": "Allow Always", "kind": "allow_always"},
        ],
    }
    worker._handle_incoming_request(1, "session/request_permission", params_ra)
    assert replies[-1] == (1, {"outcome": {"outcome": "selected", "optionId": "opt-reject-always"}})

    # 2. Catastrophic command with ONLY allow options replies cancelled (never allow)
    params_allow_only = {
        "toolCall": {"kind": "execute", "title": "rm -rf /", "rawInput": {"CommandLine": "rm -rf /"}},
        "options": [
            {"optionId": "opt-allow-once", "name": "Allow Once", "kind": "allow_once"},
            {"optionId": "opt-allow-always", "name": "Allow Always", "kind": "allow_always"},
        ],
    }
    worker._handle_incoming_request(2, "session/request_permission", params_allow_only)
    assert replies[-1] == (2, {"outcome": {"outcome": "cancelled"}})

    # 3. User explicit reject with ONLY allow options replies cancelled (never allow)
    params_user_reject = {
        "toolCall": {"kind": "execute", "title": "git push --force", "rawInput": {"CommandLine": "git push --force"}},
        "options": [
            {"optionId": "opt-allow-once", "name": "Allow Once", "kind": "allow_once"},
            {"optionId": "opt-allow-always", "name": "Allow Always", "kind": "allow_always"},
        ],
    }
    th = threading.Thread(
        target=worker._handle_incoming_request,
        args=(3, "session/request_permission", params_user_reject),
        daemon=True,
    )
    th.start()
    deadline = time.time() + 2.0
    while not worker.approvals.list_views() and time.time() < deadline:
        time.sleep(0.01)
    aid = worker.approvals.list_views()[0]["id"]
    assert worker.approvals.decide(aid, "reject") is True
    th.join(timeout=2.0)
    assert replies[-1] == (3, {"outcome": {"outcome": "cancelled"}})

    # 4. Disconnect during run_continuation_turn returns cli_error (not success)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.5)
    worker2 = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b1-disc",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
    )
    worker2.acp_session_id = "conv-b1-disc"
    worker2._watch_state = "waking"
    monkeypatch.setattr(worker2, "is_alive", lambda: True)
    monkeypatch.setattr(worker2, "_retire", lambda **kw: None)

    def _trigger_disconnect():
        time.sleep(0.08)
        worker2._disconnected_event.set()
        if worker2.active_turn is not None:
            worker2.active_turn.wake_event.set()

    threading.Thread(target=_trigger_disconnect, daemon=True).start()
    cont_res = worker2.run_continuation_turn(
        run_id="run-b1-disc",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert cont_res["status"] == "cli_error"
    assert "断开连接" in (cont_res.get("error") or "")
    assert cont_res.get("handoff_to_background") is False
    assert worker2._dirty is True


def test_audit_batch2_worker_lifecycle_read_loop_retiring_switch_profile_and_steer(tmp_path, monkeypatch):
    import io
    import json
    import threading
    import time

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.20")
    agy_profile.ensure_workspace_ready()

    # 1. #7: _read_loop non-OSError exception marks _dirty=True and is_alive()=False
    w_boom = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b2-boom",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
    )

    class _DummyProc:
        def __init__(self, lines):
            self.stdout = io.StringIO("".join(lines))
        def poll(self):
            return None

    w_boom.acp_session_id = "conv-boom"
    w_boom.proc = _DummyProc([json.dumps({"method": "session/update", "params": {"update": {}}}) + "\n"])
    monkeypatch.setattr(w_boom, "_handle_session_update", lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    w_boom._read_loop(w_boom.proc)
    assert w_boom._disconnected_event.is_set() is True
    assert w_boom._dirty is True
    assert w_boom.is_alive() is False

    # 2. #6: worker.close() exception does not wedge _retiring forever (409 lock)
    mgr = agy_runtime.AgyRuntimeManager()
    w_bad_close = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b2-retire",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
    )
    monkeypatch.setattr(w_bad_close, "close", lambda **kw: (_ for _ in ()).throw(RuntimeError("close boom")))
    monkeypatch.setattr(w_bad_close, "exit_pending", lambda: False)
    key = ("db1", "default", "s-b2-retire")
    mgr._workers[key] = w_bad_close
    with pytest.raises(RuntimeError, match="close boom"):
        mgr.close_session("db1", "s-b2-retire", force=True)
    with mgr._lock:
        assert key not in mgr._retiring

    # 3. #14: switch_profile fails atomically without mutating profiles.json
    p2 = agy_profile.add("Second Profile")
    monkeypatch.setattr(
        agy_profile,
        "activate_profile_in_workspace",
        lambda *_a, **_kw: (_ for _ in ()).throw(agy_profile.AgyProfileError(503, "win lock")),
    )
    with pytest.raises(agy_profile.AgyProfileError):
        mgr.switch_profile(p2.id)
    active_after, _ = agy_profile.snapshot()
    assert active_after == agy_profile.DEFAULT

    # 4. #9: continuation steer supersedes old prompt_seq and honors active-tool timeout
    monkeypatch.setattr(agy_runtime, "ACTIVE_TOOL_SILENT_TIMEOUT", 0.2)
    monkeypatch.setattr(agy_runtime, "INACTIVITY_TIMEOUT", 2.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.08)
    w_steer = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b2-steer",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
    )
    w_steer.acp_session_id = "conv-b2-steer"
    w_steer.init_result = {"agentInfo": {"version": "1.5.20"}}
    w_steer._watch_state = "waking"
    monkeypatch.setattr(w_steer, "is_alive", lambda: True)
    monkeypatch.setattr(w_steer, "_retire", lambda **kw: None)

    sent_ids: list[int] = []

    def _fake_send(frame: dict):
        if frame.get("method") == "session/prompt":
            sent_ids.append(frame["id"])
            if len(sent_ids) == 2:
                # Immediately settle 2nd steer while 1st stays unsettled
                with w_steer._rpc_lock:
                    entry = w_steer._pending_rpcs.pop(frame["id"], None)
                if entry is not None:
                    entry[1]["result"] = {"stopReason": "end_turn"}
                    entry[0].set()
                    if len(entry) > 2 and entry[2] is not None:
                        entry[2].set()

    monkeypatch.setattr(w_steer, "_send_frame", _fake_send)

    def _do_double_steer():
        deadline = time.time() + 2.0
        while w_steer.active_turn is None and time.time() < deadline:
            time.sleep(0.01)
        w_steer.steer_turn(prompt_text="steer 1", staged_paths=[], attachments=[], allowed_roots=[tmp_path])
        time.sleep(0.05)
        w_steer.steer_turn(prompt_text="steer 2", staged_paths=[], attachments=[], allowed_roots=[tmp_path])

    threading.Thread(target=_do_double_steer, daemon=True).start()
    res = w_steer.run_continuation_turn(
        run_id="run-b2-steer",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        allowed_roots=[tmp_path],
        on_event=lambda e: None,
    )
    assert res["status"] == "success"
    assert len(sent_ids) == 2
    mgr.shutdown()


def test_audit_batch2_early_cancel_releases_waking_and_auto_compact_checks_list_workers_and_handoff_order(tmp_path, monkeypatch):
    import threading
    import time

    from server.services import anti_engine
    from server.services.anti_engine import AntiSessions

    monkeypatch.setattr(anti_engine, "project", lambda _name: (tmp_path, tmp_path))
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    agy_profile.ensure_workspace_ready()

    db_path = tmp_path / "anti.sqlite3"

    class _FakeRuntime:
        def __init__(self):
            self.workers_list: list[dict] = []
        def list_workers(self, db_key=None):
            return list(self.workers_list)
        def session_pending_approvals(self, db_key, sid):
            return []
        def session_subagent_summary(self, db_key, sid):
            time.sleep(0.06)
            return {"subagent_state": "working", "subagent_count": 1, "active_subagents": []}

    rt = _FakeRuntime()
    eng = AntiSessions(db=db_path, runtime=rt)
    sess = eng.create("proj", title="Batch2 Test")
    sid = sess["id"]

    # 1. #8: Early cancel releases _watch_state='waking' via abort_watch_waking()
    aborted = []

    class _WakingWorker:
        def abort_watch_waking(self):
            aborted.append(True)
        def cancel_watch_mode(self):
            pass

    rid_cancel = "run-b2-early-cancel"
    now = "2026-12-11T08:00:00+00:00"
    with eng.connect() as db, db:
        db.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,mode,model,effort,status,started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rid_cancel, sid, "op-cancel", "[subagent wakeup]", "accept-edits", "gemini-4-neon", "high", "running", now),
        )
    eng._cancel_requested.add((eng._db_key, rid_cancel))
    eng._run_background(
        sid=sid,
        rid=rid_cancel,
        prompt_text="[subagent wakeup]",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        profile_id="default",
        conversation="conv-1",
        workspace=tmp_path,
        staged=[],
        staging_dirs=[],
        attachments=[],
        continuation_worker=_WakingWorker(),
    )
    assert aborted == [True]

    # 2. #11: Pre-turn auto-compact skips when list_workers reports background_watching
    monkeypatch.setattr(agy_profile, "resolve_auto_compact_trigger_tokens", lambda: 400_000)
    with eng.connect() as db, db:
        db.execute("UPDATE sessions SET context_used=500000, context_size=1000000, conversation='conv-1' WHERE id=?", (sid,))
        srow = dict(db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
        rt.workers_list = [{"session_id": sid, "background_watching": True, "subagent_state": "working"}]
        plan_blocked = eng._resolve_auto_pre_compact(
            db,
            srow,
            sid=sid,
            operation="op-pre-1",
            prompt="hello",
            model="gemini-4-neon",
            effort="high",
            orchestrator_planner=None,
            orchestrator_executor=None,
            profile_id="default",
            consume_queued_id=None,
        )
        assert plan_blocked is None
        rt.workers_list = []
        plan_allowed = eng._resolve_auto_pre_compact(
            db,
            srow,
            sid=sid,
            operation="op-pre-2",
            prompt="hello",
            model="gemini-4-neon",
            effort="high",
            orchestrator_planner=None,
            orchestrator_executor=None,
            profile_id="default",
            consume_queued_id=None,
        )
        assert plan_allowed is not None and plan_allowed[0] == "threshold"

    # 3. #13: R1 idle transition is published BEFORE arm_watch_wakeup fires R2 running
    published: list[tuple[str, str | None, str | None]] = []
    monkeypatch.setattr(
        eng,
        "_publish_anti_runtime",
        lambda payload: published.append((str(payload.get("status")), payload.get("run_id"), payload.get("completed_run_id"))),
    )

    class _HandoffWorker:
        acp_session_id = "conv-h1"
        def run_turn(self, **kw):
            return {
                "status": "success",
                "conversation_id": "conv-h1",
                "answer": "已派发子代理",
                "progress_messages": [],
                "effective_model": "gemini-4-neon",
                "usage": {},
                "handoff_to_background": True,
                "subagent_state": "working",
            }
        def arm_watch_wakeup(self):
            published.append(("running", "run-r2-wakeup", None))
            return True
        def cancel_watch_mode(self):
            pass

    rt.get_worker = lambda *a, **kw: _HandoffWorker()
    rt.register_turn = lambda *a, **kw: None
    rt.unregister_turn = lambda *a, **kw: None
    rid_h1 = "run-b2-h1"
    with eng.connect() as db, db:
        db.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,mode,model,effort,status,started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rid_h1, sid, "op-h1", "spawn child", "accept-edits", "gemini-4-neon", "high", "running", now),
        )
    eng._run_background(
        sid=sid,
        rid=rid_h1,
        prompt_text="spawn child",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        profile_id="default",
        conversation="conv-h1",
        workspace=tmp_path,
        staged=[],
        staging_dirs=[],
        attachments=[],
    )
    idle_idx = next(i for i, item in enumerate(published) if item[0] == "idle" and item[2] == rid_h1)
    r2_idx = next(i for i, item in enumerate(published) if item[0] == "running" and item[1] == "run-r2-wakeup")
    assert idle_idx < r2_idx


def test_audit_batch3_plan_roundtrip_allow_always_batch_non_handoff_subagents_and_sse_reconnect(tmp_path, monkeypatch):
    import threading
    import time

    from server.services import anti_engine
    from server.services.anti_engine import AntiSessions

    monkeypatch.setattr(anti_engine, "project", lambda _name: (tmp_path, tmp_path))
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    agy_profile.ensure_workspace_ready()

    # 1. #15(c)(d): Hot-upgraded full-access survives plan round-trip; skip_permissions in watching keeps protection
    w_hot = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b3-hot",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
        skip_permissions=False,
    )
    w_hot.apply_live_policy(mode="accept-edits", permission_mode="full-access")
    assert w_hot._policy_permission_mode == "full-access"
    w_hot._handle_session_update({"update": {"sessionUpdate": "current_mode_update", "currentModeId": "plan"}})
    assert w_hot._policy_mode == "plan"
    w_hot._handle_session_update({"update": {"sessionUpdate": "current_mode_update", "currentModeId": "accept-edits"}})
    assert w_hot._policy_permission_mode == "full-access"

    w_skip = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b3-skip",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
        skip_permissions=True,
    )
    w_skip._watch_state = "watching"
    w_skip._handle_session_update({"update": {"sessionUpdate": "current_mode_update", "currentModeId": "plan"}})
    assert w_skip._dirty is False
    assert w_skip.protection_reason(refresh_disk=False) == "background_watching"

    # 2. #15(e): allow_always unblocks queued matching approval
    w_batch = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-b3-batch",
        workspace=tmp_path,
        executable="C:/fake/agy.exe",
        version="1.5.20",
    )
    w_batch._policy_mode = "accept-edits"
    w_batch._policy_permission_mode = "approval-required"
    replies: list[tuple[int, dict]] = []
    monkeypatch.setattr(w_batch, "_reply", lambda rid, result=None, error=None: replies.append((rid, result)))
    edit_params = {
        "toolCall": {"kind": "edit", "title": "edit_file", "rawInput": {"file_path": str(tmp_path / "x.py")}},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {"optionId": "allow_always", "name": "Always", "kind": "allow_always"},
            {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
        ],
    }
    t1 = threading.Thread(target=w_batch._handle_incoming_request, args=(11, "session/request_permission", edit_params), daemon=True)
    t2 = threading.Thread(target=w_batch._handle_incoming_request, args=(12, "session/request_permission", edit_params), daemon=True)
    t1.start()
    t2.start()
    deadline = time.time() + 2.0
    while len(w_batch.approvals.list_views()) < 2 and time.time() < deadline:
        time.sleep(0.01)
    first_id = w_batch.approvals.list_views()[0]["id"]
    assert w_batch.approvals.decide(first_id, "allow_always") is True
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert len(replies) == 2

    # 3. #21 & #19 backend: non-handoff turn preserves blocked subagents in SSE & skip_initial_ephemeral skips old approvals
    db_path = tmp_path / "anti-b3.sqlite3"
    published: list[dict] = []

    class _FakeRt:
        def session_pending_approvals(self, db_key, sid):
            return []
        def session_subagent_summary(self, db_key, sid):
            return {"subagent_state": "blocked", "subagent_count": 1, "active_subagents": [{"conversation_id": "sub-1", "state": "blocked"}]}
        def get_worker(self, *a, **kw):
            class _W:
                acp_session_id = "conv-b3"
                def run_turn(self, **kw):
                    return {"status": "success", "conversation_id": "conv-b3", "answer": "done", "progress_messages": [], "effective_model": "gemini-4-neon", "usage": {}, "handoff_to_background": False}
                def cancel_watch_mode(self):
                    pass
            return _W()
        def register_turn(self, *a, **kw):
            pass
        def unregister_turn(self, *a, **kw):
            pass

    eng = AntiSessions(db=db_path, runtime=_FakeRt())
    monkeypatch.setattr(eng, "_publish_anti_runtime", published.append)
    sess = eng.create("proj", title="B3")
    sid = sess["id"]
    now = "2026-12-11T08:00:00+00:00"
    with eng.connect() as db, db:
        db.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,mode,model,effort,status,started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("r-b3-sub", sid, "op-b3", "hi", "accept-edits", "gemini-4-neon", "high", "running", now),
        )
    eng._run_background(
        sid=sid,
        rid="r-b3-sub",
        prompt_text="hi",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="auto-accept-edits",
        profile_id="default",
        conversation="conv-b3",
        workspace=tmp_path,
        staged=[],
        staging_dirs=[],
        attachments=[],
    )
    idle_evt = next(p for p in published if p.get("completed_run_id") == "r-b3-sub")
    assert idle_evt["subagent_state"] == "blocked"
    assert idle_evt["subagent_count"] == 1

    # #19 backend: skip_initial_ephemeral advances eph_cursor without replaying stale approval.requested
    key = (eng._db_key, "r-b3-sub")
    anti_engine._EVENT_BUS.notify(key, ephemeral={"type": "approval.requested", "approval": {"id": "old-a1"}})
    _, eph_cur, chunks, _ = eng.poll_stream_step(sid, "r-b3-sub", 0, 0, skip_initial_ephemeral=True)
    assert eph_cur > 0
    assert not any("approval.requested" in c for c in chunks)

    # #28(b): agy_profile has sys imported
    assert hasattr(agy_profile, "sys")


def test_disk_activity_tracker_observes_child_db_wal_messages_and_subagents(tmp_path):
    import json
    from server.services import agy_protocol

    app_dir = tmp_path / "agy-app"
    root_sid = "aaaa1111-1111-1111-1111-111111111111"
    child_sid = "bbbb2222-2222-2222-2222-222222222222"
    grand_sid = "cccc3333-3333-3333-3333-333333333333"

    root_sub_dir = app_dir / "brain" / root_sid / ".system_generated" / "subagents"
    root_sub_dir.mkdir(parents=True)
    (root_sub_dir / f"{child_sid}.json").write_text(
        json.dumps({"subagentDescriptor": {"role": "Auditor", "typeName": "research"}}),
        encoding="utf-8",
    )

    child_logs = app_dir / "brain" / child_sid / ".system_generated" / "logs"
    child_logs.mkdir(parents=True)
    (child_logs / "transcript.jsonl").write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
    (app_dir / "conversations").mkdir(parents=True)
    child_db = app_dir / "conversations" / f"{child_sid}.db"
    child_db.write_bytes(b"db-v1")

    tracker = agy_protocol.DiskTaskActivityTracker(app_dir, root_sid)
    baseline = tracker.poll()
    assert baseline.progressed is False
    assert tracker.poll().progressed is False

    # 1. Updating child .db alone counts as disk progress even when transcript.jsonl stays unchanged.
    child_db.write_bytes(b"db-v2-updated")
    assert tracker.poll().progressed is True
    assert tracker.poll().progressed is False

    # 2. Updating child .db-wal counts as disk progress.
    child_wal = app_dir / "conversations" / f"{child_sid}.db-wal"
    child_wal.write_bytes(b"wal-frame-1")
    assert tracker.poll().progressed is True

    # 3. Receiving an inbox message under child messages/ counts (while read.json is ignored).
    child_msg_dir = app_dir / "brain" / child_sid / ".system_generated" / "messages"
    child_msg_dir.mkdir(parents=True)
    (child_msg_dir / "read.json").write_text("{}", encoding="utf-8")
    assert tracker.poll().progressed is False
    (child_msg_dir / "msg-1.json").write_text(json.dumps({"sender": grand_sid}), encoding="utf-8")
    assert tracker.poll().progressed is True

    # 4. Child spawning a grandchild under child subagents/ counts as disk progress.
    child_sub_dir = app_dir / "brain" / child_sid / ".system_generated" / "subagents"
    child_sub_dir.mkdir(parents=True)
    (child_sub_dir / f"{grand_sid}.json").write_text(
        json.dumps({"subagentDescriptor": {"role": "Leaf", "typeName": "self"}}),
        encoding="utf-8",
    )
    assert tracker.poll().progressed is True


def test_subagent_activity_mtime_aggregates_wal_and_task_logs_and_serializes(tmp_path):
    import json
    import os

    app_dir = tmp_path / "agy-app"
    root_sid = "11111111-1111-1111-1111-111111111111"
    child_sid = "22222222-2222-2222-2222-222222222222"

    sub_dir = app_dir / "brain" / root_sid / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True)
    (sub_dir / f"{child_sid}.json").write_text(
        json.dumps({"subagentDescriptor": {"role": "Deep Auditor", "typeName": "research"}}),
        encoding="utf-8",
    )
    t_dir = app_dir / "brain" / child_sid / ".system_generated" / "logs"
    t_dir.mkdir(parents=True)
    t_file = t_dir / "transcript.jsonl"
    t_file.write_text('{"type":"PLANNER_RESPONSE","status":"RUNNING"}\n', encoding="utf-8")
    t0 = 1_765_700_000.0
    os.utime(t_file, (t0, t0))

    (app_dir / "conversations").mkdir(parents=True)
    wal_file = app_dir / "conversations" / f"{child_sid}.db-wal"
    wal_file.write_bytes(b"wal-1")
    os.utime(wal_file, (t0 + 200.0, t0 + 200.0))

    tracker = agy_runtime.SubagentSessionTracker(cache_ttl=0.0)
    summary1 = tracker.snapshot(app_dir, root_sid)
    assert summary1.items[0].last_activity_at == pytest.approx(t0 + 200.0)
    serialized = agy_runtime._serialize_subagent_summary(summary1)
    assert serialized["active_subagents"][0]["last_activity_at"] == pytest.approx(t0 + 200.0)

    # New task log write invalidates tracker cache and bumps last_activity_at cleanly.
    tasks_dir = app_dir / "brain" / child_sid / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-7.log"
    task_log.write_text("running pytest\n", encoding="utf-8")
    os.utime(task_log, (t0 + 350.0, t0 + 350.0))

    summary2 = tracker.snapshot(app_dir, root_sid)
    assert summary2.items[0].last_activity_at == pytest.approx(t0 + 350.0)


def test_subagent_wait_heartbeat_calm_wording_non_sticky_progress_and_unblock_close(tmp_path):
    from server.services import agy_protocol

    events: list[dict] = []
    turn = agy_runtime._ActiveTurn("r-sub-calm", "accept-edits", "full-access", tmp_path, [tmp_path], events.append)
    clock = [1000.0]
    turn.normalizer = agy_protocol.SessionUpdateNormalizer(clock=lambda: clock[0])
    turn.last_progress_at = 1000.0
    turn.last_acp_activity = 1000.0
    empty_disk = agy_protocol.DiskActivitySnapshot(progressed=False, has_running_tasks=False)
    working_summary = agy_protocol.SubagentDiskSummary(
        state="working",
        items=(agy_protocol.SubagentDiskItem(conversation_id="sub-1", role="Code Auditor", state="working"),),
    )

    # 1. Working subagent at 60s emits calm heartbeat WITHOUT "已静默" or "无新进展".
    clock[0] = 1060.0
    last_hb = agy_runtime._emit_wait_heartbeat_if_due(
        turn, empty_disk, 1060.0, 1000.0, subagent_summary=working_summary
    )
    assert last_hb == 1060.0
    assert len(events) == 1
    assert events[0]["step"]["wait_kind"] == "subagent"
    assert "Code Auditor" in events[0]["step"]["detail"]
    assert "已静默" not in events[0]["step"]["detail"]
    assert "无新进展" not in events[0]["step"]["detail"]

    # 2. Past SUBAGENT_QUIET_NOTICE_SECONDS (180s), wording upgrades calmly to "无新进展", never "已静默".
    events.clear()
    clock[0] = 1185.0
    last_hb = agy_runtime._emit_wait_heartbeat_if_due(
        turn, empty_disk, 1185.0, 1060.0, subagent_summary=working_summary
    )
    assert last_hb == 1185.0
    assert len(events) == 1
    assert "无新进展" in events[0]["step"]["detail"]
    assert "已静默" not in events[0]["step"]["detail"]

    # 3. Disk progress closes the active working heartbeat so subsequent quiet window resets to full 60s.
    events.clear()
    clock[0] = 1200.0
    turn.last_progress_at = 1200.0
    agy_runtime._close_non_sticky_wait_heartbeat_on_progress(turn)
    assert len(events) == 1
    assert events[0]["step"]["tool"] == "agy_wait"
    assert events[0]["step"]["state"] == "DONE"
    events.clear()
    assert agy_runtime._emit_wait_heartbeat_if_due(
        turn, empty_disk, 1235.0, 1185.0, subagent_summary=working_summary
    ) == 1185.0
    assert events == []

    # 4. Blocked state emits immediately; transitioning blocked -> working closes the blocked heartbeat immediately.
    blocked_summary = agy_protocol.SubagentDiskSummary(
        state="blocked",
        items=(agy_protocol.SubagentDiskItem(conversation_id="sub-1", role="Code Auditor", state="blocked"),),
    )
    turn.last_progress_at = 1235.0
    agy_runtime._emit_wait_heartbeat_if_due(
        turn, empty_disk, 1255.0, 1235.0, subagent_summary=blocked_summary
    )
    assert events[-1]["step"]["wait_kind"] == "subagent_blocked"
    assert "已静默" in events[-1]["step"]["detail"]

    events.clear()
    turn.last_progress_at = 1256.0
    ret = agy_runtime._emit_wait_heartbeat_if_due(
        turn, empty_disk, 1260.0, 1255.0, subagent_summary=working_summary
    )
    assert ret == 1255.0
    assert len(events) == 1
    assert events[0]["step"]["tool"] == "agy_wait"
    assert events[0]["step"]["state"] == "DONE"


def test_unified_oauth_token_credentials_lifecycle_and_usage(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone

    from server.services import agy_usage

    fake_home = tmp_path / "host_home"
    fake_home.mkdir()
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(agy_profile.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(agy_profile, "_read_windows_keyring_safely", lambda: None)

    # Host default uses unified OAuth token (Workspace / unified CLI login)
    host_app = fake_home / ".gemini" / agy_profile.APP_DATA_DIR_NAME
    host_app.mkdir(parents=True)
    host_tok = host_app / "antigravity-oauth-token-unified"
    host_tok.write_text(
        json.dumps({"token": {"access_token": "uni-host", "refresh_token": "rt-host"}, "unified": True}),
        encoding="utf-8",
    )
    (host_app / "antigravity-oauth-token-unified-session").write_bytes(b"")

    assert agy_profile.has_local_credentials("default") is True
    assert agy_profile._seed_default_vault_if_empty() is True
    assert (agy_profile.profile_vault_app_data_dir("default") / "antigravity-oauth-token-unified").is_file()
    assert (agy_profile.profile_vault_app_data_dir("default") / "antigravity-oauth-token-unified-session").is_file()

    captured = agy_profile.capture_default("WorkspaceRoot")
    cap_app = agy_profile.profile_vault_app_data_dir(captured.id)
    assert (cap_app / "antigravity-oauth-token-unified").is_file()
    assert (cap_app / "antigravity-oauth-token-unified-session").is_file()
    assert (cap_app / "antigravity-oauth-token-unified-session").stat().st_size == 0
    assert agy_profile.has_local_credentials(captured.id) is True

    # Stale login_required heals when unified token is newer than auth_state_at
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    cap_tok = cap_app / "antigravity-oauth-token-unified"
    cap_tok.write_text(
        json.dumps({"token": {"access_token": "uni-v1", "refresh_token": "rt-uni"}, "unified": True}),
        encoding="utf-8",
    )
    # Real agy 1.6+ unified auth creates a 0-byte marker file; empty marker alone is NOT a credential.
    (cap_app / "antigravity-oauth-token-unified-session").write_bytes(b"")
    assert agy_profile.effective_auth_state(captured.id, {"auth_state": "login_required", "auth_state_at": past_iso}) == "authenticated"

    # Hot-swap between regular account and unified account leaves no cross-account residue
    reg = agy_profile.add("Personal")
    reg_app = agy_profile.profile_vault_app_data_dir(reg.id)
    reg_app.mkdir(parents=True, exist_ok=True)
    (reg_app / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "reg-v1", "refresh_token": "rt-reg"}}),
        encoding="utf-8",
    )

    ws_app = agy_profile.workspace_app_data_dir()
    agy_profile.activate_profile_in_workspace(reg.id)
    fp_reg = agy_usage.workspace_token_fingerprint()
    assert fp_reg is not None

    agy_profile.activate_profile_in_workspace(captured.id)
    assert not (ws_app / "antigravity-oauth-token").exists()
    assert (ws_app / "antigravity-oauth-token-unified").is_file()
    assert (ws_app / "antigravity-oauth-token-unified-session").is_file()
    assert (ws_app / "antigravity-oauth-token-unified-session").stat().st_size == 0
    fp_uni = agy_usage.workspace_token_fingerprint()
    assert fp_uni is not None and fp_uni != fp_reg
    assert agy_usage._has_cli_refresh_token(captured.id) is True

    # In-place activation repairs a missing 0-byte session marker in workspace.
    (ws_app / "antigravity-oauth-token-unified-session").unlink()
    agy_profile.activate_profile_in_workspace(captured.id)
    assert (ws_app / "antigravity-oauth-token-unified-session").is_file()
    assert (ws_app / "antigravity-oauth-token-unified-session").stat().st_size == 0

    # Refresh in workspace syncs back to vault
    (ws_app / "antigravity-oauth-token-unified").write_text(
        json.dumps({"token": {"access_token": "uni-refreshed", "refresh_token": "rt-uni"}, "unified": True}),
        encoding="utf-8",
    )
    assert agy_profile.sync_workspace_credentials_to_vault(captured.id) is True
    assert json.loads(cap_tok.read_text(encoding="utf-8"))["token"]["access_token"] == "uni-refreshed"
    assert agy_usage.workspace_token_fingerprint() != fp_uni

    # Switching back cleans unified token & session marker from workspace
    agy_profile.activate_profile_in_workspace(reg.id)
    assert not (ws_app / "antigravity-oauth-token-unified").exists()
    assert not (ws_app / "antigravity-oauth-token-unified-session").exists()
    assert (ws_app / "antigravity-oauth-token").is_file()

    # clear_credentials removes unified token & session marker from both vault and workspace
    agy_profile.activate_profile_in_workspace(captured.id)
    agy_profile.clear_credentials(captured.id)
    assert not (cap_app / "antigravity-oauth-token-unified").exists()
    assert not (cap_app / "antigravity-oauth-token-unified-session").exists()
    assert not (ws_app / "antigravity-oauth-token-unified").exists()
    assert not (ws_app / "antigravity-oauth-token-unified-session").exists()
    assert agy_profile.has_local_credentials(captured.id) is False


def test_workspace_teams_tier_and_empty_quota_buckets_message(tmp_path, monkeypatch):
    import json

    from server.services import agy_usage

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "data")
    prof = agy_profile.add("WorkspaceTeams")
    prof_app = agy_profile.profile_vault_app_data_dir(prof.id)
    prof_app.mkdir(parents=True, exist_ok=True)
    (prof_app / "antigravity-oauth-token-unified").write_text(
        json.dumps({"token": {"access_token": "uni", "refresh_token": "rt"}, "unified": True}),
        encoding="utf-8",
    )
    (prof_app / "antigravity-oauth-token-unified-session").write_bytes(b"")

    tier, tier_name = agy_usage.extract_acp_account_tier({
        "_meta": {
            "antigravity": {
                "tier": {
                    "name": "Gemini Teams Premium",
                    "id": "ws-gemini-teams-premium-tier",
                }
            }
        }
    })
    assert tier == "enterprise"
    assert tier_name == "Gemini Teams Premium"

    monkeypatch.setattr(agy_profile, "require_agy_proxy", lambda: None)
    envelope = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Your Gemini usage draws from your quota, with optional pay-as-you-go overages managed by your administrator.",
                        "buckets": [],
                    }
                ]
            },
        },
    })
    monkeypatch.setattr(agy_usage, "_run_cli_usage_command", lambda _pid: ("ok", 0, envelope, ""))
    res = agy_usage.probe_account_usage(prof.id)
    assert res["state"] == "authenticated"
    assert res["rows"] == []
    assert "Workspace" in res["detail"]










