"""Turn and continuation-turn execution loops for `AgySessionWorker`."""
from __future__ import annotations

import importlib
import logging
import queue
import sys
import threading
import time
from typing import Any, Callable

from . import agy_models, agy_pricing, agy_profile, agy_usage
from .agy_profile import AgyProfileError
from .agy_protocol import (
    AgyModelSelectionError,
    DiskActivitySnapshot,
    DiskTaskActivityTracker,
    PromptOutcomeWatcher,
    SessionUpdateNormalizer,
    SubagentDiskSummary,
    build_prompt_blocks,
    classify_poisoned_thread_error,
    default_permission_mode,
    has_pending_reply_on_disk,
    is_auth_error_text,
    is_rate_limit_error_text,
    make_pre_edit_reader,
    normalize_usage_payload,
    parse_reset_seconds,
    read_awakened_subagents_at_work,
    read_detached_children_at_work,
    session_mode_for_policy,
    summarize_session_subagents_on_disk,
    supports_prompt_steering,
)
from .agy_runtime_helpers import (
    _ActiveTurn,
    _LiveCommandMonitor,
    _close_non_sticky_wait_heartbeat_on_progress,
    _close_wait_heartbeat_if_active,
    _compute_background_timeout,
    _emit_wait_heartbeat_if_due,
    _merge_prompt_usage,
    _serialize_subagent_summary,
    _supports_native_subagent_prompt_hold,
    _wait_heartbeat_wake_step,
    collect_usage_from_watcher,
)
from .agy_subagent_tracker import SubagentSessionTracker

log = logging.getLogger("server.services.agy_runtime")

BLANK_REPLY_RECOVERY_PROMPT = (
    "你刚才的回复仅输出了空白字符，没有给出可见正文。"
    "请不要重复调用工具，直接输出你已经整理好的最终结论和完整答复。"
)
BLANK_REPLY_UNRESOLVED_NOTICE = "模型本次未返回可见正文（仅输出空白），可发送「继续」让其重述结论"
INACTIVITY_SLICE = 60.0
HOST_SLEEP_TOLERANCE = 30.0
CANCEL_SUBAGENT_GRACE_TIMEOUT = 8.0


def _rt():
    mod = sys.modules.get("server.services.agy_runtime")
    if mod is None:
        mod = importlib.import_module("server.services.agy_runtime")
    return mod



