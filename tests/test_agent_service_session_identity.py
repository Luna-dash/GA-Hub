"""Session identity contract for AgentService runtimes."""
from __future__ import annotations

import asyncio
import queue
import threading
import time
from unittest import mock

import pytest

from server import _paths
from server.services import agent_service as svc_mod


class FakeAgent:
    def __init__(self) -> None:
        self.inc_out = True
        self.verbose = True
        self.last_reply_time = 0
        self._turn_end_hooks = {}
        self.is_running = False

    def put_task(self, query, *, source, images):
        q = queue.Queue()
        q.put({"next": "partial"})
        q.put({"done": "complete"})
        return q

    def run(self):
        return None


@pytest.mark.parametrize("child_finishes_first", [False, True])
def test_run_finished_waits_for_parent_handoff_and_child(child_finishes_first) -> None:
    parent = svc_mod.StreamHandle("parent", queue.Queue())
    child = svc_mod.StreamHandle("child", queue.Queue())
    parent.finished = True
    assert not parent.run_finished
    parent._continuation = child
    if child_finishes_first:
        child.finished = True
        child._fanout_done.set()
        assert not parent.run_finished
        parent._fanout_done.set()
    else:
        parent._fanout_done.set()
        assert not parent.run_finished
        child.finished = True
        assert not parent.run_finished
        child._fanout_done.set()
    assert parent.run_finished


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_session_runtime_skips_process_global_preference_hooks() -> None:
    agent = FakeAgent()
    with mock.patch.object(svc_mod, "create_main_agent") as create_main, \
         mock.patch.object(svc_mod.AgentService, "_restore_preferred_llm") as restore:
        service = svc_mod.AgentService(
            agent=agent,
            session_id="session-A",
            manage_global_preference=False,
        )

    create_main.assert_not_called()
    assert service.agent is agent
    assert service.session_id == "session-A"
    assert service.agent.verbose is True
    assert service.agent.inc_out is False
    restore.assert_not_called()


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_active_snapshot_carries_query_identity_for_partial_archive_adoption() -> None:
    from server.services.chat_stream_projection import ChatSnapshot

    service = svc_mod.AgentService(agent=FakeAgent(), session_id="session-A", manage_global_preference=False)
    snapshot = ChatSnapshot(
        stream_id="stream-A", source="webui", query="submit", started_at=1234.5,
        content="full live tool record", session_id="session-A", run_id="run-A",
    )
    service._snapshots.add(snapshot)
    assert service.active_message_snapshot("stream-A", session_id="session-A", run_id="run-A") == {
        "stream_id": "stream-A", "query": "submit", "ts": 1234.5, "source": "webui",
        "content": "full live tool record", "done": False,
        "session_id": "session-A", "run_id": "run-A", "logical_id": "",
        "retry_of": "", "retry_attempt": 0, "retry_max": 0, "retry_reason": "", "aborted": False,
    }


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_submit_and_stream_events_keep_session_and_run_identity() -> None:
    agent = FakeAgent()
    with mock.patch.object(svc_mod.bus, "publish") as publish:
        service = svc_mod.AgentService(
            agent=agent,
            session_id="session-A",
            manage_global_preference=False,
        )
        handle = service.submit(
            "hello",
            source="scheduled_task",
            session_id="session-A",
            run_id="run-1",
        )
        deadline = time.time() + 1
        while (not handle.finished or service._streams) and time.time() < deadline:
            time.sleep(0.005)

    assert handle.finished is True
    assert handle.session_id == "session-A"
    assert handle.run_id == "run-1"
    relevant = {
        topic: payload
        for (topic, payload), _kwargs in publish.call_args_list
        if topic in {"agent:submit", "chat:started", "chat:next", "chat:done"}
    }
    assert set(relevant) == {"agent:submit", "chat:started", "chat:next", "chat:done"}
    for payload in relevant.values():
        assert payload["session_id"] == "session-A"
        assert payload["run_id"] == "run-1"


