"""Shared dataclasses, wait-heartbeat formatting, usage collection, and RPC helpers for Agy runtime."""
from __future__ import annotations

import importlib
import logging
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from . import agy_pricing, agy_profile, agy_usage
from .agy_protocol import (
    ApprovalBroker,
    DiskActivitySnapshot,
    PendingApproval,
    PromptOutcomeWatcher,
    ReadRepair,
    SessionUpdateNormalizer,
    SubagentDiskSummary,
    extract_usage_fields,
    make_pre_edit_reader,
    normalize_usage_payload,
    parse_version,
)

log = logging.getLogger("server.services.agy_runtime")

AntiDaemonState = Literal["stopped", "starting", "ready", "unavailable"]
AntiAuthState = Literal["checking", "authenticated", "login_required", "unverified"]

MAX_BACKGROUND_WAIT_TIMEOUT = 21600.0
WAIT_HEARTBEAT_LONG_SCHEDULE_THRESHOLD = 60.0
WAIT_HEARTBEAT_SCHEDULE_EARLY_DELAY = 3.0
SUBAGENT_QUIET_NOTICE_SECONDS = 180.0
_MAX_WATCH_BUFFER_FRAMES = 512


def _rt():
    mod = sys.modules.get("server.services.agy_runtime")
    if mod is None:
        mod = importlib.import_module("server.services.agy_runtime")
    return mod


def _supports_native_subagent_prompt_hold(init_result: dict[str, Any] | None, version: str | None) -> bool:
    """`agy >= 1.5.15` keeps `session/prompt` open across non-daemon subagents & background tasks."""
    info = init_result.get("agentInfo") if isinstance(init_result, dict) else None
    raw_ver = info.get("version") if isinstance(info, dict) and isinstance(info.get("version"), str) else version
    parsed = parse_version(raw_ver)
    return parsed is not None and parsed >= (1, 5, 15)


def _compute_background_timeout(
    base_timeout: float,
    turn: "_ActiveTurn",
    disk_state: DiskActivitySnapshot,
    now_mono: float,
    *,
    live_command_alive: bool = False,
) -> float:
    """Extend silent-wait budget cleanly across explicit `schedule` deadlines and proven-alive command processes."""
    budget = float(base_timeout)
    if live_command_alive and _rt().LIVE_COMMAND_SILENT_TIMEOUT > budget:
        budget = float(_rt().LIVE_COMMAND_SILENT_TIMEOUT)
    ext_deadline = turn.normalizer.next_wait_deadline(now_mono)
    if disk_state.wait_remaining_seconds is not None:
        disk_deadline = now_mono + max(0.0, float(disk_state.wait_remaining_seconds))
        ext_deadline = disk_deadline if ext_deadline is None else max(ext_deadline, disk_deadline)
    if ext_deadline is not None:
        required = (ext_deadline - turn.last_progress_at) + _rt().SCHEDULE_WAIT_GRACE
        if required > budget:
            budget = min(MAX_BACKGROUND_WAIT_TIMEOUT, required)
    return budget


