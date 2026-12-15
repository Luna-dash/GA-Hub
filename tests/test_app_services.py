"""Direct unit tests for the AppServices ownership snapshot.

The lifespan relies on it for status and ordered teardown; these lock the
four behaviours the 2026-09 review called out: no service construction on
status reads, dependency-ordered shutdown, exception isolation between
services, and full reference release on clear().
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

from server.services.app_services import AppServices


class _Agent:
    def __init__(self) -> None:
        self.shutdown_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _SchedulerHost:
    def __init__(self) -> None:
        self.shutdown_calls = 0

    def status(self) -> dict:
        return {"autonomous": {"schedule_count": 2}, "tasks": {"schedule_count": 3}}

    def shutdown_all(self) -> bool:
        self.shutdown_calls += 1
        return True


def test_status_snapshot_reads_only_owned_services() -> None:
    services = AppServices()
    # Nothing owned: an empty snapshot, and no class-level getter runs that
    # could lazily construct a fresh service during partial startup.
    assert services.status_snapshot() == {}

    owned = AppServices(scheduler_host=_SchedulerHost())
    snap = owned.status_snapshot()
    assert snap["autonomous"] == {"schedule_count": 2}
    assert snap["tasks"] == {"schedule_count": 3}
    assert snap["schedulers"]["autonomous"]["schedule_count"] == 2


def test_shutdown_all_follows_dependency_order() -> None:
    order: list[str] = []

    class _Host:
        def status(self) -> dict:
            return {}

        def shutdown_all(self) -> bool:
            order.append("scheduler_host")
            return True

    class _AgyRuntime:
        def shutdown(self) -> None:
            order.append("agy_runtime")

    class _LazyAgent:
        def shutdown(self) -> bool:
            order.append("lazy_agent")
            return True

    services = AppServices(
        scheduler_host=_Host(),
        agy_runtime=_AgyRuntime(),
    )
    with mock.patch(
        "server.services.agent_service.AgentService.peek_instance",
        return_value=_LazyAgent(),
    ):
        services.shutdown_all()
    assert order == ["scheduler_host", "lazy_agent", "agy_runtime"]


def test_shutdown_all_isolates_one_service_failure() -> None:
    class _ExplodingHost:
        def shutdown_all(self) -> bool:
            raise RuntimeError("scheduler host exploded")

    class _AgyRuntime:
        def __init__(self) -> None:
            self.shutdown_calls = 0

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    runtime = _AgyRuntime()
    services = AppServices(scheduler_host=_ExplodingHost(), agy_runtime=runtime)
    services.shutdown_all()
    # scheduler_host exploded, but downstream runtime teardown still ran.
    assert runtime.shutdown_calls == 1


def test_clear_releases_every_owner() -> None:
    services = AppServices(
        scheduler_host=_SchedulerHost(),
        mykey_sync=object(),
        agy_runtime=object(),
    )
    services.clear()
    assert services.scheduler_host is None
    assert services.mykey_sync is None
    assert services.agy_runtime is None
    # A cleared snapshot observes nothing and shuts nothing down.
    assert services.status_snapshot() == {}
    services.shutdown_all()