def test_fanout_crash_finishes_handle_and_keeps_identity() -> None:
    class BrokenQueue:
        def get(self, timeout):
            raise RuntimeError("queue broke")

    service = svc_mod.AgentService.for_tests()
    handle = svc_mod.StreamHandle(
        "stream-1", queue.Queue(), session_id="session-A", run_id="run-1"
    )
    service._streams = {handle.stream_id: handle}
    snapshot = svc_mod.ChatSnapshot(
        "stream-1",
        "webui",
        "hello",
        time.time(),
        session_id="session-A",
        run_id="run-1",
    )

    with mock.patch.object(svc_mod.bus, "publish") as publish:
        service._fanout(BrokenQueue(), handle.display_queue, handle, snapshot)

    assert handle.finished is True
    assert snapshot.done is True
    assert snapshot.aborted is True
    assert service._streams == {}
    assert handle.display_queue.get_nowait()["done"] == handle.final_text
    topic, payload = publish.call_args.args
    assert topic == "chat:done"
    assert payload["session_id"] == "session-A"
    assert payload["run_id"] == "run-1"


def test_done_postprocessing_failure_emits_one_consistent_terminal() -> None:
    service = svc_mod.AgentService.for_tests()
    handle = svc_mod.StreamHandle(
        "stream-1", queue.Queue(), session_id="session-A", run_id="run-1"
    )
    service._streams[handle.stream_id] = handle
    source = queue.Queue()
    source.put({"done": "core-success"})
    snapshot = svc_mod.ChatSnapshot(
        "stream-1",
        "webui",
        "hello",
        time.time(),
        session_id="session-A",
        run_id="run-1",
    )

    with (
        mock.patch.object(service, "_sync_rewind_store", side_effect=RuntimeError("sync failed")),
        mock.patch.object(svc_mod.bus, "publish"),
    ):
        service._fanout(source, handle.display_queue, handle, snapshot)

    terminal_items = []
    while True:
        try:
            terminal_items.append(handle.display_queue.get_nowait())
        except queue.Empty:
            break
    assert len(terminal_items) == 1
    assert "stream error: sync failed" in terminal_items[0]["done"]
    assert handle.final_text == terminal_items[0]["done"]
    assert service._streams == {}


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_unconsumed_stream_queue_is_bounded_and_preserves_terminal_item() -> None:
    class VerboseAgent(FakeAgent):
        def put_task(self, query, *, source, images):
            q = queue.Queue()
            for index in range(100):
                q.put({"next": f"partial-{index}"})
            q.put({"done": "complete"})
            return q

    with mock.patch.object(svc_mod.bus, "publish"):
        service = svc_mod.AgentService(
            agent=VerboseAgent(),
            manage_global_preference=False,
        )
        handle = service.submit("hello")
        deadline = time.time() + 1
        while (not handle.finished or service._streams) and time.time() < deadline:
            time.sleep(0.005)

    queued_items = handle.display_queue.qsize()

    async def collect_stream() -> list[dict]:
        return [item async for item in service.stream(handle, poll_interval=0.01)]

    with mock.patch.object(svc_mod.bus, "publish"):
        items = asyncio.run(collect_stream())

    assert handle.finished is True
    assert queued_items <= svc_mod._STREAM_MIRROR_QUEUE_CAPACITY
    assert items[-1]["type"] == "done"
    assert items[-1]["content"] == "complete"
    assert any(
        item.get("type") == "next" and item.get("content") == "partial-99"
        for item in items
    )
    assert service._streams == {}


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_many_completed_submissions_do_not_accumulate_stream_handles() -> None:
    with mock.patch.object(svc_mod.bus, "publish"):
        service = svc_mod.AgentService(
            agent=FakeAgent(),
            manage_global_preference=False,
        )
        handles = [service.submit(f"task-{index}") for index in range(100)]
        deadline = time.time() + 2
        while (
            any(not handle.finished for handle in handles) or service._streams
        ) and time.time() < deadline:
            time.sleep(0.005)

    assert all(handle.finished for handle in handles)
    assert service._streams == {}
    assert all(
        handle.display_queue.qsize() <= svc_mod._STREAM_MIRROR_QUEUE_CAPACITY
        for handle in handles
    )


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_shutdown_wakes_a_fanout_with_no_terminal_frame() -> None:
    class StuckAgent(FakeAgent):
        def put_task(self, query, *, source, images):
            return queue.Queue()

    with mock.patch.object(svc_mod.bus, "publish"):
        service = svc_mod.AgentService(
            agent=StuckAgent(),
            manage_global_preference=False,
        )
        handle = service.submit("never finishes")
        deadline = time.time() + 1
        while not service._fanout_threads and time.time() < deadline:
            time.sleep(0.005)
        assert service._fanout_threads

        assert service.shutdown(timeout=2) is True

    assert handle.finished is True
    assert "stream aborted: service shutdown" in handle.final_text
    assert service._streams == {}
    assert not service._fanout_threads
    assert handle.display_queue.get_nowait()["done"] == handle.final_text


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_submit_is_rejected_after_agent_service_shutdown() -> None:
    service = svc_mod.AgentService(
        agent=FakeAgent(),
        manage_global_preference=False,
    )

    assert service.shutdown(timeout=0) is True
    with pytest.raises(RuntimeError, match="shutting down"):
        service.submit("late task")


