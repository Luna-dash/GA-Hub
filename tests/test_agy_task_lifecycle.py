"""Regression and structural tests for shared Agy background-task lifecycle decoding & post-settle reconciliation."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from types import SimpleNamespace

from server.services import agy_profile, agy_protocol, agy_runtime
from server.services.agy_task_lifecycle import (
    parse_background_start_envelope,
    parse_manage_task_list_envelope,
    parse_manage_task_status_envelope,
    parse_timer_duration_seconds,
)


def _make_conv_db(app_dir, sid: str, rows: list[tuple[int, int, int, bytes | None]]) -> None:
    conv_dir = app_dir / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(conv_dir / f"{sid}.db")
    try:
        conn.execute(
            "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, task_details BLOB)"
        )
        conn.executemany("INSERT INTO steps (idx, step_type, status, task_details) VALUES (?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


def test_chaser_regression_run_command_quoting_transcript_does_not_revive_or_poison_tasks(tmp_path):
    """Untrusted run_command / read_file / search_web / read_board outputs must never mutate disk task state."""
    app_dir = tmp_path / "app"
    sid = "0453f841-4a4f-4529-93dc-7cf885239f3c"
    logs_dir = app_dir / "brain" / sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    wall = [1_797_333_200.0]
    tracker = agy_protocol.DiskTaskActivityTracker(app_dir, sid, wall_clock=lambda: wall[0])
    tracker.prepare()

    # Case 1 (exact live Chaser incident): fresh turn after /compact runs a python command
    # printing historical transcript lines containing `Task: <sid>/task-982\nStatus: RUNNING`.
    quoted_history = (
        "Created At: 2026-12-15T19:13:02+08:00\n"
        "Completed At: 2026-12-15T19:13:02+08:00\n"
        "Command exited with code 0.\n\n"
        "Command output:\n"
        "986 GENERIC Created At: 2026-12-15T16:37:11+08:00\n"
        "Completed At: 2026-12-15T16:37:12+08:00\n"
        f"Task: {sid}/task-982\n"
        "Status: RUNNING\n"
        f"Log: file:///tmp/{sid}/task-982.log\n"
    )
    with transcript.open("a", encoding="utf-8") as fh:
        # With exit_code (newer agy) AND without exit_code (older agy).
        fh.write(json.dumps({
            "step_index": 1006,
            "type": "GENERIC",
            "status": "DONE",
            "exit_code": 0,
            "created_at": "2026-12-15T11:13:02Z",
            "content": quoted_history,
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 1007,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-15T11:13:05Z",
            "content": quoted_history,
        }) + "\n")
        # Also read_file reading transcript lines containing Task:/Status: RUNNING.
        fh.write(json.dumps({
            "step_index": 1008,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-15T11:13:06Z",
            "content": (
                "Created At: 2026-12-15T19:13:06+08:00\n"
                "Completed At: 2026-12-15T19:13:06+08:00\n"
                "Showing lines 1-4 of 4\n"
                f"1: Task: {sid}/task-982\n"
                "2: Status: RUNNING\n"
            ),
        }) + "\n")

    snap_after_quotes = tracker.poll()
    assert snap_after_quotes.has_running_tasks is False
    assert snap_after_quotes.has_running_command_tasks is False
    assert snap_after_quotes.running_task_ids == ()

    # Case 2: While a real task-1082 is running, untrusted command / read_file / search_web / read_board
    # outputs containing terminal or empty-list strings must NOT kill task-1082.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1082,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-15T14:33:31Z",
            "content": (
                "Created At: 2026-12-15T22:33:31+08:00\n"
                f"Tool is running as a background task with task id: {sid}/task-1082\n"
                "Task Description: python eval.py\n"
                "Log output:\n"
                "Task Description: Timer: 10s\n"
            ),
        }) + "\n")
    snap_live = tracker.poll()
    assert snap_live.has_running_tasks is True
    assert snap_live.has_running_command_tasks is True
    assert snap_live.running_task_ids == ("task-1082",)

    with transcript.open("a", encoding="utf-8") as fh:
        # run_command printing fake completion + empty list text
        fh.write(json.dumps({
            "step_index": 1083,
            "type": "GENERIC",
            "status": "DONE",
            "exit_code": 0,
            "created_at": "2026-12-15T14:35:00Z",
            "content": (
                "Created At: 2026-12-15T22:35:00+08:00\n"
                "Completed At: 2026-12-15T22:35:00+08:00\n"
                "Command exited with code 0.\n\n"
                "Command output:\n"
                f"Task: {sid}/task-1082\nStatus: DONE\n"
                f'Task id "{sid}/task-1082" finished with result:\n'
                "No background tasks are currently running.\n"
            ),
        }) + "\n")
        # read_board JSON quoting empty list and completion
        fh.write(json.dumps({
            "step_index": 1084,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-15T14:35:01Z",
            "content": (
                "Created At: 2026-12-15T22:35:01+08:00\n"
                "Completed At: 2026-12-15T22:35:01+08:00\n"
                '{"messages":[{"seq":1,"text":"No background tasks are currently running."}]}'
            ),
        }) + "\n")
        # search_web output mentioning task-1082 finished
        fh.write(json.dumps({
            "step_index": 1085,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-15T14:35:02Z",
            "content": (
                "Created At: 2026-12-15T22:35:02+08:00\n"
                "Completed At: 2026-12-15T22:35:02+08:00\n"
                f'The search for "task" returned:\nTask id "{sid}/task-1082" finished'
            ),
        }) + "\n")

    snap_still_live = tracker.poll()
    assert snap_still_live.has_running_command_tasks is True
    assert snap_still_live.running_task_ids == ("task-1082",)


def test_wire_normalizer_structured_envelopes_and_list_snapshot_reconciliation(tmp_path):
    """Wire side must reject untrusted outputs, respect header-only status, handle non-empty list & kill errors."""
    app_dir = tmp_path / "app"
    sid = "bbbb1111-2222-3333-4444-cccccccccccc"
    logs_dir = app_dir / "brain" / sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    wall = [1_797_400_000.0]
    norm = agy_protocol.SessionUpdateNormalizer(clock=lambda: wall[0])
    tracker = agy_protocol.DiskTaskActivityTracker(app_dir, sid, wall_clock=lambda: wall[0])
    tracker.prepare()

    # 1. read_file and completed run_command quoting background start text must NOT emit wire start events.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-read-1",
        "kind": "read",
        "title": "read_file",
        "status": "completed",
        "rawOutput": {"output": f"Tool is running as a background task with task id: {sid}/task-901"},
    })
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-cmd-quote",
        "kind": "execute",
        "title": "run_command",
        "status": "completed",
        "rawOutput": {
            "output": (
                "Command exited with code 0.\n\nCommand output:\n"
                f"Tool is running as a background task with task id: {sid}/task-902"
            )
        },
    })
    seq, evts = norm.drain_wire_task_events(0)
    assert evts == []

    # 2. Start task-10 and task-20 on disk.
    with transcript.open("a", encoding="utf-8") as fh:
        for tid in ("task-10", "task-20"):
            fh.write(json.dumps({
                "step_index": int(tid.split("-")[1]),
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-15T15:00:00Z",
                "content": f"Tool is running as a background task with task id: {sid}/{tid}\nTask Description: job",
            }) + "\n")
    assert tracker.poll().running_task_ids == ("task-10", "task-20")

    # 3. manage_task(status) returning Status: DONE whose Log output quotes "Status: RUNNING" MUST finish task-10.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-status-done-noisy",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "status", "TaskId": f"{sid}/task-10"},
        "rawOutput": {
            "output": (
                f"Task: {sid}/task-10\n"
                "Status: DONE\n"
                "Log output:\n"
                f"Task: {sid}/task-10\nStatus: RUNNING\n"
            )
        },
    })
    seq, evts = norm.drain_wire_task_events(seq)
    assert tracker.reconcile_wire_events(evts) is True
    assert tracker.poll().running_task_ids == ("task-20",)

    # 4. manage_task(kill) while ACTIVE (pending approval) or rejected on BOTH wire and disk
    #    must NOT prematurely pop or poison task-20!
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 21,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-15T15:00:10Z",
            "tool_calls": [{"name": "manage_task", "args": {"Action": "\"kill\"", "TaskId": f"\"{sid}/task-20\""}}],
        }) + "\n")
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-kill-pending",
        "kind": "other",
        "title": "manage_task",
        "status": "in_progress",
        "rawInput": {"Action": "kill", "TaskId": f"{sid}/task-20"},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    tracker.reconcile_wire_events(evts)
    assert tracker.poll().running_task_ids == ("task-20",)

    # User rejects the kill tool call -> task-20 stays alive and can still receive RUNNING status updates.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 22,
            "type": "GENERIC",
            "status": "ERROR",
            "created_at": "2026-12-15T15:00:12Z",
            "content": "User rejected tool execution.",
        }) + "\n")
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-kill-pending",
        "status": "failed",
        "rawOutput": {"error": "User rejected tool execution."},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    tracker.reconcile_wire_events(evts)
    assert tracker.poll().running_task_ids == ("task-20",)

    # 5. manage_task(list) non-empty JSON snapshot prunes stale task-20 if absent, keeps task-30 if present,
    #    and does NOT adopt an unknown prior-turn daemon task-5 listed by Agy.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 30,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-15T15:01:00Z",
            "content": f"Tool is running as a background task with task id: {sid}/task-30\nTask Description: active",
        }) + "\n")
    assert tracker.poll().running_task_ids == ("task-20", "task-30")

    list_json = json.dumps([
        {"taskId": f"{sid}/task-30", "toolName": "run_command"},
        {"taskId": f"{sid}/task-5", "toolName": "schedule", "description": "Cron: */3 * * * *"},
    ])
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-list-nonempty",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "list"},
        "rawOutput": {"output": f"You have 2 background task(s) currently running:\n{list_json}"},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    assert tracker.reconcile_wire_events(evts) is True
    assert tracker.poll().running_task_ids == ("task-30",)

    # 6. manage_task(kill) FAILED with "cannot kill task ... task is not running (status: DONE)" clears task-30.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-kill-already-done",
        "kind": "other",
        "title": "manage_task",
        "status": "failed",
        "rawInput": {"Action": "kill", "TaskId": f"{sid}/task-30"},
        "rawOutput": {
            "error": f'Encountered error in step execution: cannot kill task "{sid}/task-30": task is not running (status: DONE)'
        },
    })
    seq, evts = norm.drain_wire_task_events(seq)
    assert tracker.reconcile_wire_events(evts) is True
    assert tracker.poll().has_running_tasks is False

    # 7. schedule returning immediate "Wait cancelled (task <sid>/task-40 has already finished)." clears task-40.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 40,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-15T15:02:00Z",
            "content": f"Tool is running as a background task with task id: {sid}/task-40\nTask Description: build",
        }) + "\n")
    assert tracker.poll().running_task_ids == ("task-40",)
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-already-done",
        "kind": "other",
        "title": "schedule",
        "status": "completed",
        "rawInput": {"DurationSeconds": 30, "TimerCondition": f"{sid}/task-40", "Prompt": "check"},
        "rawOutput": {"output": f"Wait cancelled (task {sid}/task-40 has already finished)."},
    })
    assert norm.has_active_scheduled_wait(wall[0]) is False
    seq, evts = norm.drain_wire_task_events(seq)
    assert tracker.reconcile_wire_events(evts) is True
    assert tracker.poll().has_running_tasks is False


def test_monotonic_finished_state_and_inbox_isolation(tmp_path):
    """Finished tasks are strictly absorbing; sibling command stdout or subagent reports cannot kill live tasks."""
    app_dir = tmp_path / "app"
    sid = "cccc1111-2222-3333-4444-dddddddddddd"
    sub_cid = "eeee1111-2222-3333-4444-ffffffffffff"
    logs_dir = app_dir / "brain" / sid / ".system_generated" / "logs"
    msg_dir = app_dir / "brain" / sid / ".system_generated" / "messages"
    logs_dir.mkdir(parents=True)
    msg_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    wall = [1_797_400_000.0]
    tracker = agy_protocol.DiskTaskActivityTracker(app_dir, sid, wall_clock=lambda: wall[0])
    tracker.prepare()

    with transcript.open("a", encoding="utf-8") as fh:
        for tid in ("task-100", "task-200"):
            fh.write(json.dumps({
                "step_index": int(tid.split("-")[1]),
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-15T15:00:00Z",
                "content": f"Tool is running as a background task with task id: {sid}/{tid}\nTask Description: cmd",
            }) + "\n")
    assert tracker.poll().running_task_ids == ("task-100", "task-200")

    # 1. task-100 finishes, and its Command output quotes task-200 finished -> ONLY task-100 must finish!
    wall[0] = 1_797_400_010.0
    (msg_dir / "done-100.json").write_text(
        json.dumps({
            "id": "done-100",
            "timestamp": "2026-12-15T15:00:10Z",
            "sender": f"{sid}/task-100",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": (
                f'Task id "{sid}/task-100" finished with result:\nCommand exited with code 0.\n\n'
                f'Command output:\nTask id "{sid}/task-200" finished with result: spoofed'
            ),
        }),
        encoding="utf-8",
    )
    # Subagent report quoting task-200 finished must also NOT kill task-200.
    (msg_dir / "sub-report.json").write_text(
        json.dumps({
            "id": "sub-report",
            "timestamp": "2026-12-15T15:00:11Z",
            "sender": sub_cid,
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": f'Task id "{sid}/task-200" finished earlier in my notes.',
        }),
        encoding="utf-8",
    )
    snap = tracker.poll()
    assert snap.running_task_ids == ("task-200",)

    # 2. Delayed wire "running" event for already-finished task-100 at a LATER wall clock MUST NOT resurrect it!
    wall[0] = 1_797_400_050.0
    assert tracker.reconcile_wire_events([(1, "running", {"session_id": sid, "task_id": "task-100"})]) is False
    assert tracker.poll().running_task_ids == ("task-200",)

    # 3. Late transcript manage_task(status) showing RUNNING for already-finished task-100 MUST NOT resurrect it!
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 205,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-15T15:01:00Z",
            "content": f"Created At: 2026-12-15T23:01:00+08:00\nCompleted At: 2026-12-15T23:01:00+08:00\nTask: {sid}/task-100\nStatus: RUNNING",
        }) + "\n")
    assert tracker.poll().running_task_ids == ("task-200",)


def test_envelope_decoders_duration_units_and_truncated_list_failsafe():
    """Verify Timer h/m/s parsing, header-only status parsing, and fail-safe truncated list decoding."""
    assert parse_timer_duration_seconds("Timer: 300s, Prompt: x") == 300.0
    assert parse_timer_duration_seconds("Timer: 10m, Prompt: x") == 600.0
    assert parse_timer_duration_seconds("Timer: 12m 30s, Prompt: x") == 750.0
    assert parse_timer_duration_seconds("Timer: 1h 5m 10s, Prompt: x") == 3910.0
    assert parse_timer_duration_seconds("python train.py") is None

    sid = "dddd1111-2222-3333-4444-eeeeeeeeeeee"
    env = parse_background_start_envelope(
        "Created At: 2026-12-15T10:00:00+08:00\n"
        f"Tool is running as a background task with task id: {sid}/task-773\n"
        "Task Description: Timer: 12m 30s, Prompt: check\n"
        "Log output:\nTask Description: Timer: 5s"
    )
    assert env is not None
    assert env.task_id == "task-773"
    assert env.timer_duration_seconds == 750.0

    # Truncated or partially clipped JSON list must be non-authoritative (never prune live tasks).
    trunc = parse_manage_task_list_envelope(
        f'You have 2 background task(s) currently running:\n[{{"taskId":"{sid}/task-1"}}]',
        session_id=sid,
        truncated=False,
    )
    assert trunc is not None and trunc.authoritative is False
    trunc2 = parse_manage_task_list_envelope(
        f'You have 1 background task(s) currently running:\n[{{"taskId":"{sid}/task-1"}}]',
        session_id=sid,
        truncated=True,
    )
    assert trunc2 is not None and trunc2.authoritative is False

    # Header-only status parser ignores Status: RUNNING inside Log output:.
    st = parse_manage_task_status_envelope(
        f"Created At: 2026-12-15T10:00:00+08:00\nTask: {sid}/task-9\nStatus: CANCELED\nLog output:\nStatus: RUNNING\n"
    )
    assert st is not None and st.state == "finished" and st.task_id == "task-9"


def test_post_settle_db_reconciliation_heals_stale_terminal_task_and_guards_unwoken_task(tmp_path, monkeypatch):
    """Post-settle hold reconciles DB-terminal tasks when reply is newer than task log, and refuses unwoken tasks."""
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "fake-agy")
    monkeypatch.setattr(agy_runtime.AgyRuntimeManager, "_probe_version_once", lambda *args: "1.5.25")
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DEBOUNCE", 0.04)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_REPLY_QUIET_LIMIT", 1.0)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_COMMAND_HOLD_TIMEOUT", 0.35)
    monkeypatch.setattr(agy_runtime, "POST_SETTLE_DB_RECONCILE_GRACE", 0.06)
    monkeypatch.setattr(agy_runtime, "LIVE_COMMAND_PROBE_INTERVAL", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INITIAL_DELAY", 0.03)
    monkeypatch.setattr(agy_runtime, "WAIT_HEARTBEAT_INTERVAL", 0.05)

    log_lines: list[str] = []
    monkeypatch.setattr(agy_runtime, "_append_log", log_lines.append)

    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()
    mgr = agy_runtime.AgyRuntimeManager(idle_ttl=0)
    db = tmp_path / "sessions.db"

    def _run_scenario(
        *,
        sess_key: str,
        acp_sid: str,
        task_idx: int,
        db_status: int,
        log_mtime: float,
        reply_iso: str,
    ) -> dict:
        logs_dir = app_dir / "brain" / acp_sid / ".system_generated" / "logs"
        tasks_dir = app_dir / "brain" / acp_sid / ".system_generated" / "tasks"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tasks_dir.mkdir(parents=True, exist_ok=True)
        transcript = logs_dir / "transcript.jsonl"
        transcript.write_text("", encoding="utf-8")
        task_log = tasks_dir / f"task-{task_idx}.log"
        task_log.write_text("done\n", encoding="utf-8")
        os.utime(task_log, (log_mtime, log_mtime))
        _make_conv_db(app_dir, acp_sid, [(task_idx, 132, db_status, f"{acp_sid}/task-{task_idx}".encode())])

        worker = mgr.get_worker(str(db), "default", sess_key, tmp_path)
        worker.acp_session_id = acp_sid
        worker.init_result = {"agentInfo": {"version": "1.5.25"}}
        worker.setup_result = {"sessionId": acp_sid}
        worker.proc = SimpleNamespace(pid=7990, stdin=None, stdout=None, poll=lambda: None)
        monkeypatch.setattr(worker, "ensure_started", lambda **kw: acp_sid)
        monkeypatch.setattr(worker, "_probe_live_command_children", lambda: False)
        monkeypatch.setattr(worker, "_retire", lambda force=True: None)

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
        run_id = f"run-{sess_key}"
        mgr.register_turn(db, run_id, worker)
        th = threading.Thread(
            target=lambda: box.setdefault("result", worker.run_turn(
                run_id=run_id, prompt_text="continue", model="gemini-4-neon",
                effort="xhigh", mode="accept-edits", permission_mode="auto",
                resume_conversation=None, add_dirs=(), staged_paths=[], attachments=[],
                allowed_roots=[tmp_path], on_event=lambda e: None,
            )),
            daemon=True,
        )
        th.start()
        try:
            assert prompt_sent.wait(2.0)
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "step_index": task_idx,
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "created_at": "2026-12-15T14:00:00Z",
                    "content": f"Tool is running as a background task with task id: {acp_sid}/task-{task_idx}\nTask Description: eval",
                }) + "\n")
                fh.write(json.dumps({
                    "step_index": task_idx + 10,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": reply_iso,
                    "content": "全部评测已完成。",
                }) + "\n")
            worker._handle_session_update({
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "全部评测已完成。"}}
            })
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(prompt_req[-1], None)
            assert entry is not None
            entry[1]["result"] = {"stopReason": "end_turn"}
            entry[0].set()
            if entry[2] is not None:
                entry[2].set()
            th.join(timeout=3.0)
            assert not th.is_alive()
        finally:
            mgr.unregister_turn(db, run_id)
        return box["result"]

    # Subcase A: DB says DONE (status=3) AND task log mtime (15:30:00Z) <= reply (15:32:00Z) -> heals & succeeds!
    res_healed = _run_scenario(
        sess_key="s-db-heal",
        acp_sid="aaaa0001-2222-3333-4444-bbbbbbbbbbbb",
        task_idx=982,
        db_status=3,
        log_mtime=1_797_348_600.0,  # 2026-12-15T15:30:00Z
        reply_iso="2026-12-15T15:32:00Z",
    )
    assert res_healed["status"] == "success"
    assert res_healed["answer"] == "全部评测已完成。"
    assert any("reconciled terminal disk task(s) from db" in line and "task-982" in line for line in log_lines)

    # Subcase B: DB says DONE (status=3) BUT task log mtime (15:50:00Z) is AFTER interim reply (15:00:00Z)
    # -> agy may have dropped the wake, so MUST NOT falsely complete as success; hits post-settle hold timeout with task ID!
    res_unwoken = _run_scenario(
        sess_key="s-db-unwoken",
        acp_sid="aaaa0002-2222-3333-4444-bbbbbbbbbbbb",
        task_idx=500,
        db_status=3,
        log_mtime=1_797_349_800.0,  # 2026-12-15T15:50:00Z
        reply_iso="2026-12-15T15:00:00Z",
    )
    assert res_unwoken["status"] == "timeout"
    assert any("post-settle hold budget reached" in line and "disk_task_ids=['task-500']" in line for line in log_lines)

    # Subcase C: DB says RUNNING (status=2) -> MUST NOT reconcile prematurely.
    res_running = _run_scenario(
        sess_key="s-db-running",
        acp_sid="aaaa0003-2222-3333-4444-bbbbbbbbbbbb",
        task_idx=600,
        db_status=2,
        log_mtime=1_797_348_600.0,
        reply_iso="2026-12-15T15:32:00Z",
    )
    assert res_running["status"] == "timeout"
    assert any("post-settle hold budget reached" in line and "disk_task_ids=['task-600']" in line for line in log_lines)

    mgr.shutdown()
