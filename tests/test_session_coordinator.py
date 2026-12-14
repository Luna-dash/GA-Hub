"""Concurrency contract for the message-free session runtime coordinator."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest


@dataclass
class FakeHandle:
    stream_id: str
    finished: bool = False


class FakeRuntime:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.submissions: list[dict] = []
        self.abort_calls = 0
        self.shutdown_calls = 0
        self.handle: FakeHandle | None = None
        self.btw_questions: list[str] = []
        self.rewinds: list[dict] = []

    def submit(self, text: str, **kwargs) -> FakeHandle:
        self.submissions.append({"text": text, **kwargs})
        self.handle = FakeHandle(f"stream-{self.session_id}-{len(self.submissions)}")
        return self.handle

    def abort(self) -> None:
        self.abort_calls += 1

    def shutdown(self, timeout: float = 3.0) -> bool:
        self.shutdown_calls += 1
        return True

    def btw(self, question: str) -> str:
        self.btw_questions.append(question)
        return f"side:{self.session_id}:{question}"

    def rewind_turns(self, *, sid: str | None = None, n: int | None = None) -> dict:
        request = {"sid": sid, "n": n}
        self.rewinds.append(request)
        return {"removed_sids": [], "kept": 0, "history_lines": 0}


def test_physical_stream_completion_does_not_release_logical_run() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    runtime = FakeRuntime("A")
    chain_done = threading.Event()

    class ChainHandle:
        stream_id = "physical-stream"
        finished = True

        @property
        def run_finished(self) -> bool:
            return chain_done.is_set()

    runtime.submit = lambda *args, **kwargs: ChainHandle()
    coordinator = SessionCoordinator(lambda _: runtime, poll_interval=0.001)
    state = coordinator.submit("request", session_id="A")
    try:
        # Allow the watcher to observe the physically finished first stream.
        time.sleep(0.03)
        active = coordinator.active_run()
        assert active is not None, "physical completion released a recovering run"
        assert active.run_id == state.run_id
        with pytest.raises(AgentBusyError):
            coordinator.submit("must not overtake recovery", session_id="A")
    finally:
        chain_done.set()
    _wait_until(lambda: coordinator.active_run() is None)


def test_replace_runtime_swaps_session_and_shuts_down_previous_runtime() -> None:
    from server.services.session_coordinator import SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtime = FakeRuntime(session_id)
        runtimes[session_id] = runtime
        return runtime

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    old_runtime = coordinator.ensure_runtime("A")
    new_runtime = FakeRuntime("A")

    assert coordinator.replace_runtime("A", new_runtime) is old_runtime
    assert coordinator.ensure_runtime("A") is new_runtime
    assert old_runtime.shutdown_calls == 1


def test_session_configuration_is_atomic_and_rejected_while_running() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtime = FakeRuntime(session_id)
        runtimes[session_id] = runtime
        return runtime

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    seen: list[FakeRuntime | None] = []
    assert coordinator.configure_if_idle("A", lambda runtime: seen.append(runtime) or "saved") == "saved"
    assert seen == [None]

    coordinator.submit("alpha", session_id="A")
    with pytest.raises(AgentBusyError):
        coordinator.configure_if_idle("A", lambda runtime: None)

    assert runtimes["A"].handle is not None
    runtimes["A"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)
    coordinator.configure_if_idle("A", lambda runtime: seen.append(runtime))
    assert seen[-1] is runtimes["A"]


def test_btw_reuses_session_runtime_and_can_overlap_normal_run() -> None:
    from server.services.session_coordinator import (
        AgentBusyError,
        SessionCoordinator,
    )

    runtimes: dict[str, FakeRuntime] = {}
    coordinator = SessionCoordinator(
        lambda session_id: runtimes.setdefault(session_id, FakeRuntime(session_id)),
        poll_interval=0.005,
    )
    coordinator.submit("main", session_id="A")

    assert coordinator.side_question("A", "why") == "side:A:why"
    assert runtimes["A"].btw_questions == ["why"]
    with pytest.raises(AgentBusyError) as error:
        coordinator.rewind("A", n=1)
    assert error.value.reason == AgentBusyError.REASON_SESSION_ACTIVE

    assert runtimes["A"].handle is not None
    runtimes["A"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)


def test_rewind_is_exclusive_only_within_its_session() -> None:
    from server.services.session_coordinator import (
        SessionControlBusyError,
        SessionCoordinator,
    )

    started = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    class BlockingRuntime(FakeRuntime):
        def rewind_turns(self, *, sid: str | None = None, n: int | None = None) -> dict:
            started.set()
            if not release.wait(1):
                raise TimeoutError("rewind test gate timed out")
            return super().rewind_turns(sid=sid, n=n)

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtime = BlockingRuntime(session_id) if session_id == "A" else FakeRuntime(session_id)
        runtimes[session_id] = runtime
        return runtime

    coordinator = SessionCoordinator(factory, capacity=1, poll_interval=0.005)

    def rewind() -> None:
        try:
            coordinator.rewind("A", n=1)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    thread = threading.Thread(target=rewind)
    thread.start()
    assert started.wait(1)

    with pytest.raises(SessionControlBusyError):
        coordinator.side_question("A", "blocked")
    with pytest.raises(SessionControlBusyError):
        coordinator.configure_if_idle("A", lambda runtime: runtime)
    with pytest.raises(SessionControlBusyError):
        coordinator.submit("blocked", session_id="A")

    assert coordinator.side_question("B", "allowed") == "side:B:allowed"
    run_b = coordinator.submit("allowed", session_id="B")
    assert run_b.session_id == "B"

    release.set()
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert errors == []

    assert runtimes["B"].handle is not None
    runtimes["B"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)


def test_inflight_btw_blocks_mutating_controls_but_not_submit() -> None:
    from server.services.session_coordinator import (
        SessionControlBusyError,
        SessionCoordinator,
    )

    started = threading.Event()
    release = threading.Event()

    class BlockingBtwRuntime(FakeRuntime):
        def btw(self, question: str) -> str:
            started.set()
            if not release.wait(1):
                raise TimeoutError("BTW test gate timed out")
            return super().btw(question)

    runtime = BlockingBtwRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime, poll_interval=0.005)
    thread = threading.Thread(target=lambda: coordinator.side_question("A", "side"))
    thread.start()
    assert started.wait(1)

    with pytest.raises(SessionControlBusyError) as error:
        coordinator.rewind("A", n=1)
    assert error.value.operation == "btw"
    with pytest.raises(SessionControlBusyError):
        coordinator.configure_if_idle("A", lambda current: current)

    run = coordinator.submit("main", session_id="A")
    assert run.status == "running"

    release.set()
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert runtime.handle is not None
    runtime.handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)


def test_release_runtime_is_exclusive_and_shuts_down_cached_runtime() -> None:
    from server.services.session_coordinator import (
        AgentBusyError,
        SessionControlBusyError,
        SessionCoordinator,
    )

    runtime = FakeRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime, poll_interval=0.005)
    coordinator._runtimes["A"] = runtime
    shutdowns: list[FakeRuntime] = []

    assert coordinator.release_runtime("A", shutdown=shutdowns.append) is True
    assert shutdowns == [runtime]
    assert coordinator._runtimes == {}
    assert coordinator.release_runtime("A", shutdown=shutdowns.append) is False
    assert shutdowns == [runtime]

    coordinator._runtimes["A"] = runtime
    run = coordinator.submit("main", session_id="A")
    with pytest.raises(AgentBusyError):
        coordinator.release_runtime("A", shutdown=shutdowns.append)
    assert coordinator._runtimes["A"] is runtime

    runtime.handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)

    started = threading.Event()
    release = threading.Event()

    def blocking_release() -> None:
        started.set()
        if not release.wait(1):
            raise TimeoutError("release test gate timed out")

    import threading as _threading
    thread = _threading.Thread(
        target=lambda: coordinator.exclusive("A", "archive_delete", blocking_release)
    )
    thread.start()
    assert started.wait(1)
    with pytest.raises(SessionControlBusyError):
        coordinator.release_runtime("A", shutdown=shutdowns.append)
    release.set()
    thread.join(timeout=1)
    assert not thread.is_alive()


def test_runtime_release_and_disposal_share_one_reservation() -> None:
    from server.services.session_coordinator import (
        SessionControlBusyError,
        SessionCoordinator,
    )

    old_runtime = FakeRuntime("A")
    new_runtime = FakeRuntime("A")
    made: list[FakeRuntime] = []

    def factory(_session_id: str) -> FakeRuntime:
        runtime = made.pop(0) if made else new_runtime
        return runtime

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    coordinator._runtimes["A"] = old_runtime
    events: list[str] = []
    disposal_started = threading.Event()
    disposal_resume = threading.Event()

    def dispose() -> None:
        events.append("dispose")
        disposal_started.set()
        if not disposal_resume.wait(1):
            raise TimeoutError("disposal test gate timed out")

    thread = threading.Thread(
        target=lambda: coordinator.release_runtime(
            "A",
            shutdown=lambda _runtime: events.append("shutdown"),
            operation="archive_delete",
            after_release=dispose,
        )
    )
    thread.start()
    assert disposal_started.wait(1)

    with pytest.raises(SessionControlBusyError) as error:
        coordinator.submit("main", session_id="A")
    assert error.value.operation == "archive_delete"
    assert new_runtime.submissions == []

    disposal_resume.set()
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert events == ["shutdown", "dispose"]


def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not reached")


def test_lazy_runtime_is_reused_and_run_identity_is_propagated() -> None:
    from server.services.session_coordinator import SessionCoordinator

    made: list[FakeRuntime] = []

    def factory(session_id: str) -> FakeRuntime:
        runtime = FakeRuntime(session_id)
        made.append(runtime)
        return runtime

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    first = coordinator.submit("alpha", session_id="A", llm_index=2)

    assert len(made) == 1
    assert first.session_id == "A"
    assert first.stream_id == "stream-A-1"
    assert made[0].submissions == [{
        "text": "alpha",
        "source": "webui",
        "images": None,
        "llm_index": 2,
        "llm_key": None,
        "session_id": "A",
        "run_id": first.run_id,
    }]

    made[0].handle.finished = True
    _wait_until(lambda: coordinator.runtime_state("A").status == "idle")

    second = coordinator.submit("beta", session_id="A", llm_index=2)
    assert len(made) == 1
    assert second.run_id != first.run_id
    assert second.stream_id == "stream-A-2"


def test_completion_snapshot_survives_short_run_and_notifies_observer() -> None:
    from server.services.session_coordinator import RuntimeState, SessionCoordinator

    made: list[FakeRuntime] = []
    notifications: list[RuntimeState] = []

    def factory(session_id: str) -> FakeRuntime:
        runtime = FakeRuntime(session_id)
        made.append(runtime)
        return runtime

    coordinator = SessionCoordinator(
        factory,
        poll_interval=0.005,
        on_state_change=notifications.append,
    )
    run = coordinator.submit("quick", session_id="A")
    assert made[0].handle is not None
    made[0].handle.finished = True

    _wait_until(lambda: coordinator.runtime_state("A").status == "idle")
    completed = coordinator.runtime_state("A")
    assert completed.run_id is None
    assert completed.stream_id is None
    assert completed.completed_run_id == run.run_id
    assert notifications[-1] == completed


def test_global_run_slot_rejects_other_session_until_real_completion() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtimes[session_id] = FakeRuntime(session_id)
        return runtimes[session_id]

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    active = coordinator.submit("alpha", session_id="A")

    with pytest.raises(AgentBusyError) as exc:
        coordinator.submit("beta", session_id="B")
    assert exc.value.active_session_id == "A"
    assert exc.value.active_run_id == active.run_id
    assert "B" not in runtimes

    runtimes["A"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)
    coordinator.submit("beta", session_id="B")
    assert set(runtimes) == {"A", "B"}


def test_abort_is_scoped_and_does_not_release_slot_early() -> None:
    from server.services.session_coordinator import (
        RunMismatchError,
        SessionCoordinator,
        SessionNotActiveError,
    )

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtimes[session_id] = FakeRuntime(session_id)
        return runtimes[session_id]

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    run = coordinator.submit("alpha", session_id="A")

    with pytest.raises(SessionNotActiveError):
        coordinator.abort(session_id="B", run_id=run.run_id)
    with pytest.raises(RunMismatchError):
        coordinator.abort(session_id="A", run_id="stale-run")
    assert runtimes["A"].abort_calls == 0

    state = coordinator.abort(session_id="A", run_id=run.run_id)
    assert state.status == "aborting"
    assert runtimes["A"].abort_calls == 1
    assert coordinator.active_run() is not None

    runtimes["A"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)


def test_abort_timeout_is_error_and_keeps_slot_until_core_really_finishes() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtimes[session_id] = FakeRuntime(session_id)
        return runtimes[session_id]

    notifications: list[RuntimeState] = []
    coordinator = SessionCoordinator(
        factory,
        poll_interval=0.002,
        abort_timeout=0.02,
        on_state_change=notifications.append,
    )
    run = coordinator.submit("alpha", session_id="A")
    coordinator.abort(session_id="A", run_id=run.run_id)

    _wait_until(lambda: coordinator.runtime_state("A").status == "error")
    timed_out = coordinator.runtime_state("A")
    assert timed_out.error == "abort_timeout"
    assert coordinator.active_run() == timed_out
    assert notifications == [timed_out]

    with pytest.raises(AgentBusyError):
        coordinator.submit("beta", session_id="B")
    assert coordinator.abort(session_id="A", run_id=run.run_id) == timed_out
    assert runtimes["A"].abort_calls == 1

    runtimes["A"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)
    assert coordinator.runtime_state("A").status == "idle"


def test_capacity_two_tracks_each_session_identity_and_rejects_third() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtime = FakeRuntime(session_id)
        runtimes[session_id] = runtime
        return runtime

    coordinator = SessionCoordinator(factory, capacity=2, poll_interval=0.001)
    run_a = coordinator.submit("a", session_id="A")
    run_b = coordinator.submit("b", session_id="B")

    assert coordinator.runtime_state("A").run_id == run_a.run_id
    assert coordinator.runtime_state("B").run_id == run_b.run_id
    assert {state.session_id for state in coordinator.active_runs()} == {"A", "B"}
    with pytest.raises(AgentBusyError) as error:
        coordinator.submit("c", session_id="C")
    assert error.value.capacity == 2
    assert error.value.active_count == 2

    runtimes["A"].handle.finished = True
    _wait_until(lambda: coordinator.runtime_state("A").status == "idle")
    run_c = coordinator.submit("c", session_id="C")
    assert run_c.session_id == "C"
    assert coordinator.runtime_state("B").run_id == run_b.run_id


def test_capacity_three_admits_three_sessions_and_rejects_fourth() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    coordinator = SessionCoordinator(
        lambda session_id: FakeRuntime(session_id),
        capacity=3,
        poll_interval=0.001,
    )
    for session_id in ("A", "B", "C"):
        coordinator.submit(session_id.lower(), session_id=session_id)

    assert {state.session_id for state in coordinator.active_runs()} == {"A", "B", "C"}
    with pytest.raises(AgentBusyError) as error:
        coordinator.submit("d", session_id="D")
    assert error.value.capacity == 3
    assert error.value.active_count == 3


def test_capacity_five_admits_five_sessions_and_rejects_sixth() -> None:
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    coordinator = SessionCoordinator(
        lambda session_id: FakeRuntime(session_id),
        capacity=5,
        poll_interval=0.001,
    )
    for session_id in ("A", "B", "C", "D", "E"):
        coordinator.submit(session_id.lower(), session_id=session_id)

    assert {state.session_id for state in coordinator.active_runs()} == {"A", "B", "C", "D", "E"}
    with pytest.raises(AgentBusyError) as error:
        coordinator.submit("f", session_id="F")
    assert error.value.capacity == 5
    assert error.value.active_count == 5


@pytest.mark.parametrize("capacity", [0, 11])
def test_capacity_outside_supported_range_is_rejected(capacity: int) -> None:
    from server.services.session_coordinator import SessionCoordinator

    with pytest.raises(ValueError, match="between 1 and 10"):
        SessionCoordinator(lambda session_id: FakeRuntime(session_id), capacity=capacity)


def test_capacity_one_admission_is_atomic_under_concurrent_submit() -> None:
    import threading

    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    barrier = threading.Barrier(3)
    coordinator = SessionCoordinator(
        lambda session_id: FakeRuntime(session_id),
        capacity=1,
        poll_interval=0.001,
    )
    outcomes: list[tuple[str, str]] = []

    def submit(session_id: str) -> None:
        barrier.wait()
        try:
            coordinator.submit(session_id, session_id=session_id)
            outcomes.append((session_id, "admitted"))
        except AgentBusyError:
            outcomes.append((session_id, "busy"))

    threads = [threading.Thread(target=submit, args=(sid,)) for sid in ("A", "B")]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=1)

    assert sorted(result for _, result in outcomes) == ["admitted", "busy"]
    assert len(coordinator.active_runs()) == 1


def test_abort_if_current_is_idempotent_and_never_targets_another_session() -> None:
    from server.services.session_coordinator import SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        runtime = FakeRuntime(session_id)
        runtimes[session_id] = runtime
        return runtime

    coordinator = SessionCoordinator(factory, capacity=2, poll_interval=0.001)
    run_a = coordinator.submit("a", session_id="A")
    run_b = coordinator.submit("b", session_id="B")

    first = coordinator.abort_if_current(session_id="A")
    second = coordinator.abort_if_current(session_id="A")
    assert first.run_id == run_a.run_id
    assert second.run_id == run_a.run_id
    assert runtimes["A"].abort_calls == 1
    assert runtimes["B"].abort_calls == 0
    assert coordinator.runtime_state("B").run_id == run_b.run_id


def test_stale_watcher_cannot_clear_newer_run_for_same_session() -> None:
    from server.services.session_coordinator import SessionCoordinator

    runtime = FakeRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime, poll_interval=0.001)
    first = coordinator.submit("one", session_id="A")
    first_handle = runtime.handle
    first_handle.finished = True
    _wait_until(lambda: coordinator.runtime_state("A").status == "idle")

    second = coordinator.submit("two", session_id="A")
    assert second.run_id != first.run_id
    # Explicitly emulate a delayed stale completion callback.
    coordinator._watch_completion(runtime, first_handle, "A", first.run_id)
    assert coordinator.runtime_state("A").run_id == second.run_id


def test_shutdown_closes_idle_and_active_runtimes_before_releasing_coordinator() -> None:
    from server.services.session_coordinator import (
        SessionCoordinator,
        SessionCoordinatorStoppedError,
    )

    class ManagedRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.shutdown_timeouts: list[float] = []

        def shutdown(self, timeout: float = 5.0) -> bool:
            self.shutdown_timeouts.append(timeout)
            if self.handle is not None:
                self.handle.finished = True
            return True

    runtimes: dict[str, ManagedRuntime] = {}

    def factory(session_id: str) -> ManagedRuntime:
        runtime = ManagedRuntime(session_id)
        runtimes[session_id] = runtime
        return runtime

    coordinator = SessionCoordinator(factory, poll_interval=0.001)
    idle = factory("idle")
    coordinator._runtimes["idle"] = idle
    coordinator.submit("active", session_id="active")

    assert coordinator.shutdown(timeout=1.0) is True
    assert idle.shutdown_timeouts
    assert runtimes["active"].shutdown_timeouts
    assert coordinator._runtimes == {}
    assert coordinator.active_runs() == ()
    with pytest.raises(SessionCoordinatorStoppedError):
        coordinator.submit("late", session_id="late")


def test_submit_starts_completion_watcher_before_shutdown_can_observe_it(
    monkeypatch,
) -> None:
    from server.services.session_coordinator import SessionCoordinator

    runtime = FakeRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime)
    original_start = threading.Thread.start
    watcher_started_under_lock: list[bool] = []

    def observe_start(thread: threading.Thread) -> None:
        if thread.name.startswith("session-run-"):
            watcher_started_under_lock.append(coordinator._lock._is_owned())
        original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", observe_start)
    coordinator.submit("run", session_id="A")

    assert watcher_started_under_lock == [True]
    assert runtime.handle is not None
    runtime.handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)


def test_shutdown_timeout_retains_runtime_for_a_later_cleanup_attempt() -> None:
    from server.services.session_coordinator import SessionCoordinator

    class SlowRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.shutdown_calls = 0

        def shutdown(self, timeout: float = 5.0) -> bool:
            self.shutdown_calls += 1
            return False

    runtime = SlowRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime)
    coordinator._runtimes["A"] = runtime

    assert coordinator.shutdown(timeout=0.01) is False
    assert coordinator._runtimes["A"] is runtime
    assert runtime.shutdown_calls == 1


def test_shutdown_retries_a_failed_abort_worker() -> None:
    from server.services.session_coordinator import SessionCoordinator

    class RetryRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.shutdown_calls = 0

        def abort(self) -> None:
            self.abort_calls += 1
            if self.abort_calls == 1:
                raise RuntimeError("temporary abort failure")
            assert self.handle is not None
            self.handle.finished = True

        def shutdown(self, timeout: float = 5.0) -> bool:
            self.shutdown_calls += 1
            return bool(self.handle and self.handle.finished)

    runtime = RetryRuntime("A")
    coordinator = SessionCoordinator(
        lambda _session_id: runtime,
        poll_interval=0.001,
    )
    coordinator.submit("run", session_id="A")

    assert coordinator.shutdown(timeout=0.02) is False
    assert coordinator._runtimes["A"] is runtime
    assert coordinator.shutdown(timeout=1.0) is True
    assert runtime.abort_calls == 2
    assert runtime.shutdown_calls == 2


def test_shutdown_waits_for_inflight_btw_before_closing_runtime() -> None:
    from server.services.session_coordinator import SessionCoordinator

    started = threading.Event()
    release = threading.Event()

    class BlockingBtwRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.shutdown_calls = 0

        def btw(self, question: str) -> str:
            started.set()
            release.wait(1)
            return super().btw(question)

        def shutdown(self, timeout: float = 5.0) -> bool:
            self.shutdown_calls += 1
            if self.handle is not None:
                self.handle.finished = True
            return True

    runtime = BlockingBtwRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime, poll_interval=0.001)
    side_thread = threading.Thread(target=lambda: coordinator.side_question("A", "q"))
    side_thread.start()
    assert started.wait(1)

    started_at = time.monotonic()
    assert coordinator.shutdown(timeout=0.02) is False
    assert time.monotonic() - started_at < 0.2
    assert runtime.shutdown_calls == 0

    release.set()
    side_thread.join(timeout=1)
    assert not side_thread.is_alive()
    assert coordinator.shutdown(timeout=1.0) is True
    assert runtime.shutdown_calls == 1


def test_shutdown_deadline_is_bounded_when_coordinator_lock_is_held() -> None:
    from server.services.session_coordinator import SessionCoordinator

    runtime = FakeRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime)
    entered = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with coordinator._lock:
            entered.set()
            release.wait(1)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert entered.wait(1)
    started_at = time.monotonic()
    assert coordinator.shutdown(timeout=0.02) is False
    assert time.monotonic() - started_at < 0.2
    release.set()
    holder.join(timeout=1)
    assert not holder.is_alive()


def test_shutdown_does_not_lose_an_abort_admission_failure(monkeypatch) -> None:
    from server.services.session_coordinator import SessionCoordinator

    class ManagedRuntime(FakeRuntime):
        def shutdown(self, timeout: float = 5.0) -> bool:
            if self.handle is not None:
                self.handle.finished = True
            return True

    runtime = ManagedRuntime("A")
    coordinator = SessionCoordinator(
        lambda _session_id: runtime,
        poll_interval=0.001,
    )
    coordinator.submit("run", session_id="A")
    monkeypatch.setattr(
        coordinator,
        "_mark_shutdown_aborting",
        lambda _state, _deadline: (None, False),
    )

    assert coordinator.shutdown(timeout=1.0) is False
    assert coordinator._runtimes["A"] is runtime


def test_concurrent_shutdown_calls_share_one_runtime_shutdown_worker() -> None:
    from server.services.session_coordinator import SessionCoordinator

    entered = threading.Event()
    release = threading.Event()

    class BlockingShutdownRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.shutdown_calls = 0

        def shutdown(self, timeout: float = 5.0) -> bool:
            self.shutdown_calls += 1
            entered.set()
            release.wait(5)
            return True

    runtime = BlockingShutdownRuntime("A")
    coordinator = SessionCoordinator(lambda _session_id: runtime)
    coordinator._runtimes["A"] = runtime
    results: list[bool] = []
    second_worker_attempt = threading.Event()
    original_start_worker = coordinator._start_shutdown_worker
    worker_attempts = 0

    def observe_worker_attempt(registry, key, action):
        nonlocal worker_attempts
        worker_attempts += 1
        if worker_attempts == 2:
            second_worker_attempt.set()
        return original_start_worker(registry, key, action)

    coordinator._start_shutdown_worker = observe_worker_attempt  # type: ignore[method-assign]

    first = threading.Thread(target=lambda: results.append(coordinator.shutdown(0.02)))
    second = threading.Thread(target=lambda: results.append(coordinator.shutdown(0.3)))
    first.start()
    assert entered.wait(1)
    second.start()
    first.join(timeout=1)
    assert not first.is_alive()
    assert second_worker_attempt.wait(1)
    assert runtime.shutdown_calls == 1
    release.set()
    second.join(timeout=1)
    assert not second.is_alive()

    assert runtime.shutdown_calls == 1
    assert sorted(results) == [False, True]


def test_shutdown_waits_for_completion_projection_callback() -> None:
    from server.services.session_coordinator import SessionCoordinator

    callback_started = threading.Event()
    callback_release = threading.Event()

    class ManagedRuntime(FakeRuntime):
        def shutdown(self, timeout: float = 5.0) -> bool:
            if self.handle is not None:
                self.handle.finished = True
            return True

    def on_state_change(_state) -> None:
        callback_started.set()
        callback_release.wait(1)

    runtime = ManagedRuntime("A")
    coordinator = SessionCoordinator(
        lambda _session_id: runtime,
        poll_interval=0.001,
        on_state_change=on_state_change,
    )
    coordinator.submit("run", session_id="A")
    assert runtime.handle is not None
    runtime.handle.finished = True
    assert callback_started.wait(1)

    assert coordinator.shutdown(timeout=0.02) is False
    callback_release.set()
    assert coordinator.shutdown(timeout=1.0) is True
    assert coordinator._watchers == {}


def test_submit_stream_returns_the_handle_submit_stays_state_only() -> None:
    from server.services.session_coordinator import STATUS_RUNNING, SessionCoordinator

    runtimes: dict[str, FakeRuntime] = {}

    def factory(session_id: str) -> FakeRuntime:
        return runtimes.setdefault(session_id, FakeRuntime(session_id))

    coordinator = SessionCoordinator(factory, poll_interval=0.005)
    state, handle = coordinator.submit_stream("task", session_id="SYS")
    assert state.status == STATUS_RUNNING
    assert state.run_id is not None
    # Background channels need the exact handle for their own watchers.
    assert handle is runtimes["SYS"].handle
    assert handle.stream_id == state.stream_id

    # Plain submit() keeps returning only the projected state.
    runtimes["SYS"].handle.finished = True
    _wait_until(lambda: coordinator.active_run() is None)
    state2 = coordinator.submit("second", session_id="SYS")
    assert state2.status == STATUS_RUNNING
    assert state2.stream_id is not None
    runtimes["SYS"].handle.finished = True


def test_ensure_runtime_materializes_without_capacity_and_peek_does_not_create() -> None:
    from server.services.session_coordinator import SessionCoordinator

    created: list[str] = []

    def factory(session_id: str) -> FakeRuntime:
        created.append(session_id)
        return FakeRuntime(session_id)

    coordinator = SessionCoordinator(factory, capacity=1, poll_interval=0.005)
    # peek never creates
    assert coordinator.peek_runtime("X") is None
    assert created == []

    runtime = coordinator.ensure_runtime("X")
    assert created == ["X"]
    assert runtime is coordinator.peek_runtime("X")
    # No active run: the capacity gate stays free for real submissions.
    assert coordinator.active_run() is None

    # A run occupies the slot, but ensure/peek still resolve the same runtime.
    coordinator.submit("run", session_id="X")
    assert coordinator.ensure_runtime("X") is runtime
    with pytest.raises(Exception):
        coordinator.submit("overflow", session_id="Y")
    runtime.handle.finished = True


@pytest.mark.parametrize('is_theme', [False, True])
def test_only_theme_runs_enter_metrics(tmp_path, monkeypatch, is_theme):
    from server.services import theme_task_runs as metrics
    from server.services.session_coordinator import SessionCoordinator

    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    runtime = FakeRuntime('s')
    coordinator = SessionCoordinator(
        lambda _: runtime, poll_interval=0.001, is_theme_task=lambda _: is_theme,
    )
    state = coordinator.submit('request', session_id='s')
    try:
        assert (metrics.get('s', state.run_id) is not None) == is_theme
        runtime.handle.run_final_text = 'terminal reply'
        runtime.handle.finished = True
        _wait_until(lambda: not coordinator._watchers)
        report = metrics.get('s')
        if is_theme:
            assert report['report'] == 'terminal reply'
            assert report['finished_at'] is not None
        else:
            assert not metrics._path().exists()
    finally:
        runtime.handle.finished = True
        coordinator.shutdown()


def test_theme_report_is_final_before_idle_event_and_new_admission(tmp_path, monkeypatch):
    from server.services import theme_task_runs as metrics
    from server.services.session_coordinator import SessionCoordinator

    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    runtime = FakeRuntime('s')
    observed = []

    def on_state(state):
        if state.completed_run_id:
            observed.append(metrics.get('s'))

    coordinator = SessionCoordinator(
        lambda _: runtime, poll_interval=0.001, is_theme_task=lambda _: True,
        on_state_change=on_state,
    )
    state = coordinator.submit('request', session_id='s')
    try:
        runtime.handle.run_final_text = 'final conclusion'
        runtime.handle.finished = True
        _wait_until(lambda: not coordinator._watchers)
        assert len(observed) == 1
        assert observed[0]['run_id'] == state.run_id
        assert observed[0]['finished_at'] is not None
        assert observed[0]['report'] == 'final conclusion'
        assert observed[0]['outcome'] == 'completed'
    finally:
        runtime.handle.finished = True
        coordinator.shutdown()


@pytest.mark.parametrize('stop_first', [False, True], ids=['completion-first', 'stop-first'])
def test_stop_and_completion_agree_across_runtime_archive_and_report(
    tmp_path, monkeypatch, stop_first,
):
    import json
    from types import SimpleNamespace

    from server.services import archive_identity, theme_task_runs as metrics
    from server.services.session_coordinator import AgentBusyError, SessionCoordinator

    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    archive = tmp_path / 'messages.jsonl'
    archive.write_text('{}\n', encoding='utf-8')
    sidecar = archive.with_name(archive.name + '.hub-identity.json')
    runtime = FakeRuntime('s')
    runtime.agent = SimpleNamespace(log_path=archive)
    persisting = threading.Event()
    release = threading.Event()
    wait_expired = threading.Event()
    archive_outcomes = []
    settled = []
    finish_run = archive_identity.finish_run

    def slow_finish(*args, **kwargs):
        archive_outcomes.append(kwargs['outcome'])
        persisting.set()
        if not release.wait(timeout=5):
            wait_expired.set()
        return finish_run(*args, **kwargs)

    monkeypatch.setattr(archive_identity, 'finish_run', slow_finish)

    def on_state(state):
        if state.completed_run_id:
            record, = json.loads(sidecar.read_text(encoding='utf-8'))['runs']
            settled.append((state, record, metrics.get('s')))

    coordinator = SessionCoordinator(
        lambda sid: runtime if sid == 's' else FakeRuntime(sid),
        capacity=1, poll_interval=0.001, is_theme_task=lambda sid: sid == 's',
        on_state_change=on_state,
    )
    try:
        state = coordinator.submit('request', session_id='s')
        archive_identity.begin_run(
            archive, session_id='s', run_id=state.run_id, logical_id=state.run_id,
            stream_id=state.stream_id, ordinal=0,
        )
        if stop_first:
            assert coordinator.abort_if_current(session_id='s').status == 'aborting'
        runtime.handle.run_final_text = 'final conclusion'
        runtime.handle.finished = True
        assert persisting.wait(timeout=3)

        # Slow persistence must not hold the global lock or release the slot.
        # A second stop must not change the decision, even through shutdown.
        coordinator.abort_if_current(session_id='s')
        coordinator.abort(session_id='s', run_id=state.run_id)
        shutdown_abort, acquired = coordinator._mark_shutdown_aborting(state, time.monotonic() + 1)
        assert acquired
        assert coordinator.runtime_state('s').completed_run_id is None
        assert not settled
        with pytest.raises(AgentBusyError):
            coordinator.submit('request', session_id='other')

        release.set()
        _wait_until(lambda: not coordinator._watchers)
        assert not wait_expired.is_set()
        final, record, report = settled.pop()
        expected = 'cancelled' if stop_first else 'completed'
        assert archive_outcomes == [expected]
        assert final == coordinator.runtime_state('s')
        assert final.completed_run_id == record['run_id'] == report['run_id'] == state.run_id
        assert final.outcome == record['outcome'] == report['outcome'] == expected
        assert report['report'] == 'final conclusion'
        assert shutdown_abort is None
        assert not settled
        assert runtime.abort_calls == int(stop_first)
    finally:
        release.set()
        if runtime.handle is not None:
            runtime.handle.finished = True
        coordinator.shutdown()


def test_repeat_abort_nudges_supporting_runtime_until_finalizing() -> None:
    from server.services.session_coordinator import SessionCoordinator

    class NudgingRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.nudge_calls = 0

        def nudge_abort(self) -> None:
            self.nudge_calls += 1

    runtime = NudgingRuntime("A")
    coordinator = SessionCoordinator(
        lambda _sid: runtime,
        poll_interval=0.002,
        abort_timeout=0.03,
        abort_nudge_interval=10.0,
    )
    try:
        run = coordinator.submit("alpha", session_id="A")
        first = coordinator.abort_if_current(session_id="A")
        assert first.status == "aborting"
        assert runtime.abort_calls == 1
        assert runtime.nudge_calls == 0

        second = coordinator.abort_if_current(session_id="A")
        assert second.status == "aborting"
        assert runtime.abort_calls == 1
        assert runtime.nudge_calls == 1

        _wait_until(lambda: coordinator.runtime_state("A").status == "error")
        third = coordinator.abort(session_id="A", run_id=run.run_id)
        assert third.error == "abort_timeout"
        assert runtime.abort_calls == 1
        assert runtime.nudge_calls == 2

        coordinator._finalizing_runs.add(run.run_id)
        try:
            coordinator.abort_if_current(session_id="A")
            coordinator.abort(session_id="A", run_id=run.run_id)
            assert runtime.nudge_calls == 2
        finally:
            coordinator._finalizing_runs.discard(run.run_id)
    finally:
        if runtime.handle is not None:
            runtime.handle.finished = True
        coordinator.shutdown()


def test_periodic_watcher_nudge_unblocks_before_abort_timeout() -> None:
    from server.services.session_coordinator import SessionCoordinator

    class UnblockingRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.nudge_calls = 0

        def nudge_abort(self) -> None:
            self.nudge_calls += 1
            if self.nudge_calls >= 2 and self.handle is not None:
                self.handle.finished = True

    runtime = UnblockingRuntime("A")
    coordinator = SessionCoordinator(
        lambda _sid: runtime,
        poll_interval=0.002,
        abort_timeout=1.0,
        abort_nudge_interval=0.015,
    )
    try:
        run = coordinator.submit("alpha", session_id="A")
        state = coordinator.abort_if_current(session_id="A")
        assert state.status == "aborting"

        _wait_until(lambda: coordinator.runtime_state("A").status == "idle")
        final = coordinator.runtime_state("A")
        assert final.completed_run_id == run.run_id
        assert final.outcome == "cancelled"
        assert runtime.abort_calls == 1
        assert runtime.nudge_calls >= 2
    finally:
        if runtime.handle is not None:
            runtime.handle.finished = True
        coordinator.shutdown()


def test_periodic_watcher_nudge_continues_after_abort_timeout() -> None:
    from server.services.session_coordinator import SessionCoordinator

    class DelayedUnblockRuntime(FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            self.nudge_calls = 0
            self.allow_unblock = False

        def nudge_abort(self) -> None:
            self.nudge_calls += 1
            if self.allow_unblock and self.handle is not None:
                self.handle.finished = True

    runtime = DelayedUnblockRuntime("A")
    coordinator = SessionCoordinator(
        lambda _sid: runtime,
        poll_interval=0.002,
        abort_timeout=0.025,
        abort_nudge_interval=0.015,
    )
    try:
        run = coordinator.submit("alpha", session_id="A")
        coordinator.abort_if_current(session_id="A")
        _wait_until(lambda: coordinator.runtime_state("A").error == "abort_timeout")
        nudges_at_timeout = runtime.nudge_calls

        runtime.allow_unblock = True
        _wait_until(lambda: coordinator.runtime_state("A").status == "idle")
        final = coordinator.runtime_state("A")
        assert final.status == "idle"
        assert final.completed_run_id == run.run_id
        assert runtime.nudge_calls > nudges_at_timeout
    finally:
        if runtime.handle is not None:
            runtime.handle.finished = True
        coordinator.shutdown()