@pytest.mark.parametrize('reply', ['final reply', ''])
def test_run_final_text_reads_only_terminal_continuation(reply):
    parent = svc_mod.StreamHandle('parent', queue.Queue(), final_text='stale attempt')
    middle = svc_mod.StreamHandle('middle', queue.Queue(), final_text='stale recovery')
    child = svc_mod.StreamHandle('child', queue.Queue(), final_text=reply)
    parent._continuation = middle
    middle._continuation = child
    assert parent.run_final_text == reply
    assert child.run_final_text == reply


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_native_turns_reach_events_and_reconnect_snapshots() -> None:
    class NativeAgent(FakeAgent):
        def put_task(self, query, *, source, images):
            q = queue.Queue()
            q.put({"next": "first", "turn": 1, "outputs": ["first"]})
            q.put({"next": "firstsecond", "turn": 2, "outputs": ["first", "second"]})
            q.put({"done": "firstsecond", "turn": 2, "outputs": ["first", "second"]})
            return q

    with mock.patch.object(svc_mod.bus, "publish") as publish:
        service = svc_mod.AgentService(agent=NativeAgent(), session_id="session-A", manage_global_preference=False)
        handle = service.submit("hello", source="webui", session_id="session-A", run_id="run-native")
        assert handle._fanout_done.wait(2)
    frames = [(args[0], args[1]) for args, _ in publish.call_args_list if args[0] in {"chat:next", "chat:done"}]
    assert [frame[1]["turn_segs"] for frame in frames] == [["first"], ["first", "second"], ["first", "second"]]
    assert service.active_message_snapshot(handle.stream_id, session_id="session-A", run_id="run-native")["turn_segs"] == ["first", "second"]
    snapshot = service.run_message_snapshot(session_id="session-A", run_id="run-native")
    assert snapshot["streams"][0]["turn_segs"] == ["first", "second"]



@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_chat_file_citations_do_not_auto_add_to_transfer_box(tmp_path, monkeypatch):
    from server.services import file_transfer as transfer

    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    scratch, delivered, attachment = (tmp_path / name for name in ("scratch.md", "交付 文件.md", "input.md"))
    for path in (scratch, delivered, attachment):
        path.touch()
    first = f"[FILE:{scratch}]"
    final = f"[FILE:{delivered}]\n[FILE:{attachment}]"

    class NativeAgent(FakeAgent):
        def put_task(self, query, *, source, images):
            events = queue.Queue()
            events.put({"next": first, "turn": 1, "outputs": [first]})
            events.put({"done": first + final, "turn": 2, "outputs": [first, final]})
            return events

    with mock.patch.object(svc_mod.bus, "publish") as publish:
        service = svc_mod.AgentService(agent=NativeAgent(), session_id="session-transfer", manage_global_preference=False)
        handle = service.submit(f"hello\n[用户发送文件: {attachment}]", source="webui", session_id="session-transfer")
        assert handle._fanout_done.wait(2)
    final_frames = [args[1] for args, _ in publish.call_args_list if args[0] == "chat:done"]
    assert [frame["turn_segs"] for frame in final_frames] == [[first, final]]
    assert transfer.FileTransfer().list() == []


@pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")
def test_abort_emits_scoped_chat_aborted_for_active_and_retry_streams() -> None:
    from server.services.chat_stream_projection import ChatSnapshot

    gate = threading.Event()

    class BlockingAgent(FakeAgent):
        def __init__(self) -> None:
            super().__init__()
            self.abort_calls = 0

        def put_task(self, query, *, source, images):
            q = queue.Queue()
            q.put({"next": "working"})
            return q

        def abort(self) -> None:
            self.abort_calls += 1
            gate.set()

    agent = BlockingAgent()
    with mock.patch.object(svc_mod.bus, "publish") as publish:
        service = svc_mod.AgentService(
            agent=agent,
            session_id="session-stop",
            manage_global_preference=False,
        )
        handle = service.submit(
            "run long task",
            source="webui",
            session_id="session-stop",
            run_id="run-stop",
        )
        pending_snap = ChatSnapshot(
            stream_id="stream-retry",
            source="chat_error_retry",
            query="retry",
            started_at=time.time(),
            session_id="session-stop",
            run_id="run-retry",
        )
        with service._lock:
            service._pending_error_retry[pending_snap.stream_id] = pending_snap

        service.abort()
        assert gate.is_set()
        assert pending_snap.aborted is True
        active_snap = service._snapshots.get(handle.stream_id)
        assert active_snap is not None and active_snap.aborted is True

    aborted_frames = [
        payload
        for (topic, payload), _kwargs in publish.call_args_list
        if topic == svc_mod.CHAT_ABORTED
    ]
    assert {frame["stream_id"] for frame in aborted_frames} == {handle.stream_id, "stream-retry"}
    for frame in aborted_frames:
        assert frame["session_id"] == "session-stop"
        assert frame["run_id"] in {"run-stop", "run-retry"}


def test_nudge_abort_silently_resignals_agent_and_closes_run_socket() -> None:
    from server.services.chat_stream_projection import ChatSnapshot

    class RunningFakeAgent(FakeAgent):
        def __init__(self) -> None:
            super().__init__()
            self.is_running = True
            self.abort_calls = 0

        def abort(self) -> None:
            self.abort_calls += 1

    agent = RunningFakeAgent()
    service = svc_mod.AgentService(
        agent=agent,
        session_id="session-nudge",
        manage_global_preference=False,
    )
    fake_thread = mock.Mock()
    fake_thread.is_alive.return_value = True
    fake_thread.ident = 424242
    service._run_thread = fake_thread

    pending_snap = ChatSnapshot(
        stream_id="stream-retry",
        source="chat_error_retry",
        query="retry",
        started_at=time.time(),
        session_id="session-nudge",
        run_id="run-nudge",
    )
    with service._lock:
        service._pending_error_retry[pending_snap.stream_id] = pending_snap

    with mock.patch.object(svc_mod.bus, "publish") as publish, mock.patch.object(
        svc_mod, "close_inflight_socket"
    ) as close_sock:
        service.nudge_abort()

    assert pending_snap.aborted is True
    assert agent.abort_calls == 1
    close_sock.assert_called_once_with(424242)
    emitted_topics = [args[0] for args, _ in publish.call_args_list]
    assert svc_mod.AGENT_ABORT not in emitted_topics
    assert svc_mod.CHAT_ABORTED not in emitted_topics