def _format_elapsed_cn(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        minutes, rem = divmod(sec, 60)
        return f"{minutes} 分 {rem} 秒" if rem else f"{minutes} 分钟"
    hours, rem = divmod(sec, 3600)
    minutes = rem // 60
    return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"


_MAX_SERIALIZED_SUBAGENTS = 12


def _serialize_subagent_summary(summary: SubagentDiskSummary | None) -> dict[str, Any]:
    if summary is None or not summary.items:
        return {
            "subagent_state": "none",
            "subagent_count": 0,
            "active_subagents": [],
            "pinned_reason": None,
        }
    pinned_map = {
        "blocked": "subagent_blocked",
        "working": "subagent_working",
        "standby": "subagent_standby",
    }
    return {
        "subagent_state": summary.state,
        "subagent_count": len(summary.items),
        "active_subagents": [
            {
                "conversation_id": it.conversation_id,
                "role": it.role,
                "type_name": it.type_name,
                "state": it.state,
                "blocked_reason": it.blocked_reason,
                "depth": int(getattr(it, "depth", 1) or 1),
                "parent_conversation_id": getattr(it, "parent_conversation_id", None),
                "latest_activity": getattr(it, "latest_activity", None),
                "last_activity_at": (
                    round(float(it.last_activity_at), 1)
                    if isinstance(getattr(it, "last_activity_at", None), (int, float))
                    else None
                ),
            }
            for it in summary.items[:_MAX_SERIALIZED_SUBAGENTS]
        ],
        "pinned_reason": pinned_map.get(summary.state),
    }


def _format_subagent_labels(summary: SubagentDiskSummary, states: tuple[str, ...]) -> str:
    matched = [it.label() for it in summary.items if it.state in states]
    if not matched:
        return ""
    if len(matched) <= 2:
        return "、".join(matched)
    return f"{'、'.join(matched[:2])} 等 {len(matched)} 个"


def _format_wait_heartbeat(
    turn: "_ActiveTurn",
    disk_state: DiskActivitySnapshot,
    now_mono: float,
    *,
    subagent_summary: SubagentDiskSummary | None = None,
    live_command_alive: bool = False,
) -> str:
    silent_sec = max(0, int(round(now_mono - turn.last_progress_at)))
    elapsed_label = _format_elapsed_cn(silent_sec)
    if subagent_summary is not None and subagent_summary.state == "blocked":
        names = _format_subagent_labels(subagent_summary, ("blocked",)) or "子智能体"
        if silent_sec >= 15:
            return f"子智能体（{names}）疑似等待审批或输入（已静默 {elapsed_label}），请检查或中止重试"
        return f"子智能体（{names}）疑似等待审批或输入，请检查或中止重试"
    summary = turn.normalizer.scheduled_wait_summary(now_mono)
    if summary:
        return summary
    if disk_state.wait_remaining_seconds is not None:
        rem = max(0, int(round(disk_state.wait_remaining_seconds)))
        if rem > 0:
            return f"正在等待后台定时检查（预计剩余约 {rem}s）"
        return "正在等待后台定时检查唤醒"
    if subagent_summary is not None and subagent_summary.state == "working":
        working_count = subagent_summary.working_count
        names = _format_subagent_labels(subagent_summary, ("working",))
        if silent_sec >= SUBAGENT_QUIET_NOTICE_SECONDS:
            if names:
                return f"子智能体运行中（{working_count} 个：{names}，已 {elapsed_label} 无新进展）"
            return f"子智能体运行中（{working_count} 个，已 {elapsed_label} 无新进展）"
        if names:
            return f"子智能体运行中（{working_count} 个：{names}）"
        return f"子智能体运行中（{working_count} 个）"
    if disk_state.has_running_tasks:
        if live_command_alive and disk_state.has_running_command_tasks:
            return f"后台任务运行中（{disk_state.running_task_count} 项，子进程活跃，已静默 {elapsed_label}）"
        return f"后台任务运行中（{disk_state.running_task_count} 项，已静默 {elapsed_label}）"
    if live_command_alive:
        return f"后台命令运行中（子进程活跃，已静默 {elapsed_label}）"
    return f"正在等待后台工具执行（已等待 {elapsed_label}）"


def _wait_heartbeat_meta(
    turn: "_ActiveTurn",
    disk_state: DiskActivitySnapshot,
    now_mono: float,
    *,
    subagent_summary: SubagentDiskSummary | None = None,
) -> tuple[str, float | None]:
    if subagent_summary is not None and subagent_summary.state == "blocked":
        return "subagent_blocked", None
    sched_kind, rem_sec = turn.normalizer.scheduled_wait_info(now_mono)
    if sched_kind is not None:
        return sched_kind, (time.time() + rem_sec) if rem_sec and rem_sec > 0 else None
    if disk_state.wait_remaining_seconds is not None:
        rem = max(0.0, float(disk_state.wait_remaining_seconds))
        return "schedule", (time.time() + rem) if rem > 0 else None
    if subagent_summary is not None and subagent_summary.state == "working":
        return "subagent", None
    if disk_state.has_running_tasks:
        return "task", None
    return "tool", None


def _wait_heartbeat_initial_delay(
    turn: "_ActiveTurn",
    disk_state: DiskActivitySnapshot,
    now_mono: float,
) -> tuple[float, bool]:
    base_delay = max(0.0, float(_rt().WAIT_HEARTBEAT_INITIAL_DELAY))
    long_threshold = max(0.0, float(WAIT_HEARTBEAT_LONG_SCHEDULE_THRESHOLD))
    early_delay = min(base_delay, max(0.0, float(WAIT_HEARTBEAT_SCHEDULE_EARLY_DELAY)))
    schedule_durations = [
        v
        for v in (
            turn.normalizer.max_schedule_wait_duration(now_mono),
            disk_state.wait_duration_seconds,
            disk_state.wait_remaining_seconds,
        )
        if v is not None
    ]
    if schedule_durations and max(schedule_durations) > long_threshold:
        return early_delay, True
    return base_delay, False


def _emit_wait_heartbeat_if_due(
    turn: "_ActiveTurn",
    disk_state: DiskActivitySnapshot,
    now_mono: float,
    last_heartbeat: float,
    *,
    subagent_summary: SubagentDiskSummary | None = None,
    live_command_alive: bool = False,
) -> float:
    with turn.event_lock:
        has_active_hb = turn.normalizer._wait_heartbeat_idx is not None
        prev_kind = getattr(turn.normalizer, "_wait_heartbeat_kind", None)
        wait_kind, wait_until = _wait_heartbeat_meta(
            turn, disk_state, now_mono, subagent_summary=subagent_summary
        )
        if has_active_hb and prev_kind == "subagent_blocked" and wait_kind != "subagent_blocked":
            for close_evt in turn.normalizer.close_wait_heartbeat():
                try:
                    turn.on_event(close_evt)
                except Exception:
                    log.debug("Failed to close Agy wait heartbeat", exc_info=True)
            has_active_hb = False
        urgent_blocked = wait_kind == "subagent_blocked" and prev_kind != "subagent_blocked"
        initial_delay, is_long_schedule = _wait_heartbeat_initial_delay(turn, disk_state, now_mono)
        last_ref = getattr(turn, "last_acp_activity", turn.last_progress_at) if is_long_schedule else turn.last_progress_at
        idle_for = now_mono - last_ref
        if not urgent_blocked:
            if not has_active_hb:
                if idle_for < initial_delay:
                    return last_heartbeat
            elif (
                idle_for < _rt().WAIT_HEARTBEAT_INTERVAL
                or now_mono - last_heartbeat < _rt().WAIT_HEARTBEAT_INTERVAL
            ):
                return last_heartbeat
        detail = _format_wait_heartbeat(
            turn,
            disk_state,
            now_mono,
            subagent_summary=subagent_summary,
            live_command_alive=live_command_alive,
        )
        evt = turn.normalizer.emit_wait_heartbeat(detail, wait_kind=wait_kind, wait_until=wait_until)
        try:
            turn.on_event(evt)
        except Exception:
            log.debug("Failed to deliver Agy wait heartbeat", exc_info=True)
    return now_mono


def _wait_heartbeat_wake_step(
    turn: "_ActiveTurn",
    disk_state: DiskActivitySnapshot,
    now_mono: float,
) -> float:
    with turn.event_lock:
        if turn.normalizer._wait_heartbeat_idx is not None:
            return max(0.02, float(_rt().WAIT_HEARTBEAT_INTERVAL))
        initial_delay, is_long_schedule = _wait_heartbeat_initial_delay(turn, disk_state, now_mono)
        last_ref = getattr(turn, "last_acp_activity", turn.last_progress_at) if is_long_schedule else turn.last_progress_at
        idle_for = now_mono - last_ref
        return max(0.02, initial_delay - idle_for)


def _close_wait_heartbeat_if_active(
    turn: "_ActiveTurn",
    *,
    preserve_kinds: tuple[str, ...] = (),
    log_label: str = "Failed to close Agy wait heartbeat",
) -> None:
    with turn.event_lock:
        if turn.normalizer._wait_heartbeat_idx is None:
            return
        if preserve_kinds and getattr(turn.normalizer, "_wait_heartbeat_kind", None) in preserve_kinds:
            return
        events = turn.normalizer.close_wait_heartbeat()
        for evt in events:
            try:
                turn.on_event(evt)
            except Exception:
                log.debug(log_label, exc_info=True)


def _close_non_sticky_wait_heartbeat_on_progress(turn: "_ActiveTurn") -> None:
    _close_wait_heartbeat_if_active(
        turn,
        preserve_kinds=("subagent_blocked", "schedule", "timer"),
        log_label="Failed to close Agy wait heartbeat on progress",
    )


def _merge_prompt_usage(acc: dict[str, int], payload: Any) -> None:
    delta = normalize_usage_payload(payload)
    for key, val in delta.items():
        acc[key] = acc.get(key, 0) + val


def _backfill_usage_from_step_usages(
    usage: dict[str, Any],
    step_usages: list[dict[str, Any]],
    *,
    has_prompt_result_usage: bool = False,
) -> dict[str, Any]:
    """Backfill parent token counts and call count from `transcript.jsonl` steps when ACP omitted them."""
    merged = dict(usage)
    if not step_usages:
        return merged

    u_total_in, _, u_cr, u_cw = agy_pricing.split_inclusive_input(
        max(0, int(merged.get("input_tokens") or 0)),
        max(0, int(merged.get("cache_read_tokens") or 0)),
        max(0, int(merged.get("cache_write_tokens") or 0)),
    )
    u_out = max(0, int(merged.get("output_tokens") or 0))
    u_think = max(0, int(merged.get("thinking_tokens") or 0))
    has_usage_tokens = u_total_in > 0 or u_out > 0 or u_think > 0 or u_cr > 0 or u_cw > 0

    sum_uncached_in = 0
    sum_cr = 0
    sum_cw = 0
    sum_out_total = 0
    sum_think = 0
    valid_steps = 0
    for step in step_usages:
        if not isinstance(step, dict):
            continue
        valid_steps += 1
        s_in = max(0, int(step.get("input_tokens") or 0))
        s_cr = max(0, int(step.get("cache_read_tokens") or 0))
        s_cw = max(0, int(step.get("cache_write_tokens") or 0))
        s_out = max(0, int(step.get("output_tokens") or 0))
        s_th = max(0, int(step.get("thinking_tokens") or 0))
        sum_uncached_in += s_in
        sum_cr += s_cr
        sum_cw += s_cw
        sum_out_total += max(s_out, s_th)
        sum_think += s_th

    step_total_in = sum_uncached_in + sum_cr + sum_cw
    if (step_total_in > 0 or sum_out_total > 0 or sum_think > 0) and (
        not has_usage_tokens
        or (
            not has_prompt_result_usage
            and (step_total_in > u_total_in or sum_out_total > max(u_out, u_think))
        )
    ):
        merged["input_tokens"] = step_total_in
        merged["output_tokens"] = sum_out_total
        merged["cache_read_tokens"] = sum_cr
        merged["thinking_tokens"] = sum_think
        if sum_cw > 0:
            merged["cache_write_tokens"] = sum_cw
        else:
            merged.pop("cache_write_tokens", None)

    if valid_steps > 0 and max(0, int(merged.get("model_calls") or 0)) <= 0:
        merged["model_calls"] = valid_steps
    return merged


def _merge_subagent_usage(
    usage: dict[str, Any],
    subagent_step_usages: list[dict[str, Any]],
    *,
    parent_step_usages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fold subagent transcript step tokens/calls into `usage`, omitting parallel `generation_ms`."""
    merged = dict(usage)
    if not subagent_step_usages:
        return merged

    p_total_in, _, p_cr, p_cw = agy_pricing.split_inclusive_input(
        max(0, int(merged.get("input_tokens") or 0)),
        max(0, int(merged.get("cache_read_tokens") or 0)),
        max(0, int(merged.get("cache_write_tokens") or 0)),
    )
    p_out = max(0, int(merged.get("output_tokens") or 0))
    p_think = max(0, int(merged.get("thinking_tokens") or 0))
    p_billable_out = max(p_out, p_think)

    sub_uncached_in = 0
    sub_cr = 0
    sub_cw = 0
    sub_out_total = 0
    sub_think = 0
    for step in subagent_step_usages:
        if not isinstance(step, dict):
            continue
        s_in = max(0, int(step.get("input_tokens") or 0))
        s_cr = max(0, int(step.get("cache_read_tokens") or 0))
        s_cw = max(0, int(step.get("cache_write_tokens") or 0))
        s_out = max(0, int(step.get("output_tokens") or 0))
        s_th = max(0, int(step.get("thinking_tokens") or 0))
        sub_uncached_in += s_in
        sub_cr += s_cr
        sub_cw += s_cw
        sub_out_total += max(s_out, s_th)
        sub_think += s_th

    sub_total_in = sub_uncached_in + sub_cr + sub_cw
    merged["input_tokens"] = p_total_in + sub_total_in
    merged["cache_read_tokens"] = p_cr + sub_cr
    merged["cache_write_tokens"] = p_cw + sub_cw
    merged["output_tokens"] = p_billable_out + sub_out_total
    merged["thinking_tokens"] = p_think + sub_think

    parent_calls = max(0, int(merged.get("model_calls") or 0))
    if parent_calls <= 0:
        if parent_step_usages:
            parent_calls = len(parent_step_usages)
        elif p_total_in > 0 or p_billable_out > 0:
            parent_calls = 1
    merged["model_calls"] = parent_calls + len(subagent_step_usages)
    # Parallel descendant turns share wall-clock generation time; keeping parent-only ms inflates tok/s.
    merged.pop("generation_ms", None)
    return merged


def collect_usage_from_watcher(
    outcome_watcher: PromptOutcomeWatcher,
    *,
    effective_model: str,
    requested_effort: str | None = None,
    base_usage: dict[str, Any] | None = None,
    has_prompt_result_usage: bool = False,
    normalizer_generation_ms: int = 0,
    normalizer_avg_ttft_ms: int = 0,
    normalizer_ttft_samples: int = 0,
    orchestrator_planner: str | None = None,
    orchestrator_executor: str | None = None,
) -> dict[str, Any]:
    """Aggregate metrics, step transcript backfills, subagent costs, and breakdowns from a turn watcher."""
    usage = dict(base_usage or {})
    model_calls, db_gen_ms = outcome_watcher.turn_model_metrics()
    if model_calls > 0:
        usage["model_calls"] = model_calls
    gen_ms = db_gen_ms if db_gen_ms > 0 else (normalizer_generation_ms if model_calls <= 1 else 0)
    if gen_ms > 0:
        usage["generation_ms"] = gen_ms
    if normalizer_avg_ttft_ms > 0:
        usage["avg_ttft_ms"] = normalizer_avg_ttft_ms
        if normalizer_ttft_samples > 0:
            usage["ttft_samples"] = normalizer_ttft_samples
    step_usages = outcome_watcher.turn_step_usages()
    subagent_step_usages = outcome_watcher.turn_subagent_step_usages()
    usage = _backfill_usage_from_step_usages(
        usage,
        step_usages,
        has_prompt_result_usage=has_prompt_result_usage,
    )
    if subagent_step_usages:
        usage = _merge_subagent_usage(
            usage,
            subagent_step_usages,
            parent_step_usages=step_usages,
        )
        step_usages = [*step_usages, *subagent_step_usages]
    cost_info = agy_pricing.calculate_run_cost(
        model=effective_model,
        usage=usage,
        step_usages=step_usages,
        orchestrator_planner=orchestrator_planner,
        orchestrator_executor=orchestrator_executor,
        requested_effort=requested_effort,
        include_slices=True,
    )
    usage["estimated_cost_usd"] = cost_info["estimated_cost_usd"]
    usage["model_breakdown"] = cost_info["model_breakdown"]
    if cost_info.get("actual_model"):
        usage["actual_model"] = cost_info["actual_model"]
    if cost_info.get("actual_model_enum"):
        usage["actual_model_enum"] = cost_info["actual_model_enum"]
    if cost_info.get("actual_models"):
        usage["actual_models"] = cost_info["actual_models"]
    if cost_info.get("model_slices"):
        usage["_usage_slices"] = cost_info["model_slices"]
    return usage


@dataclass(frozen=True)
class AntiDaemonStatus:
    state: AntiDaemonState
    detail: str | None = None
    agy_available: bool | None = None
    active_count: int | None = None
    auth_state: AntiAuthState | None = None
    managed: bool | None = None
    port: int | None = None
    version: str | None = None
    max_concurrency: int | None = None
    supports_steering: bool | None = None


def _drain_stderr_pipe(stream: Any, session_id: str) -> None:
    """Drain child ACP stderr via pipe into rotating log so Windows never locks agy-acp.log."""
    if stream is None:
        return
    try:
        for raw_line in stream:
            text = raw_line.rstrip("\r\n") if isinstance(raw_line, str) else ""
            if text:
                _rt()._append_log(f"[stderr:{session_id[:8]}] {text[:1000]}")
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


_PendingPermission = PendingApproval


class _ActiveTurn:
    def __init__(
        self,
        run_id: str,
        mode: str,
        permission_mode: str,
        workspace: Path,
        allowed_roots: list[Path],
        on_event: Callable[[dict[str, Any]], None],
        approvals: ApprovalBroker | None = None,
    ):
        self.run_id = run_id
        self.mode = mode
        self.permission_mode = permission_mode
        self.workspace = workspace
        self.allowed_roots = allowed_roots
        self.on_event = on_event
        self.approvals = approvals if approvals is not None else ApprovalBroker()
        self.normalizer = SessionUpdateNormalizer(make_pre_edit_reader(workspace))
        self.read_repair = ReadRepair(workspace)
        now = time.monotonic()
        self.last_activity = now
        self.last_acp_activity = now
        self.last_progress_at = now
        self.cancelled = False
        self.force_cancelled = False
        self.had_denied_approval = False
        self.had_timed_out_approval = False
        self.is_compact_prompt = False
        self.cancel_event = threading.Event()
        self.wake_event = threading.Event()
        self.prompt_dispatching = threading.Event()
        self.prompt_queued = threading.Event()
        self.event_lock = threading.Lock()
        self.prompt_lock = threading.Lock()
        self.prompt_seq = 0
        self.current_prompt_req_id: int | None = None
        self.current_prompt_event: threading.Event | None = None
        self.current_prompt_box: dict[str, Any] = {}
        self.superseded_prompts: list[tuple[int, threading.Event, dict[str, Any]]] = []
        self._perm_lock = threading.Lock()
        self._open_incoming_requests = 0
        self.effective_effort: str | None = None
        self.done_event = threading.Event()

    def touch(self) -> None:
        now = time.monotonic()
        self.last_activity = now
        self.last_acp_activity = now
        self.last_progress_at = now
        self.wake_event.set()

    def pause_inactivity(self) -> None:
        """Advance inactivity/progress timestamps without waking `wake_event` or faking ACP traffic."""
        now = time.monotonic()
        self.last_activity = now
        self.last_progress_at = now

    def touch_progress(self) -> None:
        self.last_progress_at = time.monotonic()

    def begin_incoming_request(self) -> None:
        with self._perm_lock:
            self._open_incoming_requests += 1
            self.last_progress_at = time.monotonic()
        self.wake_event.set()

    def end_incoming_request(self) -> None:
        with self._perm_lock:
            if self._open_incoming_requests > 0:
                self._open_incoming_requests -= 1
            self.last_progress_at = time.monotonic()
        self.wake_event.set()

    def inactivity_paused(self) -> bool:
        with self._perm_lock:
            has_open_req = self._open_incoming_requests > 0
        return (
            self.approvals.has_pending()
            or has_open_req
            or self.normalizer.has_active_tools()
            or self.normalizer.has_active_compaction()
        )

    def has_post_settle_work(self) -> bool:
        with self._perm_lock:
            has_open_req = self._open_incoming_requests > 0
        return (
            self.approvals.has_pending()
            or has_open_req
            or self.normalizer.has_outliving_background_work()
            or self.normalizer.has_active_compaction()
        )

    def current_prompt_state(self) -> tuple[int | None, threading.Event | None, dict[str, Any], int]:
        with self.prompt_lock:
            return (
                self.current_prompt_req_id,
                self.current_prompt_event,
                self.current_prompt_box,
                self.prompt_seq,
            )

    def current_approval(self) -> dict[str, Any] | None:
        return self.approvals.first_view()

    def current_approvals(self) -> list[dict[str, Any]]:
        return self.approvals.list_views()

    def decide(
        self,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> bool:
        return self.approvals.decide(approval_id, decision, option_id=option_id, persist=persist)

    def cancel_pending(self, *, force: bool = False) -> None:
        self.cancelled = True
        if force:
            self.force_cancelled = True
        self.approvals.cancel_all()
        self.cancel_event.set()
        self.wake_event.set()

    def wake_on_disconnect(self) -> None:
        self.approvals.cancel_all()
        self.wake_event.set()


class _LiveCommandMonitor:
    """Throttled OS child-process liveness tracker for silent background command waits."""

    def __init__(self, worker: "AgySessionWorker") -> None:
        self._worker = worker
        self._last_probe_at: float = -1e9
        self._last_result: bool | None = None
        self._was_live: bool = False

    def check(
        self,
        now_mono: float,
        *,
        has_cmd_wait: bool,
        turn: _ActiveTurn,
        force: bool = False,
    ) -> tuple[bool | None, bool]:
        """Return `(probe_result, live_command_alive)` and touch progress once on live->exited edge."""
        if not has_cmd_wait:
            if self._was_live:
                turn.touch_progress()
                self._was_live = False
            self._last_result = None
            return None, False
        interval = max(0.05, float(_rt().LIVE_COMMAND_PROBE_INTERVAL))
        if force or self._last_probe_at < 0.0 or (now_mono - self._last_probe_at) >= interval:
            self._last_probe_at = now_mono
            self._last_result = self._worker._probe_live_command_children()
        live_now = self._last_result is True
        if self._was_live and not live_now:
            # Child process exited (or probe lost visibility) after a long silent wait; grant a fresh
            # progress window so agy can flush exit status / completion without tripping a race timeout.
            turn.touch_progress()
        self._was_live = live_now
        return self._last_result, live_now


_RPC_EXECUTOR_LOCK = threading.Lock()
_RPC_IO_EXECUTOR: ThreadPoolExecutor | None = None
_RPC_APPROVAL_EXECUTOR: ThreadPoolExecutor | None = None
_RPC_IO_MAX_WORKERS = 12
_RPC_APPROVAL_MAX_WORKERS = 64


def _get_rpc_executor(method: Any) -> ThreadPoolExecutor:
    """Return a shared bounded executor split between fast I/O RPCs and blocking approvals."""
    global _RPC_IO_EXECUTOR, _RPC_APPROVAL_EXECUTOR
    is_approval = method == "session/request_permission"
    with _RPC_EXECUTOR_LOCK:
        if is_approval:
            if _RPC_APPROVAL_EXECUTOR is None:
                _RPC_APPROVAL_EXECUTOR = ThreadPoolExecutor(
                    max_workers=_RPC_APPROVAL_MAX_WORKERS,
                    thread_name_prefix="agy-rpc-perm",
                )
            return _RPC_APPROVAL_EXECUTOR
        if _RPC_IO_EXECUTOR is None:
            _RPC_IO_EXECUTOR = ThreadPoolExecutor(
                max_workers=_RPC_IO_MAX_WORKERS,
                thread_name_prefix="agy-rpc-io",
            )
        return _RPC_IO_EXECUTOR


def _submit_rpc_task(method: Any, fn: Callable[..., Any], *args: Any) -> None:
    try:
        _get_rpc_executor(method).submit(fn, *args)
    except RuntimeError:
        # Interpreter teardown or closed pool: ignore late incoming RPC frames cleanly.
        log.debug("Skipping Agy RPC %s during executor shutdown", method)


def _sync_profile_tier_from_setup(profile_id: str, setup_result: dict[str, Any] | None) -> None:
    if not isinstance(setup_result, dict):
        return
    try:
        tier, tier_name = agy_usage.extract_acp_account_tier(setup_result)
        if tier:
            agy_profile.record_account_tier(profile_id, tier, account_tier_name=tier_name)
    except Exception:
        log.debug("Failed syncing account tier from ACP setup for profile %s", profile_id, exc_info=True)

