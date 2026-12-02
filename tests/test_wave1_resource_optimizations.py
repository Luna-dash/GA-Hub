"""Regression tests for Wave 1 backend resource optimizations."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routes.im import router as im_router
from server.services import agy_profile
from server.services.agy_runtime import (
    IDLE_SESSION_TTL,
    MAX_IDLE_WORKERS,
    AgyRuntimeManager,
)
from server.services.event_bus import EventBus
from server.services.im_adapter import IMAdapter, IMRegistry
from server.services.session_coordinator import (
    IDLE_RUNTIME_TTL,
    MAX_IDLE_RUNTIMES,
    SessionCoordinator,
)


class _DummyIMAdapter:
    def __init__(self, adapter_id: str = "demo", name: str = "Demo IM", *, explode: bool = False) -> None:
        self.id = adapter_id
        self.name = name
        self._explode = explode
        self.shutdown_called = False

    def status(self) -> dict:
        if self._explode:
            raise RuntimeError("boom")
        return {"running": True, "summary": "已连接"}

    def start(self) -> dict:
        return {"running": True}

    def stop(self) -> dict:
        return {"running": False}

    def send_text(self, target_id: str, text: str, **kwargs) -> dict:
        return {"ok": True, "target_id": target_id, "text": text}

    def shutdown(self) -> None:
        self.shutdown_called = True


def test_im_registry_empty_and_adapter_lifecycle() -> None:
    reg = IMRegistry()
    assert not reg.has_adapters()
    assert reg.status_snapshot() == {"configured": False, "adapters": []}

    adapter = _DummyIMAdapter()
    assert isinstance(adapter, IMAdapter)
    reg.register(adapter)
    assert reg.has_adapters()
    snap = reg.status_snapshot()
    assert snap["configured"] is True
    assert snap["adapters"][0]["id"] == "demo"
    assert snap["adapters"][0]["running"] is True

    app = FastAPI()
    app.state.im_registry = reg
    app.include_router(im_router)
    with TestClient(app) as client:
        res = client.get("/api/im/status")
        assert res.status_code == 200
        assert res.json()["configured"] is True
        assert res.json()["adapters"][0]["id"] == "demo"

    reg.shutdown_all()
    assert adapter.shutdown_called is True
    reg.unregister("demo")
    assert not reg.has_adapters()


def test_agy_runtime_balanced_defaults_and_lru_eviction(tmp_path: Path) -> None:
    assert IDLE_SESSION_TTL == 600.0
    assert MAX_IDLE_WORKERS == 2

    mgr = AgyRuntimeManager(idle_ttl=600.0, max_idle_workers=2)
    closed: list[str] = []

    class _FakeWorker:
        def __init__(self, sid: str, last_used: float) -> None:
            self.session_id = sid
            self.profile_id = "default"
            self.workspace = tmp_path
            self.active_turn = None
            self._closed = False
            self._retired = False
            self.last_used = last_used

        def exit_pending(self) -> bool:
            return False

        def close(self, force: bool = False) -> None:
            closed.append(self.session_id)

    now = 1000.0
    mgr._workers[(str(tmp_path), "default", "s1")] = _FakeWorker("s1", now - 30)
    mgr._workers[(str(tmp_path), "default", "s2")] = _FakeWorker("s2", now - 20)
    mgr._workers[(str(tmp_path), "default", "s3")] = _FakeWorker("s3", now - 10)
    mgr._workers[(str(tmp_path), "default", "s4")] = _FakeWorker("s4", now - 5)

    reaped = mgr.reap_idle_workers(now=now)
    assert reaped == 2
    assert set(closed) == {"s1", "s2"}
    assert {k[2] for k in mgr._workers} == {"s3", "s4"}


def test_session_coordinator_idle_runtime_lru_eviction() -> None:
    assert MAX_IDLE_RUNTIMES == 5
    assert IDLE_RUNTIME_TTL == 1800.0

    shut_down: list[str] = []

    def factory(sid: str):
        return SimpleNamespace(
            submit=lambda *a, **k: None,
            abort=lambda: None,
            shutdown=lambda _sid=sid: (shut_down.append(_sid), True)[1],
        )

    coord = SessionCoordinator(factory, capacity=2, max_idle_runtimes=2, idle_runtime_ttl=1800.0)
    base = time.monotonic()
    for i, sid in enumerate(("s1", "s2", "s3", "s4")):
        coord._runtimes[sid] = factory(sid)
        coord._runtime_last_used[sid] = base + i

    evicted = coord.reap_idle_runtimes(now=base + 10)
    assert evicted == 2
    assert set(shut_down) == {"s1", "s2"}
    assert set(coord._runtimes) == {"s3", "s4"}


def test_event_bus_ephemeral_delivers_live_without_polluting_history() -> None:
    async def scenario() -> None:
        eb = EventBus(history=100)
        eb.attach_loop(asyncio.get_running_loop())
        seen: list[str] = []

        async def reader() -> None:
            async for evt in eb.subscribe(["chat:"]):
                seen.append(evt.topic)
                if evt.topic == "chat:done":
                    break

        task = asyncio.create_task(reader())
        await asyncio.sleep(0.01)
        eb.publish("chat:started", {"n": 1})
        eb.publish("chat:next", {"content": "x" * 500}, ephemeral=True)
        eb.publish("chat:done", {"n": 2})
        await asyncio.wait_for(task, timeout=2.0)
        assert seen == ["chat:started", "chat:next", "chat:done"]
        assert [e.topic for e in eb._history] == ["chat:started", "chat:done"]

    asyncio.run(scenario())


def test_agy_profile_preserves_host_toolchain_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_profile, "_root", lambda: tmp_path / "agy-profiles")
    host = tmp_path / "real-host"
    base_env = {"USERPROFILE": str(host), "HOME": str(host), "PATH": "C:\\Windows"}
    env = agy_profile.clean_agy_env("default", base_env=base_env)
    assert env["HOME"] != str(host)
    assert env["RUSTUP_HOME"] == str(host / ".rustup")
    assert env["CARGO_HOME"] == str(host / ".cargo")
    assert env["GOMODCACHE"] == str(host / "go" / "pkg" / "mod")
    assert "PIP_CACHE_DIR" in env
    assert "UV_CACHE_DIR" in env
    assert "NPM_CONFIG_CACHE" in env

    # Explicit host override must win over default.
    custom = {**base_env, "CARGO_HOME": "E:\\custom-cargo"}
    env2 = agy_profile.clean_agy_env("default", base_env=custom)
    assert env2["CARGO_HOME"] == "E:\\custom-cargo"


def test_agy_standby_subagent_workers_bounded_by_cap_and_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.services.agy_runtime import (
        MAX_STANDBY_IDLE_WORKERS,
        STALE_PROTECTION_TTL,
        STANDBY_SUBAGENT_IDLE_TTL,
    )

    assert STANDBY_SUBAGENT_IDLE_TTL == 900.0
    assert MAX_STANDBY_IDLE_WORKERS == 2

    mgr = AgyRuntimeManager(idle_ttl=600.0, max_idle_workers=2, standby_idle_ttl=900.0, max_standby_idle_workers=2)
    closed: list[str] = []

    class _FakeWorker:
        def __init__(self, sid: str, last_used: float, state: tuple[bool, bool]) -> None:
            self.session_id = sid
            self.profile_id = "default"
            self.workspace = tmp_path
            self.active_turn = None
            self._closed = False
            self._retired = False
            self.last_used = last_used
            self._sub_state = state

        def exit_pending(self) -> bool:
            return False

        def close(self, force: bool = False) -> None:
            closed.append(self.session_id)

    monkeypatch.setattr(mgr, "_worker_subagent_state", lambda w: w._sub_state)
    now = 10_000.0
    # 3 standby-subagent idle workers -> oldest 1 evicted by MAX_STANDBY_IDLE_WORKERS=2
    mgr._workers[(str(tmp_path), "default", "sb1")] = _FakeWorker("sb1", now - 300, (True, False))
    mgr._workers[(str(tmp_path), "default", "sb2")] = _FakeWorker("sb2", now - 200, (True, False))
    mgr._workers[(str(tmp_path), "default", "sb3")] = _FakeWorker("sb3", now - 100, (True, False))
    # 1 abandoned busy worker past STALE_PROTECTION_TTL -> reaped by safety ceiling
    mgr._workers[(str(tmp_path), "default", "stuck")] = _FakeWorker("stuck", now - STALE_PROTECTION_TTL - 10, (True, True))

    reaped = mgr.reap_idle_workers(now=now)
    assert reaped == 2
    assert set(closed) == {"sb1", "stuck"}
    assert {k[2] for k in mgr._workers} == {"sb2", "sb3"}


def test_disk_task_activity_tracker_throttles_descendant_scan_with_zero_subagents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.services import agy_protocol

    calls = 0
    wall = [100.0]

    def fake_discover(*args, **kwargs):
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(agy_protocol, "discover_descendant_conversations", fake_discover)
    tracker = agy_protocol.DiskTaskActivityTracker(
        tmp_path,
        "11111111-1111-1111-1111-111111111111",
        wall_clock=lambda: wall[0],
    )
    tracker.poll()
    wall[0] = 101.0
    tracker.poll()
    wall[0] = 104.5
    tracker.poll()
    assert calls == 1  # Throttled across 4.5s despite empty descendants!
    wall[0] = 105.5
    tracker.poll()
    assert calls == 2


def test_file_tail_read_tail_lines_respects_max_bytes_ceiling(tmp_path: Path) -> None:
    from server.services.file_tail import read_tail_lines

    log_file = tmp_path / "big.log"
    # Write ~300 KiB of lines
    lines = [f"line-{i:05d}-" + ("x" * 100) for i in range(2800)]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tail = read_tail_lines(log_file, 5000, max_bytes=64 * 1024)
    assert len(tail) < 700
    assert tail[-1] == lines[-1]


def test_health_liveness_header_skips_heavy_service_panel() -> None:
    from server.routes.system import health_summary

    panel_calls = 0

    class _FakeRegistry:
        def health_summary(self):
            nonlocal panel_calls
            panel_calls += 1
            return {"status": "healthy", "services": [{"id": "anti", "status": "healthy", "summary": "ok"}], "timestamp": 1}

    fake_state = SimpleNamespace(
        setup_mode=False,
        core_contract=SimpleNamespace(ok=True),
        service_registry=_FakeRegistry(),
    )
    req_fast = SimpleNamespace(app=SimpleNamespace(state=fake_state), headers={"x-hub-liveness": "1"})
    r_fast = health_summary(req_fast)
    assert r_fast["status"] == "healthy"
    assert panel_calls == 0

    req_full = SimpleNamespace(app=SimpleNamespace(state=fake_state), headers={})
    r_full = health_summary(req_full)
    assert r_full["status"] == "healthy"
    assert panel_calls == 1


def test_mykey_auto_sync_only_schedules_job_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.services.mykey_auto_sync import MykeyAutoSync

    jobs: dict[str, object] = {}

    class _FakeRuntime:
        def add_job(self, func, trigger, **kwargs):
            jobs[kwargs["id"]] = func

        def remove_job(self, job_id):
            jobs.pop(job_id, None)

    sync = MykeyAutoSync(path=tmp_path / "state.json", scheduler_runtime=_FakeRuntime())
    sync.start()
    assert "mykey-auto-sync" not in jobs  # Disabled by default -> no 1-min idle job!

    sync.configure(enabled=True)
    assert "mykey-auto-sync" in jobs

    sync.configure(enabled=False)
    assert "mykey-auto-sync" not in jobs


def test_goalhive_service_event_driven_change_notifications() -> None:
    from server.services.goalhive_service import GoalHiveService

    async def scenario() -> None:
        svc = GoalHiveService(agent_factory=lambda: SimpleNamespace(inc_out=False, history=[], run=lambda: None))
        loop = asyncio.get_running_loop()
        evt = asyncio.Event()
        unsub = svc.subscribe_changes(loop, evt)
        v0 = svc.version()
        svc.reset()
        await asyncio.wait_for(evt.wait(), timeout=1.0)
        assert svc.version() > v0
        unsub()

    asyncio.run(scenario())


def test_goalhive_reap_idle_tears_down_agent_and_keeps_messages() -> None:
    from server.services.goalhive_service import GoalHiveService, HiveMessage

    stopped = []

    class _FakeAgent:
        def __init__(self) -> None:
            self.inc_out = False
            self.history = []

        def run(self) -> None:
            pass

        def stop(self) -> None:
            stopped.append(True)

    svc = GoalHiveService(agent_factory=_FakeAgent)
    svc.agent = _FakeAgent()
    svc.messages.append(HiveMessage(id="m1", role="assistant", content="hello", ts=1.0))
    svc._last_used_at = 100.0

    # Not expired yet
    assert svc.reap_idle(idle_ttl=600.0, now=500.0) is False
    assert svc.agent is not None

    # Expired -> tears down agent, preserves messages
    assert svc.reap_idle(idle_ttl=600.0, now=800.0) is True
    assert svc.agent is None
    assert stopped == [True]
    assert len(svc.get_messages()) == 1


def test_network_proxy_tcp_probe_ttl_cache_and_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.services import network_proxy

    connects = 0

    class _DummySock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_create_connection(addr, timeout=None):
        nonlocal connects
        connects += 1
        return _DummySock()

    network_proxy.clear_proxy_probe_cache()
    monkeypatch.setattr(network_proxy.socket, "create_connection", fake_create_connection)
    ok1, _ = network_proxy.probe_proxy_tcp("http://127.0.0.1:17890")
    ok2, _ = network_proxy.probe_proxy_tcp("http://127.0.0.1:17890")
    assert ok1 is True and ok2 is True
    assert connects == 1

    network_proxy.clear_proxy_probe_cache()
    ok3, _ = network_proxy.probe_proxy_tcp("http://127.0.0.1:17890")
    assert ok3 is True
    assert connects == 2


def test_normalizer_throttles_tool_call_content_chunks() -> None:
    from server.services.agy_protocol import SessionUpdateNormalizer

    clock = [10.0]
    norm = SessionUpdateNormalizer(clock=lambda: clock[0])
    # First chunk emits immediately
    e1 = norm.normalize({"sessionUpdate": "tool_call_content_chunk", "toolCallId": "t1", "text": "part1"})
    assert len(e1) == 1
    # Rapid subsequent chunks within 0.25s are coalesced (buffered in snapshot, not emitted)
    clock[0] = 10.05
    e2 = norm.normalize({"sessionUpdate": "tool_call_content_chunk", "toolCallId": "t1", "text": "part2"})
    assert len(e2) == 0
    # After 0.25s elapsed, emits combined output
    clock[0] = 10.35
    e3 = norm.normalize({"sessionUpdate": "tool_call_content_chunk", "toolCallId": "t1", "text": "part3"})
    assert len(e3) == 1
    assert "part1part2part3" in e3[0]["step"]["output"]


def test_conductor_store_prune_history_bounds_terminal_rows_and_preserves_active(tmp_path: Path) -> None:
    import json
    from server.services.conductor_store import ConductorStore
    from server.services.conductor_workflow import WorkflowTracker

    tracker = WorkflowTracker()
    store = ConductorStore(tmp_path / "conductor.sqlite3", "eng-1", tracker)
    try:
        store.WORKFLOW_HISTORY_CAP = 3
        store.COMMAND_HISTORY_CAP = 2
        store.TOMBSTONE_TTL_SECONDS = 100
        with store.transaction():
            # 1 active + 5 terminal workflows
            store.db.execute(
                "INSERT INTO workflows VALUES(?,?,?,?)",
                ("eng-1", "wf-active", json.dumps({"request_id": "wf-active", "created_at": 1, "terminal_event": None}), None),
            )
            for idx in range(5):
                store.db.execute(
                    "INSERT INTO workflows VALUES(?,?,?,?)",
                    ("eng-1", f"wf-done-{idx}", json.dumps({"request_id": f"wf-done-{idx}", "created_at": 10 + idx, "terminal_event": "completed"}), None),
                )
            # 1 pending + 4 succeeded commands
            store.db.execute(
                "INSERT INTO commands VALUES(?,?,?,?,?,?,?)",
                ("eng-1", "cmd-pending", "fp", "{}", "pending", None, 1.0),
            )
            for idx in range(4):
                store.db.execute(
                    "INSERT INTO commands VALUES(?,?,?,?,?,?,?)",
                    ("eng-1", f"cmd-done-{idx}", "fp", "{}", "succeeded", "{}", 10.0 + idx),
                )
            # 1 old + 1 recent tombstone
            store.db.execute("INSERT INTO workflow_tombstones VALUES(?,?,?)", ("eng-1", "old-t", 10.0))
            store.db.execute("INSERT INTO workflow_tombstones VALUES(?,?,?)", ("eng-1", "new-t", 950.0))

        removed = store.prune_history(now=1000.0, checkpoint=True)
        assert removed == {"workflows": 2, "commands": 2, "tombstones": 1}

        wf_ids = {r[0] for r in store.db.execute("SELECT request_id FROM workflows WHERE engine_key='eng-1'")}
        assert "wf-active" in wf_ids
        assert wf_ids == {"wf-active", "wf-done-2", "wf-done-3", "wf-done-4"}

        cmd_ids = {r[0] for r in store.db.execute("SELECT operation_id FROM commands WHERE engine_key='eng-1'")}
        assert cmd_ids == {"cmd-pending", "cmd-done-2", "cmd-done-3"}

        tomb_ids = {r[0] for r in store.db.execute("SELECT request_id FROM workflow_tombstones WHERE engine_key='eng-1'")}
        assert tomb_ids == {"new-t"}
    finally:
        store.close()


def test_conductor_service_reap_idle_stops_process_and_keeps_service_open() -> None:
    from server.services.conductor_service import ConductorService

    svc = ConductorService.for_tests()
    try:
        stopped_proc = []

        class _FakeProc:
            def poll(self):
                return None

        svc._process_manager._proc = _FakeProc()
        svc._process_manager.stop = lambda timeout=5.0: stopped_proc.append(timeout) or True
        svc._last_activity_at = 100.0
        svc._started = False

        # Before TTL: should not reap
        assert svc.reap_idle(idle_ttl=60.0, now=130.0) is False
        assert not stopped_proc

        # While started: should not reap
        svc._started = True
        assert svc.reap_idle(idle_ttl=60.0, now=200.0) is False
        assert not stopped_proc

        # Stopped & past TTL: reaps subprocess while keeping service open
        svc._started = False
        assert svc.reap_idle(idle_ttl=60.0, now=200.0) is True
        assert len(stopped_proc) == 1
        assert svc._closed is False
    finally:
        svc.store.close()


def test_storage_cleanup_avoids_double_scan_and_caches_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.routes import storage as storage_route
    from server.services import agy_profile, agy_storage_gc

    admin_data = tmp_path / "admin"
    temp_dir = tmp_path / "tmp"
    logs_dir = admin_data / "logs"
    logs_dir.mkdir(parents=True)
    temp_dir.mkdir(parents=True)
    (logs_dir / "old.log").write_bytes(b"x" * 128)

    monkeypatch.setattr(storage_route._paths, "ADMIN_DATA", admin_data)
    monkeypatch.setattr(agy_storage_gc._paths, "ADMIN_DATA", admin_data)
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", admin_data)
    monkeypatch.setattr(storage_route.tempfile, "gettempdir", lambda: str(temp_dir))
    storage_route.invalidate_summary_cache()

    calls = 0
    real_build = storage_route._build_categories

    def counting_build():
        nonlocal calls
        calls += 1
        return real_build()

    monkeypatch.setattr(storage_route, "_build_categories", counting_build)

    s1 = storage_route._collect_summary()
    s2 = storage_route._collect_summary()
    assert calls == 1
    assert s1.total_bytes == s2.total_bytes

    # Cleanup should only rebuild summary ONCE after deleting (never before + after)
    res = storage_route._run_cleanup(["logs"])
    assert res.reclaimed_bytes >= 128
    assert calls == 2
    assert not (logs_dir / "old.log").exists()


def test_agy_rpc_executors_are_bounded_and_isolated() -> None:
    from server.services import agy_runtime

    io_exec = agy_runtime._get_rpc_executor("fs/read_text_file")
    perm_exec = agy_runtime._get_rpc_executor("session/request_permission")
    assert io_exec is not perm_exec
    assert io_exec._max_workers == agy_runtime._RPC_IO_MAX_WORKERS
    assert perm_exec._max_workers == agy_runtime._RPC_APPROVAL_MAX_WORKERS


def test_autonomous_scheduler_idle_loop_wakes_on_upsert_and_shutdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.services import autonomous_scheduler
    from server.services.autonomous_scheduler import AutonomousScheduler

    monkeypatch.setattr(autonomous_scheduler._paths, "schedules_file", lambda: tmp_path / "sched.json")
    monkeypatch.setattr(autonomous_scheduler._paths, "runs_file", lambda: tmp_path / "runs.jsonl")
    monkeypatch.setattr(autonomous_scheduler._paths, "reports_dir", lambda: tmp_path / "reports")

    class _FakeSched:
        running = False
        def start(self): self.running = True
        def shutdown(self, wait=False): self.running = False
        def remove_job(self, jid): pass
        def add_job(self, *args, **kwargs): pass

    sched = AutonomousScheduler(object(), scheduler_runtime=_FakeSched())
    try:
        sched.start()
        # Default schedule is disabled, so idle thread sleeps event-driven
        assert sched._idle_thread is not None and sched._idle_thread.is_alive()
        assert not sched._has_enabled_idle_schedules()

        # Enabling via upsert triggers _idle_wakeup
        sched.upsert({"id": "default_idle_30m", "type": "idle", "enabled": True, "idle_minutes": 30})
        assert sched._has_enabled_idle_schedules()

        # Shutdown wakes and exits promptly without waiting 30s
        t0 = time.monotonic()
        assert sched.shutdown(timeout=2.0) is True
        assert (time.monotonic() - t0) < 1.5
    finally:
        sched.shutdown(timeout=1.0)
