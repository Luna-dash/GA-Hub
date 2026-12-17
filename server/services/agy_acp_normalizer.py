"""ACP streaming session/update event normalizer."""
from __future__ import annotations

import sys
import time
from typing import Any

from .agy_acp_tools import (
    _DEFAULT_CRON_WAIT_WINDOW_SECONDS,
    _MAX_SCHEDULE_WAIT_WINDOW_SECONDS,
    _MAX_TERMINAL_OUTPUT_BYTES,
    _NATIVE_ID_RE,
    _READ_KINDS,
    _SCHEDULE_WAIT_GRACE_SECONDS,
    _TERMINAL_EMIT_INTERVAL,
    _TOOL_TEXT_LIMIT,
    _UNSET,
    _bound_text,
    _decode_terminal_chunk,
    _embedded_terminal_ids,
    _extract_checklist_tool_update,
    _extract_command,
    _extract_cwd,
    _extract_diff_from_content,
    _extract_step_detail,
    _extract_target_path,
    _extract_terminal_exit_code,
    _extract_tool_output_text,
    _extract_update_text,
    _is_manage_task_tool,
    _is_mcp_tool_call,
    _is_schedule_tool,
    _is_truthy_arg,
    _map_tool_status,
    _matches_builtin_tool,
    _parse_positive_float,
    _trim_utf8_tail,
    _unquote_transcript_arg,
    build_edit_patch_with_status,
    extract_local_image_path,
    is_background_outliving_tool,
    map_acp_mode_to_hub_mode,
    normalize_task_steps,
    normalize_usage_payload,
    read_pre_edit_file,
    sanitize_tool_payload,
)
from .agy_task_lifecycle import (
    parse_background_start_envelope,
    parse_manage_task_list_envelope,
    parse_manage_task_status_envelope,
    parse_task_ref,
    parse_task_terminal_envelope,
)

PROMPT_ACTIVITY_UPDATES = frozenset({
    "agent_message",
    "agent_message_chunk",
    "agent_thought",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "tool_call_content_chunk",
    "terminal_output_chunk",
    "terminal_update",
    "plan",
    "plan_update",
    "plan_removed",
    "compaction_update",
    "compaction_summary_chunk",
})


def _schedule_wait_grace_seconds() -> float:
    mod = sys.modules.get("server.services.agy_protocol")
    if mod is not None and hasattr(mod, "_SCHEDULE_WAIT_GRACE_SECONDS"):
        return float(mod._SCHEDULE_WAIT_GRACE_SECONDS)
    return _SCHEDULE_WAIT_GRACE_SECONDS


