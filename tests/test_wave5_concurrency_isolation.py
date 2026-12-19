"""Wave 5 concurrency isolation, async Depends, singleflight, and fast-control-lane tests."""
from __future__ import annotations

import asyncio
import inspect
import threading
import time
from types import SimpleNamespace
from unittest import mock

import anyio.to_thread
from fastapi import FastAPI
import httpx
import pytest

from server.desktop_auth import require_desktop_instance
from server.error_mapping import install_error_handlers
from server.routes import anti, conversations, mykey, sessions, tasks
from server.services import agy_profile, agy_usage
from server.services.agy_slow_lane import AgySlowLaneBusyError, AgySlowTaskLane
from server.services.app_services import AppServices
from server.services.session_lifecycle import SessionLifecycle
from server.services.session_metadata import SessionMetadataStore


def test_lightweight_dependencies_are_async_coroutines() -> None:
    """Zero-I/O FastAPI dependencies must be async so they never consume AnyIO worker tokens."""
    assert inspect.iscoroutinefunction(require_desktop_instance)
    assert inspect.iscoroutinefunction(sessions._request_lifecycle)
    assert inspect.iscoroutinefunction(conversations._request_lifecycle)
    assert inspect.iscoroutinefunction(tasks._task_service)
    assert inspect.iscoroutinefunction(anti._optional_agy_lane)


def test_saturated_anyio_limiter_does_not_stall_async_ga_session_or_task_routes(tmp_path) -> None:
    """Reproduces the 12/12 AnyIO token exhaustion scenario: GA async routes stay fast."""

    async def _scenario() -> None:
        app = FastAPI()
        install_error_handlers(app)
        lifecycle = SessionLifecycle(store=SessionMetadataStore(tmp_path))
        lifecycle.store.create(title="GA Session 1")
        app.state.session_lifecycle = lifecycle

        fake_task_svc = SimpleNamespace(list=lambda: [{"id": "sched-1", "name": "Daily", "enabled": True, "type": "interval", "spec": "60", "action": "ping"}])
        fake_host = SimpleNamespace(service_of=lambda name: fake_task_svc if name == "tasks" else None)
        app.state.services = AppServices(scheduler_host=fake_host)
        app.state.desktop_instance_token = "tok-123"

        app.include_router(sessions.router)
        app.include_router(mykey.router)

        limiter = anyio.to_thread.current_default_thread_limiter()
        orig_tokens = limiter.total_tokens
        limiter.total_tokens = 12
        release_gate = threading.Event()
        all_occupied = threading.Event()
        occupied_count = 0
        occ_lock = threading.Lock()

        def _hog_anyio_token() -> None:
            nonlocal occupied_count
            with occ_lock:
                occupied_count += 1
                if occupied_count == 12:
                    all_occupied.set()
            release_gate.wait(timeout=3.0)

        hog_tasks = [asyncio.create_task(anyio.to_thread.run_sync(_hog_anyio_token)) for _ in range(12)]
        try:
            await asyncio.to_thread(all_occupied.wait, 2.0)
            assert occupied_count == 12

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
                t0 = time.perf_counter()
                resp = await client.get("/api/sessions")
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                assert resp.status_code == 200
                assert resp.json()["total"] == 1
                assert elapsed_ms < 80.0, f"GET /api/sessions stalled for {elapsed_ms:.1f}ms under AnyIO saturation"

                # Desktop auth check also runs on event loop without waiting for AnyIO tokens.
                t1 = time.perf_counter()
                denied = await client.get("/api/mykey", headers={"X-GA-Hub-Instance": "wrong"})
                denied_ms = (time.perf_counter() - t1) * 1000.0
                assert denied.status_code == 403
                assert denied_ms < 50.0
        finally:
            release_gate.set()
            await asyncio.gather(*hog_tasks, return_exceptions=True)
            limiter.total_tokens = orig_tokens

    asyncio.run(_scenario())


