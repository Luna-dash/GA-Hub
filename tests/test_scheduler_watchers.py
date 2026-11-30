"""Scheduler watcher threads remain owned by their service lifecycle."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from server.services.autonomous_scheduler import AutonomousScheduler, Schedule
from server.services.session_coordinator import AgentBusyError
from server.services.task_scheduler import TaskRun, TaskSchedule, TaskScheduler
from server.services.watcher_registry import WatcherRegistry


class _Handle:
    def __init__(self, *, finished: bool = False) -> None:
        self.stream_id = "stream-1"
        self.finished = finished
        self.final_text = "final result" if finished else ""
        self.last_chunk = "partial result"


class _AgentService:
    def __init__(self, handle: _Handle) -> None:
        self.handle = handle
        self.agent = SimpleNamespace(last_reply_time=0, is_running=False)

    def submit(self, _prompt: str, *, source: str) -> _Handle:
        assert source in {"autonomous", "scheduled_task"}
        return self.handle


def _autonomous_scheduler(handle: _Handle) -> AutonomousScheduler:
    runtime = SimpleNamespace(running=True)
    with mock.patch.object(AutonomousScheduler, "_load"):
        service = AutonomousScheduler(_AgentService(handle), scheduler_runtime=runtime)
    service.schedules["auto-1"] = Schedule(id="auto-1", type="interval")
    return service


def _task_scheduler(handle: _Handle) -> TaskScheduler:
    runtime = SimpleNamespace(running=True)
    with mock.patch.object(TaskScheduler, "_load"):
        service = TaskScheduler(_AgentService(handle), scheduler_runtime=runtime)
    service.schedules["task-1"] = TaskSchedule(id="task-1", prompt="run")
    return service


def test_registry_shutdown_reports_a_watcher_that_misses_the_deadline() -> None:
    registry = WatcherRegistry()
    entered = threading.Event()
    release = threading.Event()

    def blocked(_stop_event: threading.Event) -> None:
        entered.set()
        release.wait()

    assert registry.start(blocked, name="blocked-watch")
    assert entered.wait(1)
    assert registry.shutdown(timeout=0) is False
    assert registry.active_count == 1

    release.set()
    assert registry.shutdown(timeout=1) is True
    assert registry.active_count == 0


def test_registry_zero_timeout_does_not_block_on_a_final_callback() -> None:
    registry = WatcherRegistry()
    entered = threading.Event()
    release = threading.Event()

    def blocking_callback() -> None:
        entered.set()
        release.wait()

    def watcher(_stop_event: threading.Event) -> None:
        registry.run_if_active(blocking_callback)

    assert registry.start(watcher, name="blocking-final-callback")
    assert entered.wait(1)

    started_at = time.monotonic()
    assert registry.shutdown(timeout=0) is False
    assert time.monotonic() - started_at < 0.25

    release.set()
    assert registry.shutdown(timeout=1) is True


def test_registry_can_restart_only_after_shutdown_completed() -> None:
    registry = WatcherRegistry()

    assert registry.shutdown(timeout=0) is True
    assert registry.shutdown(timeout=0) is True
    registry.reset()

    finished = threading.Event()
    assert registry.start(lambda _stop_event: finished.set(), name="restarted-watch")
    assert finished.wait(1)
    assert registry.shutdown(timeout=1) is True


def test_autonomous_shutdown_cancels_pending_watcher_without_side_effects() -> None:
    service = _autonomous_scheduler(_Handle())

    with (
        mock.patch.object(service, "_persist"),
        mock.patch.object(service, "_snapshot_reports", return_value=set()),
        mock.patch.object(service, "_record_run") as record_run,
        mock.patch("server.services.autonomous_scheduler.bus.publish") as publish,
    ):
        result = service.trigger_now("auto-1")
        assert result["stream_id"] == "stream-1"
        assert service._watchers.active_count == 1
        assert service.shutdown(timeout=1) is True

    record_run.assert_not_called()
    assert [call.args[0] for call in publish.call_args_list] == ["autonomous:fired"]
    assert service._watchers.active_count == 0


def test_task_shutdown_cancels_pending_watcher_without_side_effects() -> None:
    service = _task_scheduler(_Handle())

    with (
        mock.patch.object(service, "_persist"),
        mock.patch.object(service, "_record_run") as record_run,
        mock.patch("server.services.task_scheduler.bus.publish") as publish,
    ):
        result = service.trigger_now("task-1")
        assert result["stream_id"] == "stream-1"
        assert service._watchers.active_count == 1
        assert service.shutdown(timeout=1) is True

    record_run.assert_not_called()
    assert [call.args[0] for call in publish.call_args_list] == ["task:fired"]
    assert service._watchers.active_count == 0


@pytest.mark.parametrize(
    ("scheduler_type", "service_factory", "instance_attr"),
    [
        ("task", _task_scheduler, TaskScheduler),
        ("autonomous", _autonomous_scheduler, AutonomousScheduler),
    ],
)
def test_shutdown_timeout_barriers_fire_before_releasing_singleton(
    scheduler_type: str,
    service_factory,
    instance_attr,
) -> None:
    if scheduler_type == "autonomous":
        from server import _paths
        if _paths.GA_ROOT is None:
            pytest.skip("requires configured GA_ROOT")
    service = service_factory(_Handle())
    entered = threading.Event()
    release = threading.Event()
    submitted = mock.Mock(wraps=service.channel.submit)

    def blocked_submit(*args, **kwargs) -> dict:
        # Barrier sits inside submit: the fire passed its stop-check and is
        # mid-admission when shutdown(times out) arrives. Since the 2026-09
        # reorder (count AFTER a successful submit) this is the seam between
        # "refused before submit" and "run is live".
        entered.set()
        release.wait(1)
        return SimpleNamespace(
            stream_id="stream-1", finished=True, final_text="", last_chunk="",
        )

    service.channel.submit = submitted
    submitted.side_effect = blocked_submit
    instance_attr._instance = service
    result: dict[str, object] = {}
    try:
        with mock.patch.object(service, "_persist"), \
             mock.patch(f"server.services.{'task_scheduler' if scheduler_type == 'task' else 'autonomous_scheduler'}.bus.publish"):
            thread = threading.Thread(
                target=lambda: result.update(service.trigger_now("task-1" if scheduler_type == "task" else "auto-1")),
                daemon=True,
            )
            thread.start()
            assert entered.wait(1)
            assert service.shutdown(timeout=0) is False
            assert instance_attr._instance is service
            release.set()
            thread.join(1)
        # The submit went out before shutdown was observed, so the trigger
        # counts as fired (counted, not silently consumed).
        assert result.get("run_id") or result.get("stream_id")
        submitted.assert_called_once()
        assert service.shutdown(timeout=1) is True
        assert instance_attr._instance is None
    finally:
        release.set()
        instance_attr._instance = None


@pytest.mark.parametrize(
    ("scheduler_type", "service_factory"),
    [
        ("task", _task_scheduler),
        ("autonomous", _autonomous_scheduler),
    ],
)
def test_fire_refuses_without_counting_when_already_stopped(
    scheduler_type: str,
    service_factory,
) -> None:
    """The entry stop-check refuses a fire after shutdown; submit is never
    reached and the trigger is not counted."""
    service = service_factory(_Handle())
    schedule_id = "task-1" if scheduler_type == "task" else "auto-1"
    submitted = mock.Mock(wraps=service.channel.submit)
    service.channel.submit = submitted
    service._stop_event.set()
    try:
        assert service.trigger_now(schedule_id) == {"error": "shutting_down"}
        submitted.assert_not_called()
        schedule = service.schedules[schedule_id]
        assert schedule.fire_count == 0
    finally:
        service._stop_event.clear()


def test_task_instance_does_not_reuse_a_scheduler_still_shutting_down() -> None:
    service = _task_scheduler(_Handle())
    entered = threading.Event()
    release = threading.Event()

    def blocked(_stop_event: threading.Event) -> None:
        entered.set()
        release.wait(1)

    assert service._watchers.start(blocked, name="stale-task-watch")
    assert entered.wait(1)
    service._stop_event.set()
    TaskScheduler._instance = service
    try:
        with pytest.raises(RuntimeError, match="still shutting down"):
            TaskScheduler.instance(SimpleNamespace(), scheduler_runtime=SimpleNamespace())
        assert TaskScheduler._instance is service
    finally:
        release.set()
        assert service.shutdown(timeout=1) is True
        TaskScheduler._instance = None


def test_completed_task_watcher_records_and_reaps_itself() -> None:
    service = _task_scheduler(_Handle(finished=True))
    recorded = threading.Event()

    with (
        mock.patch.object(service, "_persist"),
        mock.patch.object(service, "_record_run", side_effect=lambda _run: recorded.set()),
        mock.patch("server.services.task_scheduler.bus.publish") as publish,
    ):
        service.trigger_now("task-1")
        assert recorded.wait(1)
        assert service.shutdown(timeout=1) is True

    assert [call.args[0] for call in publish.call_args_list] == ["task:fired", "task:done"]
    assert service._watchers.active_count == 0


@pytest.mark.parametrize(
    ("factory", "schedule_id"),
    [(_autonomous_scheduler, "auto-1"), (_task_scheduler, "task-1")],
)
def test_timed_out_shutdown_keeps_inflight_fire_admissible(
    factory, schedule_id: str,
) -> None:
    if factory is _autonomous_scheduler:
        from server import _paths
        if _paths.GA_ROOT is None:
            pytest.skip("requires configured GA_ROOT")
    service = factory(_Handle())
    entered = threading.Event()
    release = threading.Event()
    result: list[dict] = []

    def blocked_submit(_prompt: str, *, source: str) -> _Handle:
        assert source in {"autonomous", "scheduled_task"}
        entered.set()
        release.wait()
        return service.channel.handle

    service.channel.submit = blocked_submit
    with (
        mock.patch.object(service, "_persist"),
        mock.patch("server.services.autonomous_scheduler.bus.publish"),
        mock.patch("server.services.task_scheduler.bus.publish"),
    ):
        fire_thread = threading.Thread(
            target=lambda: result.append(service.trigger_now(schedule_id)),
            daemon=True,
        )
        fire_thread.start()
        assert entered.wait(1)
        assert service.shutdown(timeout=0.01) is False

        release.set()
        fire_thread.join(timeout=1)
        assert not fire_thread.is_alive()
        assert result and "run_id" in result[0]

        deadline = time.monotonic() + 1
        while service._watchers.active_count and time.monotonic() < deadline:
            time.sleep(0.01)
        assert service._watchers.active_count == 0
        assert service.shutdown(timeout=1) is True

def test_upsert_rejects_invalid_cron_before_persisting(tmp_path):
    from server.services.task_scheduler import TaskScheduler

    sched = TaskScheduler(channel=mock.Mock(), scheduler_runtime=mock.Mock())
    with pytest.raises(ValueError, match="invalid cron"):
        sched.upsert({"name": "bad", "type": "cron", "cron": "not-a-cron", "prompt": "x"})
    # Seeded defaults exist; the rejected schedule must not be among them.
    assert all(row["name"] != "bad" for row in sched.list())


def test_task_finalize_run_extracts_final_conclusion_over_opening_summary(tmp_path) -> None:
    from server.services.task_scheduler import extract_task_result

    raw = (
        "\n**LLM Running (Turn 1) ...**\n\n"
        "<summary>开头步骤：读取配置并运行 dry-run。</summary>\n\n"
        "🛠️ Tool: `code_run`  📥 args:\n````text\n{\"script\": \"print(1)\"}\n````\n"
        "````text\n[stdout] 1\n````\n\n"
        "**LLM Running (Turn 2) ...**\n\n"
        "<summary>任务完成：所有检查均已通过。</summary>\n\n"
        "### 最终结论\n归档已核验完成，释放 12 MB。\n"
        "````\n[Info] Final response to user.\n````\n"
    )
    preview = extract_task_result(raw)
    assert "开头步骤" not in preview
    assert "LLM Running" not in preview
    assert "### 最终结论" in preview
    assert "归档已核验完成，释放 12 MB。" in preview
    assert "Final response to user" not in preview

    short_turns = "\nTurn 1 ...\n\n正在核验\n\nTurn 2 ...\n\n**核验完成**"
    assert extract_task_result(short_turns) == "**核验完成**"
    assert extract_task_result(short_turns + "\n\n**Turn 3 ...**\n\n") == ""
    assert extract_task_result("说明：Turn 4 ... 不是轮次标题。") == "说明：Turn 4 ... 不是轮次标题。"

    dangling_raw = (
        "**LLM Running (Turn 1) ...**\n"
        "<summary>第 1 步：开始检查。</summary>\n"
        "🛠️ Tool: `code_run`  📥 args:\n````text\n{}\n````\n"
        "**LLM Running (Turn 2) ...**\n"
        "<summary>第 2 步：已找出异常并准备重试。</summary>\n"
        "🛠️ Tool: `update_plan`  📥 args:\n````text\n{}\n````\n"
    )
    assert extract_task_result(dangling_raw) == ""

    handle = _Handle(finished=True)
    handle.final_text = "**LLM Running (Turn 1) ...**\n<summary>中间截断</summary>\n[!!! Response truncated: max_tokens"
    heading = "### 最终结论\n归档已核验完成，释放 12 MB。"
    expected = heading + "\n\n" + "核验通过。" * 150 + "\n\n**全部完成**"
    handle.run_final_text = raw[:raw.index(heading)] + expected  # Current engines omit the old final marker.
    service = _task_scheduler(handle)
    with mock.patch.object(service, "_runs_file", return_value=str(tmp_path / "runs.jsonl")):
        _assert_task_result_saved(service, expected)


def _assert_task_result_saved(service, expected):
    with (
        mock.patch.object(service, "_persist"),
        mock.patch("server.services.task_scheduler.bus.publish"),
    ):
        run_id = service.trigger_now("task-1")["run_id"]
        deadline = time.monotonic() + 2
        rows = service.list_runs()
        while not rows and time.monotonic() < deadline:
            time.sleep(0.01)
            rows = service.list_runs()
    [row] = rows
    assert row["id"] == run_id
    assert row["status"] == "done"
    assert row["has_result"] is True
    assert row["result_preview"] == expected[:500]
    assert "result_text" not in row
    assert service.get_run_result(run_id) == expected
    assert service.get_run_result("0" * 32) is None
    assert service.get_run_result("../runs") is None


def test_task_result_preserves_status_like_lines_in_fenced_code():
    from server.services.task_scheduler import extract_task_result

    example = "~~~text\n[Status] Backup complete\n[Error] Example error\n~~~"
    assert extract_task_result("[Info] Starting\n" + example + "\n[Status] Done") == example
    assert extract_task_result("```text\n[Status] Backup complete\n```") == (
        "```text\n[Status] Backup complete\n```"
    )


@pytest.mark.parametrize("sample", [
    "```text\n[Info] Final response to user.\n```",
    "```text\n[Info] Final response to user.",
    "~~~text\n[Info] Final response to user.\n~~~",
])
def test_task_result_preserves_legacy_marker_inside_user_code(sample):
    from server.services.task_scheduler import extract_task_result

    assert extract_task_result(sample) == sample


@pytest.mark.parametrize("example", [
    "```text\n[Info] Final response to user.\n```",
    "~~~text\n[Info] Final response to user.\n~~~",
    "```inline```\nBody after inline code.",
])
def test_task_result_skips_false_markers_before_legacy_end(example):
    from server.services.task_scheduler import extract_task_result

    assert extract_task_result(example + "\n[Info] Final response to user.") == example


@pytest.mark.parametrize("reason", ["already_running", "session_active", "capacity_full"])
def test_automatic_task_rejection_is_a_durable_skip_not_a_run(tmp_path, monkeypatch, reason):
    service = _task_scheduler(_Handle())
    monkeypatch.setattr(service, "_runs_file", lambda: str(tmp_path / "runs.jsonl"))
    schedule = service.schedules["task-1"]
    if reason == "already_running":
        service._active[schedule.id] = TaskRun("previous", schedule.id, "", 1)
    else:
        monkeypatch.setattr(service.channel, "submit", mock.Mock(side_effect=AgentBusyError("session", "run", reason=reason)))

    assert service._fire(schedule.id) == {"error": reason}
    assert not (tmp_path / "runs.jsonl").exists()
    assert service._fire_scheduled(schedule.id) == {"error": reason}
    [row] = [row for row in service.list_runs() if row["id"] != "previous"]
    assert (row["status"], row["note"], row["has_result"]) == ("skipped", reason, False)
    assert row["finished_at"] >= row["fired_at"] > 0
    assert schedule.fire_count == 0
    assert service._watchers.active_count == 0


def test_task_history_filters_before_limit_across_jsonl_blocks(tmp_path, monkeypatch):
    service = _task_scheduler(_Handle())
    path = tmp_path / "runs.jsonl"
    monkeypatch.setattr(service, "_runs_file", lambda: str(path))
    with path.open("w", encoding="utf-8") as log:
        for i in range(113):
            task = "rare" if i in (0, 1, 2) else "frequent"
            log.write(json.dumps({"id": str(i), "task_id": task, "fired_at": i, "note": "汉" * 800}, ensure_ascii=False) + "\n")
        log.write("{incomplete")
    service._active["rare"] = TaskRun("active", "rare", "", 999)
    assert [row["id"] for row in service.list_runs(limit=3, task_id="rare")] == ["active", "2", "1"]
    assert not service.list_runs(limit=2, task_id="missing")


def test_action_cancel_targets_only_its_run_and_records_terminal_status(tmp_path, monkeypatch):
    service = _task_scheduler(_Handle())
    monkeypatch.setattr(service, "_runs_file", lambda: str(tmp_path / "runs.jsonl"))
    monkeypatch.setattr(service, "_persist", lambda: None)
    monkeypatch.setattr(service.actions, "resolve", lambda *_: (None, []))
    service.schedules["task-1"].execution = {"kind": "action", "action_id": "test"}
    seen = threading.Event()
    second = None

    def execute(_entry, _command, stop, *, shutdown):
        seen.set()
        assert stop.wait(2)
        return "cancelled", None, "partial output"

    monkeypatch.setattr("server.services.task_scheduler.execute", execute)
    try:
        first = service._fire("task-1")["run_id"]
        assert seen.wait(1)
        assert not service.cancel_action("task-1")
        assert service.cancel_action(first)
        deadline = time.monotonic() + 2
        while service._watchers.active_count and time.monotonic() < deadline:
            time.sleep(0.01)
        [row] = service.list_runs()
        assert (row["id"], row["status"], row["result_preview"]) == (first, "cancelled", "partial output")
        seen.clear()
        second = service._fire("task-1")["run_id"]
        assert seen.wait(1)
        assert not service.cancel_action(first)
        assert any(row["id"] == second and row["status"] == "running" for row in service.list_runs())
        assert service.cancel_action(second)
    finally:
        if second:
            service.cancel_action(second)
        assert service._watchers.shutdown(timeout=3)