class SessionUpdateNormalizer:
    """Translates raw ACP `session/update` notifications into GA-Hub AntiEvent dicts."""

    def __init__(self, pre_edit_reader: Any = None, *, clock: Any = None) -> None:
        self._seq = 0
        self._next_step_idx = 0
        self._tool_indices: dict[str, int] = {}
        self._tool_snapshots: dict[str, dict[str, Any]] = {}
        self._terminals: dict[str, dict[str, Any]] = {}
        self._terminal_to_tools: dict[str, list[str]] = {}
        self._last_terminal_emit: dict[str, float] = {}
        self._last_tool_chunk_emit: dict[str, float] = {}
        self._last_compaction_emit: float | None = None
        self._clock = clock or time.monotonic
        self._thought_idx: int | None = None
        self._reply_idx: int | None = None
        self._plan_idx: int | None = None
        self._compaction_idx: int | None = None
        self._compaction_summary_chunks: list[str] = []
        self._pre_edit_reader = pre_edit_reader or read_pre_edit_file
        self.answer_chunks: list[str] = []
        self._current_reply_chunks: list[str] = []
        self._soft_flush_pending = False
        self.progress_messages: list[str] = []
        self.usage: dict[str, int] = {}
        self.available_commands: list[dict[str, Any]] = []
        self.config_options: list[dict[str, Any]] = []
        self.current_mode_id: str | None = None
        self.task_steps: list[dict[str, str]] = []
        self.task_focus: str | None = None
        self._last_checklist_sig: tuple[tuple[tuple[str, str], ...], str | None] | None = None
        self._checklist_tool_kinds: dict[str, str] = {}
        self.context_used: int | None = None
        self.context_size: int | None = None
        self._last_context_sig: tuple[int, int] | None = None
        self.session_title: str | None = None
        self._last_session_title: str | None = None
        self._last_session_mode: str | None = None
        self.prompt_settled = False
        self.reply_open = False
        self._gen_burst_start: float | None = None
        self._gen_last_chunk: float | None = None
        self._gen_active_seconds: float = 0.0
        self._llm_wait_start: float | None = None
        self._ttft_samples_ms: list[int] = []
        self._scheduled_waits: dict[str, dict[str, Any]] = {}
        self._wire_task_event_seq: int = 0
        self._wire_task_events: list[tuple[int, str, dict[str, Any]]] = []
        self._wire_started_task_ids: set[str] = set()
        self._wire_emitted_keys: set[tuple[str, str]] = set()
        self._wait_heartbeat_idx: int | None = None
        self._trailing_blank_reply_signal = False
        self._saw_compaction = False
        self._post_compaction_usage_grace = False
        self._saw_permission_denied = False
        self._last_message_delta_at: float | None = None

    def mark_llm_wait_start(self) -> None:
        self._llm_wait_start = float(self._clock())

    def clear_llm_wait(self) -> None:
        self._llm_wait_start = None

    def _record_ttft_if_waiting(self) -> None:
        if self._llm_wait_start is None:
            return
        now = float(self._clock())
        delta_sec = now - self._llm_wait_start
        self._llm_wait_start = None
        if 0.0 < delta_sec <= 300.0:
            self._ttft_samples_ms.append(max(1, int(round(delta_sec * 1000.0))))

    @property
    def ttft_samples_ms(self) -> list[int]:
        return list(self._ttft_samples_ms)

    @property
    def avg_ttft_ms(self) -> int:
        if not self._ttft_samples_ms:
            return 0
        return max(1, int(round(sum(self._ttft_samples_ms) / len(self._ttft_samples_ms))))

    def _touch_generation_burst(self) -> None:
        now = float(self._clock())
        if self._gen_burst_start is None or self._gen_last_chunk is None:
            self._gen_burst_start = now
            self._gen_last_chunk = now
            return
        if (now - self._gen_last_chunk) > 2.5:
            self._gen_active_seconds += max(0.0, self._gen_last_chunk - self._gen_burst_start)
            self._gen_burst_start = now
        self._gen_last_chunk = now

    def _flush_generation_burst(self) -> None:
        if self._gen_burst_start is not None and self._gen_last_chunk is not None:
            self._gen_active_seconds += max(0.0, self._gen_last_chunk - self._gen_burst_start)
        self._gen_burst_start = None
        self._gen_last_chunk = None

    @property
    def generation_ms(self) -> int:
        total = self._gen_active_seconds
        if self._gen_burst_start is not None and self._gen_last_chunk is not None:
            total += max(0.0, self._gen_last_chunk - self._gen_burst_start)
        return max(0, int(round(total * 1000.0)))

    @property
    def final_answer(self) -> str:
        return "".join(self._current_reply_chunks)

    @property
    def has_blank_reply_signal(self) -> bool:
        return bool(self._trailing_blank_reply_signal and not self.final_answer.strip())

    @property
    def has_compaction(self) -> bool:
        return self._saw_compaction

    @property
    def has_permission_denied(self) -> bool:
        return self._saw_permission_denied

    @property
    def last_message_delta_at(self) -> float | None:
        return self._last_message_delta_at

    def discard_blank_reply(self, events: list[dict[str, Any]]) -> bool:
        """Close and drop an empty/whitespace-only trailing reply buffer before an auto-recovery steer."""
        self._trailing_blank_reply_signal = False
        if not self._current_reply_chunks:
            return False
        if "".join(self._current_reply_chunks).strip():
            return False
        self._soft_flush_pending = False
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        self._current_reply_chunks.clear()
        return True

    def backfill_disk_final_answer(self, text: str) -> list[dict[str, Any]]:
        """Backfill a terminal reply observed in Agy's on-disk transcript when ACP stopped streaming updates."""
        if not isinstance(text, str) or not text.strip():
            return []
        if self.final_answer.strip() == text.strip():
            return []
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        self._close_thought(events)
        if self._current_reply_chunks:
            if "".join(self._current_reply_chunks).strip():
                self._flush_reply_as_progress(events)
            else:
                self.discard_blank_reply(events)
        self.answer_chunks.append(text)
        self._current_reply_chunks.append(text)
        self._trailing_blank_reply_signal = False
        self._last_message_delta_at = float(self._clock())
        self._reply_idx = self._alloc_idx()
        events.append(
            self._emit(
                "message.delta",
                text=text,
                step={"index": self._reply_idx, "kind": "agent_response", "state": "ACTIVE"},
            )
        )
        events.append(
            self._emit(
                "step.update",
                step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"},
            )
        )
        self._reply_idx = None
        return events

    def _mark_soft_reply_boundary(self, events: list[dict[str, Any]]) -> None:
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        if self._current_reply_chunks and "".join(self._current_reply_chunks).strip():
            self._soft_flush_pending = True

    def _flush_reply_as_progress(self, events: list[dict[str, Any]]) -> None:
        self._soft_flush_pending = False
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        if self._current_reply_chunks:
            text = "".join(self._current_reply_chunks).strip()
            if text:
                self.progress_messages.append(text)
            self._current_reply_chunks.clear()

    def _emit(self, event_type: str, **payload: Any) -> dict[str, Any]:
        self._seq += 1
        return {"seq": self._seq, "type": event_type, **payload}

    def _alloc_idx(self) -> int:
        idx = self._next_step_idx
        self._next_step_idx += 1
        return idx

    def _prune_expired_waits(self, now: float | None = None) -> None:
        cur = float(self._clock()) if now is None else float(now)
        for key, entry in list(self._scheduled_waits.items()):
            if cur > float(entry["deadline"]) + float(entry.get("grace", _schedule_wait_grace_seconds())):
                self._scheduled_waits.pop(key, None)

    def clear_scheduled_waits(self, *, kind: str | None = None) -> None:
        if kind is None:
            self._scheduled_waits.clear()
            return
        for key, entry in list(self._scheduled_waits.items()):
            if entry.get("kind") == kind:
                self._scheduled_waits.pop(key, None)

    def has_active_scheduled_wait(self, now: float | None = None) -> bool:
        self._prune_expired_waits(now)
        return bool(self._scheduled_waits)

    def next_wait_deadline(self, now: float | None = None) -> float | None:
        self._prune_expired_waits(now)
        if not self._scheduled_waits:
            return None
        return max(float(entry["deadline"]) for entry in self._scheduled_waits.values())

    def scheduled_wait_summary(self, now: float | None = None) -> str | None:
        cur = float(self._clock()) if now is None else float(now)
        deadline = self.next_wait_deadline(cur)
        if deadline is None:
            return None
        rem = max(0, int(round(deadline - cur)))
        if rem > 0:
            return f"正在等待后台任务或定时检查（预计剩余约 {rem}s）"
        return "正在等待后台定时检查唤醒"

    def scheduled_wait_info(self, now: float | None = None) -> tuple[str | None, float | None]:
        cur = float(self._clock()) if now is None else float(now)
        deadline = self.next_wait_deadline(cur)
        if deadline is None:
            return None, None
        has_schedule = any(entry.get("kind") == "schedule" for entry in self._scheduled_waits.values())
        return ("schedule" if has_schedule else "tool"), max(0.0, float(deadline) - cur)

    def max_schedule_wait_duration(self, now: float | None = None) -> float | None:
        self._prune_expired_waits(now)
        durations = [
            float(entry["duration"])
            for entry in self._scheduled_waits.values()
            if entry.get("kind") == "schedule"
            and entry.get("explicit") is True
            and isinstance(entry.get("duration"), (int, float))
        ]
        return max(durations) if durations else None

    @property
    def wire_task_event_seq(self) -> int:
        return self._wire_task_event_seq

    def _record_wire_task_event(self, dedup_key: tuple[str, str] | None, kind: str, payload: dict[str, Any]) -> None:
        if dedup_key is not None:
            if dedup_key in self._wire_emitted_keys:
                return
            self._wire_emitted_keys.add(dedup_key)
        self._wire_task_event_seq += 1
        self._wire_task_events.append((self._wire_task_event_seq, kind, payload))
        if len(self._wire_task_events) > 256:
            self._wire_task_events = self._wire_task_events[-128:]

    def drain_wire_task_events(self, after_seq: int) -> tuple[int, list[tuple[int, str, dict[str, Any]]]]:
        if self._wire_task_event_seq <= after_seq:
            return after_seq, []
        out = [ev for ev in self._wire_task_events if ev[0] > after_seq]
        return self._wire_task_event_seq, out

    def _sync_scheduled_wait(
        self,
        tid: str,
        merged: dict[str, Any],
        mapped_status: str,
        output_text: str | None,
    ) -> None:
        if _is_mcp_tool_call(merged):
            return
        now = float(self._clock())
        raw_input = merged.get("rawInput") if isinstance(merged.get("rawInput"), dict) else {}
        raw_output = merged.get("rawOutput") if isinstance(merged.get("rawOutput"), dict) else {}
        out_str = output_text if isinstance(output_text, str) and output_text else ""
        if not out_str and raw_output:
            for rk in ("output", "result", "message", "text", "error"):
                rv = raw_output.get(rk)
                if isinstance(rv, str) and rv:
                    out_str = rv
                    break
        if _is_manage_task_tool(merged):
            # Waking up to inspect/manage background tasks supersedes prior timer waits.
            self.clear_scheduled_waits(kind="schedule")
            self._record_wire_task_event((tid, "clear_timers"), "clear_timers", {})
            action = str(_unquote_transcript_arg(raw_input.get("Action") or raw_input.get("action") or "") or "").strip().lower()
            if action == "list" and mapped_status == "DONE" and out_str:
                list_sig = parse_manage_task_list_envelope(out_str)
                if list_sig is not None and list_sig.authoritative:
                    if not list_sig.running_task_ids:
                        self.clear_scheduled_waits()
                        self._record_wire_task_event(
                            (tid, "clear_all"),
                            "clear_all",
                            {"seen_task_ids": frozenset(self._wire_started_task_ids)},
                        )
                    else:
                        payload_snap: dict[str, Any] = {
                            "running_task_ids": list_sig.running_task_ids,
                            "authoritative": True,
                            "seen_task_ids": frozenset(self._wire_started_task_ids),
                        }
                        if list_sig.session_id:
                            payload_snap["session_id"] = list_sig.session_id
                        self._record_wire_task_event((tid, "list_snapshot"), "list_snapshot", payload_snap)
            elif action == "kill" and mapped_status != "ACTIVE":
                raw_tid = str(_unquote_transcript_arg(raw_input.get("TaskId") or raw_input.get("taskId") or "") or "").strip()
                term_sig = parse_task_terminal_envelope(out_str) if out_str else None
                if term_sig is not None:
                    self._record_wire_task_event(
                        (tid, f"finish:{term_sig.task_id}"),
                        "finish",
                        {"session_id": term_sig.session_id, "task_id": term_sig.task_id},
                    )
                elif mapped_status == "DONE":
                    fb_sid, fb_tid = parse_task_ref(raw_tid)
                    if fb_tid:
                        fin_payload: dict[str, Any] = {"task_id": fb_tid}
                        if fb_sid:
                            fin_payload["session_id"] = fb_sid
                        self._record_wire_task_event((tid, f"finish:{fb_tid}"), "finish", fin_payload)
            elif action == "status" and mapped_status != "ACTIVE" and out_str:
                raw_tid = str(_unquote_transcript_arg(raw_input.get("TaskId") or raw_input.get("taskId") or "") or "").strip()
                status_sig = parse_manage_task_status_envelope(out_str, fallback_task_ref=raw_tid)
                if status_sig is not None:
                    st_payload: dict[str, Any] = {"task_id": status_sig.task_id}
                    if status_sig.session_id:
                        st_payload["session_id"] = status_sig.session_id
                    if status_sig.state == "running":
                        self._record_wire_task_event((tid, f"running:{status_sig.task_id}"), "running", st_payload)
                    else:
                        self._record_wire_task_event((tid, f"finish:{status_sig.task_id}"), "finish", st_payload)
            elif mapped_status != "ACTIVE" and out_str:
                term_sig = parse_task_terminal_envelope(out_str)
                if term_sig is not None:
                    self._record_wire_task_event(
                        (tid, f"finish:{term_sig.task_id}"),
                        "finish",
                        {"session_id": term_sig.session_id, "task_id": term_sig.task_id},
                    )
            return
        if _is_schedule_tool(merged):
            is_daemon = _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon"))
            out_low = out_str.lower()
            start_env = parse_background_start_envelope(out_str) if out_str else None
            if is_daemon and start_env is not None:
                self._record_wire_task_event(
                    (tid, f"daemon:{start_env.task_id}"),
                    "daemon",
                    {"session_id": start_env.session_id, "task_id": start_env.task_id},
                )
            if mapped_status != "ACTIVE" and out_str:
                term_sig = parse_task_terminal_envelope(out_str)
                if term_sig is not None:
                    self._record_wire_task_event(
                        (tid, f"finish:{term_sig.task_id}"),
                        "finish",
                        {"session_id": term_sig.session_id, "task_id": term_sig.task_id},
                    )
            if (
                is_daemon
                or mapped_status == "FAILED"
                or "wait cancelled" in out_low
                or "wait canceled" in out_low
            ):
                self._scheduled_waits.pop(tid, None)
                return
            dur = _parse_positive_float(_unquote_transcript_arg(raw_input.get("DurationSeconds") or raw_input.get("durationSeconds")))
            cron_expr = str(_unquote_transcript_arg(raw_input.get("CronExpression") or raw_input.get("cronExpression") or "") or "").strip()
            if dur is not None or cron_expr or mapped_status == "ACTIVE":
                window = min(dur, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS) if dur is not None else _DEFAULT_CRON_WAIT_WINDOW_SECONDS
                existing = self._scheduled_waits.get(tid)
                started_at = float(existing["started_at"]) if existing else now
                timer_cond = str(_unquote_transcript_arg(raw_input.get("TimerCondition") or raw_input.get("timerCondition") or "") or "").strip().lower()
                cancel_on_wake = bool(timer_cond and timer_cond != "never")
                if existing is not None and "cancel_on_wake" in existing and not timer_cond:
                    cancel_on_wake = bool(existing["cancel_on_wake"])
                armed_in_prompt = bool(existing["armed_in_prompt"]) if existing is not None else (not self.prompt_settled)
                self._scheduled_waits[tid] = {
                    "kind": "schedule",
                    "explicit": bool(dur is not None or cron_expr),
                    "started_at": started_at,
                    "deadline": started_at + window,
                    "duration": window,
                    "grace": _schedule_wait_grace_seconds(),
                    "cancel_on_wake": cancel_on_wake,
                    "timer_condition": timer_cond,
                    "armed_in_prompt": armed_in_prompt,
                }
                if start_env is not None:
                    self._wire_started_task_ids.add(start_env.task_id)
                    self._record_wire_task_event(
                        (tid, f"timer:{start_env.task_id}"),
                        "timer",
                        {
                            "session_id": start_env.session_id,
                            "task_id": start_env.task_id,
                            "duration": window,
                            "cancel_on_wake": cancel_on_wake,
                            "timer_condition": timer_cond,
                            "armed_in_prompt": armed_in_prompt,
                        },
                    )
            elif mapped_status != "ACTIVE":
                self._scheduled_waits.pop(tid, None)
            return
        tool_kind = str(merged.get("kind") or "").strip().lower()
        start_env = (
            parse_background_start_envelope(out_str)
            if out_str and tool_kind not in _READ_KINDS
            else None
        )
        if start_env is not None:
            if _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon")):
                self._record_wire_task_event(
                    (tid, f"daemon:{start_env.task_id}"),
                    "daemon",
                    {"session_id": start_env.session_id, "task_id": start_env.task_id},
                )
            else:
                self._wire_started_task_ids.add(start_env.task_id)
                self._record_wire_task_event(
                    (tid, f"start:{start_env.task_id}"),
                    "start",
                    {"session_id": start_env.session_id, "task_id": start_env.task_id},
                )
        cmd_key = f"cmd:{tid}"
        if mapped_status == "ACTIVE":
            notif = _parse_positive_float(
                raw_input.get("NotificationTimeoutSeconds") or raw_input.get("notificationTimeoutSeconds")
            )
            if notif is not None:
                window = min(notif, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                existing = self._scheduled_waits.get(cmd_key)
                started_at = float(existing["started_at"]) if existing else now
                self._scheduled_waits[cmd_key] = {
                    "kind": "command_notify",
                    "started_at": started_at,
                    "deadline": started_at + window,
                    "duration": window,
                    "grace": _schedule_wait_grace_seconds(),
                }
        else:
            self._scheduled_waits.pop(cmd_key, None)

    def clear_scheduled_waits_after_prompt_wake(self, *, only_cancel_on_wake: bool = True) -> None:
        for key, entry in list(self._scheduled_waits.items()):
            if entry.get("kind") != "schedule":
                continue
            if not entry.get("armed_in_prompt"):
                continue
            if only_cancel_on_wake and not entry.get("cancel_on_wake"):
                continue
            self._scheduled_waits.pop(key, None)

    def has_active_tools(self) -> bool:
        for snap in self._tool_snapshots.values():
            if _map_tool_status(snap.get("status")) == "ACTIVE":
                return True
        for term in self._terminals.values():
            if term.get("exit_status") is None:
                return True
        return False

    def has_active_compaction(self) -> bool:
        return self._compaction_idx is not None

    def has_active_command_tools(self) -> bool:
        """Return True when a non-MCP, non-daemon command execution tool or terminal is currently active."""
        for snap in list(self._tool_snapshots.values()):
            if _map_tool_status(snap.get("status")) != "ACTIVE":
                continue
            if _is_mcp_tool_call(snap):
                continue
            raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
            if _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon")):
                continue
            kind = str(snap.get("kind") or "").strip().lower()
            title_low = str(snap.get("title") or "").strip().lower()
            raw_tool = str(raw_input.get("ToolName") or raw_input.get("tool") or "").strip().lower()
            if (
                kind == "execute"
                or raw_tool == "run_command"
                or title_low in ("run_command", "terminal")
                or any(k in raw_input for k in ("CommandLine", "commandLine", "command", "cmd"))
            ):
                return True
        for term_id, term in list(self._terminals.items()):
            if term.get("exit_status") is not None:
                continue
            linked = list(self._terminal_to_tools.get(term_id) or ())
            if not linked:
                return True
            for tid in linked:
                snap = self._tool_snapshots.get(tid) or {}
                if _is_mcp_tool_call(snap):
                    continue
                raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
                if not _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon")):
                    return True
        return False

    def has_outliving_non_schedule_work(self) -> bool:
        for snap in self._tool_snapshots.values():
            if _is_schedule_tool(snap):
                continue
            if is_background_outliving_tool(snap, self._terminals):
                return True
        for term_id, term in self._terminals.items():
            if term.get("exit_status") is None and not self._terminal_to_tools.get(term_id):
                return True
        return False

    def has_outliving_background_work(self, now: float | None = None) -> bool:
        return self.has_outliving_non_schedule_work() or self.has_active_scheduled_wait(now)

    def collect_subagent_tool_ids(self) -> list[str]:
        """Return toolCallIds of non-MCP subagent/workflow/swarm launches observed during this turn."""
        return [
            tid
            for tid, snap in self._tool_snapshots.items()
            if _matches_builtin_tool(snap, ("invoke_subagent", "start_subagent", "run_workflow", "swarm"))
        ]

    def collect_send_message_calls(self) -> tuple[list[str], set[str]]:
        """Return (toolCallIds, recipient conversationIds) for `send_message` calls in this turn."""
        call_ids: list[str] = []
        recipients: set[str] = set()
        for tid, snap in self._tool_snapshots.items():
            if not _matches_builtin_tool(snap, ("send_message",)):
                continue
            call_ids.append(tid)
            raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
            recipient = raw_input.get("Recipient") or raw_input.get("recipient")
            if isinstance(recipient, str):
                cleaned = recipient.strip()
                if cleaned and _NATIVE_ID_RE.fullmatch(cleaned):
                    recipients.add(cleaned)
        return call_ids, recipients

    def emit_steer(self, prompt_text: str) -> list[dict[str, Any]]:
        self._flush_generation_burst()
        self.clear_llm_wait()
        self.clear_scheduled_waits(kind="schedule")
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        self._close_thought(events)
        self._flush_reply_as_progress(events)
        idx = self._alloc_idx()
        cleaned = (prompt_text or "").strip()
        steer_step: dict[str, Any] = {
            "index": idx,
            "kind": "user_steer",
            "state": "DONE",
            "tool": "user_steer",
            "text_delta": _bound_text(cleaned, 2000),
        }
        if cleaned:
            steer_step["detail"] = _bound_text(cleaned, 512)
        events.append(self._emit("step.update", step=steer_step))
        return events

    def _project_terminal_steps(
        self,
        terminal_id: str,
        events: list[dict[str, Any]],
        *,
        force_emit: bool = False,
    ) -> None:
        term = self._terminals.get(terminal_id)
        if term is None:
            return
        linked_ids = self._terminal_to_tools.get(terminal_id)
        now = float(self._clock())
        last_emit = self._last_terminal_emit.get(terminal_id)
        if not force_emit and last_emit is not None and (now - last_emit) < _TERMINAL_EMIT_INTERVAL:
            term["dirty"] = True
            return
        term["dirty"] = False
        self._last_terminal_emit[terminal_id] = now
        output_text = _bound_text(term["output"], _TOOL_TEXT_LIMIT, tail=True) if term.get("output") else None
        if linked_ids:
            for tid in linked_ids:
                idx = self._tool_indices.get(tid)
                if idx is None:
                    continue
                prev = self._tool_snapshots.get(tid, {})
                raw_input = prev.get("rawInput") if isinstance(prev.get("rawInput"), dict) else {}
                raw_output = prev.get("rawOutput") if isinstance(prev.get("rawOutput"), dict) else {}
                title = str(prev.get("title") or "").strip()
                tool_kind = str(prev.get("kind") or "execute")
                command = term.get("command") or _extract_command(raw_input, raw_output)
                cwd = term.get("cwd") or _extract_cwd(raw_input, raw_output)
                exit_code = term.get("exit_code")
                if exit_code is None:
                    raw_ec = raw_output.get("exitCode") if raw_output.get("exitCode") is not None else raw_output.get("exit_code")
                    if isinstance(raw_ec, int) and not isinstance(raw_ec, bool):
                        exit_code = raw_ec
                resolved_tool = (
                    "run_command"
                    if command and (not title or title == command or title == "Terminal" or tool_kind == "execute")
                    else (title or tool_kind)
                )
                step: dict[str, Any] = {
                    "index": idx,
                    "kind": "tool_call",
                    "state": _map_tool_status(prev.get("status")),
                    "tool": _bound_text(resolved_tool, 128),
                }
                if command:
                    step["command"] = command
                if cwd:
                    step["cwd"] = cwd
                eff_output = output_text or (
                    _bound_text(prev["_chunk_output"], _TOOL_TEXT_LIMIT, tail=True)
                    if isinstance(prev.get("_chunk_output"), str) and prev["_chunk_output"]
                    else None
                )
                if eff_output:
                    step["output"] = eff_output
                if isinstance(exit_code, int):
                    step["exit_code"] = exit_code
                events.append(self._emit("step.update", step=step))
            return

        synth_tid = f"acp-agent-terminal:{terminal_id}"
        if synth_tid not in self._tool_indices:
            self._close_thought(events)
            self._flush_reply_as_progress(events)
            self._tool_indices[synth_tid] = self._alloc_idx()
            self._tool_snapshots[synth_tid] = {
                "toolCallId": synth_tid,
                "kind": "execute",
                "title": term.get("command") or "Terminal",
                "status": "in_progress",
            }
        idx = self._tool_indices[synth_tid]
        snap = self._tool_snapshots[synth_tid]
        exit_status = term.get("exit_status")
        if exit_status is None:
            state = "ACTIVE"
            snap["status"] = "in_progress"
        elif term.get("exit_code") == 0:
            state = "DONE"
            snap["status"] = "completed"
        else:
            state = "FAILED"
            snap["status"] = "failed"
        cmd = term.get("command")
        if cmd:
            snap["title"] = cmd
        step = {
            "index": idx,
            "kind": "tool_call",
            "state": state,
            "tool": "run_command" if cmd else "Terminal",
        }
        if cmd:
            step["command"] = cmd
        if term.get("cwd"):
            step["cwd"] = term["cwd"]
        if output_text:
            step["output"] = output_text
        if isinstance(term.get("exit_code"), int):
            step["exit_code"] = term["exit_code"]
        events.append(self._emit("step.update", step=step))

    def flush_pending_terminals(self, events: list[dict[str, Any]]) -> None:
        for term_id, term in list(self._terminals.items()):
            if term.get("dirty"):
                self._project_terminal_steps(term_id, events, force_emit=True)

    def emit_notice(self, tool: str, detail: str) -> dict[str, Any]:
        idx = self._alloc_idx()
        return self._emit(
            "step.update",
            step={
                "index": idx,
                "kind": "tool_call",
                "state": "DONE",
                "tool": _bound_text(tool, 128),
                "detail": _bound_text(detail, 512),
            },
        )

    def emit_wait_heartbeat(
        self,
        detail: str,
        *,
        wait_kind: str | None = None,
        wait_until: float | None = None,
    ) -> dict[str, Any]:
        self.clear_llm_wait()
        if self._wait_heartbeat_idx is None:
            self._wait_heartbeat_idx = self._alloc_idx()
        step: dict[str, Any] = {
            "index": self._wait_heartbeat_idx,
            "kind": "tool_call",
            "state": "ACTIVE",
            "tool": "agy_wait",
            "detail": _bound_text(detail, 512),
        }
        if wait_kind:
            step["wait_kind"] = wait_kind
        self._wait_heartbeat_kind: str | None = wait_kind
        if isinstance(wait_until, (int, float)):
            step["wait_until"] = float(wait_until)
        return self._emit("step.update", step=step)

    def close_wait_heartbeat(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        return events

    def _close_wait_heartbeat(self, events: list[dict[str, Any]]) -> None:
        if self._wait_heartbeat_idx is not None:
            events.append(
                self._emit(
                    "step.update",
                    step={
                        "index": self._wait_heartbeat_idx,
                        "kind": "tool_call",
                        "state": "DONE",
                        "tool": "agy_wait",
                        "detail": "后台等待阶段结束，继续执行",
                    },
                )
            )
            self._wait_heartbeat_idx = None
            self._wait_heartbeat_kind = None

    def _close_thought(self, events: list[dict[str, Any]]) -> None:
        if self._thought_idx is not None:
            events.append(self._emit("step.update", step={"index": self._thought_idx, "kind": "thought", "state": "DONE"}))
            self._thought_idx = None

    def _apply_checklist_change(
        self,
        events: list[dict[str, Any]],
        *,
        steps: Any = _UNSET,
        focus: Any = _UNSET,
    ) -> None:
        if steps is not _UNSET:
            self.task_steps = steps
        if focus is not _UNSET:
            self.task_focus = focus
        sig = (tuple((s["title"], s["status"]) for s in self.task_steps), self.task_focus)
        if sig != self._last_checklist_sig and (bool(self.task_steps or self.task_focus) or self._last_checklist_sig is not None):
            self._close_thought(events)
            self._flush_generation_burst()
            self._mark_soft_reply_boundary(events)
            self._last_checklist_sig = sig
            events.append(
                self._emit(
                    "steps.update",
                    steps=[dict(s) for s in self.task_steps],
                    focus=self.task_focus,
                )
            )

    def _close_compaction(self, events: list[dict[str, Any]]) -> None:
        if self._compaction_idx is None:
            return
        summary_text = "".join(self._compaction_summary_chunks).strip()
        step: dict[str, Any] = {
            "index": self._compaction_idx,
            "kind": "tool_call",
            "state": "DONE",
            "tool": "compact",
            "detail": "上下文压缩完成",
        }
        if summary_text:
            step["output"] = _bound_text(summary_text, _TOOL_TEXT_LIMIT, tail=True)
        events.append(self._emit("step.update", step=step))
        self._compaction_idx = None
        self._last_compaction_emit = None
        self._compaction_summary_chunks.clear()

    def finish_turn(self) -> list[dict[str, Any]]:
        self._flush_generation_burst()
        self.clear_llm_wait()
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        self.flush_pending_terminals(events)
        self._close_thought(events)
        self._close_compaction(events)
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        return events

    def normalize(self, update: dict[str, Any]) -> list[dict[str, Any]]:
        kind = update.get("sessionUpdate")
        events: list[dict[str, Any]] = []

        if kind in ("agent_message_chunk", "agent_message"):
            text = _extract_update_text(update)
            if isinstance(text, str) and text:
                if text.strip():
                    self._trailing_blank_reply_signal = False
                    self._last_message_delta_at = float(self._clock())
                else:
                    self._trailing_blank_reply_signal = True
                self._close_wait_heartbeat(events)
                self._close_compaction(events)
                self._post_compaction_usage_grace = False
                self._record_ttft_if_waiting()
                self._touch_generation_burst()
                if self.prompt_settled:
                    self.reply_open = True
                if self._soft_flush_pending:
                    self._flush_reply_as_progress(events)
                self.answer_chunks.append(text)
                self._current_reply_chunks.append(text)
                self._close_thought(events)
                if self._reply_idx is None:
                    self._reply_idx = self._alloc_idx()
                events.append(
                    self._emit(
                        "message.delta",
                        text=text,
                        step={"index": self._reply_idx, "kind": "agent_response", "state": "ACTIVE"},
                    )
                )
                if kind == "agent_message":
                    events.append(
                        self._emit(
                            "step.update",
                            step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"},
                        )
                    )
                    self._reply_idx = None
            return events

        if kind in ("agent_thought_chunk", "agent_thought"):
            text = _extract_update_text(update)
            if isinstance(text, str) and text:
                self._trailing_blank_reply_signal = True
                self._close_wait_heartbeat(events)
                self._close_compaction(events)
                self._post_compaction_usage_grace = False
                self._record_ttft_if_waiting()
                self._touch_generation_burst()
                if self.prompt_settled:
                    self.reply_open = True
                self._mark_soft_reply_boundary(events)
                if self._thought_idx is None:
                    self._thought_idx = self._alloc_idx()
                events.append(
                    self._emit(
                        "step.update",
                        step={
                            "index": self._thought_idx,
                            "kind": "thought",
                            "state": "DONE" if kind == "agent_thought" else "ACTIVE",
                            "text_delta": text,
                        },
                    )
                )
                if kind == "agent_thought":
                    self._thought_idx = None
            return events

        if kind in ("compaction_update", "compaction_summary_chunk"):
            self._saw_compaction = True
            self._trailing_blank_reply_signal = False
            if self.prompt_settled:
                self.reply_open = True
            self._close_wait_heartbeat(events)
            self._close_thought(events)
            self._flush_reply_as_progress(events)
            if self._compaction_idx is None:
                self._compaction_idx = self._alloc_idx()
                self._compaction_summary_chunks.clear()
            text = _extract_update_text(update)
            if isinstance(text, str) and text:
                self._compaction_summary_chunks.append(text)
            raw_status = update.get("status") or update.get("state")
            mapped_state = _map_tool_status(raw_status) if raw_status is not None else "ACTIVE"
            if kind == "compaction_summary_chunk" and raw_status is None:
                mapped_state = "ACTIVE"
            now_ts = float(self._clock())
            should_emit_compaction = (
                kind == "compaction_update"
                or mapped_state != "ACTIVE"
                or len(self._compaction_summary_chunks) <= 1
                or self._last_compaction_emit is None
                or (now_ts - self._last_compaction_emit) >= _TERMINAL_EMIT_INTERVAL
            )
            if should_emit_compaction:
                self._last_compaction_emit = now_ts
                summary_text = "".join(self._compaction_summary_chunks).strip()
                detail_val = (
                    str(update.get("detail") or update.get("message") or "").strip()
                    or ("上下文压缩完成" if mapped_state == "DONE" else "正在压缩上下文")
                )
                step: dict[str, Any] = {
                    "index": self._compaction_idx,
                    "kind": "tool_call",
                    "state": mapped_state,
                    "tool": "compact",
                    "detail": _bound_text(detail_val, 512),
                }
                if summary_text:
                    step["output"] = _bound_text(summary_text, _TOOL_TEXT_LIMIT, tail=True)
                events.append(self._emit("step.update", step=step))
            if mapped_state != "ACTIVE":
                self._compaction_idx = None
                self._last_compaction_emit = None
                self._compaction_summary_chunks.clear()
                if self.prompt_settled:
                    self._post_compaction_usage_grace = True
            return events

        if kind == "tool_call_content_chunk":
            tid = str(update.get("toolCallId") or "")
            if not tid:
                return events
            content = update.get("content")
            chunk = (
                content.get("text")
                if isinstance(content, dict) and content.get("type") == "text"
                else update.get("text")
            )
            if not isinstance(chunk, str) or not chunk:
                return events
            if self.prompt_settled:
                self.reply_open = True
            first_chunk = tid not in self._tool_indices
            if first_chunk:
                self._close_thought(events)
                self._flush_reply_as_progress(events)
                self._tool_indices[tid] = self._alloc_idx()
                self._tool_snapshots[tid] = {"toolCallId": tid, "kind": "other", "status": "in_progress"}
            idx = self._tool_indices[tid]
            snap = self._tool_snapshots[tid]
            had_chunk = bool(snap.get("_chunk_output"))
            snap["_chunk_output"] = _trim_utf8_tail(
                str(snap.get("_chunk_output") or "") + chunk,
                _MAX_TERMINAL_OUTPUT_BYTES,
            )
            now_ts = float(self._clock())
            last_emit = self._last_tool_chunk_emit.get(tid)
            if not first_chunk and had_chunk and last_emit is not None and (now_ts - last_emit) < _TERMINAL_EMIT_INTERVAL:
                return events
            self._last_tool_chunk_emit[tid] = now_ts
            raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
            raw_output = snap.get("rawOutput") if isinstance(snap.get("rawOutput"), dict) else {}
            title = str(snap.get("title") or "").strip()
            tool_kind = str(snap.get("kind") or "other")
            step: dict[str, Any] = {
                "index": idx,
                "kind": "tool_call",
                "state": _map_tool_status(snap.get("status")),
                "tool": _bound_text(title or tool_kind, 128),
                "output": _bound_text(snap["_chunk_output"], _TOOL_TEXT_LIMIT, tail=True),
            }
            command = _extract_command(raw_input, raw_output)
            cwd = _extract_cwd(raw_input, raw_output)
            if command:
                step["command"] = command
            if cwd:
                step["cwd"] = cwd
            events.append(self._emit("step.update", step=step))
            return events

        if kind == "terminal_output_chunk":
            term_id = update.get("terminalId")
            encoded = update.get("data")
            if not isinstance(term_id, str) or not term_id or not isinstance(encoded, str):
                return events
            if self.prompt_settled:
                self.reply_open = True
            first_seen = term_id not in self._terminals
            term = self._terminals.setdefault(term_id, {
                "command": None,
                "cwd": None,
                "output": "",
                "pending_bytes": b"",
                "exit_code": None,
                "exit_status": None,
                "dirty": False,
            })
            decoded = _decode_terminal_chunk(term["pending_bytes"], encoded)
            if decoded is None:
                return events
            chunk_text, rest = decoded
            term["pending_bytes"] = rest
            had_output = bool(term["output"])
            if chunk_text:
                term["output"] = _trim_utf8_tail(term["output"] + chunk_text, _MAX_TERMINAL_OUTPUT_BYTES)
            self._project_terminal_steps(term_id, events, force_emit=first_seen or not had_output)
            return events

        if kind == "terminal_update":
            term_id = update.get("terminalId")
            if not isinstance(term_id, str) or not term_id:
                return events
            if self.prompt_settled:
                self.reply_open = True
            first_seen = term_id not in self._terminals
            term = self._terminals.setdefault(term_id, {
                "command": None,
                "cwd": None,
                "output": "",
                "pending_bytes": b"",
                "exit_code": None,
                "exit_status": None,
                "dirty": False,
            })
            if "command" in update:
                cmd_val = update["command"]
                term["command"] = (
                    _bound_text(cmd_val.strip(), _TOOL_TEXT_LIMIT, tail=True)
                    if isinstance(cmd_val, str) and cmd_val.strip()
                    else None
                )
            if "cwd" in update:
                cwd_val = update["cwd"]
                term["cwd"] = (
                    _bound_text(cwd_val.strip(), 512)
                    if isinstance(cwd_val, str) and cwd_val.strip()
                    else None
                )
            if "output" in update:
                out_val = update["output"]
                if out_val is None:
                    term["output"] = ""
                    term["pending_bytes"] = b""
                elif isinstance(out_val, dict) and isinstance(out_val.get("data"), str):
                    decoded = _decode_terminal_chunk(b"", out_val["data"])
                    if decoded is not None:
                        term["output"] = _trim_utf8_tail(decoded[0], _MAX_TERMINAL_OUTPUT_BYTES)
                        term["pending_bytes"] = decoded[1]
            if "exitStatus" in update:
                exit_val = update["exitStatus"]
                if exit_val is None:
                    term["exit_status"] = None
                    term["exit_code"] = None
                elif isinstance(exit_val, dict):
                    if term["pending_bytes"]:
                        flushed = bytes(term["pending_bytes"]).decode("utf-8", errors="replace")
                        term["output"] = _trim_utf8_tail(term["output"] + flushed, _MAX_TERMINAL_OUTPUT_BYTES)
                        term["pending_bytes"] = b""
                    term["exit_status"] = exit_val
                    term["exit_code"] = _extract_terminal_exit_code(exit_val)
            force_emit = bool(first_seen or "command" in update or "exitStatus" in update or "output" in update)
            self._project_terminal_steps(term_id, events, force_emit=force_emit)
            return events

        if kind in ("tool_call", "tool_call_update"):
            tid = str(update.get("toolCallId") or "")
            if not tid:
                return events
            known_cl_kind = self._checklist_tool_kinds.get(tid)
            cl_kind, cl_steps, cl_focus = _extract_checklist_tool_update(update, known_kind=known_cl_kind)
            if cl_kind is not None:
                if kind == "tool_call" or tid not in self._checklist_tool_kinds:
                    self._close_thought(events)
                    self._flush_generation_burst()
                    self._mark_soft_reply_boundary(events)
                self._checklist_tool_kinds[tid] = cl_kind
                self._apply_checklist_change(events, steps=cl_steps, focus=cl_focus)
                return events
            prev_was_active = (
                tid in self._tool_indices
                and _map_tool_status(self._tool_snapshots.get(tid, {}).get("status")) == "ACTIVE"
            )
            if kind == "tool_call":
                self._close_wait_heartbeat(events)
                self._close_compaction(events)
                self._post_compaction_usage_grace = False
                self.clear_llm_wait()
            if self.prompt_settled and kind == "tool_call":
                self.reply_open = True
            if kind == "tool_call" or tid not in self._tool_indices:
                self._trailing_blank_reply_signal = False
                self._close_thought(events)
                self._flush_generation_burst()
                self._flush_reply_as_progress(events)
            if tid not in self._tool_indices:
                self._tool_indices[tid] = self._alloc_idx()
                self._tool_snapshots[tid] = {}
            idx = self._tool_indices[tid]
            prev = self._tool_snapshots[tid]
            sanitized_update: dict[str, Any] = {}
            for k, v in update.items():
                if v is None:
                    continue
                if k in ("rawInput", "rawOutput"):
                    sanitized_val = sanitize_tool_payload(v)
                    if sanitized_val is not None:
                        sanitized_update[k] = sanitized_val
                else:
                    sanitized_update[k] = v
            merged = {**prev, **sanitized_update}
            self._tool_snapshots[tid] = merged

            term_ids = _embedded_terminal_ids(merged.get("content"))
            for term_id in term_ids:
                linked = self._terminal_to_tools.setdefault(term_id, [])
                if tid not in linked:
                    linked.append(tid)
                synth_tid = f"acp-agent-terminal:{term_id}"
                if synth_tid in self._tool_snapshots:
                    self._tool_snapshots[synth_tid]["status"] = "completed"

            raw_input = merged.get("rawInput") if isinstance(merged.get("rawInput"), dict) else {}
            raw_output = merged.get("rawOutput") if isinstance(merged.get("rawOutput"), dict) else {}
            title = str(merged.get("title") or "").strip()
            tool_kind = str(merged.get("kind") or "other")
            command = _extract_command(raw_input, raw_output)
            cwd = _extract_cwd(raw_input, raw_output)
            image_path = extract_local_image_path(raw_output.get("imagePath"))
            output_text = _extract_tool_output_text(merged, raw_output)
            exit_code = raw_output.get("exitCode") if raw_output.get("exitCode") is not None else raw_output.get("exit_code")
            for term_id in term_ids:
                term = self._terminals.get(term_id)
                if not term:
                    continue
                if not command and term.get("command"):
                    command = term["command"]
                if not cwd and term.get("cwd"):
                    cwd = term["cwd"]
                if output_text is None and term.get("output"):
                    output_text = term["output"]
                if exit_code is None and term.get("exit_code") is not None:
                    exit_code = term["exit_code"]
                term["dirty"] = False
                self._last_terminal_emit[term_id] = float(self._clock())
            if output_text is None and isinstance(merged.get("_chunk_output"), str) and merged["_chunk_output"]:
                output_text = merged["_chunk_output"]

            mapped_status = _map_tool_status(merged.get("status"))
            if mapped_status == "FAILED":
                deny_candidates: list[str] = []
                if isinstance(output_text, str) and output_text:
                    deny_candidates.append(output_text)
                for rk in ("output", "error", "message"):
                    rv = raw_output.get(rk)
                    if isinstance(rv, str) and rv:
                        deny_candidates.append(rv)
                for cand in deny_candidates:
                    low_out = cand.lower()
                    if "permission check failed" in low_out or "user denied permission" in low_out:
                        self._saw_permission_denied = True
                        break
            self._sync_scheduled_wait(tid, merged, mapped_status, output_text)
            if mapped_status != "ACTIVE":
                for term_id, linked_tools in self._terminal_to_tools.items():
                    if tid in linked_tools:
                        term = self._terminals.get(term_id)
                        if term is not None and term.get("exit_status") is None and all(
                            _map_tool_status(self._tool_snapshots.get(other, {}).get("status")) != "ACTIVE"
                            for other in linked_tools
                        ):
                            term["exit_status"] = {"inferred": True}

            diff_text = _extract_diff_from_content(merged.get("content"))
            diff_omitted = False
            if diff_text is None and tool_kind == "edit":
                locs = merged.get("locations") if isinstance(merged.get("locations"), list) else []
                target_path = _extract_target_path(raw_input, locs)
                if isinstance(target_path, str) and target_path:
                    diff_text, diff_omitted = build_edit_patch_with_status(
                        target_path,
                        raw_input,
                        locs,
                        self._pre_edit_reader if merged.get("status") in (None, "pending", "in_progress") else None,
                    )
                elif not any(
                    isinstance(entry, dict) and entry.get("type") == "diff"
                    for entry in (merged.get("content") if isinstance(merged.get("content"), list) else ())
                ):
                    diff_omitted = True

            resolved_tool = (
                "run_command"
                if command and (not title or title == command or title == "Terminal" or tool_kind == "execute")
                else (title or tool_kind)
            )
            step: dict[str, Any] = {
                "index": idx,
                "kind": "tool_call",
                "state": mapped_status,
                "tool": _bound_text(resolved_tool, 128),
            }
            if command:
                step["command"] = command
            if cwd:
                step["cwd"] = cwd
            if image_path:
                step["image_path"] = image_path
            if isinstance(output_text, str) and output_text:
                step["output"] = _bound_text(output_text, _TOOL_TEXT_LIMIT, tail=True)
            if isinstance(exit_code, int):
                step["exit_code"] = exit_code
            if diff_text:
                step["diff"] = diff_text
            elif diff_omitted:
                step["diff_omitted"] = True
            detail = _extract_step_detail(command, raw_input, merged.get("locations"), image_path)
            if isinstance(detail, str) and detail:
                step["detail"] = _bound_text(detail, 512)
            events.append(self._emit("step.update", step=step))
            if (
                self._wait_heartbeat_idx is not None
                and mapped_status != "ACTIVE"
                and not self.has_outliving_background_work()
            ):
                self._close_wait_heartbeat(events)
            if (prev_was_active or kind == "tool_call") and mapped_status != "ACTIVE":
                has_active_tools = any(
                    _map_tool_status(snap.get("status")) == "ACTIVE"
                    for snap in self._tool_snapshots.values()
                )
                now_mono = float(self._clock())
                if (
                    not has_active_tools
                    and not self.prompt_settled
                    and not self.has_outliving_background_work(now_mono)
                ):
                    self.mark_llm_wait_start()
            return events

        if kind in ("plan", "plan_update"):
            entries = update.get("entries")
            if entries is None and isinstance(update.get("steps"), list):
                entries = update.get("steps")
            if isinstance(entries, list):
                self._apply_checklist_change(events, steps=normalize_task_steps(entries))
            return events

        if kind == "plan_removed":
            self._apply_checklist_change(events, steps=[], focus=None)
            return events

        if kind == "usage_update":
            parsed_usage = normalize_usage_payload(update)
            if parsed_usage:
                self.usage = parsed_usage
            raw_used = update.get("used")
            raw_size = update.get("size")
            if (
                isinstance(raw_used, int)
                and not isinstance(raw_used, bool)
                and isinstance(raw_size, int)
                and not isinstance(raw_size, bool)
                and raw_used >= 0
                and raw_size > 0
            ):
                self.context_used = raw_used
                self.context_size = raw_size
                ctx_sig = (raw_used, raw_size)
                if ctx_sig != self._last_context_sig:
                    self._last_context_sig = ctx_sig
                    events.append(self._emit("context.update", used=raw_used, size=raw_size))
            if self.prompt_settled and not self.has_active_compaction():
                if self._post_compaction_usage_grace:
                    # Compaction completion is typically followed immediately by a context-reset
                    # usage_update before the resumed reply begins; consume that once without closing reply_open.
                    self._post_compaction_usage_grace = False
                else:
                    self.reply_open = False
            return events

        if kind == "available_commands_update":
            cmds = update.get("availableCommands")
            if isinstance(cmds, list):
                self.available_commands = cmds
            return events

        if kind == "config_option_update":
            opts = update.get("configOptions")
            if isinstance(opts, list):
                self.config_options = opts
            return events

        if kind == "current_mode_update":
            mid = update.get("currentModeId")
            if isinstance(mid, str) and mid:
                self.current_mode_id = mid
                mapped = map_acp_mode_to_hub_mode(mid)
                if mapped and mapped != self._last_session_mode:
                    self._last_session_mode = mapped
                    events.append({"seq": 0, "type": "session.mode", "mode": mapped, "raw_mode_id": mid})
            return events

        if kind == "session_info_update":
            raw_title = update.get("title")
            if isinstance(raw_title, str):
                cleaned = " ".join(raw_title.split()).strip()
                if cleaned:
                    bounded = _bound_text(cleaned, 120)
                    self.session_title = bounded
                    if bounded != self._last_session_title:
                        self._last_session_title = bounded
                        events.append({"seq": 0, "type": "session.title", "title": bounded})
            return events

        return events