def test_slow_lane_singleflight_coalesces_on_event_loop_with_single_worker() -> None:
    """12 concurrent duplicate probes occupy only 1 worker thread and isolate follower cancellation."""

    async def _scenario() -> None:
        lane = AgySlowTaskLane(max_workers=2, max_queue=1, acquire_timeout=0.1)
        gate = threading.Event()
        entered = threading.Event()
        calls = 0
        active_peak = 0
        cur_active = 0
        lock = threading.Lock()

        def _slow_probe() -> dict[str, list[str]]:
            nonlocal calls, active_peak, cur_active
            with lock:
                calls += 1
                cur_active += 1
                active_peak = max(active_peak, cur_active)
                entered.set()
            try:
                gate.wait(timeout=2.0)
                return {"rows": ["ok"]}
            finally:
                with lock:
                    cur_active -= 1

        try:
            coros = [
                asyncio.create_task(lane.run_slow(_slow_probe, coalesce_key=("account_usage", "default")))
                for _ in range(12)
            ]
            await asyncio.to_thread(entered.wait, 1.0)
            assert lane.status_snapshot()["active_workers"] == 1

            # Cancel one impatient follower while the probe is in flight; remaining 11 must still succeed!
            coros[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await coros[0]

            # Another distinct slow request can still run immediately on worker #2 because all 12 probes share worker #1!
            other = await lane.run_slow(lambda: "second-worker-free", coalesce_key=("other",))
            assert other == "second-worker-free"

            gate.set()
            results = await asyncio.gather(*coros[1:])
            assert len(results) == 11
            assert calls == 1
            assert active_peak == 1
            # Payloads are deep-copied so caller mutation cannot bleed into siblings.
            results[0]["rows"].append("mutated")
            assert results[1]["rows"] == ["ok"]
        finally:
            gate.set()
            lane.shutdown()

    asyncio.run(_scenario())


def test_slow_lane_bounded_queue_fast_fail_timeout_and_zero_slot_leak() -> None:
    """Exceeding max_workers + max_queue fails immediately with 503; timed-out waiters leak zero slots."""

    async def _scenario() -> None:
        lane = AgySlowTaskLane(max_workers=2, max_queue=2, acquire_timeout=0.08)
        gate = threading.Event()
        both_running = threading.Event()
        running = 0
        lock = threading.Lock()

        def _block() -> str:
            nonlocal running
            with lock:
                running += 1
                if running == 2:
                    both_running.set()
            gate.wait(timeout=2.0)
            return "done"

        try:
            active_tasks = [asyncio.create_task(lane.run_slow(_block)) for _ in range(2)]
            await asyncio.to_thread(both_running.wait, 1.0)

            # Queue 2 waiters (fills max_queue=2).
            queued_tasks = [asyncio.create_task(lane.run_slow(_block)) for _ in range(2)]
            await asyncio.sleep(0.02)
            assert lane.status_snapshot()["queued_waiters"] == 2

            # 5th uncoalesced task overflows max_workers + max_queue -> instant 503 (< 30ms).
            t0 = time.perf_counter()
            with pytest.raises(AgySlowLaneBusyError) as exc_info:
                await lane.run_slow(_block)
            fast_fail_ms = (time.perf_counter() - t0) * 1000.0
            assert fast_fail_ms < 40.0
            assert exc_info.value.status == 503
            assert exc_info.value.code == "agy_service_busy"

            # The 2 queued tasks time out after ~80ms because workers remain blocked.
            for qt in queued_tasks:
                with pytest.raises(AgySlowLaneBusyError):
                    await qt

            # Release the 2 running tasks and verify slot counters return cleanly to 0.
            gate.set()
            assert await asyncio.gather(*active_tasks) == ["done", "done"]
            snap = lane.status_snapshot()
            assert snap["active_workers"] == 0
            assert snap["queued_waiters"] == 0

            # Subsequent task runs normally.
            assert await lane.run_slow(lambda: 42) == 42
        finally:
            gate.set()
            lane.shutdown()

    asyncio.run(_scenario())


def test_cross_engine_ga_sessions_and_agy_cancel_stay_fast_when_agy_slow_lane_is_saturated(
    tmp_path, monkeypatch
) -> None:
    """End-to-end HTTP test: saturating Agy slow probes never blocks GA sessions or Agy cancel/stop."""

    async def _scenario() -> None:
        app = FastAPI()
        install_error_handlers(app)
        lifecycle = SessionLifecycle(store=SessionMetadataStore(tmp_path))
        lifecycle.store.create(title="Responsive GA Chat")
        app.state.session_lifecycle = lifecycle

        lane = AgySlowTaskLane(max_workers=2, max_queue=2, acquire_timeout=0.15)
        app.state.services = AppServices(agy_slow_lane=lane)
        app.include_router(sessions.router)
        app.include_router(anti.router)

        probe_gate = threading.Event()
        probes_started = threading.Event()
        started_count = 0
        lock = threading.Lock()

        def _slow_discover(auto_record: bool = False) -> dict:
            nonlocal started_count
            with lock:
                started_count += 1
                if started_count == 2:
                    probes_started.set()
            probe_gate.wait(timeout=3.0)
            return {
                "candidates": [],
                "recommended_path": None,
                "config": {
                    "saved_path": None,
                    "saved_exists": False,
                    "env_override": False,
                    "resolved_path": None,
                    "resolved_source": "missing",
                    "recorded": None,
                    "auto_compact_override": None,
                    "compact_idle_minutes": 30,
                    "compact_cold_minutes": 180,
                    "compact_idle_model": "",
                    "compact_idle_auto": False,
                    "compact_idle_min_tokens": "150K",
                },
            }

        fake_cancelled_run = {
            "id": "run-1",
            "session_id": "sid-1",
            "operation": "chat",
            "prompt": "hi",
            "status": "cancelled",
            "answer": None,
            "error": "已停止",
        }
        fake_sessions_svc = SimpleNamespace(
            cancel=lambda sid, rid, force=False: {**fake_cancelled_run, "session_id": sid, "id": rid},
            force_cancel_all_active=lambda: None,
        )
        monkeypatch.setattr(agy_profile, "discover_and_record_agy_acp", _slow_discover)
        monkeypatch.setattr(anti, "_get_sessions", lambda: fake_sessions_svc)
        monkeypatch.setattr(
            agy_usage,
            "probe_account_usage",
            lambda _pid: (probe_gate.wait(timeout=3.0), {"state": "unverified", "rows": []})[1],
        )

        headers_gw = {"Host": "127.0.0.1:8765", "X-GA-Hub-Action": "manage-anti-gateway"}
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
                # Saturate both slow workers + both queue slots + trigger immediate 503 overflow.
                bg_slow = [
                    asyncio.create_task(
                        client.post("/api/anti/acp/discover", headers=headers_gw, json={"auto_record": True})
                    )
                    for _ in range(12)
                ]
                assert await asyncio.to_thread(probes_started.wait, 1.0)
                assert lane.status_snapshot()["active_workers"] == 2

                # 1. GA session listing responds in single-digit ms despite saturated Agy slow lane.
                t_ga = time.perf_counter()
                ga_resp = await client.get("/api/sessions")
                ga_ms = (time.perf_counter() - t_ga) * 1000.0
                assert ga_resp.status_code == 200
                assert ga_resp.json()["total"] == 1
                assert ga_ms < 50.0, f"GA /api/sessions took {ga_ms:.1f}ms"

                # 2. Agy run cancellation responds immediately on the dedicated control fast lane!
                t_cancel = time.perf_counter()
                cancel_resp = await client.post("/api/anti/sessions/sid-1/runs/run-1/cancel?force=true")
                cancel_ms = (time.perf_counter() - t_cancel) * 1000.0
                assert cancel_resp.status_code == 200
                assert cancel_resp.json()["status"] == "cancelled"
                assert cancel_ms < 50.0, f"Agy cancel took {cancel_ms:.1f}ms"

                # Collect all 12 slow tasks: overflow/queued ones return structured 503 agy_service_busy.
                probe_gate.set()
                slow_resps = await asyncio.gather(*bg_slow)
                statuses = [r.status_code for r in slow_resps]
                assert statuses.count(503) >= 8
                assert set(statuses) == {200, 503}
                busy_body = next(r.json() for r in slow_resps if r.status_code == 503)
                assert busy_body["detail"]["code"] == "agy_service_busy"
        finally:
            probe_gate.set()
            app.state.services.shutdown_all()

    asyncio.run(_scenario())


@pytest.mark.parametrize("max_queue", [0, 1])
def test_cancellation_keeps_capacity_until_actual_worker_exit(max_queue: int) -> None:
    async def scenario() -> None:
        lane = AgySlowTaskLane(max_workers=1, max_queue=max_queue)
        started, gate = threading.Event(), threading.Event()

        def block() -> None:
            started.set()
            gate.wait(3)

        try:
            running = asyncio.create_task(lane.run_slow(block))
            assert await asyncio.to_thread(started.wait, 1)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            for _ in range(3):
                if max_queue:
                    queued = asyncio.create_task(lane.run_slow(lambda: pytest.fail("ran cancelled job")))
                    await asyncio.sleep(0)
                    assert lane.status_snapshot()["queued_waiters"] == 1
                    queued.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await queued
                assert lane.status_snapshot()["queued_waiters"] == 0
                assert lane.status_snapshot()["active_workers"] == 1
                with pytest.raises(AgySlowLaneBusyError):
                    await lane.run_slow(lambda: None, acquire_timeout=0.01)
            gate.set()
            async with asyncio.timeout(1):
                while lane.status_snapshot()["active_workers"]:
                    await asyncio.sleep(0.001)
            assert await lane.run_slow(lambda: 42) == 42
        finally:
            gate.set()
            lane.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_blocked_daemon_operations_leave_control_threads_free(action, monkeypatch) -> None:
    from server.routes import system
    from server.services.agy_runtime import AntiDaemonStatus

    async def scenario() -> None:
        app = FastAPI()
        lane = AgySlowTaskLane(max_workers=2)
        app.state.services = AppServices(agy_slow_lane=lane)
        app.state.setup_mode = False
        app.include_router(system.router)
        app.include_router(anti.router)
        gate = threading.Event()
        started = threading.Barrier(3, timeout=3)

        def blocked(*, force=False):
            started.wait()
            gate.wait(timeout=3)
            return AntiDaemonStatus(state="stopped")

        monkeypatch.setattr(anti.daemon, action, blocked)
        monkeypatch.setattr(anti, "_get_sessions", lambda: SimpleNamespace(force_cancel_all_active=lambda: None))
        monkeypatch.setattr(anti.daemon, "status", lambda **kw: AntiDaemonStatus(state="ready"))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            requests = [asyncio.create_task(client.post(
                f"/api/anti/{action}?force=true", headers={"X-GA-Hub-Action": f"{action}-anti"}
            )) for _ in range(2)]
            try:
                await asyncio.to_thread(started.wait)
                status = await asyncio.wait_for(client.get("/api/anti/status"), timeout=0.5)
                assert status.json()["state"] == "ready"
                snapshot = await client.get("/api/status")
                assert snapshot.json()["agy_slow_lane"] == lane.status_snapshot()
                assert snapshot.json()["agy_slow_lane"]["active_workers"] == 2
            finally:
                gate.set()
                try:
                    responses = await asyncio.gather(*requests)
                finally:
                    app.state.services.shutdown_all()
            assert [r.status_code for r in responses] == [200, 200]

    asyncio.run(scenario())