class _AgyWorkerTurnsMixin:
    """Turn and async continuation-turn execution methods mixed into `AgySessionWorker`."""

    def run_turn(
        self,
        *,
        run_id: str,
        prompt_text: str,
        model: str,
        effort: str,
        mode: str,
        permission_mode: str,
        resume_conversation: str | None,
        add_dirs: tuple[str, ...],
        staged_paths: list[Path],
        attachments: list[dict[str, Any]],
        allowed_roots: list[Path],
        on_event: Callable[[dict[str, Any]], None],
        allow_auto_fallback: bool | None = None,
        fallback_handoff_context: str | None = None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
        on_turn_prepared: Callable[[dict[str, Any]], None] | None = None,
        on_usage_snapshot: Callable[[dict[str, Any]], None] | None = None,
        defer_watch_arm: bool = False,
    ) -> dict[str, Any]:
        """Execute a complete conversational/editing turn inside the persistent ACP session."""
        if self._abort_event.is_set() or self._closed:
            self._dirty = True
            self._retire(force=True)
            return {
                "status": "cancelled",
                "conversation_id": resume_conversation,
                "answer": None,
                "progress_messages": [],
                "effective_model": model,
                "fallback_notice": None,
                "usage": {},
            }
        is_compact_turn = (prompt_text or "").strip().lower().startswith("/compact")
        compact_phase_seq = 0
        active_turn_ref: list[_ActiveTurn] = []

        def _emit_compact_phase(phase: str, detail: str, state: str = "ACTIVE") -> None:
            nonlocal compact_phase_seq
            if not is_compact_turn:
                return
            compact_phase_seq += 1
            evt = {
                "seq": compact_phase_seq,
                "type": "step.update",
                "step": {
                    "index": -1,
                    "kind": "tool_call",
                    "state": state,
                    "tool": "compact_phase",
                    "wait_kind": phase,
                    "detail": detail,
                },
            }
            try:
                if active_turn_ref:
                    with active_turn_ref[0].event_lock:
                        on_event(evt)
                else:
                    on_event(evt)
            except Exception:
                log.debug("Failed emitting compact phase event", exc_info=True)

        needs_cold_start = (
            not self.is_alive()
            or not self.acp_session_id
            or bool(resume_conversation and self.acp_session_id != resume_conversation)
        )
        if needs_cold_start:
            _emit_compact_phase("resuming", "正在连接并恢复会话上下文…")
        else:
            _emit_compact_phase("preparing", "正在准备上下文压缩…")

        pre_tok_fp = agy_usage.workspace_token_fingerprint()
        try:
            acp_sid = self.ensure_started(resume_conversation=resume_conversation, add_dirs=add_dirs)
        except AgyProfileError as exc:
            if exc.status == 499 or self._abort_event.is_set():
                self._dirty = True
                self._retire(force=True)
                return {
                    "status": "cancelled",
                    "conversation_id": resume_conversation,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": model,
                    "fallback_notice": None,
                    "usage": {},
                }
            raise
        resumed_fb = self.resumed_fallback
        fb_reason = self._resume_fallback_reason
        self.resumed_fallback = False
        self._resume_fallback_reason = None

        permission_mode = default_permission_mode(mode, permission_mode)
        self._policy_mode = mode
        self._policy_permission_mode = permission_mode
        self._policy_allowed_roots = list(allowed_roots)
        turn = _ActiveTurn(
            run_id=run_id,
            mode=mode,
            permission_mode=permission_mode,
            workspace=self.workspace,
            allowed_roots=allowed_roots,
            on_event=on_event,
            approvals=self.approvals,
        )
        turn.is_compact_prompt = is_compact_turn
        active_turn_ref.append(turn)
        if needs_cold_start:
            _emit_compact_phase("preparing", "会话已恢复，正在准备压缩环境…")
        preempted_watch_frames: list[dict[str, Any]] = []
        with self._watch_lock:
            if self._watch_buffer:
                preempted_watch_frames = list(self._watch_buffer)
            self._watch_state = "none"
            self._watch_context = None
            self._watch_buffer.clear()
            self._last_watch_reported_state = None
            self._watch_attach_event.set()
            self.active_turn = turn
        for buffered_upd in preempted_watch_frames:
            self._deliver_update_to_turn(turn, buffered_upd)
        pending_watch_ctx: dict[str, Any] | None = None
        final_subagent_state: str | None = None
        notices: list[str] = []
        effective_model = model
        try:
            if self._abort_event.is_set() or self._closed:
                turn.cancel_pending(force=True)
                self._dirty = True
                return {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": effective_model,
                    "fallback_notice": None,
                    "usage": {},
                }

            effective_prompt = prompt_text
            if resumed_fb:
                if fallback_handoff_context:
                    effective_prompt = f"{fallback_handoff_context}\n\n{prompt_text}"
                    fb_msg = "原生上下文续接失败，已自动附带前文摘要继续对话"
                else:
                    fb_msg = (
                        f"原生上下文续接失败，已重建对话上下文（{fb_reason}）"
                        if fb_reason
                        else "原生上下文续接失败，已重建对话上下文"
                    )
                notices.append(fb_msg)
                evt = turn.normalizer.emit_notice("runtime_notice", fb_msg)
                with turn.event_lock:
                    turn.on_event(evt)
            elif fallback_handoff_context and not resume_conversation:
                effective_prompt = f"{fallback_handoff_context}\n\n{prompt_text}"
                fb_msg = "已自动附带前文摘要开启新会话"
                notices.append(fb_msg)
                evt = turn.normalizer.emit_notice("runtime_notice", fb_msg)
                with turn.event_lock:
                    turn.on_event(evt)

            avail_modes = (
                self.setup_result.get("modes", {}).get("availableModes")
                if isinstance(self.setup_result.get("modes"), dict)
                else None
            )
            wire_mode = session_mode_for_policy(mode, permission_mode, avail_modes)
            try:
                self._rpc(
                    "session/set_mode",
                    {"sessionId": acp_sid, "modeId": wire_mode},
                    timeout=20.0,
                    cancel_event=turn.cancel_event,
                )
            except AgyProfileError as exc:
                if exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                    self._dirty = True
                    return {
                        "status": "cancelled",
                        "conversation_id": acp_sid,
                        "answer": None,
                        "progress_messages": [],
                        "effective_model": effective_model,
                        "fallback_notice": None,
                        "usage": {},
                    }
                _rt()._append_log(f"session/set_mode({wire_mode}) skipped: {exc}")
                mode_msg = f"上游未接受模式「{wire_mode}」，已沿用默认模式（工具权限仍由 GA-Hub 策略拦截控制）"
                notices.append(mode_msg)
                notice_evt = turn.normalizer.emit_notice("runtime_notice", mode_msg)
                with turn.event_lock:
                    turn.on_event(notice_evt)

            resolved_model, early_result = self._apply_model_and_effort(
                turn, acp_sid, model, effort, allow_auto_fallback, notices,
            )
            if early_result is not None:
                return early_result
            assert resolved_model is not None
            effective_model = resolved_model
            effective_effort = turn.effective_effort or effort

            caps = self.init_result.get("agentCapabilities") if isinstance(self.init_result, dict) else {}
            prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else {}
            blocks = build_prompt_blocks(effective_prompt, staged_paths, attachments, prompt_caps)

            if turn.cancelled or self._abort_event.is_set():
                return {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": effective_model,
                    "fallback_notice": "；".join(notices) if notices else None,
                    "usage": {},
                }

            is_orch_model = agy_models.is_orchestrator_model(effective_model)
            eff_planner = (
                orchestrator_planner
                if orchestrator_planner is not None
                else (self.loaded_orchestrator[0] if self.loaded_orchestrator else None)
            ) if is_orch_model else None
            eff_executor = (
                orchestrator_executor
                if orchestrator_executor is not None
                else (self.loaded_orchestrator[1] if self.loaded_orchestrator else None)
            ) if is_orch_model else None
            app_data_dir = agy_profile.workspace_app_data_dir()
            outcome_watcher = PromptOutcomeWatcher(app_data_dir, acp_sid)
            outcome_watcher.prepare()
            if on_turn_prepared is not None:
                cursor_payload = outcome_watcher.export_cursor()
                cursor_payload["effective_model"] = effective_model
                cursor_payload["effort"] = effective_effort
                if eff_planner is not None:
                    cursor_payload["orchestrator_planner"] = eff_planner
                if eff_executor is not None:
                    cursor_payload["orchestrator_executor"] = eff_executor
                try:
                    on_turn_prepared(cursor_payload)
                except Exception:
                    log.debug("Failed to persist Agy turn recovery cursor for run %s", run_id, exc_info=True)
            disk_tracker = DiskTaskActivityTracker(app_data_dir, acp_sid)
            disk_tracker.prepare()
            disk_state = DiskActivitySnapshot(progressed=False, has_running_tasks=False)
            last_timer_clear_seq = 0
            last_wire_event_seq = 0
            outcome_resumed = False
            blank_reply_recovered = False
            turn.is_compact_prompt = prompt_text.strip().lower().startswith("/compact")
            hidden_outcome: dict[str, Any] | None = None

            def _sync_wire_to_disk() -> bool:
                nonlocal last_wire_event_seq
                with turn.event_lock:
                    next_seq, wire_events = turn.normalizer.drain_wire_task_events(last_wire_event_seq)
                if not wire_events:
                    return False
                last_wire_event_seq = next_seq
                return disk_tracker.reconcile_wire_events(wire_events)

            def _sync_disk_timer_clear(d_state: DiskActivitySnapshot) -> None:
                nonlocal last_timer_clear_seq
                if d_state.timer_clear_seq > last_timer_clear_seq:
                    last_timer_clear_seq = d_state.timer_clear_seq
                    with turn.event_lock:
                        turn.normalizer.clear_scheduled_waits(kind="schedule")

            def _current_subagent_summary(d_state: DiskActivitySnapshot) -> SubagentDiskSummary | None:
                _, send_recipients = turn.normalizer.collect_send_message_calls()
                extra_awake = set(d_state.awakened_subagents)
                for cid in send_recipients:
                    if cid not in d_state.turn_reported_subagents:
                        extra_awake.add(cid)
                summary = self.subagent_tracker.snapshot(
                    app_data_dir,
                    acp_sid,
                    extra_reported_senders=d_state.reported_subagents,
                    extra_awakened_subagents=extra_awake,
                    killed_subagents=d_state.killed_subagents,
                    stop_before_step=d_state.subagent_stop_step,
                    force=bool(d_state.progressed),
                )
                return summary if summary.has_live else None

            def _has_working_detached_children(
                d_state: DiskActivitySnapshot,
                summary: SubagentDiskSummary | None = None,
            ) -> bool:
                if summary is not None and summary.has_busy:
                    return True
                sub_ids = turn.normalizer.collect_subagent_tool_ids()
                if sub_ids and read_detached_children_at_work(
                    app_data_dir,
                    acp_sid,
                    sub_ids,
                    extra_reported_senders=d_state.reported_subagents,
                    killed_subagents=d_state.killed_subagents,
                    stop_before_step=d_state.subagent_stop_step,
                ):
                    return True
                send_ids, send_recipients = turn.normalizer.collect_send_message_calls()
                return bool(
                    read_awakened_subagents_at_work(
                        app_data_dir,
                        acp_sid,
                        send_tool_call_ids=send_ids,
                        send_recipients=send_recipients,
                        disk_awakened=d_state.awakened_subagents,
                        turn_reported_senders=d_state.turn_reported_subagents,
                        killed_subagents=d_state.killed_subagents,
                    )
                )

            def _disk_post_settle_state(
                *,
                propagate_loop1_progress: bool = False,
                now_mono: float | None = None,
            ) -> tuple[bool, bool, DiskActivitySnapshot, SubagentDiskSummary | None]:
                nonlocal last_disk_poll, usage_dirty
                _sync_wire_to_disk()
                d_state = disk_tracker.poll()
                _sync_disk_timer_clear(d_state)
                if propagate_loop1_progress:
                    prog_now = time.monotonic() if now_mono is None else now_mono
                    last_disk_poll = prog_now
                    if d_state.progressed:
                        turn.touch_progress()
                        turn.last_activity = prog_now
                        _close_non_sticky_wait_heartbeat_on_progress(turn)
                        usage_dirty = True
                summary = _current_subagent_summary(d_state)
                child_working = _has_working_detached_children(d_state, summary)
                pending_reply = has_pending_reply_on_disk(app_data_dir, acp_sid)
                return child_working, pending_reply, d_state, summary

            self._dispatch_prompt(turn, acp_sid, blocks)
            _emit_compact_phase("compacting", "已发送压缩请求，正在整理上下文摘要…")

            last_usage_snapshot_at = time.monotonic()
            last_usage_probe_at = last_usage_snapshot_at
            usage_dirty = False
            last_snapshot_sig: tuple[int, int, float, int] | None = None
            best_snapshot_key: tuple[int, int] = (0, 0)

            def _emit_usage_snapshot_if_due(now_mono: float) -> None:
                nonlocal last_usage_snapshot_at, last_usage_probe_at, usage_dirty
                nonlocal last_snapshot_sig, best_snapshot_key
                if (
                    on_usage_snapshot is None
                    or turn.cancelled
                    or self._abort_event.is_set()
                    or self._closed
                ):
                    return
                is_dirty = usage_dirty or (turn.last_acp_activity > last_usage_probe_at)
                req_interval = (
                    _rt().USAGE_SNAPSHOT_INTERVAL
                    if is_dirty
                    else max(_rt().USAGE_SNAPSHOT_INTERVAL, _rt().USAGE_SNAPSHOT_FALLBACK_INTERVAL)
                )
                if now_mono - last_usage_snapshot_at < req_interval:
                    return
                last_usage_probe_at = now_mono
                last_usage_snapshot_at = now_mono
                usage_dirty = False
                with turn.event_lock:
                    base_usage = dict(turn.normalizer.usage)
                    norm_gen_ms = turn.normalizer.generation_ms
                    norm_ttft_ms = turn.normalizer.avg_ttft_ms
                    norm_ttft_samples = len(turn.normalizer.ttft_samples_ms)
                try:
                    snap = collect_usage_from_watcher(
                        outcome_watcher,
                        effective_model=effective_model,
                        requested_effort=effective_effort,
                        base_usage=base_usage,
                        has_prompt_result_usage=False,
                        normalizer_generation_ms=norm_gen_ms,
                        normalizer_avg_ttft_ms=norm_ttft_ms,
                        normalizer_ttft_samples=norm_ttft_samples,
                        orchestrator_planner=eff_planner,
                        orchestrator_executor=eff_executor,
                    )
                except Exception:
                    log.debug("Periodic Agy usage collection failed for run %s", run_id, exc_info=True)
                    return
                total_in, _, _, _ = agy_pricing.split_inclusive_input(
                    int(snap.get("input_tokens") or 0),
                    int(snap.get("cache_read_tokens") or 0),
                    int(snap.get("cache_write_tokens") or 0),
                )
                total_out = max(int(snap.get("output_tokens") or 0), int(snap.get("thinking_tokens") or 0))
                total_tokens = total_in + total_out
                model_calls = max(0, int(snap.get("model_calls") or 0))
                if total_tokens <= 0 and model_calls <= 0:
                    return
                if total_tokens < best_snapshot_key[0] or model_calls < best_snapshot_key[1]:
                    return
                cost = round(max(0.0, float(snap.get("estimated_cost_usd") or 0.0)), 6)
                slice_count = len(snap.get("_usage_slices") or ())
                sig = (total_tokens, model_calls, cost, slice_count)
                if sig == last_snapshot_sig:
                    return
                best_snapshot_key = (total_tokens, model_calls)
                last_snapshot_sig = sig
                try:
                    on_usage_snapshot(snap)
                except Exception:
                    log.debug("Failed persisting Agy usage snapshot for run %s", run_id, exc_info=True)

            timed_out = False
            timeout_diag = ""
            disk_settled_in_loop1 = False
            upstream_cancelled = False
            disconnected_during_hold = False
            disconnect_error_msg: str | None = None
            handoff_to_background = False
            disk_child_working = False
            subagent_summary: SubagentDiskSummary | None = None
            wall_mono_gap = time.time() - time.monotonic()
            last_disk_poll = time.monotonic()
            last_post_settle_probe = -1e9
            last_heartbeat = turn.last_progress_at
            live_cmd_monitor = _LiveCommandMonitor(self)
            snap_wake_cap = max(0.02, float(_rt().USAGE_SNAPSHOT_INTERVAL)) if on_usage_snapshot is not None else 1.0
            while True:
                req_id, ev, box, cur_seq = turn.current_prompt_state()
                assert req_id is not None and ev is not None
                while not ev.is_set():
                    if turn.cancelled or self._abort_event.is_set() or self._disconnected_event.is_set():
                        if self._disconnected_event.is_set() and not ev.is_set() and "error" not in box:
                            box["error"] = {"message": "Agy ACP 连接已关闭"}
                        break
                    _, _, _, latest_seq = turn.current_prompt_state()
                    if latest_seq != cur_seq:
                        break
                    turn.wake_event.clear()
                    if ev.is_set() or turn.cancelled or self._abort_event.is_set() or self._disconnected_event.is_set():
                        if self._disconnected_event.is_set() and not ev.is_set() and "error" not in box:
                            box["error"] = {"message": "Agy ACP 连接已关闭"}
                        break
                    _, _, _, latest_seq = turn.current_prompt_state()
                    if latest_seq != cur_seq:
                        break
                    now_mono = time.monotonic()
                    _emit_usage_snapshot_if_due(now_mono)
                    # Pause inactivity countdown while waiting for user approval / question input.
                    if turn.approvals.has_pending():
                        turn.pause_inactivity()
                        turn.wake_event.wait(min(1.0, INACTIVITY_SLICE, snap_wake_cap))
                        wall_mono_gap = time.time() - time.monotonic()
                        continue
                    now_wall = time.time()
                    cur_gap = now_wall - now_mono
                    if abs(cur_gap - wall_mono_gap) > HOST_SLEEP_TOLERANCE:
                        turn.pause_inactivity()
                        with turn.event_lock:
                            turn.normalizer.clear_llm_wait()
                    wall_mono_gap = cur_gap
                    if (
                        now_mono - last_disk_poll >= _rt().DISK_PROGRESS_POLL_INTERVAL
                        or turn.normalizer.wire_task_event_seq > last_wire_event_seq
                    ):
                        _sync_wire_to_disk()
                        disk_state = disk_tracker.poll()
                        _sync_disk_timer_clear(disk_state)
                        last_disk_poll = now_mono
                        if disk_state.progressed:
                            turn.touch_progress()
                            turn.last_activity = now_mono
                            _close_non_sticky_wait_heartbeat_on_progress(turn)
                            usage_dirty = True
                        subagent_summary = _current_subagent_summary(disk_state)
                        disk_child_working = _has_working_detached_children(disk_state, subagent_summary)
                    has_bg_wait = (
                        turn.inactivity_paused()
                        or disk_state.has_running_tasks
                        or disk_child_working
                        or turn.normalizer.has_active_scheduled_wait(now_mono)
                    )
                    if has_bg_wait:
                        turn.last_activity = now_mono
                        has_cmd_wait = (
                            disk_state.has_running_command_tasks
                            or turn.normalizer.has_active_command_tools()
                        )
                        live_cmd_probe, live_command_alive = live_cmd_monitor.check(
                            now_mono,
                            has_cmd_wait=has_cmd_wait,
                            turn=turn,
                        )
                        silent_tool = now_mono - turn.last_progress_at
                        wait_budget = _compute_background_timeout(
                            _rt().ACTIVE_TOOL_SILENT_TIMEOUT,
                            turn,
                            disk_state,
                            now_mono,
                            live_command_alive=live_command_alive,
                        )
                        if silent_tool > wait_budget and has_cmd_wait and not live_command_alive:
                            live_cmd_probe, live_command_alive = live_cmd_monitor.check(
                                now_mono,
                                has_cmd_wait=True,
                                turn=turn,
                                force=True,
                            )
                            silent_tool = now_mono - turn.last_progress_at
                            wait_budget = _compute_background_timeout(
                                _rt().ACTIVE_TOOL_SILENT_TIMEOUT,
                                turn,
                                disk_state,
                                now_mono,
                                live_command_alive=live_command_alive,
                            )
                        if silent_tool > wait_budget:
                            timed_out = True
                            timeout_diag = (
                                f"kind=bg_wait silent={silent_tool:.1f}s budget={wait_budget:.1f}s "
                                f"inactivity_paused={turn.inactivity_paused()} "
                                f"disk_tasks={disk_state.running_task_count} "
                                f"disk_cmd_tasks={disk_state.has_running_command_tasks} "
                                f"has_cmd_wait={has_cmd_wait} "
                                f"live_cmd_children={live_cmd_probe} "
                                f"child_working={disk_child_working} "
                                f"wait_rem={disk_state.wait_remaining_seconds}"
                            )
                            self._dirty = True
                            turn.cancel_pending(force=True)
                            break
                        last_heartbeat = _emit_wait_heartbeat_if_due(
                            turn,
                            disk_state,
                            now_mono,
                            last_heartbeat,
                            subagent_summary=subagent_summary,
                            live_command_alive=live_command_alive,
                        )
                        remaining = wait_budget - silent_tool
                        wake_step = _wait_heartbeat_wake_step(turn, disk_state, now_mono)
                        turn.wake_event.wait(
                            min(1.0, _rt().DISK_PROGRESS_POLL_INTERVAL, snap_wake_cap, wake_step, max(0.02, remaining))
                        )
                        continue
                    live_cmd_monitor.check(now_mono, has_cmd_wait=False, turn=turn)
                    _close_wait_heartbeat_if_active(turn)
                    allow_loop1_disk_settle = not _supports_native_subagent_prompt_hold(self.init_result, self.version)
                    if allow_loop1_disk_settle and disk_state.terminal_reply_observed and turn.current_approval() is None:
                        quiet_since_last = now_mono - max(turn.last_acp_activity, turn.last_progress_at)
                        if (
                            quiet_since_last >= _rt().LOOP1_DISK_SETTLE_GRACE
                            and (now_mono - last_post_settle_probe) >= _rt().DISK_PROGRESS_POLL_INTERVAL
                        ):
                            with turn._perm_lock:
                                has_open_req = turn.approvals.has_pending() or turn._open_incoming_requests > 0
                            has_reply_text = bool(turn.normalizer.final_answer.strip() or turn.normalizer.answer_chunks)
                            if (
                                not has_open_req
                                and has_reply_text
                                and not turn.normalizer.has_active_tools()
                                and not turn.normalizer.has_active_compaction()
                                and not turn.normalizer.has_active_scheduled_wait(now_mono)
                            ):
                                last_post_settle_probe = now_mono
                                disk_child_working, disk_pending_reply, fresh_disk, subagent_summary = _disk_post_settle_state(
                                    propagate_loop1_progress=True,
                                    now_mono=now_mono,
                                )
                                disk_state = fresh_disk
                                if (
                                    fresh_disk.terminal_reply_observed
                                    and not fresh_disk.has_running_tasks
                                    and not disk_child_working
                                    and not disk_pending_reply
                                ):
                                    hidden_outcome = outcome_watcher.check(None)
                                    with self._rpc_lock:
                                        self._pending_rpcs.pop(req_id, None)
                                        for sup_id, _, _ in turn.superseded_prompts:
                                            self._pending_rpcs.pop(sup_id, None)
                                    self._dirty = True
                                    disk_settled_in_loop1 = True
                                    break
                    elapsed = now_mono - turn.last_activity
                    if elapsed > _rt().INACTIVITY_TIMEOUT:
                        timed_out = True
                        timeout_diag = (
                            f"kind=inactivity elapsed={elapsed:.1f}s budget={_rt().INACTIVITY_TIMEOUT:.1f}s "
                            f"silent_progress={now_mono - turn.last_progress_at:.1f}s "
                            f"disk_tasks={disk_state.running_task_count}"
                        )
                        self._dirty = True
                        turn.cancel_pending(force=True)
                        break
                    remaining = _rt().INACTIVITY_TIMEOUT - elapsed
                    wait_cap = min(1.0, _rt().DISK_PROGRESS_POLL_INTERVAL, snap_wake_cap, max(0.05, remaining))
                    if disk_state.terminal_reply_observed:
                        quiet_since_last = now_mono - max(turn.last_acp_activity, turn.last_progress_at)
                        if quiet_since_last < _rt().LOOP1_DISK_SETTLE_GRACE:
                            wait_cap = min(wait_cap, max(0.02, _rt().LOOP1_DISK_SETTLE_GRACE - quiet_since_last))
                    turn.wake_event.wait(wait_cap)

                if disk_settled_in_loop1:
                    break

                _, _, _, latest_seq = turn.current_prompt_state()
                if not timed_out and not turn.cancelled and not self._abort_event.is_set() and latest_seq != cur_seq:
                    disk_tracker.reset_terminal_reply()
                    outcome_watcher.prepare(reset_turn=False)
                    continue

                if timed_out or turn.cancelled or self._abort_event.is_set() or "error" in box:
                    break

                hidden_outcome = outcome_watcher.check(box.get("result"))
                if hidden_outcome is not None:
                    resume_with = hidden_outcome.get("resume_with")
                    init_info = self.init_result.get("agentInfo") if isinstance(self.init_result, dict) else None
                    probe_init = (
                        self.init_result
                        if isinstance(init_info, dict) and isinstance(init_info.get("version"), str) and init_info.get("version")
                        else {"agentInfo": {"version": self.version}}
                    )
                    if resume_with and not outcome_resumed and supports_prompt_steering(probe_init):
                        outcome_resumed = True
                        hidden_outcome = None
                        msg = "遇到上游瞬态 404，已自动发送 continue 恢复执行"
                        notices.append(msg)
                        _rt()._append_log(f"transient 404 recovery steer: {acp_sid}")
                        evt = turn.normalizer.emit_notice("runtime_notice", msg)
                        with turn.event_lock:
                            turn.on_event(evt)
                        disk_tracker.reset_terminal_reply()
                        outcome_watcher.prepare(reset_turn=False)
                        self._dispatch_prompt(turn, acp_sid, [{"type": "text", "text": str(resume_with)}])
                        continue
                    break

                prompt_result = box.get("result")
                if (
                    isinstance(prompt_result, dict)
                    and str(prompt_result.get("stopReason") or "").strip().lower() == "cancelled"
                ):
                    upstream_cancelled = True
                    _rt()._append_log(
                        f"prompt settled with upstream stopReason=cancelled session={self.session_id} "
                        f"acp_sid={acp_sid} run_id={run_id} had_denied={turn.had_denied_approval} "
                        f"had_timeout={turn.had_timed_out_approval}"
                    )
                    break

                disk_child_working, disk_pending_reply, disk_state, subagent_summary = _disk_post_settle_state()
                has_disk_bg = disk_child_working or disk_state.has_running_tasks
                handoff_to_background = False
                if turn.has_post_settle_work() or has_disk_bg or disk_pending_reply:
                    turn.normalizer.prompt_settled = True
                    disk_tracker.mark_prompt_settled()
                    with turn.event_lock:
                        turn.normalizer.clear_llm_wait()
                    if disk_pending_reply:
                        turn.normalizer.reply_open = True
                    settled_seq = cur_seq
                    settled_acp_activity = turn.last_acp_activity
                    else_entered_at: float | None = None
                    else_acp_activity = turn.last_acp_activity
                    turn.touch_progress()
                    last_disk_check = time.monotonic()
                    steered_during_hold = False
                    disconnected_during_hold = False
                    bg_handoff_since: float | None = None
                    in_bg_hold = False
                    while (
                        not turn.cancelled
                        and not self._abort_event.is_set()
                        and not self._closed
                        and not self._disconnected_event.is_set()
                    ):
                        _, _, _, seq_now = turn.current_prompt_state()
                        if seq_now > settled_seq:
                            turn.normalizer.prompt_settled = False
                            disk_tracker.mark_prompt_unsettled()
                            steered_during_hold = True
                            break
                        now_wall = time.time()
                        now_mono = time.monotonic()
                        cur_gap = now_wall - now_mono
                        if abs(cur_gap - wall_mono_gap) > HOST_SLEEP_TOLERANCE:
                            turn.touch()
                            with turn.event_lock:
                                turn.normalizer.clear_llm_wait()
                        wall_mono_gap = cur_gap

                        disk_progressed = False
                        silent_disk = max(0.0, now_mono - max(turn.last_progress_at, turn.last_acp_activity))
                        disk_check_interval = 0.4 if silent_disk < 5.0 else (1.0 if silent_disk < 30.0 else 2.0)
                        if (
                            now_mono - last_disk_check >= disk_check_interval
                            or turn.normalizer.wire_task_event_seq > last_wire_event_seq
                        ):
                            disk_child_working, disk_pending_reply, disk_state, subagent_summary = _disk_post_settle_state()
                            if disk_pending_reply:
                                turn.normalizer.reply_open = True
                            disk_progressed = disk_state.progressed
                            last_disk_check = now_mono
                        if turn.last_acp_activity > settled_acp_activity:
                            settled_acp_activity = turn.last_acp_activity
                            has_non_sched_bg = (
                                disk_child_working
                                or disk_state.has_running_command_tasks
                                or turn.normalizer.has_outliving_non_schedule_work()
                            )
                            with turn.event_lock:
                                turn.normalizer.clear_scheduled_waits_after_prompt_wake(
                                    only_cancel_on_wake=has_non_sched_bg
                                )
                            if disk_tracker.clear_timers_after_prompt_wake(
                                only_cancel_on_wake=has_non_sched_bg
                            ):
                                disk_child_working, disk_pending_reply, disk_state, subagent_summary = _disk_post_settle_state()
                                last_disk_check = now_mono
                        _emit_usage_snapshot_if_due(now_mono)

                        with turn._perm_lock:
                            has_open_req = turn.approvals.has_pending() or turn._open_incoming_requests > 0
                        in_bg_hold = (
                            turn.normalizer.has_outliving_background_work(now_mono)
                            or turn.normalizer.has_active_compaction()
                            or disk_child_working
                            or disk_state.has_running_tasks
                        )
                        if disk_progressed:
                            if (
                                in_bg_hold
                                or disk_pending_reply
                                or (disk_state.root_transcript_progressed and not disk_state.terminal_reply_observed)
                            ):
                                turn.touch_progress()
                                _close_non_sticky_wait_heartbeat_on_progress(turn)
                            usage_dirty = True

                        if has_open_req:
                            else_entered_at = None
                            bg_handoff_since = None
                            turn.touch_progress()
                            wait_for = 0.25
                        elif in_bg_hold:
                            else_entered_at = None
                            has_cmd_wait = (
                                disk_state.has_running_command_tasks
                                or turn.normalizer.has_active_command_tools()
                            )
                            live_cmd_probe, live_command_alive = live_cmd_monitor.check(
                                now_mono,
                                has_cmd_wait=has_cmd_wait,
                                turn=turn,
                            )
                            silent = now_mono - turn.last_progress_at
                            hold_budget = _compute_background_timeout(
                                _rt().POST_SETTLE_COMMAND_HOLD_TIMEOUT,
                                turn,
                                disk_state,
                                now_mono,
                                live_command_alive=live_command_alive,
                            )
                            if silent >= hold_budget and has_cmd_wait and not live_command_alive:
                                live_cmd_probe, live_command_alive = live_cmd_monitor.check(
                                    now_mono,
                                    has_cmd_wait=True,
                                    turn=turn,
                                    force=True,
                                )
                                silent = now_mono - turn.last_progress_at
                                hold_budget = _compute_background_timeout(
                                    _rt().POST_SETTLE_COMMAND_HOLD_TIMEOUT,
                                    turn,
                                    disk_state,
                                    now_mono,
                                    live_command_alive=live_command_alive,
                                )
                            if silent >= hold_budget:
                                _rt()._append_log(
                                    f"post-settle hold budget reached session={self.session_id} acp_sid={acp_sid} "
                                    f"run_id={run_id} silent={silent:.1f}s budget={hold_budget:.1f}s "
                                    f"disk_tasks={disk_state.running_task_count} "
                                    f"disk_cmd_tasks={disk_state.has_running_command_tasks} "
                                    f"has_cmd_wait={has_cmd_wait} "
                                    f"live_cmd_children={live_cmd_probe} "
                                    f"child_working={disk_child_working}"
                                )
                                timed_out = True
                                timeout_diag = f"kind=post_settle_hold silent={silent:.1f}s budget={hold_budget:.1f}s"
                                self._dirty = True
                                notices.append("后台任务或子代理等待超时，已结束本轮等待")
                                break
                            can_handoff_bg = (
                                self._on_async_wakeup is not None
                                and _rt().POST_SETTLE_INLINE_SUBAGENT_GRACE > 0
                                and disk_child_working
                                and not self.approvals.has_pending()
                                and (subagent_summary is None or subagent_summary.state != "blocked")
                                and not turn.normalizer.has_active_tools()
                                and not turn.normalizer.has_active_compaction()
                                and not disk_pending_reply
                                and (now_mono - turn.last_acp_activity) >= _rt().POST_SETTLE_DEBOUNCE
                            )
                            if can_handoff_bg:
                                if bg_handoff_since is None:
                                    bg_handoff_since = now_mono
                                if (now_mono - bg_handoff_since) >= _rt().POST_SETTLE_INLINE_SUBAGENT_GRACE:
                                    handoff_to_background = True
                                    _close_wait_heartbeat_if_active(turn)
                                    break
                            else:
                                bg_handoff_since = None
                            last_heartbeat = _emit_wait_heartbeat_if_due(
                                turn,
                                disk_state,
                                now_mono,
                                last_heartbeat,
                                subagent_summary=subagent_summary,
                                live_command_alive=live_command_alive,
                            )
                            wake_step = _wait_heartbeat_wake_step(turn, disk_state, now_mono)
                            wait_for = min(0.25, wake_step, max(0.02, hold_budget - silent))
                            if can_handoff_bg and bg_handoff_since is not None:
                                handoff_rem = _rt().POST_SETTLE_INLINE_SUBAGENT_GRACE - (now_mono - bg_handoff_since)
                                wait_for = min(wait_for, max(0.02, handoff_rem))
                        else:
                            live_cmd_monitor.check(now_mono, has_cmd_wait=False, turn=turn)
                            bg_handoff_since = None
                            _close_wait_heartbeat_if_active(turn)
                            if disk_state.terminal_reply_observed and not disk_pending_reply:
                                with turn.event_lock:
                                    turn.normalizer.reply_open = False
                            if else_entered_at is None or turn.last_acp_activity > else_acp_activity:
                                else_entered_at = now_mono
                                else_acp_activity = turn.last_acp_activity
                            debounce = (
                                _rt().POST_SETTLE_REPLY_QUIET_LIMIT
                                if turn.normalizer.reply_open
                                else _rt().POST_SETTLE_DEBOUNCE
                            )
                            quiet = now_mono - turn.last_progress_at
                            else_elapsed = now_mono - else_entered_at
                            if quiet >= debounce or else_elapsed >= _rt().POST_SETTLE_REPLY_QUIET_LIMIT:
                                break
                            wait_for = min(
                                0.25,
                                max(0.05, debounce - quiet),
                                max(0.05, _rt().POST_SETTLE_REPLY_QUIET_LIMIT - else_elapsed),
                            )

                        turn.wake_event.clear()
                        _, _, _, seq_now = turn.current_prompt_state()
                        if seq_now > settled_seq:
                            turn.normalizer.prompt_settled = False
                            disk_tracker.mark_prompt_unsettled()
                            steered_during_hold = True
                            break
                        if turn.cancelled or self._abort_event.is_set() or self._closed:
                            break
                        if self._disconnected_event.is_set():
                            disconnected_during_hold = True
                            break
                        turn.wake_event.wait(wait_for)

                    if self._disconnected_event.is_set() and not turn.cancelled:
                        disconnected_during_hold = True
                    if disconnected_during_hold:
                        self._dirty = True
                        _rt()._append_log(
                            f"post-settle hold aborted on acp disconnect session={self.session_id} "
                            f"acp_sid={acp_sid} in_bg_hold={in_bg_hold} child_working={disk_child_working}"
                        )
                        disconnect_error_msg = (
                            "Agy 后台进程在等待子代理或后台任务期间断开连接"
                            if (in_bg_hold or disk_child_working)
                            else "Agy 后台进程在等待回复期间断开连接"
                        )
                        notices.append(disconnect_error_msg)
                    if steered_during_hold:
                        disk_tracker.reset_terminal_reply()
                        outcome_watcher.prepare(reset_turn=False)
                        continue

                if (
                    not timed_out
                    and not turn.cancelled
                    and not self._abort_event.is_set()
                    and not self._closed
                    and not self._disconnected_event.is_set()
                    and not self._dirty
                    and not handoff_to_background
                    and "error" not in box
                    and hidden_outcome is None
                ):
                    self._maybe_backfill_disk_answer(
                        turn,
                        disk_tracker,
                        acp_sid,
                        is_compact=turn.is_compact_prompt,
                    )
                    needs_blank_recovery = (
                        not turn.is_compact_prompt
                        and not turn.normalizer.has_permission_denied
                        and not turn.had_denied_approval
                        and turn.normalizer.has_blank_reply_signal
                        and not turn.approvals.has_pending()
                    )
                    if needs_blank_recovery:
                        if not blank_reply_recovered:
                            blank_reply_recovered = True
                            _rt()._append_log(
                                f"blank final answer detected; auto-steering once session={self.session_id} acp_sid={acp_sid}"
                            )
                            with turn.event_lock:
                                cleanup_evts: list[dict[str, Any]] = []
                                turn.normalizer.discard_blank_reply(cleanup_evts)
                                for evt in cleanup_evts:
                                    turn.on_event(evt)
                                turn.on_event(
                                    turn.normalizer.emit_notice(
                                        "runtime_notice",
                                        "检测到本轮仅输出空白正文，正在自动请求模型补全结论…",
                                    )
                                )
                            disk_tracker.reset_terminal_reply()
                            outcome_watcher.prepare(reset_turn=False)
                            self._dispatch_prompt(
                                turn,
                                acp_sid,
                                [{"type": "text", "text": BLANK_REPLY_RECOVERY_PROMPT}],
                            )
                            continue
                        with turn.event_lock:
                            cleanup_evts = []
                            turn.normalizer.discard_blank_reply(cleanup_evts)
                            for evt in cleanup_evts:
                                turn.on_event(evt)
                        notices.append(BLANK_REPLY_UNRESOLVED_NOTICE)
                        _rt()._append_log(
                            f"blank final answer persisted after auto-steer session={self.session_id} acp_sid={acp_sid}"
                        )
                break

            def _finalize_usage(*, has_prompt_result_usage: bool) -> dict[str, Any]:
                return collect_usage_from_watcher(
                    outcome_watcher,
                    effective_model=effective_model,
                    requested_effort=effective_effort,
                    base_usage=turn.normalizer.usage,
                    has_prompt_result_usage=has_prompt_result_usage,
                    normalizer_generation_ms=turn.normalizer.generation_ms,
                    normalizer_avg_ttft_ms=turn.normalizer.avg_ttft_ms,
                    normalizer_ttft_samples=len(turn.normalizer.ttft_samples_ms),
                    orchestrator_planner=eff_planner,
                    orchestrator_executor=eff_executor,
                )

            req_id, ev, box, _ = turn.current_prompt_state()
            assert req_id is not None and ev is not None

            if timed_out:
                _rt()._append_log(
                    f"turn timeout session={self.session_id} acp_sid={acp_sid} run_id={run_id} "
                    f"{timeout_diag or 'kind=unknown'}"
                )
                with self._rpc_lock:
                    self._pending_rpcs.pop(req_id, None)
                    for sup_id, _, _ in turn.superseded_prompts:
                        self._pending_rpcs.pop(sup_id, None)
                with turn.event_lock:
                    for evt in turn.normalizer.finish_turn():
                        turn.on_event(evt)
                timeout_usage = _finalize_usage(has_prompt_result_usage=False)
                self._retire(force=True)
                return {
                    "status": "timeout",
                    "conversation_id": acp_sid,
                    "answer": turn.normalizer.final_answer or None,
                    "progress_messages": list(turn.normalizer.progress_messages),
                    "error": (
                        "上下文压缩等待超时，已重置后台进程，可重新发起压缩或继续对话"
                        if turn.is_compact_prompt
                        else "Agy 任务响应超时，已重置后台进程，可继续发送消息续接上下文"
                    ),
                    "effective_model": effective_model,
                    "fallback_notice": "；".join(notices) if notices else None,
                    "usage": timeout_usage,
                }

            if turn.cancelled and not ev.is_set():
                if not turn.force_cancelled and not self._abort_event.is_set():
                    cancel_grace = (
                        CANCEL_SUBAGENT_GRACE_TIMEOUT
                        if ((subagent_summary is not None and subagent_summary.has_live) or disk_child_working)
                        else _rt().CANCEL_GRACE_TIMEOUT
                    )
                    grace_deadline = time.monotonic() + cancel_grace
                    while not ev.is_set() and not turn.force_cancelled and not self._abort_event.is_set():
                        rem = grace_deadline - time.monotonic()
                        if rem <= 0:
                            break
                        turn.wake_event.clear()
                        if ev.is_set() or turn.force_cancelled or self._abort_event.is_set():
                            break
                        turn.wake_event.wait(min(0.25, rem))
                if not ev.is_set():
                    with self._rpc_lock:
                        self._pending_rpcs.pop(req_id, None)
                        for sup_id, _, _ in turn.superseded_prompts:
                            self._pending_rpcs.pop(sup_id, None)
                    self._dirty = True

            if disk_settled_in_loop1 and not timed_out and not turn.cancelled and "error" not in box and hidden_outcome is None:
                self._maybe_backfill_disk_answer(
                    turn,
                    disk_tracker,
                    acp_sid,
                    is_compact=turn.is_compact_prompt,
                )

            with turn.event_lock:
                for evt in turn.normalizer.finish_turn():
                    turn.on_event(evt)

            with turn.prompt_lock:
                superseded_boxes = [b for _, e, b in turn.superseded_prompts if e.is_set()]
            has_prompt_result_usage = False
            if superseded_boxes:
                prompt_usage: dict[str, int] = {}
                for sb in superseded_boxes:
                    _merge_prompt_usage(prompt_usage, sb.get("result"))
                if ev.is_set() and "result" in box:
                    _merge_prompt_usage(prompt_usage, box.get("result"))
                if prompt_usage:
                    turn.normalizer.usage = prompt_usage
                    has_prompt_result_usage = True
            elif ev.is_set():
                prompt_usage = normalize_usage_payload(box.get("result"))
                if prompt_usage:
                    turn.normalizer.usage = prompt_usage
                    has_prompt_result_usage = True

            answer = turn.normalizer.final_answer
            progress_messages = list(turn.normalizer.progress_messages)
            usage = _finalize_usage(has_prompt_result_usage=has_prompt_result_usage)
            notice_text = "；".join(notices) if notices else None
            if turn.cancelled or upstream_cancelled:
                if upstream_cancelled and not turn.cancelled:
                    cancel_notice = (
                        "审批等待超时未响应，Agy 已中止本轮执行"
                        if turn.had_timed_out_approval
                        else "Agy 上游返回 cancelled，本轮执行已中止"
                    )
                    notice_text = f"{notice_text}；{cancel_notice}" if notice_text else cancel_notice
                return {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "effective_model": effective_model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                }
            if "error" in box:
                err = box["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                msg_text = str(msg)
                if is_rate_limit_error_text(msg_text):
                    return {
                        "status": "rate_limited",
                        "conversation_id": acp_sid,
                        "answer": answer or None,
                        "progress_messages": progress_messages,
                        "error": msg_text,
                        "reset_seconds": parse_reset_seconds(msg_text),
                        "effective_model": effective_model,
                        "fallback_notice": notice_text,
                        "usage": usage,
                    }
                is_auth_err = is_auth_error_text(msg_text) or "401" in msg_text or "invalid_grant" in msg_text.lower()
                if is_auth_err:
                    self._dirty = True
                    try:
                        agy_profile.sync_workspace_credentials_to_vault(self.profile_id)
                    except Exception:
                        pass
                    post_tok_fp = agy_usage.workspace_token_fingerprint()
                    transient_refreshed = bool(pre_tok_fp and post_tok_fp and post_tok_fp != pre_tok_fp)
                    refresh_outcome = "ok" if transient_refreshed else agy_usage.refresh_profile_token(self.profile_id)
                    if refresh_outcome == "ok":
                        agy_profile.record_auth_state(self.profile_id, "authenticated")
                        return {
                            "status": "cli_error",
                            "conversation_id": acp_sid,
                            "answer": answer or None,
                            "progress_messages": progress_messages,
                            "error": "登录凭据跨 1 小时自动续期时遇到瞬态 401，已自动刷新凭据并重置进程，请直接重试（上下文已保留）。",
                            "auth_transient": True,
                            "effective_model": effective_model,
                            "fallback_notice": notice_text,
                            "usage": usage,
                        }
                    if refresh_outcome == "login_required":
                        agy_profile.record_auth_state(self.profile_id, "login_required")
                poisoned = classify_poisoned_thread_error(msg_text)
                if poisoned is not None:
                    self._dirty = True
                    return {
                        "status": poisoned["status"],
                        "conversation_id": acp_sid,
                        "answer": answer or None,
                        "progress_messages": progress_messages,
                        "error": poisoned["error"],
                        "error_code": poisoned["code"],
                        "thread_broken": True,
                        "effective_model": effective_model,
                        "fallback_notice": notice_text,
                        "usage": usage,
                    }
                return {
                    "status": "cli_error",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": msg_text,
                    "effective_model": effective_model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                }
            if hidden_outcome is not None:
                if hidden_outcome.get("thread_broken") or hidden_outcome.get("status") == "rate_limited":
                    self._dirty = True
                return {
                    "status": hidden_outcome["status"],
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": hidden_outcome.get("error"),
                    "error_code": hidden_outcome.get("code"),
                    "thread_broken": bool(hidden_outcome.get("thread_broken")),
                    "reset_seconds": hidden_outcome.get("reset_seconds"),
                    "effective_model": effective_model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                }
            if disconnected_during_hold:
                return {
                    "status": "cli_error",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": disconnect_error_msg or "Agy 后台进程意外断开连接",
                    "effective_model": effective_model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                    "handoff_to_background": False,
                }
            if handoff_to_background and not self._dirty and not self._disconnected_event.is_set():
                pending_watch_ctx = {
                    "model": effective_model,
                    "effort": effort,
                    "mode": mode,
                    "permission_mode": permission_mode,
                    "allowed_roots": list(allowed_roots),
                    "profile_id": self.profile_id,
                    "orchestrator_planner": eff_planner,
                    "orchestrator_executor": eff_executor,
                    "acp_session_id": acp_sid,
                    "handoff_cursor": outcome_watcher.export_handoff_cursor(),
                }
            final_subagent_state = (
                subagent_summary.state
                if subagent_summary is not None
                else ("working" if pending_watch_ctx is not None else None)
            )
            _emit_compact_phase("done", "上下文压缩完成", state="DONE")
            return {
                "status": "success",
                "conversation_id": acp_sid,
                "answer": answer,
                "progress_messages": progress_messages,
                "effective_model": effective_model,
                "fallback_notice": notice_text,
                "usage": usage,
                "handoff_to_background": bool(pending_watch_ctx is not None),
                "subagent_state": final_subagent_state,
            }
        finally:
            with self._watch_lock:
                self.active_turn = None
                if (
                    pending_watch_ctx is not None
                    and not turn.cancelled
                    and not self._abort_event.is_set()
                    and not self._dirty
                    and not self._closed
                    and not self._disconnected_event.is_set()
                ):
                    self._watch_state = "handoff_pending" if defer_watch_arm else "watching"
                    self._watch_context = pending_watch_ctx
                    self._watch_buffer.clear()
                    self._watch_entered_at = time.monotonic()
                    self._last_watch_reported_state = final_subagent_state
                    self._watch_attach_event.clear()
                    _rt()._append_log(
                        f"enter background watch ({self._watch_state}) session={self.session_id} acp_sid={acp_sid}"
                    )
            turn.done_event.set()
            self.last_used = time.monotonic()
            cancelled_or_aborted = turn.cancelled or self._abort_event.is_set()
            if cancelled_or_aborted:
                profile_id = self.profile_id

                def _sync_creds_bg() -> None:
                    try:
                        agy_profile.sync_workspace_credentials_to_vault(profile_id)
                    except Exception:
                        log.debug("Failed syncing workspace credentials after cancelled turn", exc_info=True)

                threading.Thread(target=_sync_creds_bg, name="agy-cred-sync", daemon=True).start()
            else:
                try:
                    agy_profile.sync_workspace_credentials_to_vault(self.profile_id)
                except Exception:
                    log.debug("Failed syncing workspace credentials after turn", exc_info=True)
            if self._dirty or self._abort_event.is_set():
                self._retire(force=True)

    def run_continuation_turn(
        self,
        *,
        run_id: str,
        model: str,
        effort: str,
        mode: str,
        permission_mode: str,
        allowed_roots: list[Path],
        on_event: Callable[[dict[str, Any]], None],
        handoff_cursor: dict[str, Any] | None = None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
        on_turn_prepared: Callable[[dict[str, Any]], None] | None = None,
        on_usage_snapshot: Callable[[dict[str, Any]], None] | None = None,
        defer_watch_arm: bool = False,
    ) -> dict[str, Any]:
        """Attach to an async subagent wakeup stream on a live worker without sending `session/prompt`."""
        acp_sid = self.acp_session_id or ""
        permission_mode = default_permission_mode(mode, permission_mode)
        self._policy_mode = mode
        self._policy_permission_mode = permission_mode
        self._policy_allowed_roots = list(allowed_roots)
        turn = _ActiveTurn(
            run_id=run_id,
            mode=mode,
            permission_mode=permission_mode,
            workspace=self.workspace,
            allowed_roots=allowed_roots,
            on_event=on_event,
            approvals=self.approvals,
        )
        turn.normalizer.prompt_settled = True
        turn.normalizer.reply_open = True
        # Continuation turns attach directly to an already-active ACP session, so steer_turn()
        # and soft cancel_turn() must be enabled immediately.
        turn.prompt_queued.set()
        buffered: list[dict[str, Any]] = []
        with self._watch_lock:
            if not self.is_alive() or self.active_turn is not None or self._closed or self._abort_event.is_set():
                self._watch_state = "none"
                self._watch_buffer.clear()
                self._watch_context = None
                self._watch_attach_event.set()
                return {
                    "status": "cancelled",
                    "conversation_id": acp_sid or None,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": model,
                    "fallback_notice": None,
                    "usage": {},
                    "handoff_to_background": False,
                }
            self.active_turn = turn
            self._watch_state = "none"
            buffered = list(self._watch_buffer)
            self._watch_buffer.clear()
            self._watch_context = None
            self._watch_attach_event.set()

        pending_watch_ctx: dict[str, Any] | None = None
        final_subagent_state: str | None = None
        notices: list[str] = []
        is_orch_model = agy_models.is_orchestrator_model(model)
        eff_planner = orchestrator_planner if is_orch_model else None
        eff_executor = orchestrator_executor if is_orch_model else None
        pre_tok_fp = agy_usage.workspace_token_fingerprint()
        try:
            app_data_dir = agy_profile.workspace_app_data_dir()
            outcome_watcher = (
                PromptOutcomeWatcher.from_cursor(app_data_dir, handoff_cursor)
                if isinstance(handoff_cursor, dict)
                else None
            )
            if outcome_watcher is None:
                outcome_watcher = PromptOutcomeWatcher(app_data_dir, acp_sid)
                outcome_watcher.prepare()
            if on_turn_prepared is not None:
                try:
                    prepared_cursor = outcome_watcher.export_cursor()
                    prepared_cursor["effective_model"] = model
                    prepared_cursor["effort"] = effort
                    if eff_planner is not None:
                        prepared_cursor["orchestrator_planner"] = eff_planner
                    if eff_executor is not None:
                        prepared_cursor["orchestrator_executor"] = eff_executor
                    on_turn_prepared(prepared_cursor)
                except Exception:
                    log.debug("Failed persisting continuation cursor for run %s", run_id, exc_info=True)

            disk_tracker = DiskTaskActivityTracker(app_data_dir, acp_sid)
            disk_tracker.prepare()
            disk_tracker.mark_prompt_settled()
            last_timer_clear_seq = 0
            last_wire_event_seq = 0

            def _sync_wire_to_disk() -> bool:
                nonlocal last_wire_event_seq
                with turn.event_lock:
                    next_seq, wire_events = turn.normalizer.drain_wire_task_events(last_wire_event_seq)
                if not wire_events:
                    return False
                last_wire_event_seq = next_seq
                return disk_tracker.reconcile_wire_events(wire_events)

            def _sync_disk_timer_clear(d_state: DiskActivitySnapshot) -> None:
                nonlocal last_timer_clear_seq
                if d_state.timer_clear_seq > last_timer_clear_seq:
                    last_timer_clear_seq = d_state.timer_clear_seq
                    with turn.event_lock:
                        turn.normalizer.clear_scheduled_waits(kind="schedule")

            def _current_subagent_summary(d_state: DiskActivitySnapshot) -> SubagentDiskSummary | None:
                _, send_recipients = turn.normalizer.collect_send_message_calls()
                extra_awake = set(d_state.awakened_subagents)
                for cid in send_recipients:
                    if cid not in d_state.turn_reported_subagents:
                        extra_awake.add(cid)
                summary = self.subagent_tracker.snapshot(
                    app_data_dir,
                    acp_sid,
                    force=True,
                    extra_reported_senders=d_state.reported_subagents,
                    extra_awakened_subagents=extra_awake,
                    killed_subagents=d_state.killed_subagents,
                    stop_before_step=d_state.subagent_stop_step,
                )
                return summary if summary.has_live else None

            def _has_working_detached_children(
                d_state: DiskActivitySnapshot,
                summary: SubagentDiskSummary | None = None,
            ) -> bool:
                if summary is not None and summary.has_busy:
                    return True
                sub_ids = turn.normalizer.collect_subagent_tool_ids()
                if sub_ids and read_detached_children_at_work(
                    app_data_dir,
                    acp_sid,
                    sub_ids,
                    extra_reported_senders=d_state.reported_subagents,
                    killed_subagents=d_state.killed_subagents,
                    stop_before_step=d_state.subagent_stop_step,
                ):
                    return True
                send_ids, send_recipients = turn.normalizer.collect_send_message_calls()
                return bool(
                    read_awakened_subagents_at_work(
                        app_data_dir,
                        acp_sid,
                        send_tool_call_ids=send_ids,
                        send_recipients=send_recipients,
                        disk_awakened=d_state.awakened_subagents,
                        turn_reported_senders=d_state.turn_reported_subagents,
                        killed_subagents=d_state.killed_subagents,
                    )
                )

            def _disk_state_snapshot() -> tuple[bool, bool, DiskActivitySnapshot, SubagentDiskSummary | None]:
                _sync_wire_to_disk()
                d_state = disk_tracker.poll()
                _sync_disk_timer_clear(d_state)
                summary = _current_subagent_summary(d_state)
                return (
                    _has_working_detached_children(d_state, summary),
                    has_pending_reply_on_disk(app_data_dir, acp_sid),
                    d_state,
                    summary,
                )

            for upd in buffered:
                self._deliver_update_to_turn(turn, upd)

            last_usage_snapshot_at = time.monotonic()
            last_usage_probe_at = last_usage_snapshot_at
            usage_dirty = bool(buffered)
            last_snapshot_sig: tuple[int, int, float, int] | None = None
            best_snapshot_key: tuple[int, int] = (0, 0)

            def _emit_usage_snapshot_if_due(now_mono: float) -> None:
                nonlocal last_usage_snapshot_at, last_usage_probe_at, usage_dirty
                nonlocal last_snapshot_sig, best_snapshot_key
                if (
                    on_usage_snapshot is None
                    or turn.cancelled
                    or self._abort_event.is_set()
                    or self._closed
                ):
                    return
                is_dirty = usage_dirty or (turn.last_acp_activity > last_usage_probe_at)
                req_interval = (
                    _rt().USAGE_SNAPSHOT_INTERVAL
                    if is_dirty
                    else max(_rt().USAGE_SNAPSHOT_INTERVAL, _rt().USAGE_SNAPSHOT_FALLBACK_INTERVAL)
                )
                if now_mono - last_usage_snapshot_at < req_interval:
                    return
                last_usage_probe_at = now_mono
                last_usage_snapshot_at = now_mono
                usage_dirty = False
                with turn.event_lock:
                    base_usage = dict(turn.normalizer.usage)
                    norm_gen_ms = turn.normalizer.generation_ms
                    norm_ttft_ms = turn.normalizer.avg_ttft_ms
                    norm_ttft_samples = len(turn.normalizer.ttft_samples_ms)
                try:
                    snap = collect_usage_from_watcher(
                        outcome_watcher,
                        effective_model=model,
                        requested_effort=effort,
                        base_usage=base_usage,
                        has_prompt_result_usage=False,
                        normalizer_generation_ms=norm_gen_ms,
                        normalizer_avg_ttft_ms=norm_ttft_ms,
                        normalizer_ttft_samples=norm_ttft_samples,
                        orchestrator_planner=eff_planner,
                        orchestrator_executor=eff_executor,
                    )
                except Exception:
                    return
                total_in, _, _, _ = agy_pricing.split_inclusive_input(
                    int(snap.get("input_tokens") or 0),
                    int(snap.get("cache_read_tokens") or 0),
                    int(snap.get("cache_write_tokens") or 0),
                )
                total_out = max(int(snap.get("output_tokens") or 0), int(snap.get("thinking_tokens") or 0))
                total_tokens = total_in + total_out
                model_calls = max(0, int(snap.get("model_calls") or 0))
                if total_tokens <= 0 and model_calls <= 0:
                    return
                if total_tokens < best_snapshot_key[0] or model_calls < best_snapshot_key[1]:
                    return
                cost = round(max(0.0, float(snap.get("estimated_cost_usd") or 0.0)), 6)
                slice_count = len(snap.get("_usage_slices") or ())
                sig = (total_tokens, model_calls, cost, slice_count)
                if sig == last_snapshot_sig:
                    return
                best_snapshot_key = (total_tokens, model_calls)
                last_snapshot_sig = sig
                try:
                    on_usage_snapshot(snap)
                except Exception:
                    pass

            wall_mono_gap = time.time() - time.monotonic()
            last_heartbeat = turn.last_progress_at
            live_cmd_monitor = _LiveCommandMonitor(self)
            handoff_to_background = False
            disconnected_during_hold = False
            disk_child_working, disk_pending_reply, disk_state, subagent_summary = _disk_state_snapshot()
            else_entered_at: float | None = None
            else_acp_activity = turn.last_acp_activity
            settled_acp_activity = turn.last_acp_activity
            bg_handoff_since: float | None = None
            last_disk_check = time.monotonic()
            in_bg_hold = False
            steered_req_seq = 0
            steer_timed_out = False
            upstream_cancelled = False
            last_steer_req_id: int | None = None
            last_steer_ev: threading.Event | None = None
            last_steer_box: dict[str, Any] = {}

            while (
                not turn.cancelled
                and not self._abort_event.is_set()
                and not self._closed
                and not self._disconnected_event.is_set()
            ):
                req_id, ev, box, seq_now = turn.current_prompt_state()
                if seq_now > steered_req_seq and ev is not None:
                    # User steered mid-continuation; wait for steered prompt RPC to settle with bounded inactivity guard.
                    steered_req_seq = seq_now
                    last_steer_req_id = req_id
                    last_steer_ev = ev
                    last_steer_box = box
                    turn.normalizer.prompt_settled = False
                    disk_tracker.mark_prompt_unsettled()
                    turn.touch()
                    steer_wall_gap = time.time() - time.monotonic()
                    superseded_steer = False
                    while (
                        not ev.is_set()
                        and not turn.cancelled
                        and not self._abort_event.is_set()
                        and not self._disconnected_event.is_set()
                    ):
                        _, _, _, latest_seq = turn.current_prompt_state()
                        if latest_seq != steered_req_seq:
                            superseded_steer = True
                            break
                        now_m = time.monotonic()
                        cur_g = time.time() - now_m
                        if abs(cur_g - steer_wall_gap) > HOST_SLEEP_TOLERANCE:
                            turn.touch()
                        steer_wall_gap = cur_g
                        if turn.approvals.has_pending():
                            turn.pause_inactivity()
                        elif turn.inactivity_paused():
                            silent_pause = now_m - max(turn.last_progress_at, turn.last_acp_activity)
                            if silent_pause >= _rt().ACTIVE_TOOL_SILENT_TIMEOUT:
                                steer_timed_out = True
                                _rt()._append_log(
                                    f"steer active-tool timeout session={self.session_id} acp_sid={acp_sid} "
                                    f"run_id={run_id} silent={silent_pause:.1f}s budget={_rt().ACTIVE_TOOL_SILENT_TIMEOUT:.1f}s"
                                )
                                self._dirty = True
                                notices.append("插话等待工具执行超时，已结束本轮续跑")
                                break
                            turn.pause_inactivity()
                        elif (now_m - turn.last_activity) >= _rt().INACTIVITY_TIMEOUT:
                            steer_timed_out = True
                            _rt()._append_log(
                                f"steer timeout session={self.session_id} acp_sid={acp_sid} run_id={run_id} "
                                f"elapsed={now_m - turn.last_activity:.1f}s budget={_rt().INACTIVITY_TIMEOUT:.1f}s"
                            )
                            self._dirty = True
                            notices.append("插话等待响应超时，已结束本轮续跑")
                            break
                        turn.wake_event.clear()
                        _, _, _, latest_seq = turn.current_prompt_state()
                        if (
                            ev.is_set()
                            or latest_seq != steered_req_seq
                            or turn.cancelled
                            or self._abort_event.is_set()
                            or self._disconnected_event.is_set()
                        ):
                            if latest_seq != steered_req_seq:
                                superseded_steer = True
                            break
                        turn.wake_event.wait(0.25)
                    if superseded_steer:
                        continue
                    turn.normalizer.prompt_settled = True
                    disk_tracker.mark_prompt_settled()
                    settled_acp_activity = turn.last_acp_activity
                    if (
                        ev.is_set()
                        and isinstance(last_steer_box.get("result"), dict)
                        and last_steer_box["result"].get("stopReason") == "cancelled"
                    ):
                        upstream_cancelled = True
                        break
                    if steer_timed_out or "error" in last_steer_box:
                        break
                    disk_tracker.reset_terminal_reply()
                    turn.touch_progress()
                    else_entered_at = None
                    bg_handoff_since = None
                    continue

                now_wall = time.time()
                now_mono = time.monotonic()
                cur_gap = now_wall - now_mono
                if abs(cur_gap - wall_mono_gap) > HOST_SLEEP_TOLERANCE:
                    turn.touch()
                wall_mono_gap = cur_gap

                disk_progressed = False
                silent_disk = max(0.0, now_mono - max(turn.last_progress_at, turn.last_acp_activity))
                disk_check_interval = 0.4 if silent_disk < 5.0 else (1.0 if silent_disk < 30.0 else 2.0)
                if (
                    now_mono - last_disk_check >= disk_check_interval
                    or turn.normalizer.wire_task_event_seq > last_wire_event_seq
                ):
                    disk_child_working, disk_pending_reply, disk_state, subagent_summary = _disk_state_snapshot()
                    if disk_pending_reply:
                        turn.normalizer.reply_open = True
                    disk_progressed = disk_state.progressed
                    last_disk_check = now_mono
                if turn.last_acp_activity > settled_acp_activity:
                    settled_acp_activity = turn.last_acp_activity
                    has_non_sched_bg = (
                        disk_child_working
                        or disk_state.has_running_command_tasks
                        or turn.normalizer.has_outliving_non_schedule_work()
                    )
                    with turn.event_lock:
                        turn.normalizer.clear_scheduled_waits_after_prompt_wake(
                            only_cancel_on_wake=has_non_sched_bg
                        )
                    if disk_tracker.clear_timers_after_prompt_wake(
                        only_cancel_on_wake=has_non_sched_bg
                    ):
                        disk_child_working, disk_pending_reply, disk_state, subagent_summary = _disk_state_snapshot()
                        last_disk_check = now_mono
                _emit_usage_snapshot_if_due(now_mono)

                with turn._perm_lock:
                    has_open_req = turn.approvals.has_pending() or turn._open_incoming_requests > 0
                in_bg_hold = (
                    turn.normalizer.has_outliving_background_work(now_mono)
                    or turn.normalizer.has_active_tools()
                    or turn.normalizer.has_active_compaction()
                    or disk_child_working
                    or disk_state.has_running_tasks
                )
                if disk_progressed:
                    if in_bg_hold or disk_pending_reply or (disk_state.root_transcript_progressed and not disk_state.terminal_reply_observed):
                        turn.touch_progress()
                        _close_non_sticky_wait_heartbeat_on_progress(turn)
                    usage_dirty = True

                if has_open_req:
                    else_entered_at = None
                    bg_handoff_since = None
                    turn.touch_progress()
                    wait_for = 0.25
                elif in_bg_hold:
                    else_entered_at = None
                    has_cmd_wait = (
                        disk_state.has_running_command_tasks
                        or turn.normalizer.has_active_command_tools()
                    )
                    live_cmd_probe, live_command_alive = live_cmd_monitor.check(
                        now_mono,
                        has_cmd_wait=has_cmd_wait,
                        turn=turn,
                    )
                    silent = now_mono - turn.last_progress_at
                    hold_budget = _compute_background_timeout(
                        _rt().POST_SETTLE_COMMAND_HOLD_TIMEOUT,
                        turn,
                        disk_state,
                        now_mono,
                        live_command_alive=live_command_alive,
                    )
                    if silent >= hold_budget and has_cmd_wait and not live_command_alive:
                        live_cmd_probe, live_command_alive = live_cmd_monitor.check(
                            now_mono,
                            has_cmd_wait=True,
                            turn=turn,
                            force=True,
                        )
                        silent = now_mono - turn.last_progress_at
                        hold_budget = _compute_background_timeout(
                            _rt().POST_SETTLE_COMMAND_HOLD_TIMEOUT,
                            turn,
                            disk_state,
                            now_mono,
                            live_command_alive=live_command_alive,
                        )
                    if silent >= hold_budget:
                        _rt()._append_log(
                            f"continuation hold budget reached session={self.session_id} acp_sid={acp_sid} "
                            f"run_id={run_id} silent={silent:.1f}s budget={hold_budget:.1f}s "
                            f"disk_tasks={disk_state.running_task_count} "
                            f"disk_cmd_tasks={disk_state.has_running_command_tasks} "
                            f"has_cmd_wait={has_cmd_wait} "
                            f"live_cmd_children={live_cmd_probe} "
                            f"child_working={disk_child_working}"
                        )
                        steer_timed_out = True
                        self._dirty = True
                        notices.append("子代理续跑等待超时，已结束本轮等待")
                        break
                    can_handoff_bg = (
                        self._on_async_wakeup is not None
                        and _rt().POST_SETTLE_INLINE_SUBAGENT_GRACE > 0
                        and disk_child_working
                        and not self.approvals.has_pending()
                        and (subagent_summary is None or subagent_summary.state != "blocked")
                        and not turn.normalizer.has_active_tools()
                        and not turn.normalizer.has_active_compaction()
                        and not disk_pending_reply
                        and (now_mono - turn.last_acp_activity) >= _rt().POST_SETTLE_DEBOUNCE
                    )
                    if can_handoff_bg:
                        if bg_handoff_since is None:
                            bg_handoff_since = now_mono
                        if (now_mono - bg_handoff_since) >= _rt().POST_SETTLE_INLINE_SUBAGENT_GRACE:
                            handoff_to_background = True
                            _close_wait_heartbeat_if_active(turn)
                            break
                    else:
                        bg_handoff_since = None
                    last_heartbeat = _emit_wait_heartbeat_if_due(
                        turn,
                        disk_state,
                        now_mono,
                        last_heartbeat,
                        subagent_summary=subagent_summary,
                        live_command_alive=live_command_alive,
                    )
                    wake_step = _wait_heartbeat_wake_step(turn, disk_state, now_mono)
                    wait_for = min(0.25, wake_step, max(0.02, hold_budget - silent))
                    if can_handoff_bg and bg_handoff_since is not None:
                        handoff_rem = _rt().POST_SETTLE_INLINE_SUBAGENT_GRACE - (now_mono - bg_handoff_since)
                        wait_for = min(wait_for, max(0.02, handoff_rem))
                else:
                    live_cmd_monitor.check(now_mono, has_cmd_wait=False, turn=turn)
                    bg_handoff_since = None
                    _close_wait_heartbeat_if_active(turn)
                    if disk_state.terminal_reply_observed and not disk_pending_reply:
                        with turn.event_lock:
                            turn.normalizer.reply_open = False
                    if else_entered_at is None or turn.last_acp_activity > else_acp_activity:
                        else_entered_at = now_mono
                        else_acp_activity = turn.last_acp_activity
                    debounce = (
                        _rt().POST_SETTLE_REPLY_QUIET_LIMIT
                        if (turn.normalizer.reply_open and not turn.normalizer.final_answer.strip() and not turn.normalizer.answer_chunks)
                        else _rt().POST_SETTLE_DEBOUNCE
                    )
                    quiet = now_mono - turn.last_progress_at
                    else_elapsed = now_mono - else_entered_at
                    if quiet >= debounce or else_elapsed >= _rt().POST_SETTLE_REPLY_QUIET_LIMIT:
                        break
                    wait_for = min(
                        0.25,
                        max(0.05, debounce - quiet),
                        max(0.05, _rt().POST_SETTLE_REPLY_QUIET_LIMIT - else_elapsed),
                    )

                turn.wake_event.clear()
                if turn.cancelled or self._abort_event.is_set() or self._closed:
                    break
                if self._disconnected_event.is_set():
                    disconnected_during_hold = True
                    break
                turn.wake_event.wait(wait_for)

            if self._disconnected_event.is_set() and not turn.cancelled:
                disconnected_during_hold = True
            disconnect_error_msg: str | None = None
            if disconnected_during_hold:
                self._dirty = True
                disconnect_error_msg = "Agy 后台进程在子代理汇总续跑期间断开连接"
                notices.append(disconnect_error_msg)

            if turn.cancelled and last_steer_ev is not None and not last_steer_ev.is_set():
                if not turn.force_cancelled and not self._abort_event.is_set():
                    cancel_grace = (
                        CANCEL_SUBAGENT_GRACE_TIMEOUT
                        if ((subagent_summary is not None and subagent_summary.has_live) or disk_child_working)
                        else _rt().CANCEL_GRACE_TIMEOUT
                    )
                    grace_deadline = time.monotonic() + cancel_grace
                    while not last_steer_ev.is_set() and not turn.force_cancelled and not self._abort_event.is_set():
                        rem = grace_deadline - time.monotonic()
                        if rem <= 0:
                            break
                        turn.wake_event.clear()
                        if last_steer_ev.is_set() or turn.force_cancelled or self._abort_event.is_set():
                            break
                        turn.wake_event.wait(min(0.25, rem))
                if not last_steer_ev.is_set():
                    with self._rpc_lock:
                        if last_steer_req_id is not None:
                            self._pending_rpcs.pop(last_steer_req_id, None)
                        for sup_id, _, _ in turn.superseded_prompts:
                            self._pending_rpcs.pop(sup_id, None)
                    self._dirty = True

            if (
                not steer_timed_out
                and not turn.cancelled
                and not self._abort_event.is_set()
                and not self._closed
                and not self._disconnected_event.is_set()
                and not self._dirty
                and not handoff_to_background
                and "error" not in last_steer_box
            ):
                self._maybe_backfill_disk_answer(turn, disk_tracker, acp_sid, is_compact=False)
                if (
                    not turn.normalizer.has_permission_denied
                    and not turn.had_denied_approval
                    and turn.normalizer.has_blank_reply_signal
                ):
                    with turn.event_lock:
                        cleanup_evts: list[dict[str, Any]] = []
                        turn.normalizer.discard_blank_reply(cleanup_evts)
                        for evt in cleanup_evts:
                            turn.on_event(evt)
                    notices.append(BLANK_REPLY_UNRESOLVED_NOTICE)

            with turn.event_lock:
                for evt in turn.normalizer.finish_turn():
                    turn.on_event(evt)

            with turn.prompt_lock:
                superseded_boxes = [b for _, e, b in turn.superseded_prompts if e.is_set()]
            has_prompt_result_usage = False
            if superseded_boxes:
                prompt_usage: dict[str, int] = {}
                for sb in superseded_boxes:
                    _merge_prompt_usage(prompt_usage, sb.get("result"))
                if last_steer_ev is not None and last_steer_ev.is_set() and "result" in last_steer_box:
                    _merge_prompt_usage(prompt_usage, last_steer_box.get("result"))
                if prompt_usage:
                    turn.normalizer.usage = prompt_usage
                    has_prompt_result_usage = True
            elif last_steer_ev is not None and last_steer_ev.is_set() and "result" in last_steer_box:
                prompt_usage = normalize_usage_payload(last_steer_box.get("result"))
                if prompt_usage:
                    turn.normalizer.usage = prompt_usage
                    has_prompt_result_usage = True

            answer = turn.normalizer.final_answer
            progress_messages = list(turn.normalizer.progress_messages)
            usage = collect_usage_from_watcher(
                outcome_watcher,
                effective_model=model,
                requested_effort=effort,
                base_usage=turn.normalizer.usage,
                has_prompt_result_usage=has_prompt_result_usage,
                normalizer_generation_ms=turn.normalizer.generation_ms,
                normalizer_avg_ttft_ms=turn.normalizer.avg_ttft_ms,
                normalizer_ttft_samples=len(turn.normalizer.ttft_samples_ms),
                orchestrator_planner=eff_planner,
                orchestrator_executor=eff_executor,
            )
            notice_text = "；".join(notices) if notices else None
            if steer_timed_out:
                return {
                    "status": "timeout",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": "Agy 续跑插话响应超时，已重置后台进程，可继续发送消息续接上下文",
                    "effective_model": model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                    "handoff_to_background": False,
                }
            if turn.cancelled or upstream_cancelled:
                if upstream_cancelled and not turn.cancelled:
                    cancel_notice = (
                        "审批等待超时未响应，Agy 已中止本轮续跑"
                        if turn.had_timed_out_approval
                        else "Agy 上游返回 cancelled，本轮续跑已中止"
                    )
                    notice_text = f"{notice_text}；{cancel_notice}" if notice_text else cancel_notice
                return {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "effective_model": model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                    "handoff_to_background": False,
                }
            if "error" in last_steer_box:
                err = last_steer_box["error"]
                msg_text = str(err.get("message") if isinstance(err, dict) else err)
                if is_rate_limit_error_text(msg_text):
                    self._dirty = True
                    return {
                        "status": "rate_limited",
                        "conversation_id": acp_sid,
                        "answer": answer or None,
                        "progress_messages": progress_messages,
                        "error": msg_text,
                        "reset_seconds": parse_reset_seconds(msg_text),
                        "effective_model": model,
                        "fallback_notice": notice_text,
                        "usage": usage,
                        "handoff_to_background": False,
                    }
                is_auth_err = is_auth_error_text(msg_text) or "401" in msg_text or "invalid_grant" in msg_text.lower()
                if is_auth_err:
                    self._dirty = True
                    try:
                        agy_profile.sync_workspace_credentials_to_vault(self.profile_id)
                    except Exception:
                        pass
                    post_tok_fp = agy_usage.workspace_token_fingerprint()
                    transient_refreshed = bool(pre_tok_fp and post_tok_fp and post_tok_fp != pre_tok_fp)
                    refresh_outcome = "ok" if transient_refreshed else agy_usage.refresh_profile_token(self.profile_id)
                    if refresh_outcome == "ok":
                        agy_profile.record_auth_state(self.profile_id, "authenticated")
                        return {
                            "status": "cli_error",
                            "conversation_id": acp_sid,
                            "answer": answer or None,
                            "progress_messages": progress_messages,
                            "error": "登录凭据跨 1 小时自动续期时遇到瞬态 401，已自动刷新凭据并重置进程，请直接重试（上下文已保留）。",
                            "auth_transient": True,
                            "effective_model": model,
                            "fallback_notice": notice_text,
                            "usage": usage,
                            "handoff_to_background": False,
                        }
                    if refresh_outcome == "login_required":
                        agy_profile.record_auth_state(self.profile_id, "login_required")
                poisoned = classify_poisoned_thread_error(msg_text)
                if poisoned is not None:
                    self._dirty = True
                    return {
                        "status": poisoned["status"],
                        "conversation_id": acp_sid,
                        "answer": answer or None,
                        "progress_messages": progress_messages,
                        "error": poisoned["error"],
                        "error_code": poisoned["code"],
                        "thread_broken": True,
                        "effective_model": model,
                        "fallback_notice": notice_text,
                        "usage": usage,
                        "handoff_to_background": False,
                    }
                return {
                    "status": "cli_error",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": msg_text,
                    "effective_model": model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                    "handoff_to_background": False,
                }
            prompt_res = (
                last_steer_box.get("result")
                if last_steer_ev is not None and last_steer_ev.is_set() and isinstance(last_steer_box.get("result"), dict)
                else None
            )
            hidden_outcome = outcome_watcher.check(prompt_res)
            if hidden_outcome is not None:
                if hidden_outcome.get("thread_broken") or hidden_outcome.get("status") == "rate_limited":
                    self._dirty = True
                return {
                    "status": hidden_outcome["status"],
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": hidden_outcome.get("error"),
                    "error_code": hidden_outcome.get("code"),
                    "thread_broken": bool(hidden_outcome.get("thread_broken")),
                    "reset_seconds": hidden_outcome.get("reset_seconds"),
                    "effective_model": model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                    "handoff_to_background": False,
                }
            if disconnected_during_hold:
                return {
                    "status": "cli_error",
                    "conversation_id": acp_sid,
                    "answer": answer or None,
                    "progress_messages": progress_messages,
                    "error": disconnect_error_msg or "Agy 后台进程在子代理汇总续跑期间断开连接",
                    "effective_model": model,
                    "fallback_notice": notice_text,
                    "usage": usage,
                    "handoff_to_background": False,
                }
            if handoff_to_background and not self._dirty and not self._disconnected_event.is_set():
                pending_watch_ctx = {
                    "model": model,
                    "effort": effort,
                    "mode": mode,
                    "permission_mode": permission_mode,
                    "allowed_roots": list(allowed_roots),
                    "profile_id": self.profile_id,
                    "orchestrator_planner": eff_planner,
                    "orchestrator_executor": eff_executor,
                    "acp_session_id": acp_sid,
                    "handoff_cursor": outcome_watcher.export_handoff_cursor(),
                }
            final_subagent_state = (
                subagent_summary.state
                if subagent_summary is not None
                else ("working" if pending_watch_ctx is not None else None)
            )
            return {
                "status": "success",
                "conversation_id": acp_sid,
                "answer": answer,
                "progress_messages": progress_messages,
                "effective_model": model,
                "fallback_notice": notice_text,
                "usage": usage,
                "handoff_to_background": bool(pending_watch_ctx is not None),
                "subagent_state": final_subagent_state,
            }
        finally:
            with self._watch_lock:
                self.active_turn = None
                if (
                    pending_watch_ctx is not None
                    and not turn.cancelled
                    and not self._abort_event.is_set()
                    and not self._dirty
                    and not self._closed
                    and not self._disconnected_event.is_set()
                ):
                    self._watch_state = "handoff_pending" if defer_watch_arm else "watching"
                    self._watch_context = pending_watch_ctx
                    self._watch_buffer.clear()
                    self._watch_entered_at = time.monotonic()
                    self._last_watch_reported_state = final_subagent_state
                    self._watch_attach_event.clear()
                    _rt()._append_log(
                        f"re-enter background watch ({self._watch_state}) session={self.session_id} acp_sid={acp_sid}"
                    )
            turn.done_event.set()
            self.last_used = time.monotonic()
            cancelled_or_aborted = turn.cancelled or self._abort_event.is_set()
            if cancelled_or_aborted:
                profile_id = self.profile_id

                def _sync_creds_bg() -> None:
                    try:
                        agy_profile.sync_workspace_credentials_to_vault(profile_id)
                    except Exception:
                        log.debug("Failed syncing workspace credentials after cancelled continuation", exc_info=True)

                threading.Thread(target=_sync_creds_bg, name="agy-cred-sync", daemon=True).start()
            else:
                try:
                    agy_profile.sync_workspace_credentials_to_vault(self.profile_id)
                except Exception:
                    log.debug("Failed syncing workspace credentials after continuation", exc_info=True)
            if self._dirty or self._abort_event.is_set():
                self._retire(force=True)
