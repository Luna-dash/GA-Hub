"""Unified Antigravity ACP runtime manager and per-session stdio worker.

Replaces both the external AntiCLI HTTP daemon (`anti_daemon.py`) and the
ephemeral per-turn `anti_acp.py` thread with T3 Code's persistent, resumable
`agy acp` architecture directly inside GA-Hub.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, get_args
from uuid import uuid4

from .. import _paths
from ..process_utils import hidden_process_kwargs
from . import agy_models, agy_pricing, agy_profile, agy_usage, child_job
from .agy_subagent_tracker import SubagentSessionTracker, summarize_descendant_subagents_on_disk
from .agy_profile import AgyProfileError, CodeLoginFlow
from .agy_protocol import (
    AgyModelSelectionError,
    ApprovalBroker,
    DiskActivitySnapshot,
    DiskTaskActivityTracker,
    PROMPT_ACTIVITY_UPDATES,
    PendingApproval,
    RuntimeGrants,
    ReadRepair,
    SessionUpdateNormalizer,
    SubagentDiskSummary,
    build_prompt_blocks,
    classify_poisoned_thread_error,
    client_info_for_version,
    default_permission_mode,
    evaluate_permission,
    extract_enriched_model_catalog_from_setup,
    extract_model_catalog_from_setup,
    extract_permission_prompt,
    extract_usage_fields,
    find_model_config_option,
    handle_read_text_file,
    has_pending_reply_on_disk,
    inspect_session_subagents_on_disk,
    is_auth_error_text,
    is_rate_limit_error_text,
    make_pre_edit_reader,
    map_acp_mode_to_hub_mode,
    normalize_usage_payload,
    parse_reset_seconds,
    parse_version,
    PromptOutcomeWatcher,
    read_awakened_subagents_at_work,
    read_detached_children_at_work,
    read_pre_edit_file,
    resolve_model_target,
    select_effort_call_for_config,
    select_model_and_effort_calls,
    session_mode_for_policy,
    should_skip_permissions,
    summarize_session_subagents_on_disk,
    supports_prompt_steering,
)

log = logging.getLogger(__name__)

AntiDaemonState = Literal["stopped", "starting", "ready", "unavailable"]
AntiAuthState = Literal["checking", "authenticated", "login_required", "unverified"]

INACTIVITY_TIMEOUT = 900.0
ACTIVE_TOOL_SILENT_TIMEOUT = 1800.0
LIVE_COMMAND_SILENT_TIMEOUT = 21600.0
LIVE_COMMAND_PROBE_INTERVAL = 5.0
LOOP1_DISK_SETTLE_GRACE = 15.0
POST_SETTLE_DEBOUNCE = 3.0
POST_SETTLE_REPLY_QUIET_LIMIT = 120.0
POST_SETTLE_COMMAND_HOLD_TIMEOUT = 1800.0
POST_SETTLE_INLINE_SUBAGENT_GRACE = 15.0
BLANK_REPLY_RECOVERY_PROMPT = (
    "你刚才的回复仅输出了空白字符，没有给出可见正文。"
    "请不要重复调用工具，直接输出你已经整理好的最终结论和完整答复。"
)
BLANK_REPLY_UNRESOLVED_NOTICE = "模型本次未返回可见正文（仅输出空白），可发送「继续」让其重述结论"
_MAX_WATCH_BUFFER_FRAMES = 512
_WATCH_PERMISSION_ATTACH_TIMEOUT = 5.0
SCHEDULE_WAIT_GRACE = 120.0
MAX_BACKGROUND_WAIT_TIMEOUT = 21600.0
_CONSOLE_HELPER_PROCESS_NAMES = frozenset({"conhost.exe", "openconsole.exe"})
DISK_PROGRESS_POLL_INTERVAL = 1.0
WAIT_HEARTBEAT_INITIAL_DELAY = 60.0
WAIT_HEARTBEAT_LONG_SCHEDULE_THRESHOLD = 60.0
WAIT_HEARTBEAT_SCHEDULE_EARLY_DELAY = 3.0
WAIT_HEARTBEAT_INTERVAL = 30.0
SUBAGENT_QUIET_NOTICE_SECONDS = 180.0
USAGE_SNAPSHOT_INTERVAL = 30.0
USAGE_SNAPSHOT_FALLBACK_INTERVAL = 45.0
APPROVAL_TIMEOUT = 900.0
INIT_TIMEOUT = 120.0
RESUME_TIMEOUT = 120.0
IDLE_SESSION_TTL = 600.0
MAX_IDLE_WORKERS = 2
STANDBY_SUBAGENT_IDLE_TTL = 900.0
MAX_STANDBY_IDLE_WORKERS = 2
STALE_PROTECTION_TTL = 7200.0
CANCEL_GRACE_TIMEOUT = 2.0
CANCEL_SUBAGENT_GRACE_TIMEOUT = 8.0
INACTIVITY_SLICE = 60.0
HOST_SLEEP_TOLERANCE = 30.0
WATCH_PATROL_INTERVAL = 5.0
WATCH_ORPHAN_EXIT_GRACE = 15.0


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
    if live_command_alive and LIVE_COMMAND_SILENT_TIMEOUT > budget:
        budget = float(LIVE_COMMAND_SILENT_TIMEOUT)
    ext_deadline = turn.normalizer.next_wait_deadline(now_mono)
    if disk_state.wait_remaining_seconds is not None:
        disk_deadline = now_mono + max(0.0, float(disk_state.wait_remaining_seconds))
        ext_deadline = disk_deadline if ext_deadline is None else max(ext_deadline, disk_deadline)
    if ext_deadline is not None:
        required = (ext_deadline - turn.last_progress_at) + SCHEDULE_WAIT_GRACE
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
    base_delay = max(0.0, float(WAIT_HEARTBEAT_INITIAL_DELAY))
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
                idle_for < WAIT_HEARTBEAT_INTERVAL
                or now_mono - last_heartbeat < WAIT_HEARTBEAT_INTERVAL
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
            return max(0.02, float(WAIT_HEARTBEAT_INTERVAL))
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


_LOG_LOCK = threading.Lock()


def _log_path() -> Path:
    return _paths.ADMIN_DATA / "logs" / "agy-acp.log"


def _append_log(line: str) -> None:
    try:
        path = _log_path()
        with _LOG_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                backup = path.with_suffix(".log.1")
                try:
                    path.replace(backup)
                except OSError:
                    pass
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with path.open("a", encoding="utf-8", errors="replace") as fp:
                fp.write(f"[{stamp}] {line}\n")
    except OSError:
        pass


def _drain_stderr_pipe(stream: Any, session_id: str) -> None:
    """Drain child ACP stderr via pipe into rotating log so Windows never locks agy-acp.log."""
    if stream is None:
        return
    try:
        for raw_line in stream:
            text = raw_line.rstrip("\r\n") if isinstance(raw_line, str) else ""
            if text:
                _append_log(f"[stderr:{session_id[:8]}] {text[:1000]}")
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
        interval = max(0.05, float(LIVE_COMMAND_PROBE_INTERVAL))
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


class AgySessionWorker:
    """Long-lived JSON-RPC over stdio worker bound to one `(profile_id, session_id)`."""

    def __init__(
        self,
        *,
        profile_id: str,
        session_id: str,
        workspace: Path,
        executable: str,
        version: str | None,
        skip_permissions: bool = False,
        grants: RuntimeGrants | None = None,
        on_models: Callable[[list[dict[str, str]]], None] | None = None,
        on_commands: Callable[[list[dict[str, Any]]], None] | None = None,
        on_retire: Callable[["AgySessionWorker"], None] | None = None,
        on_async_wakeup: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None,
        on_async_disconnect: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None,
        on_approval_changed: Callable[["AgySessionWorker"], None] | None = None,
        on_watch_state_changed: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None,
        on_session_title: Callable[["AgySessionWorker", str], None] | None = None,
        on_session_mode: Callable[["AgySessionWorker", str], None] | None = None,
        on_session_context: Callable[["AgySessionWorker", int, int], None] | None = None,
    ):
        self.profile_id = profile_id
        self.session_id = session_id
        self.workspace = workspace
        self.executable = executable
        self.version = version
        self.skip_permissions = bool(skip_permissions)
        self._on_models = on_models
        self._on_commands = on_commands
        self._on_retire = on_retire
        self._on_async_wakeup = on_async_wakeup
        self._on_async_disconnect = on_async_disconnect
        self._on_approval_changed = on_approval_changed
        self._on_watch_state_changed = on_watch_state_changed
        self._on_session_title = on_session_title
        self._on_session_mode = on_session_mode
        self._on_session_context = on_session_context
        self.last_context: tuple[int, int] | None = None

        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._watch_lock = threading.Lock()
        self._next_id = 1
        self._pending_rpcs: dict[int, tuple[threading.Event, dict[str, Any], threading.Event | None]] = {}

        self.proc: subprocess.Popen | None = None
        self._process_group: child_job.ProcessGroupHandle | None = None
        self._baseline_child_pids: set[int] = set()
        self.temp_dir: Path | None = None
        self._lock_id: str = profile_id
        self._profile_lock_held = False
        self.acp_session_id: str | None = None
        self.init_result: dict[str, Any] = {}
        self.setup_result: dict[str, Any] = {}
        self.grants = grants if grants is not None else RuntimeGrants()
        self.approvals = ApprovalBroker()
        self.subagent_tracker = SubagentSessionTracker()
        self._policy_mode: str = "accept-edits"
        self._policy_permission_mode: str = "full-access" if self.skip_permissions else "auto-accept-edits"
        self._pre_plan_permission_mode: str | None = None
        self._policy_allowed_roots: list[Path] = [workspace]
        self.active_turn: _ActiveTurn | None = None
        self.add_dirs: tuple[str, ...] = ()
        self.last_used = time.monotonic()
        self._closed = False
        self._retired = False
        self._dirty = False
        self.resumed_fallback = False
        self._resume_fallback_reason: str | None = None
        self.loaded_orchestrator: tuple[str | None, str | None] | None = None
        self._abort_event = threading.Event()
        self._disconnected_event = threading.Event()
        self._exit_pending: threading.Event | None = None
        self._reader_thread: threading.Thread | None = None
        self._watch_state: Literal["none", "handoff_pending", "watching", "waking"] = "none"
        self._watch_buffer: list[dict[str, Any]] = []
        self._watch_context: dict[str, Any] | None = None
        self._watch_entered_at: float = 0.0
        self._last_watch_reported_state: str | None = None
        self._last_watch_reported_sig: Any = None
        self._watch_attach_event = threading.Event()

    def is_alive(self) -> bool:
        return (
            not self._closed
            and not self._disconnected_event.is_set()
            and self.proc is not None
            and self.proc.poll() is None
            and bool(self.acp_session_id)
        )

    def _list_worker_descendant_pids(self) -> list[int] | None:
        """Return live descendant PIDs of the ACP worker, or None when OS probing is unavailable."""
        with self._proc_lock:
            proc = self.proc
            group = self._process_group
        if proc is None:
            return None
        root_pid = getattr(proc, "pid", None)
        if not isinstance(root_pid, int) or root_pid <= 0:
            return None
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn):
            try:
                if poll_fn() is not None:
                    return []
            except Exception:
                pass
        if group is not None and group.has_job:
            member_pids = group.live_member_pids()
            if member_pids is not None:
                return [p for p in member_pids if p > 0 and p != root_pid]
        if not isinstance(proc, subprocess.Popen):
            return None
        try:
            import psutil

            children = psutil.Process(root_pid).children(recursive=True)
        except Exception as exc:
            if exc.__class__.__name__ == "NoSuchProcess":
                return []
            return None
        out: list[int] = []
        for child in children:
            c_pid = getattr(child, "pid", None)
            if isinstance(c_pid, int) and c_pid > 0 and c_pid != root_pid:
                out.append(c_pid)
        return out

    def _snapshot_baseline_children(self) -> None:
        pids = self._list_worker_descendant_pids()
        self._baseline_child_pids = set(pids) if pids else set()

    def _probe_live_command_children(self) -> bool | None:
        """Return True if the ACP worker has live non-baseline, non-console child processes.

        Returns False when OS inspection cleanly finds zero active command children,
        or None when OS inspection is unavailable (e.g. mocked test workers / access denied).
        """
        pids = self._list_worker_descendant_pids()
        if pids is None:
            return None
        baseline = self._baseline_child_pids
        candidates = [p for p in pids if p not in baseline]
        if not candidates:
            return False
        try:
            import psutil
        except Exception:
            return True
        zombie_status = getattr(psutil, "STATUS_ZOMBIE", "zombie")
        for pid in candidates:
            try:
                proc_info = psutil.Process(pid)
                if proc_info.status() == zombie_status:
                    continue
                name = str(proc_info.name() or "").strip().lower()
                if name in _CONSOLE_HELPER_PROCESS_NAMES:
                    continue
                return True
            except psutil.NoSuchProcess:
                continue
            except getattr(psutil, "ZombieProcess", Exception):
                continue
            except psutil.AccessDenied:
                return True
            except Exception:
                return True
        return False

    def is_background_watching(self) -> bool:
        with self._watch_lock:
            return self._watch_state in ("handoff_pending", "watching", "waking")

    def apply_live_policy(
        self,
        mode: str | None = None,
        permission_mode: str | None = None,
    ) -> dict[str, Any]:
        """Hot-update in-memory permission policy on a live worker when safe.

        Asymmetric security invariant:
        - Downgrading a `--dangerously-skip-permissions` worker (`skip_permissions=True`)
          to a restricted policy cannot be enforced in-process and must wait for process replacement.
        - Updating a restricted worker (`skip_permissions=False`) — including upgrading to
          `full-access` — is safe because every tool call already routes through GA-Hub's
          `evaluate_permission()`. Any queued non-question approvals now permitted by the new
          policy are auto-approved immediately to unblock stalled subagents.
        """
        eff_mode = mode if mode in ("plan", "accept-edits") else self._policy_mode
        eff_perm = default_permission_mode(eff_mode, permission_mode if permission_mode is not None else self._policy_permission_mode)
        if self.skip_permissions and eff_perm != "full-access":
            if self.protection_reason(refresh_disk=False) is None:
                self._dirty = True
            return {"applied": False, "requires_restart": True, "auto_approved": 0}

        self._policy_mode = eff_mode
        self._policy_permission_mode = eff_perm
        if eff_mode != "plan":
            self._pre_plan_permission_mode = eff_perm
        turn = self.active_turn
        if turn is not None:
            turn.mode = eff_mode
            turn.permission_mode = eff_perm
        with self._watch_lock:
            if isinstance(self._watch_context, dict):
                self._watch_context["mode"] = eff_mode
                self._watch_context["permission_mode"] = eff_perm

        eff_roots = list(turn.allowed_roots) if turn is not None else list(self._policy_allowed_roots)
        eff_workspace = turn.workspace if turn is not None else self.workspace

        def _now_allowed(item: Any) -> bool:
            raw_params = getattr(item, "raw_params", None)
            if isinstance(raw_params, dict):
                return evaluate_permission(
                    eff_mode,
                    eff_perm,
                    raw_params,
                    self.grants,
                    eff_workspace,
                    eff_roots[1:],
                ) == "allow"
            return eff_perm == "full-access"

        auto_approved = self.approvals.auto_approve_matching(_now_allowed)
        return {"applied": True, "requires_restart": False, "auto_approved": auto_approved}

    def protection_reason(self, *, refresh_disk: bool = False) -> str | None:
        """Unified guard predicate used by reaper, stop/restart, profile switch, orchestrator, GC, and login."""
        if self._closed or self._dirty:
            return None
        if self.active_turn is not None:
            return "active_turn"
        if self.approvals.has_pending():
            return "pending_approval"
        if self.is_background_watching():
            return "background_watching"
        summary = (
            self.subagent_tracker.snapshot(agy_profile.workspace_app_data_dir(), self.acp_session_id)
            if refresh_disk
            else self.subagent_tracker.cached_summary()
        )
        if summary.state == "blocked":
            return "subagent_blocked"
        if summary.state == "working":
            return "subagent_working"
        return None

    def arm_watch_wakeup(self) -> bool:
        """Phase-2 handoff completion: open wakeup dispatch only after caller finalized SQLite run status."""
        wake_cb: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None
        wake_ctx: dict[str, Any] | None = None
        with self._watch_lock:
            if self._watch_state != "handoff_pending":
                return self._watch_state in ("watching", "waking")
            if self._closed or self._dirty or self._abort_event.is_set() or self._disconnected_event.is_set():
                self._watch_state = "none"
                self._watch_buffer.clear()
                self._watch_context = None
                self._watch_attach_event.set()
                return False
            self._watch_state = "watching"
            if self._watch_buffer and self._on_async_wakeup is not None:
                wake_cb, wake_ctx = self._trigger_watch_wakeup_locked()
        if wake_cb is not None and wake_ctx is not None:
            threading.Thread(
                target=wake_cb,
                args=(self, wake_ctx),
                name="agy-async-wakeup",
                daemon=True,
            ).start()
        return True

    def cancel_watch_mode(self) -> None:
        with self._watch_lock:
            self._watch_state = "none"
            self._watch_buffer.clear()
            self._watch_context = None
            self._last_watch_reported_state = None
            self._last_watch_reported_sig = None
            self._watch_attach_event.set()

    def abort_watch_waking(self) -> None:
        with self._watch_lock:
            if self._watch_state == "waking":
                self._watch_state = "none"
                # Keep _watch_buffer intact when preempted by a concurrent submit() so
                # run_turn() can still replay any buffered frames; clear only when no turn is imminent.
                self._watch_context = None
                self._last_watch_reported_state = None
                self._last_watch_reported_sig = None
                self._watch_attach_event.set()

    def _trigger_watch_wakeup_locked(
        self,
    ) -> tuple[Callable[["AgySessionWorker", dict[str, Any]], None] | None, dict[str, Any] | None]:
        if self._watch_state == "watching" and self._on_async_wakeup is not None:
            self._watch_state = "waking"
            self._watch_attach_event.clear()
            return self._on_async_wakeup, dict(self._watch_context or {})
        return None, None

    def _send_frame(self, frame: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise AgyProfileError(503, "Agy ACP 进程未运行")
        line = json.dumps(frame, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError as exc:
                raise AgyProfileError(503, "Agy ACP 输入通道已断开") from exc

    def _wake_pending_rpcs(self, message: str) -> None:
        with self._rpc_lock:
            items = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for entry in items:
            ev, box = entry[0], entry[1]
            wake_ev = entry[2] if len(entry) > 2 else None
            box.setdefault("error", {"code": -32000, "message": message})
            ev.set()
            if wake_ev is not None:
                wake_ev.set()

    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = INIT_TIMEOUT,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if self._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            self._dirty = True
            raise AgyProfileError(499, "Agy 任务已取消")
        wake_ev = threading.Event()
        with self._rpc_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending_rpcs[req_id] = (ev, box, wake_ev)
        try:
            self._send_frame({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except BaseException:
            with self._rpc_lock:
                self._pending_rpcs.pop(req_id, None)
            raise
        deadline = time.monotonic() + timeout
        while not ev.is_set():
            if self._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                with self._rpc_lock:
                    self._pending_rpcs.pop(req_id, None)
                self._dirty = True
                raise AgyProfileError(499, "Agy 任务已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._rpc_lock:
                    self._pending_rpcs.pop(req_id, None)
                raise AgyProfileError(504, f"Agy ACP {method} 超时")
            step = min(remaining, 0.05 if cancel_event is not None else 0.2)
            ev.wait(step)
        if "error" in box:
            err = box["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else None
            if self._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                self._dirty = True
                raise AgyProfileError(499, "Agy 任务已取消")
            raise AgyProfileError(502, f"Agy ACP {method} 失败 ({code}): {msg}")
        return box.get("result") or {}

    def _reply(self, req_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> None:
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            frame["error"] = error
        else:
            frame["result"] = result
        try:
            self._send_frame(frame)
        except AgyProfileError:
            pass

    def _read_loop(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                if self._closed:
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if "id" in frame and "method" not in frame:
                    rid = frame["id"]
                    with self._rpc_lock:
                        entry = self._pending_rpcs.pop(rid, None)
                    if entry is not None:
                        ev, box = entry[0], entry[1]
                        wake_ev = entry[2] if len(entry) > 2 else None
                        if "error" in frame:
                            box["error"] = frame["error"]
                        else:
                            box["result"] = frame.get("result")
                        ev.set()
                        if wake_ev is not None:
                            wake_ev.set()
                    continue

                method = frame.get("method")
                params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                if "id" in frame:
                    # Dispatch incoming requests onto bounded executors split between
                    # fast I/O RPCs and blocking approvals so stdout never blocks and
                    # tool bursts never spawn unbounded OS threads.
                    if method == "session/request_permission":
                        # Evaluate fast allow/deny & enqueue UI approvals on the non-blocking I/O pool
                        # so saturated blocking approval slots never starve unrelated sessions or hide prompts.
                        _submit_rpc_task("session/request_permission:eval", self._dispatch_permission_request, frame["id"], params)
                    else:
                        _submit_rpc_task(method, self._handle_incoming_request, frame["id"], method, params)
                elif method == "session/update":
                    self._handle_session_update(params)
        except OSError:
            pass
        except Exception:
            log.exception("Unhandled error in Agy ACP read loop for session %s", self.session_id)
        finally:
            rc = None
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn):
                try:
                    rc = poll_fn()
                except Exception:
                    rc = None
            turn = self.active_turn
            _append_log(
                f"acp reader eof session={self.session_id} acp_sid={self.acp_session_id} "
                f"rc={rc} active_turn={turn is not None} abort={self._abort_event.is_set()} closed={self._closed}"
            )
            if not self._closed:
                self._dirty = True
            self._disconnected_event.set()
            with self._watch_lock:
                was_watching = self._watch_state in ("handoff_pending", "watching", "waking")
                disc_ctx = dict(self._watch_context or {}) if was_watching else None
                disc_cb = self._on_async_disconnect if was_watching else None
                self._watch_state = "none"
                self._watch_buffer.clear()
                self._watch_context = None
                self._last_watch_reported_state = None
                self._watch_attach_event.set()
            # Wake any pending RPC callers and approvals on unexpected exit.
            self._wake_pending_rpcs("Agy ACP 连接已关闭")
            self.approvals.cancel_all()
            if turn is not None:
                if self._abort_event.is_set():
                    turn.cancel_pending(force=True)
                else:
                    turn.wake_on_disconnect()
            elif was_watching and not self._closed:
                self._dirty = True
                if disc_cb is not None and disc_ctx is not None:
                    threading.Thread(
                        target=disc_cb,
                        args=(self, disc_ctx),
                        name="agy-async-disconnect",
                        daemon=True,
                    ).start()

    @staticmethod
    def _deliver_update_to_turn(turn: _ActiveTurn, update: dict[str, Any]) -> None:
        update_kind = update.get("sessionUpdate")
        if update_kind in PROMPT_ACTIVITY_UPDATES:
            turn.touch()
        lock = getattr(turn, "event_lock", None)
        if lock is not None:
            with lock:
                repaired = turn.read_repair.track_update(update)
                for evt in turn.normalizer.normalize(repaired):
                    try:
                        turn.on_event(evt)
                    except Exception:
                        log.debug("Failed to deliver ACP session update", exc_info=True)
        else:
            repaired = turn.read_repair.track_update(update)
            for evt in turn.normalizer.normalize(repaired):
                try:
                    turn.on_event(evt)
                except Exception:
                    log.debug("Failed to deliver ACP session update", exc_info=True)
        if update_kind == "usage_update" and getattr(turn.normalizer, "prompt_settled", False):
            wake_ev = getattr(turn, "wake_event", None)
            if wake_ev is not None:
                wake_ev.set()

    def _handle_session_update(self, params: dict[str, Any]) -> None:
        update = params.get("update")
        if not isinstance(update, dict):
            return
        # Command snapshots may arrive before, during, or between active turns.
        update_kind = update.get("sessionUpdate")
        if update_kind == "available_commands_update":
            cmds = update.get("availableCommands")
            if isinstance(cmds, list) and self._on_commands:
                self._on_commands(cmds)
        idle_title: str | None = None
        idle_mode: str | None = None
        idle_context: tuple[int, int] | None = None
        parsed_context: tuple[int, int] | None = None
        if update_kind == "usage_update":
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
                parsed_context = (raw_used, raw_size)
        mapped_mode = (
            map_acp_mode_to_hub_mode(update.get("currentModeId"))
            if update_kind == "current_mode_update"
            else None
        )
        wake_cb: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None
        wake_ctx: dict[str, Any] | None = None
        with self._watch_lock:
            turn = self.active_turn
            if parsed_context is not None:
                if turn is None:
                    if parsed_context != self.last_context:
                        self.last_context = parsed_context
                        idle_context = parsed_context
                else:
                    self.last_context = parsed_context
            if mapped_mode is not None:
                prev_mode = self._policy_mode
                prev_perm = self._policy_permission_mode
                self._policy_mode = mapped_mode
                if mapped_mode == "plan":
                    if prev_mode != "plan" and prev_perm != "approval-required":
                        self._pre_plan_permission_mode = prev_perm
                    new_perm = "approval-required"
                    self._policy_permission_mode = new_perm
                    if self.skip_permissions and self._watch_state == "none":
                        # A --dangerously-skip-permissions worker cannot intercept tool approvals;
                        # mark dirty when not actively background-watching so protection isn't dropped mid-watch.
                        self._dirty = True
                elif prev_mode == "plan":
                    restored = self._pre_plan_permission_mode
                    if restored not in ("auto-accept-edits", "approval-required", "full-access"):
                        restored = "full-access" if self.skip_permissions else "auto-accept-edits"
                    self._policy_permission_mode = restored
                if turn is not None:
                    turn.mode = mapped_mode
                    turn.permission_mode = self._policy_permission_mode
            if turn is None:
                if update_kind == "session_info_update":
                    raw_title = update.get("title")
                    if isinstance(raw_title, str):
                        cleaned = " ".join(raw_title.split()).strip()
                        if cleaned:
                            idle_title = cleaned[:120]
                elif mapped_mode is not None:
                    idle_mode = mapped_mode
                if self._watch_state in ("handoff_pending", "watching", "waking") and update_kind in PROMPT_ACTIVITY_UPDATES:
                    if len(self._watch_buffer) >= _MAX_WATCH_BUFFER_FRAMES:
                        self._watch_buffer.pop(0)
                    self._watch_buffer.append(dict(update))
                    if self._watch_state == "watching":
                        wake_cb, wake_ctx = self._trigger_watch_wakeup_locked()
                elif idle_title is None and idle_mode is None and idle_context is None:
                    return
        if turn is not None:
            self._deliver_update_to_turn(turn, update)
        elif idle_title is not None:
            cb = self._on_session_title
            if cb is not None:
                try:
                    cb(self, idle_title)
                except Exception:
                    log.debug("Failed notifying session title update for session %s", self.session_id, exc_info=True)
        elif idle_mode is not None:
            cb_mode = self._on_session_mode
            if cb_mode is not None:
                try:
                    cb_mode(self, idle_mode)
                except Exception:
                    log.debug("Failed notifying session mode update for session %s", self.session_id, exc_info=True)
        elif idle_context is not None:
            cb_ctx = self._on_session_context
            if cb_ctx is not None:
                try:
                    cb_ctx(self, idle_context[0], idle_context[1])
                except Exception:
                    log.debug("Failed notifying session context update for session %s", self.session_id, exc_info=True)
        elif wake_cb is not None and wake_ctx is not None:
            threading.Thread(
                target=wake_cb,
                args=(self, wake_ctx),
                name="agy-async-wakeup",
                daemon=True,
            ).start()

    def _notify_approval_changed(self) -> None:
        cb = self._on_approval_changed
        if cb is not None:
            try:
                cb(self)
            except Exception:
                log.debug("Failed notifying approval queue change for session %s", self.session_id, exc_info=True)

    def _handle_incoming_request(self, req_id: Any, method: Any, params: dict[str, Any]) -> None:
        turn = self.active_turn
        if method == "fs/read_text_file":
            if turn is not None:
                turn.begin_incoming_request()
            try:
                roots = turn.allowed_roots if turn else list(self._policy_allowed_roots)
                res, err = handle_read_text_file(params, roots)
                target_path = str(params.get("path") or "")
                if turn is not None and target_path:
                    lock = getattr(turn, "event_lock", None)
                    if lock is not None:
                        with lock:
                            completed_tid = turn.read_repair.attempted(target_path, err is None)
                            if completed_tid:
                                for evt in turn.normalizer.normalize({
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": completed_tid,
                                    "status": "completed",
                                }):
                                    turn.on_event(evt)
                    else:
                        completed_tid = turn.read_repair.attempted(target_path, err is None)
                        if completed_tid:
                            for evt in turn.normalizer.normalize({
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": completed_tid,
                                "status": "completed",
                            }):
                                turn.on_event(evt)
                self._reply(req_id, result=res, error=err)
            finally:
                if turn is not None:
                    turn.end_incoming_request()
            return

        if method == "session/request_permission":
            self._handle_permission_request(req_id, params, async_wait=False)
            return

        self._reply(req_id, error={"code": -32601, "message": f"Method not implemented: {method}"})

    def _dispatch_permission_request(self, req_id: Any, params: dict[str, Any]) -> None:
        self._handle_permission_request(req_id, params, async_wait=True)

    def _handle_permission_request(
        self,
        req_id: Any,
        params: dict[str, Any],
        *,
        async_wait: bool,
    ) -> None:
        turn = self.active_turn
        if self._closed or self._abort_event.is_set():
            return
        if turn is not None and turn.cancelled:
            self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
            return

        eff_mode = turn.mode if turn is not None else self._policy_mode
        eff_perm = turn.permission_mode if turn is not None else self._policy_permission_mode
        eff_roots = list(turn.allowed_roots) if turn is not None else list(self._policy_allowed_roots)
        eff_workspace = turn.workspace if turn is not None else self.workspace

        if turn is not None:
            turn.begin_incoming_request()
        handed_off = False
        try:
            disposition = evaluate_permission(
                eff_mode,
                eff_perm,
                params,
                self.grants,
                eff_workspace,
                eff_roots[1:],
            )
            prompt_info = extract_permission_prompt(
                params,
                make_pre_edit_reader(eff_workspace),
                app_data_dir=agy_profile.workspace_app_data_dir(),
                root_session_id=self.acp_session_id,
                workspace=eff_workspace,
            )
            option_map = prompt_info["option_map"]

            if disposition == "allow":
                allow_oid = option_map.get("allow") or option_map.get("allow_always")
                if allow_oid:
                    self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": allow_oid}})
                    return
            if disposition == "deny":
                if turn is not None:
                    turn.had_denied_approval = True
                if prompt_info.get("prompt_type") == "question":
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                    return
                allow_oids = {
                    oid
                    for oid in (option_map.get("allow"), option_map.get("allow_always"))
                    if oid
                }
                default_oid = prompt_info.get("default_option")
                reject_oid = (
                    option_map.get("reject")
                    or option_map.get("reject_always")
                    or (default_oid if default_oid and default_oid not in allow_oids else None)
                )
                log.warning(
                    "Agy ACP auto-denied catastrophic request session=%s kind=%s title=%s command=%s",
                    self.acp_session_id or "",
                    prompt_info.get("tool_kind"),
                    prompt_info.get("title"),
                    str(prompt_info.get("command") or "")[:200],
                )
                if reject_oid:
                    self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": reject_oid}})
                else:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return

            # Concurrent FIFO queue on worker: supports parallel subagents & background watch without overwrite.
            pending = self.approvals.enqueue(prompt_info, raw_params=params)
            view = pending.public_view()
            queue_views = self.approvals.list_views()
            active_turn = self.active_turn
            if active_turn is not None and not active_turn.cancelled:
                active_turn.touch()
                active_turn.on_event({"seq": 0, "type": "approval.requested", "approval": view})
                active_turn.on_event({"seq": 0, "type": "approval.queue_updated", "approvals": queue_views})
            self._notify_approval_changed()

            if async_wait:
                handed_off = True
                try:
                    _get_rpc_executor("session/request_permission").submit(
                        self._await_and_reply_permission,
                        req_id,
                        pending,
                        prompt_info,
                        turn,
                    )
                except RuntimeError:
                    handed_off = False
                    self.approvals.remove(pending.id)
                    self._notify_approval_changed()
                return

            handed_off = True
            self._await_and_reply_permission(req_id, pending, prompt_info, turn)
        except Exception:
            log.exception("Unhandled error handling session/request_permission for session %s", self.session_id)
            if not self._closed:
                try:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                except Exception:
                    pass
        finally:
            if turn is not None and not handed_off:
                turn.end_incoming_request()

    def _await_and_reply_permission(
        self,
        req_id: Any,
        pending: Any,
        prompt_info: dict[str, Any],
        turn: _ActiveTurn | None,
    ) -> None:
        option_map = prompt_info["option_map"]
        try:
            timed_out = False
            try:
                timed_out = not pending.event.wait(APPROVAL_TIMEOUT)
            finally:
                self.approvals.remove(pending.id)
                active_turn = self.active_turn
                if active_turn is not None:
                    active_turn.touch()
                    if not active_turn.cancelled:
                        active_turn.on_event({
                            "seq": 0,
                            "type": "approval.queue_updated",
                            "approvals": self.approvals.list_views(),
                        })
                self._notify_approval_changed()

            active_turn = self.active_turn
            if pending.decision == "cancel" or self._closed or self._abort_event.is_set() or (active_turn is not None and active_turn.cancelled):
                if active_turn is not None and pending.decision == "cancel":
                    active_turn.had_denied_approval = True
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return

            if timed_out and pending.decision is None and not pending.option_id:
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                    active_turn.had_timed_out_approval = True
                is_question = prompt_info.get("prompt_type") == "question"
                title = str(prompt_info.get("title") or "").strip()
                wait_label = _format_elapsed_cn(int(round(APPROVAL_TIMEOUT)))
                subject = "问题回答" if is_question else "审批"
                suffix = f"（{title}）" if title else ""
                notice_msg = f"{subject}等待超过 {wait_label} 未响应，已自动取消该操作{suffix}"
                reject_oid: str | None = None
                if not is_question:
                    allow_oids = {
                        oid
                        for oid in (option_map.get("allow"), option_map.get("allow_always"))
                        if oid
                    }
                    default_oid = prompt_info.get("default_option")
                    reject_oid = (
                        option_map.get("reject")
                        or option_map.get("reject_always")
                        or (default_oid if default_oid and default_oid not in allow_oids else None)
                    )
                _append_log(
                    f"approval timeout ({APPROVAL_TIMEOUT:.0f}s) auto-{'rejected' if reject_oid else 'cancelled'} "
                    f"for session {self.session_id}: {title or pending.id}"
                )
                if active_turn is not None and not active_turn.cancelled:
                    with active_turn.event_lock:
                        evt = active_turn.normalizer.emit_notice("runtime_notice", notice_msg)
                        active_turn.on_event(evt)
                if not self._closed:
                    if reject_oid:
                        # Reject only this timed-out tool call instead of sending ACP outcome="cancelled",
                        # which aborts the entire prompt turn and drops any completed background work.
                        self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": reject_oid}})
                    else:
                        self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return

            allow_oids = {
                oid
                for oid in (option_map.get("allow"), option_map.get("allow_always"))
                if oid
            }
            default_oid = prompt_info.get("default_option")
            safe_default_reject = default_oid if default_oid and default_oid not in allow_oids else None

            chosen_oid: str | None = None
            if pending.option_id and pending.option_id in option_map:
                chosen_oid = option_map[pending.option_id]
            elif prompt_info.get("prompt_type") == "question":
                # Interactive questions without a valid chosen option must always cancel rather than
                # accidentally selecting the last option.
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return
            elif pending.decision == "allow_always":
                chosen_oid = option_map.get("allow_always") or option_map.get("allow")
                if chosen_oid:
                    granted_kind = str(prompt_info.get("tool_kind") or "other")
                    self.grants.record(granted_kind)
                    if pending.persist:
                        rule = prompt_info.get("persistable_rule")
                        if isinstance(rule, str) and rule.strip():
                            try:
                                agy_profile.append_workspace_permission_allow(rule)
                            except Exception:
                                log.warning(
                                    "Failed persisting workspace permission rule %r for session %s",
                                    rule,
                                    self.session_id,
                                    exc_info=True,
                                )
                    # Unblock any other queued approvals already permitted by the newly recorded grant.
                    eff_m = active_turn.mode if active_turn is not None else self._policy_mode
                    eff_p = active_turn.permission_mode if active_turn is not None else self._policy_permission_mode
                    eff_r = list(active_turn.allowed_roots) if active_turn is not None else list(self._policy_allowed_roots)
                    eff_ws = active_turn.workspace if active_turn is not None else self.workspace

                    def _matches_new_grant(item: Any) -> bool:
                        raw_p = getattr(item, "raw_params", None)
                        if isinstance(raw_p, dict):
                            return evaluate_permission(eff_m, eff_p, raw_p, self.grants, eff_ws, eff_r[1:]) == "allow"
                        return False

                    self.approvals.auto_approve_matching(_matches_new_grant)
            elif pending.decision == "allow":
                chosen_oid = option_map.get("allow") or option_map.get("allow_always")
            elif pending.decision in ("reject", "reject_always", "deny"):
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                if pending.decision == "reject_always":
                    chosen_oid = option_map.get("reject_always") or option_map.get("reject") or safe_default_reject
                else:
                    chosen_oid = option_map.get("reject") or option_map.get("reject_always") or safe_default_reject
                if not chosen_oid:
                    if not self._closed:
                        self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                    return
            elif pending.decision is None and not pending.option_id:
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return
            if not chosen_oid:
                chosen_oid = safe_default_reject
            if not chosen_oid:
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return
            if active_turn is not None and (
                pending.decision in ("reject", "reject_always", "deny")
                or (
                    chosen_oid in (option_map.get("reject"), option_map.get("reject_always"), "reject")
                    and chosen_oid not in allow_oids
                )
            ):
                active_turn.had_denied_approval = True

            self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": chosen_oid}})
        except Exception:
            log.exception("Unhandled error handling session/request_permission for session %s", self.session_id)
            if not self._closed:
                try:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                except Exception:
                    pass
        finally:
            if turn is not None:
                turn.end_incoming_request()

    def ensure_started(self, *, resume_conversation: str | None, add_dirs: tuple[str, ...]) -> str:
        """Start (or reuse) the persistent ACP process and return the native sessionId."""
        with self._lock:
            if self._abort_event.is_set():
                self._dirty = True
                raise AgyProfileError(499, "Agy 任务已取消")
            if self._retired or self.exit_pending() or self._closed:
                raise AgyProfileError(409, "Agy 正在关闭旧会话，请稍后重试")
            if self.is_alive() and set(add_dirs).issubset(set(self.add_dirs)):
                self.last_used = time.monotonic()
                assert self.acp_session_id is not None
                return self.acp_session_id
            if self.proc is not None:
                self._teardown_locked()
                if self.exit_pending():
                    raise AgyProfileError(409, "Agy 正在关闭旧会话，请稍后重试")

            self.resumed_fallback = False
            self._resume_fallback_reason = None
            agy_profile.claim_workspace_lock()
            self._lock_id = agy_profile.WORKSPACE_LOCK_ID
            self._profile_lock_held = True
            try:
                agy_profile.prepare_workspace(self.profile_id)
                agy_profile.ensure_workspace_trusted_dir(self.workspace)
                if self._abort_event.is_set():
                    self._dirty = True
                    raise AgyProfileError(499, "Agy 任务已取消")
                try:
                    orch = agy_profile.get_orchestrator_settings(self.profile_id)
                    self.loaded_orchestrator = (orch.get("planner"), orch.get("executor"))
                except AgyProfileError:
                    self.loaded_orchestrator = (None, None)
                self.temp_dir = agy_profile.make_runtime_temp_dir(agy_profile.WORKSPACE_LOCK_ID)
                agy_profile.register_runtime_temp_dir(self.temp_dir)
                self.add_dirs = tuple(dict.fromkeys(add_dirs))
                agy_profile.require_agy_proxy()
                cmd = agy_profile.acp_spawn_command(
                    self.executable,
                    self.profile_id,
                    add_dirs=self.add_dirs,
                    sandbox=False,
                    skip_permissions=self.skip_permissions,
                )
                env = agy_profile.clean_agy_env(self.profile_id, temp_dir=self.temp_dir)
                _append_log(
                    f"spawn acp profile={self.profile_id} session={self.session_id} "
                    f"skip_permissions={self.skip_permissions} cwd={self.workspace}"
                )

                try:
                    proc = child_job.spawn(
                        cmd,
                        kind="agy-acp",
                        marker=self.executable,
                        cwd=str(self.workspace),
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        **hidden_process_kwargs(),
                    )
                    group = child_job.create_process_group(proc)
                    with self._proc_lock:
                        self.proc = proc
                        self._process_group = group
                except OSError as exc:
                    if self.temp_dir:
                        agy_profile.retire_runtime_temp_dir(self.temp_dir)
                        self.temp_dir = None
                    raise AgyProfileError(503, f"无法启动 agy acp 进程: {exc}") from exc

                self._closed = False
                self._disconnected_event.clear()
                stderr_stream = getattr(proc, "stderr", None)
                if stderr_stream is not None:
                    threading.Thread(
                        target=_drain_stderr_pipe,
                        args=(stderr_stream, self.session_id),
                        daemon=True,
                        name=f"agy-stderr-{self.session_id[:8]}",
                    ).start()
                self._reader_thread = threading.Thread(target=self._read_loop, args=(self.proc,), daemon=True)
                self._reader_thread.start()

                self.init_result = self._rpc(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                        "clientInfo": client_info_for_version(self.version),
                    },
                    timeout=INIT_TIMEOUT,
                )
                try:
                    self._rpc("authenticate", {"methodId": "oauth-personal"}, timeout=60.0)
                except AgyProfileError as exc:
                    if exc.status == 499 or self._abort_event.is_set():
                        raise
                    msg = str(exc)
                    if "-32000" in msg or "-32603" in msg or is_auth_error_text(msg):
                        raise AgyProfileError(409, "Agy 账号未登录或凭据已失效，请先完成登录。") from exc
                    # Older builds or already-authenticated setups may return non-fatal auth notices.
                    _append_log(f"authenticate note: {msg}")

                base_session: dict[str, Any] = {
                    "cwd": str(self.workspace),
                    "mcpServers": [],
                }
                if self.add_dirs:
                    base_session["additionalDirectories"] = list(self.add_dirs)

                started: dict[str, Any] | None = None
                if resume_conversation:
                    try:
                        started = self._rpc(
                            "session/resume",
                            {**base_session, "sessionId": resume_conversation},
                            timeout=RESUME_TIMEOUT,
                        )
                        if not isinstance(started.get("sessionId"), str) or not started["sessionId"]:
                            started = {"sessionId": resume_conversation, **started}
                    except AgyProfileError as exc:
                        if exc.status == 499 or self._abort_event.is_set():
                            raise
                        caps = self.init_result.get("agentCapabilities") if isinstance(self.init_result, dict) else None
                        if isinstance(caps, dict) and caps.get("loadSession") is True:
                            try:
                                started = self._rpc(
                                    "session/load",
                                    {**base_session, "sessionId": resume_conversation},
                                    timeout=RESUME_TIMEOUT,
                                )
                                if not isinstance(started.get("sessionId"), str) or not started["sessionId"]:
                                    started = {"sessionId": resume_conversation, **started}
                                _append_log(f"session/resume recovered via session/load ({resume_conversation})")
                            except AgyProfileError as load_exc:
                                if load_exc.status == 499 or self._abort_event.is_set():
                                    raise
                                started = None
                                self.resumed_fallback = True
                                self._resume_fallback_reason = str(exc)
                                _append_log(f"session/resume+load fallback to session/new ({resume_conversation}): {exc}; load={load_exc}")
                        else:
                            self.resumed_fallback = True
                            self._resume_fallback_reason = str(exc)
                            _append_log(f"session/resume fallback to session/new ({resume_conversation}): {exc}")
                            started = None

                if started is None:
                    started = self._rpc("session/new", base_session, timeout=60.0)

                sid = started.get("sessionId")
                if not isinstance(sid, str) or not sid:
                    raise AgyProfileError(502, "Agy ACP 未返回有效的 sessionId")
                self.acp_session_id = sid
                self.setup_result = started
                self._snapshot_baseline_children()
                _sync_profile_tier_from_setup(self.profile_id, started)
                models = extract_enriched_model_catalog_from_setup(started)
                if models and self._on_models:
                    self._on_models(models)
                self.last_used = time.monotonic()
                return sid
            except BaseException:
                self._teardown_locked(force=self._abort_event.is_set())
                raise


    def _retire(self, *, force: bool = True) -> None:
        _append_log(
            f"retire acp worker session={self.session_id} acp_sid={self.acp_session_id} "
            f"force={force} dirty={self._dirty}"
        )
        if self._on_retire is not None:
            self._on_retire(self)
        else:
            self.close(force=force)

    def _dispatch_prompt(
        self,
        turn: _ActiveTurn,
        acp_sid: str,
        blocks: list[dict[str, Any]],
    ) -> tuple[int, threading.Event, dict[str, Any]]:
        with self._rpc_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending_rpcs[req_id] = (ev, box, turn.wake_event)

        with turn.prompt_lock:
            prev = (
                (turn.current_prompt_req_id, turn.current_prompt_event, turn.current_prompt_box)
                if turn.current_prompt_req_id is not None and turn.current_prompt_event is not None
                else None
            )
            if prev is not None:
                turn.superseded_prompts.append(prev)
            prev_seq = turn.prompt_seq
            prev_settled = turn.normalizer.prompt_settled
            prev_reply_open = turn.normalizer.reply_open
            turn.prompt_seq += 1
            turn.current_prompt_req_id = req_id
            turn.current_prompt_event = ev
            turn.current_prompt_box = box
            turn.normalizer.prompt_settled = False
            turn.normalizer.reply_open = False

        turn.prompt_dispatching.set()
        with turn.event_lock:
            turn.normalizer.mark_llm_wait_start()
        try:
            self._send_frame({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/prompt",
                "params": {"sessionId": acp_sid, "prompt": blocks},
            })
        except BaseException:
            turn.prompt_dispatching.clear()
            with turn.event_lock:
                turn.normalizer.clear_llm_wait()
            with self._rpc_lock:
                self._pending_rpcs.pop(req_id, None)
            with turn.prompt_lock:
                if turn.current_prompt_req_id == req_id:
                    if prev is not None:
                        if turn.superseded_prompts and turn.superseded_prompts[-1][0] == prev[0]:
                            turn.superseded_prompts.pop()
                        turn.current_prompt_req_id, turn.current_prompt_event, turn.current_prompt_box = prev
                    else:
                        turn.current_prompt_req_id = None
                        turn.current_prompt_event = None
                        turn.current_prompt_box = {}
                    turn.prompt_seq = prev_seq
                    turn.normalizer.prompt_settled = prev_settled
                    turn.normalizer.reply_open = prev_reply_open
            raise

        turn.prompt_queued.set()
        turn.prompt_dispatching.clear()
        turn.touch()
        return req_id, ev, box

    def steer_turn(
        self,
        *,
        prompt_text: str,
        staged_paths: list[Path],
        attachments: list[dict[str, Any]],
        allowed_roots: list[Path],
    ) -> dict[str, Any]:
        """Steer the active ACP turn via a new `session/prompt` (`agy >= 1.5.0`)."""
        if self._closed or self._abort_event.is_set() or not self.is_alive() or not self.acp_session_id:
            raise AgyProfileError(409, "当前会话进程未运行，请重试或重连会话。")
        turn = self.active_turn
        if turn is None or turn.cancelled or not turn.prompt_queued.is_set():
            raise AgyProfileError(409, "当前任务尚未就绪或已结束，请直接发送新消息。")

        init_info = self.init_result.get("agentInfo") if isinstance(self.init_result, dict) else None
        probe_init = (
            self.init_result
            if isinstance(init_info, dict) and isinstance(init_info.get("version"), str) and init_info.get("version")
            else {"agentInfo": {"version": self.version}}
        )
        if not supports_prompt_steering(probe_init):
            raise AgyProfileError(409, "当前 agy 版本不支持运行中插话纠偏，请加入排队等待本轮结束。")

        with turn._perm_lock:
            for root in allowed_roots:
                if root not in turn.allowed_roots:
                    turn.allowed_roots.append(root)

        caps = self.init_result.get("agentCapabilities") if isinstance(self.init_result, dict) else {}
        prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else {}
        blocks = build_prompt_blocks(prompt_text, staged_paths, attachments, prompt_caps)

        lock = getattr(turn, "event_lock", None)
        if lock is not None:
            with lock:
                for evt in turn.normalizer.emit_steer(prompt_text):
                    turn.on_event(evt)
        else:
            for evt in turn.normalizer.emit_steer(prompt_text):
                turn.on_event(evt)

        if not (prompt_text or "").strip().lower().startswith("/compact"):
            turn.is_compact_prompt = False

        self._dispatch_prompt(turn, self.acp_session_id, blocks)
        return {"steered": True, "prompt_seq": turn.prompt_seq}

    def _switch_model_rpc(
        self,
        acp_sid: str,
        model_id: str,
        config_option_id: str | None,
        turn: _ActiveTurn,
    ) -> None:
        if config_option_id:
            res = self._rpc(
                "session/set_config_option",
                {"sessionId": acp_sid, "configId": config_option_id, "value": model_id},
                timeout=20.0,
                cancel_event=turn.cancel_event,
            )
            if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
                self.setup_result = {**self.setup_result, "configOptions": res["configOptions"]}
                with turn.event_lock:
                    turn.normalizer.config_options = res["configOptions"]
        else:
            res = self._rpc(
                "session/set_model",
                {"sessionId": acp_sid, "modelId": model_id},
                timeout=20.0,
                cancel_event=turn.cancel_event,
            )
            if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
                self.setup_result = {**self.setup_result, "configOptions": res["configOptions"]}
                with turn.event_lock:
                    turn.normalizer.config_options = res["configOptions"]

    def _apply_model_and_effort(
        self,
        turn: _ActiveTurn,
        acp_sid: str,
        model: str,
        effort: str,
        allow_auto_fallback: bool | None,
        notices: list[str],
    ) -> tuple[str | None, dict[str, Any] | None]:
        cfg = agy_models.load_models_config()
        defs = cfg.get("defaults") or {}
        auto_fb = bool(defs.get("allow_auto_fallback", True)) if allow_auto_fallback is None else bool(allow_auto_fallback)
        default_model = str(defs.get("model") or agy_models.DEFAULT_MODEL_ID)
        aliases = cfg.get("aliases") or {}

        try:
            plan = resolve_model_target(
                self.setup_result,
                model,
                effort,
                default_model=default_model,
                aliases=aliases,
                allow_auto_fallback=auto_fb,
            )
        except AgyModelSelectionError as exc:
            _append_log(f"model selection rejected ({model}): {exc}")
            with turn.event_lock:
                for evt in turn.normalizer.finish_turn():
                    turn.on_event(evt)
            return None, {
                "status": "rejected",
                "conversation_id": acp_sid,
                "answer": None,
                "progress_messages": [],
                "error": str(exc),
                "effective_model": model,
                "fallback_notice": None,
                "usage": {},
            }

        target_model = str(plan["target_model"])
        resolved_effort = str(plan["resolved_effort"])
        use_cfg_id: str | None = plan["use_config_option_id"]
        if plan["alias_from"]:
            msg = f"模型「{plan['alias_from']}」已按本地映射切换为「{target_model}」"
            notices.append(msg)
            evt = turn.normalizer.emit_notice("runtime_notice", msg)
            with turn.event_lock:
                turn.on_event(evt)
        if plan["fallback_reason"]:
            msg = f"{plan['fallback_reason']}，已自动回退至「{target_model}」执行"
            notices.append(msg)
            _append_log(f"model auto-fallback: {model} -> {target_model} ({plan['fallback_reason']})")
            evt = turn.normalizer.emit_notice("runtime_notice", msg)
            with turn.event_lock:
                turn.on_event(evt)

        if turn.cancelled or self._abort_event.is_set():
            return None, {
                "status": "cancelled",
                "conversation_id": acp_sid,
                "answer": None,
                "progress_messages": [],
                "effective_model": target_model,
                "fallback_notice": "；".join(notices) if notices else None,
                "usage": {},
            }

        effective_model = target_model
        try:
            self._switch_model_rpc(acp_sid, target_model, use_cfg_id, turn)
        except AgyProfileError as exc:
            if exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                self._dirty = True
                return None, {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": effective_model,
                    "fallback_notice": "；".join(notices) if notices else None,
                    "usage": {},
                }
            switched_fb = False
            model_opt = find_model_config_option(turn.normalizer.config_options or self.setup_result.get("configOptions"))
            if use_cfg_id is None and isinstance(model_opt, dict) and isinstance(model_opt.get("id"), str):
                try:
                    self._switch_model_rpc(acp_sid, target_model, str(model_opt["id"]), turn)
                    switched_fb = True
                except AgyProfileError as cfg_exc:
                    if cfg_exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                        self._dirty = True
                        return None, {
                            "status": "cancelled",
                            "conversation_id": acp_sid,
                            "answer": None,
                            "progress_messages": [],
                            "effective_model": effective_model,
                            "fallback_notice": "；".join(notices) if notices else None,
                            "usage": {},
                        }
            if auto_fb and not switched_fb:
                for fb in plan["fallback_candidates"]:
                    if turn.cancelled or self._abort_event.is_set():
                        break
                    try:
                        self._switch_model_rpc(acp_sid, fb, use_cfg_id, turn)
                    except AgyProfileError as fb_exc:
                        if fb_exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                            self._dirty = True
                            return None, {
                                "status": "cancelled",
                                "conversation_id": acp_sid,
                                "answer": None,
                                "progress_messages": [],
                                "effective_model": fb,
                                "fallback_notice": "；".join(notices) if notices else None,
                                "usage": {},
                            }
                        continue
                    effective_model = fb
                    switched_fb = True
                    msg = f"模型「{target_model}」切换失败，已自动回退至「{fb}」执行（{exc}）"
                    notices.append(msg)
                    _append_log(f"session/set_model fallback {target_model} -> {fb}: {exc}")
                    evt = turn.normalizer.emit_notice("runtime_notice", msg)
                    with turn.event_lock:
                        turn.on_event(evt)
                    break
            if not switched_fb:
                _append_log(f"session/set_model({target_model}) rejected: {exc}")
                with turn.event_lock:
                    for evt in turn.normalizer.finish_turn():
                        turn.on_event(evt)
                return None, {
                    "status": "rejected",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "error": f"当前账号拒绝使用模型「{model}」：{exc}。请切换其他可用模型后重试。",
                    "effective_model": model,
                    "fallback_notice": None,
                    "usage": {},
                }

        live_config = turn.normalizer.config_options or self.setup_result.get("configOptions")
        effort_call, effort_notice = select_effort_call_for_config(live_config, effective_model, resolved_effort)
        effective_effort = resolved_effort
        if effort_notice:
            notices.append(effort_notice)
            _append_log(effort_notice)
            evt = turn.normalizer.emit_notice("runtime_notice", effort_notice)
            with turn.event_lock:
                turn.on_event(evt)
        if effort_call is not None:
            if turn.cancelled or self._abort_event.is_set():
                return None, {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": effective_model,
                    "fallback_notice": "；".join(notices) if notices else None,
                    "usage": {},
                }
            rpc_method, rpc_params = effort_call
            try:
                self._rpc(
                    rpc_method,
                    {"sessionId": acp_sid, **rpc_params},
                    timeout=20.0,
                    cancel_event=turn.cancel_event,
                )
                if isinstance(rpc_params.get("value"), str) and rpc_params["value"].strip():
                    effective_effort = rpc_params["value"].strip().lower()
            except AgyProfileError as exc:
                if exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                    self._dirty = True
                    return None, {
                        "status": "cancelled",
                        "conversation_id": acp_sid,
                        "answer": None,
                        "progress_messages": [],
                        "effective_model": effective_model,
                        "fallback_notice": "；".join(notices) if notices else None,
                        "usage": {},
                    }
                msg = f"模型「{effective_model}」不支持思考档位「{resolved_effort}」，已沿用模型默认档位（{exc}）"
                notices.append(msg)
                _append_log(f"{rpc_method} skipped: {exc}")
                evt = turn.normalizer.emit_notice("runtime_notice", msg)
                with turn.event_lock:
                    turn.on_event(evt)
        turn.effective_effort = effective_effort
        return effective_model, None

    def _maybe_backfill_disk_answer(
        self,
        turn: _ActiveTurn,
        disk_tracker: DiskTaskActivityTracker,
        acp_sid: str,
        *,
        is_compact: bool = False,
    ) -> bool:
        """Backfill the final terminal PLANNER_RESPONSE from disk when ACP stopped streaming updates (e.g. post-subagent wake)."""
        if is_compact:
            return False
        try:
            disk_tracker.poll()
            disk_reply = disk_tracker.read_terminal_reply()
        except Exception:
            log.debug("Failed polling disk terminal reply for session %s", self.session_id, exc_info=True)
            return False
        if not isinstance(disk_reply, str) or not disk_reply.strip():
            return False
        with turn.event_lock:
            mem_ans = turn.normalizer.final_answer.strip()
            should_backfill = (not mem_ans) or (
                disk_tracker.terminal_reply_after_wake and disk_reply.strip() != mem_ans
            )
            if not should_backfill:
                return False
            backfill_events = turn.normalizer.backfill_disk_final_answer(disk_reply)
            for evt in backfill_events:
                turn.on_event(evt)
        if backfill_events:
            _append_log(
                f"backfilled final answer from disk session={self.session_id} acp_sid={acp_sid} "
                f"after_wake={disk_tracker.terminal_reply_after_wake} chars={len(disk_reply)}"
            )
            return True
        return False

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
                _append_log(f"session/set_mode({wire_mode}) skipped: {exc}")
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
                    USAGE_SNAPSHOT_INTERVAL
                    if is_dirty
                    else max(USAGE_SNAPSHOT_INTERVAL, USAGE_SNAPSHOT_FALLBACK_INTERVAL)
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
            snap_wake_cap = max(0.02, float(USAGE_SNAPSHOT_INTERVAL)) if on_usage_snapshot is not None else 1.0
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
                        now_mono - last_disk_poll >= DISK_PROGRESS_POLL_INTERVAL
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
                            ACTIVE_TOOL_SILENT_TIMEOUT,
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
                                ACTIVE_TOOL_SILENT_TIMEOUT,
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
                            min(1.0, DISK_PROGRESS_POLL_INTERVAL, snap_wake_cap, wake_step, max(0.02, remaining))
                        )
                        continue
                    live_cmd_monitor.check(now_mono, has_cmd_wait=False, turn=turn)
                    _close_wait_heartbeat_if_active(turn)
                    allow_loop1_disk_settle = not _supports_native_subagent_prompt_hold(self.init_result, self.version)
                    if allow_loop1_disk_settle and disk_state.terminal_reply_observed and turn.current_approval() is None:
                        quiet_since_last = now_mono - max(turn.last_acp_activity, turn.last_progress_at)
                        if (
                            quiet_since_last >= LOOP1_DISK_SETTLE_GRACE
                            and (now_mono - last_post_settle_probe) >= DISK_PROGRESS_POLL_INTERVAL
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
                    if elapsed > INACTIVITY_TIMEOUT:
                        timed_out = True
                        timeout_diag = (
                            f"kind=inactivity elapsed={elapsed:.1f}s budget={INACTIVITY_TIMEOUT:.1f}s "
                            f"silent_progress={now_mono - turn.last_progress_at:.1f}s "
                            f"disk_tasks={disk_state.running_task_count}"
                        )
                        self._dirty = True
                        turn.cancel_pending(force=True)
                        break
                    remaining = INACTIVITY_TIMEOUT - elapsed
                    wait_cap = min(1.0, DISK_PROGRESS_POLL_INTERVAL, snap_wake_cap, max(0.05, remaining))
                    if disk_state.terminal_reply_observed:
                        quiet_since_last = now_mono - max(turn.last_acp_activity, turn.last_progress_at)
                        if quiet_since_last < LOOP1_DISK_SETTLE_GRACE:
                            wait_cap = min(wait_cap, max(0.02, LOOP1_DISK_SETTLE_GRACE - quiet_since_last))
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
                        _append_log(f"transient 404 recovery steer: {acp_sid}")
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
                    _append_log(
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
                                POST_SETTLE_COMMAND_HOLD_TIMEOUT,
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
                                    POST_SETTLE_COMMAND_HOLD_TIMEOUT,
                                    turn,
                                    disk_state,
                                    now_mono,
                                    live_command_alive=live_command_alive,
                                )
                            if silent >= hold_budget:
                                _append_log(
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
                                and POST_SETTLE_INLINE_SUBAGENT_GRACE > 0
                                and disk_child_working
                                and not self.approvals.has_pending()
                                and (subagent_summary is None or subagent_summary.state != "blocked")
                                and not turn.normalizer.has_active_tools()
                                and not turn.normalizer.has_active_compaction()
                                and not disk_pending_reply
                                and (now_mono - turn.last_acp_activity) >= POST_SETTLE_DEBOUNCE
                            )
                            if can_handoff_bg:
                                if bg_handoff_since is None:
                                    bg_handoff_since = now_mono
                                if (now_mono - bg_handoff_since) >= POST_SETTLE_INLINE_SUBAGENT_GRACE:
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
                                handoff_rem = POST_SETTLE_INLINE_SUBAGENT_GRACE - (now_mono - bg_handoff_since)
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
                                POST_SETTLE_REPLY_QUIET_LIMIT
                                if turn.normalizer.reply_open
                                else POST_SETTLE_DEBOUNCE
                            )
                            quiet = now_mono - turn.last_progress_at
                            else_elapsed = now_mono - else_entered_at
                            if quiet >= debounce or else_elapsed >= POST_SETTLE_REPLY_QUIET_LIMIT:
                                break
                            wait_for = min(
                                0.25,
                                max(0.05, debounce - quiet),
                                max(0.05, POST_SETTLE_REPLY_QUIET_LIMIT - else_elapsed),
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
                        _append_log(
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
                            _append_log(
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
                        _append_log(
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
                _append_log(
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
                        else CANCEL_GRACE_TIMEOUT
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
                    _append_log(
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
                    USAGE_SNAPSHOT_INTERVAL
                    if is_dirty
                    else max(USAGE_SNAPSHOT_INTERVAL, USAGE_SNAPSHOT_FALLBACK_INTERVAL)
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
                            if silent_pause >= ACTIVE_TOOL_SILENT_TIMEOUT:
                                steer_timed_out = True
                                _append_log(
                                    f"steer active-tool timeout session={self.session_id} acp_sid={acp_sid} "
                                    f"run_id={run_id} silent={silent_pause:.1f}s budget={ACTIVE_TOOL_SILENT_TIMEOUT:.1f}s"
                                )
                                self._dirty = True
                                notices.append("插话等待工具执行超时，已结束本轮续跑")
                                break
                            turn.pause_inactivity()
                        elif (now_m - turn.last_activity) >= INACTIVITY_TIMEOUT:
                            steer_timed_out = True
                            _append_log(
                                f"steer timeout session={self.session_id} acp_sid={acp_sid} run_id={run_id} "
                                f"elapsed={now_m - turn.last_activity:.1f}s budget={INACTIVITY_TIMEOUT:.1f}s"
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
                        POST_SETTLE_COMMAND_HOLD_TIMEOUT,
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
                            POST_SETTLE_COMMAND_HOLD_TIMEOUT,
                            turn,
                            disk_state,
                            now_mono,
                            live_command_alive=live_command_alive,
                        )
                    if silent >= hold_budget:
                        _append_log(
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
                        and POST_SETTLE_INLINE_SUBAGENT_GRACE > 0
                        and disk_child_working
                        and not self.approvals.has_pending()
                        and (subagent_summary is None or subagent_summary.state != "blocked")
                        and not turn.normalizer.has_active_tools()
                        and not turn.normalizer.has_active_compaction()
                        and not disk_pending_reply
                        and (now_mono - turn.last_acp_activity) >= POST_SETTLE_DEBOUNCE
                    )
                    if can_handoff_bg:
                        if bg_handoff_since is None:
                            bg_handoff_since = now_mono
                        if (now_mono - bg_handoff_since) >= POST_SETTLE_INLINE_SUBAGENT_GRACE:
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
                        handoff_rem = POST_SETTLE_INLINE_SUBAGENT_GRACE - (now_mono - bg_handoff_since)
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
                        POST_SETTLE_REPLY_QUIET_LIMIT
                        if (turn.normalizer.reply_open and not turn.normalizer.final_answer.strip() and not turn.normalizer.answer_chunks)
                        else POST_SETTLE_DEBOUNCE
                    )
                    quiet = now_mono - turn.last_progress_at
                    else_elapsed = now_mono - else_entered_at
                    if quiet >= debounce or else_elapsed >= POST_SETTLE_REPLY_QUIET_LIMIT:
                        break
                    wait_for = min(
                        0.25,
                        max(0.05, debounce - quiet),
                        max(0.05, POST_SETTLE_REPLY_QUIET_LIMIT - else_elapsed),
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
                        else CANCEL_GRACE_TIMEOUT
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
                    _append_log(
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

    def force_abort(self, reason: str = "Agy 任务已强制终止") -> None:
        """Immediately abort active RPCs, approvals, and child processes without waiting on `_lock`."""
        self._closed = True
        self._retired = True
        self._dirty = True
        self._abort_event.set()
        self.cancel_watch_mode()
        self.approvals.cancel_all()
        turn = self.active_turn
        if turn is not None:
            turn.cancel_pending(force=True)
        self._wake_pending_rpcs(reason)
        with self._proc_lock:
            proc = self.proc
            group = self._process_group
            self._process_group = None
        if group is not None:
            group.terminate(getattr(proc, "pid", None))
        elif proc is not None and proc.poll() is None:
            child_job.terminate_tree(getattr(proc, "pid", None))

    def cancel_turn(self, *, force: bool = False) -> None:
        if force:
            self.force_abort("Agy 任务已强制终止")
            return
        turn = self.active_turn
        if turn is None:
            self.force_abort("Agy 启动阶段已取消")
            return
        turn.cancel_pending(force=False)
        if not turn.prompt_queued.is_set() and turn.prompt_dispatching.is_set() and self.is_alive():
            wait_deadline = time.monotonic() + 2.0
            while (
                turn.prompt_dispatching.is_set()
                and not turn.prompt_queued.is_set()
                and not turn.done_event.is_set()
                and not turn.force_cancelled
                and self.is_alive()
                and time.monotonic() < wait_deadline
            ):
                turn.prompt_queued.wait(0.05)
        if turn.prompt_queued.is_set() and self.acp_session_id and self.is_alive():
            try:
                self._send_frame({
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.acp_session_id},
                })
            except AgyProfileError:
                pass

    def _teardown_locked(self, *, force: bool = False) -> None:
        try:
            self._closed = True
            if force:
                self._retired = True
                self._abort_event.set()
            turn = self.active_turn
            if turn is not None:
                turn.cancel_pending(force=force)
            self._wake_pending_rpcs("Agy ACP 会话已关闭")
            with self._proc_lock:
                proc = self.proc
                self.proc = None
                group = self._process_group
                self._process_group = None
                self._baseline_child_pids.clear()
            sid = self.acp_session_id
            self.acp_session_id = None
            self.last_context = None
            if proc is not None:
                if not force and sid and proc.stdin and proc.poll() is None:
                    try:
                        proc.stdin.write(json.dumps({
                            "jsonrpc": "2.0",
                            "id": 999999,
                            "method": "session/close",
                            "params": {"sessionId": sid},
                        }) + "\n")
                        proc.stdin.flush()
                    except OSError:
                        pass
                if group is not None:
                    if force or proc.poll() is None:
                        group.terminate(proc.pid)
                        for _ in range(10):
                            if proc.poll() is not None:
                                break
                            time.sleep(0.01)
                    else:
                        group.close()
                elif proc.poll() is None:
                    child_job.terminate_tree(proc.pid)
                if proc.poll() is None:
                    # The worker may already have been evicted. Transfer its
                    # lock reference and temp directory to the exit waiter.
                    lock_id = self._lock_id
                    held = self._profile_lock_held
                    temp_dir = self.temp_dir
                    self._profile_lock_held = False
                    self.temp_dir = None
                    exited = self._exit_pending = threading.Event()
                    for stream in (proc.stdin, proc.stdout):
                        close_fn = getattr(stream, "close", None)
                        if callable(close_fn):
                            try:
                                close_fn()
                            except OSError:
                                pass

                    def wait_for_exit() -> None:
                        wait_fn = getattr(proc, "wait", None)
                        if callable(wait_fn):
                            wait_fn()
                        child_job.forget(proc.pid)
                        if temp_dir is not None:
                            agy_profile.retire_runtime_temp_dir(temp_dir)
                        if held:
                            agy_profile.release_profile_lock(lock_id)
                        exited.set()

                    try:
                        threading.Thread(target=wait_for_exit, name="agy-acp-exit", daemon=True).start()
                    except RuntimeError:
                        log.error("Cannot monitor Agy worker exit; retaining lock for %s", lock_id)
                    return
                for stream in (proc.stdin, proc.stdout):
                    close_fn = getattr(stream, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except OSError:
                            pass
                child_job.forget(proc.pid)
            elif group is not None:
                group.close()
            if self.temp_dir is not None:
                agy_profile.retire_runtime_temp_dir(self.temp_dir)
                self.temp_dir = None
        finally:
            if self._profile_lock_held:
                self._profile_lock_held = False
                agy_profile.release_profile_lock(self._lock_id)


    def exit_pending(self) -> bool:
        exited = self._exit_pending
        return exited is not None and not exited.is_set()

    def close(self, *, force: bool = False) -> None:
        if force:
            self.force_abort()
        with self._lock:
            self._teardown_locked(force=force)

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        current = time.monotonic() if now is None else now
        with self._proc_lock:
            pid = getattr(self.proc, "pid", None) if self.proc is not None else None
            proc_alive = self.proc is not None and self.proc.poll() is None
        turn = self.active_turn
        exit_pending = self.exit_pending()
        busy = turn is not None
        if self._retired or exit_pending:
            state = "retiring"
        elif busy:
            state = "running"
        elif self.is_alive():
            state = "idle"
        else:
            state = "stopped"
        sub_info = _serialize_subagent_summary(
            self.subagent_tracker.snapshot(agy_profile.workspace_app_data_dir(), self.acp_session_id)
            if (proc_alive and not self._closed and not self._dirty and isinstance(self.acp_session_id, str) and self.acp_session_id)
            else None
        )
        return {
            "profile_id": self.profile_id,
            "session_id": self.session_id,
            "workspace": str(self.workspace),
            "pid": int(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None,
            "alive": bool(proc_alive and not self._closed),
            "busy": busy,
            "state": state,
            "active_run_id": turn.run_id if turn is not None else None,
            "idle_seconds": max(0, int(current - self.last_used)) if not busy else 0,
            "dirty": bool(self._dirty),
            "retired": bool(self._retired),
            "exit_pending": bool(exit_pending),
            "background_watching": self.is_background_watching(),
            **sub_info,
        }


class AgyRuntimeManager:
    """Process-wide manager for standalone Agy ACP workers, models, and logins."""

    def __init__(
        self,
        *,
        idle_ttl: float = IDLE_SESSION_TTL,
        max_idle_workers: int = MAX_IDLE_WORKERS,
        standby_idle_ttl: float = STANDBY_SUBAGENT_IDLE_TTL,
        max_standby_idle_workers: int = MAX_STANDBY_IDLE_WORKERS,
        reaper_interval: float | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._workers: dict[tuple[str, str, str], AgySessionWorker] = {}
        # Keep detached sessions reserved until close() and any exit waiter finish.
        self._retiring: dict[tuple[str, str, str], tuple[AgySessionWorker, threading.Event]] = {}
        self._changing_profiles: set[str] = set()
        self._switching_profile = False
        self._session_grants: dict[tuple[str, str], RuntimeGrants] = {}
        self._active_turns: dict[tuple[Path, str], AgySessionWorker] = {}
        self._async_wakeup_handlers: dict[str, Callable[[AgySessionWorker, dict[str, Any]], None]] = {}
        self._async_disconnect_handlers: dict[str, Callable[[AgySessionWorker, dict[str, Any]], None]] = {}
        self._approval_changed_handlers: dict[str, Callable[[AgySessionWorker], None]] = {}
        self._watch_state_handlers: dict[str, Callable[[AgySessionWorker, dict[str, Any]], None]] = {}
        self._session_title_handlers: dict[str, Callable[[AgySessionWorker, str], None]] = {}
        self._session_mode_handlers: dict[str, Callable[[AgySessionWorker, str], None]] = {}
        self._session_context_handlers: dict[str, Callable[[AgySessionWorker, int, int], None]] = {}
        self._stopped_manually = False
        self._draining_workers = False
        self._active_submissions = 0
        self._lifecycle_lock = threading.Lock()
        self._cached_version: str | None = None
        self._version_checked = False
        self._version_epoch = 0
        self._config_epoch = 0
        self._cached_models: dict[str, list[dict[str, str]]] = {}
        self._cached_commands: dict[str, list[dict[str, Any]]] = {}
        self._login: subprocess.Popen | None = None
        self._login_group: child_job.ProcessGroupHandle | None = None
        self._login_profile: str | None = None
        self._code_login: CodeLoginFlow | None = None
        self._idle_ttl = max(0.0, float(idle_ttl))
        self._max_idle_workers = max(0, int(max_idle_workers))
        self._standby_idle_ttl = max(0.0, float(standby_idle_ttl))
        self._max_standby_idle_workers = max(0, int(max_standby_idle_workers))
        self._reaper_interval = (
            float(reaper_interval)
            if reaper_interval is not None
            else min(60.0, max(5.0, self._idle_ttl / 6.0 if self._idle_ttl > 0 else 60.0))
        )
        self._shutdown_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        self._model_sync_thread: threading.Thread | None = None
        self._storage_gc_thread: threading.Thread | None = None

    def invalidate_executable_cache(self) -> None:
        """Drop cached CLI version metadata after agy_path changes."""
        with self._lock:
            self._cached_version = None
            self._version_checked = False
            self._version_epoch += 1

    def invalidate_runtime_config(self, *, recycle_idle: bool = True) -> int:
        """Advance runtime config epoch and optionally recycle idle unprotected workers."""
        with self._lock:
            self._config_epoch += 1
            if not recycle_idle:
                return 0
            epoch = self._config_epoch
            candidates: list[tuple[tuple[str, str, str], Any]] = []
            for key, worker in self._workers.items():
                if worker in self._active_turns.values() or getattr(worker, "active_turn", None) is not None:
                    continue
                if getattr(worker, "_closed", False):
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                if getattr(worker, "_config_epoch", epoch) != epoch:
                    candidates.append((key, worker))
        if not candidates:
            return 0
        # Inspect disk subagent state outside self._lock before detaching idle workers.
        detach_keys: list[tuple[str, str, str]] = []
        for key, worker in candidates:
            try:
                has_live_sub, has_busy_sub = self._worker_subagent_state(worker)
            except Exception:
                has_live_sub, has_busy_sub = (False, False)
            if not has_live_sub and not has_busy_sub:
                detach_keys.append(key)
        if not detach_keys:
            return 0
        with self._lock:
            verified_keys = [
                key
                for key in detach_keys
                if (w := self._workers.get(key)) is not None
                and not getattr(w, "_closed", False)
                and self._worker_protection_reason(w, refresh_disk=False) is None
            ]
            detached = self._detach_workers_locked(verified_keys)
        if detached:
            threading.Thread(
                target=self._close_detached,
                args=(detached,),
                name="agy-config-recycle",
                daemon=True,
            ).start()
        return len(detached)

    def _probe_version_once(self, executable: str) -> str | None:
        with self._lock:
            if self._version_checked:
                return self._cached_version
            self._version_checked = True
            epoch = self._version_epoch
        version = None
        try:
            res = subprocess.run(
                [executable, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                **hidden_process_kwargs(),
            )
            if res.returncode == 0:
                m = re.search(r"(\d+\.\d+\.\d+)", res.stdout or res.stderr or "")
                if m:
                    version = m.group(1)
        except (OSError, subprocess.SubprocessError):
            pass
        with self._lock:
            if epoch == self._version_epoch:
                self._cached_version = version
            return self._cached_version

    def _active_turn_count(self) -> int:
        with self._lock:
            return sum(1 for w in self._active_turns.values() if w.active_turn is not None)

    def _auth_state_fast(self, profile_id: str) -> AntiAuthState:
        if not agy_profile.has_local_credentials(profile_id):
            return "login_required"
        return "login_required" if agy_profile.effective_auth_state(profile_id) == "login_required" else "authenticated"

    @staticmethod
    def _supports_steering_for_version(version: str | None) -> bool | None:
        parsed = parse_version(version)
        return parsed >= (1, 5, 0) if parsed is not None else None

    def status(self, *, verify_auth: bool = False) -> AntiDaemonStatus:
        """Fast, non-spawning runtime snapshot (T3 Code health-check discipline)."""
        executable = agy_profile.agy_executable_or_none()
        if executable is None:
            return AntiDaemonStatus(
                state="unavailable",
                detail="找不到官方 agy CLI，请先安装 agy 并加入 PATH",
                agy_available=False,
                active_count=0,
                auth_state="unverified" if verify_auth else None,
                managed=True,
                supports_steering=None,
            )
        with self._lock:
            stopped = self._stopped_manually
            version = self._cached_version
        if not stopped and version is None:
            version = self._probe_version_once(executable)
        steering = self._supports_steering_for_version(version)
        with self._lock:
            if self._stopped_manually:
                return AntiDaemonStatus(
                    state="stopped",
                    detail="Agy 运行时已手动停止",
                    agy_available=True,
                    active_count=0,
                    auth_state=None,
                    managed=True,
                    version=version,
                    supports_steering=steering,
                )
        proxy_state = agy_profile.agy_proxy_status(check_reachable=True)
        if not proxy_state["ok"]:
            return AntiDaemonStatus(
                state="unavailable",
                detail=proxy_state["message"],
                agy_available=True,
                active_count=0,
                auth_state="unverified" if verify_auth else None,
                managed=True,
                version=version,
                supports_steering=steering,
            )
        active_id = agy_profile.snapshot()[0]
        auth_state = self._auth_state_fast(active_id) if verify_auth else None
        with self._lock:
            if self._stopped_manually:
                return AntiDaemonStatus(
                    state="stopped",
                    detail="Agy 运行时已手动停止",
                    agy_available=True,
                    active_count=0,
                    auth_state=None,
                    managed=True,
                    version=version,
                    supports_steering=steering,
                )
            active_count = self._active_turn_count()
        return AntiDaemonStatus(
            state="ready",
            detail=None,
            agy_available=True,
            active_count=active_count,
            auth_state=auth_state,
            managed=True,
            version=version,
            supports_steering=steering,
        )

    def panel_status(self) -> AntiDaemonStatus:
        return self.status(verify_auth=False)

    def start(self) -> AntiDaemonStatus:
        with self._lock:
            self._require_workers_available_locked()
            executable = agy_profile.agy_executable_or_none()
            if executable is None:
                raise AgyProfileError(503, "找不到官方 agy CLI，请先安装 agy 并加入 PATH")
            agy_profile.require_agy_proxy()
            self._shutdown_event.clear()
            self._stopped_manually = False
            self._cached_version = None
            self._version_checked = False
            self._version_epoch += 1
            self._ensure_model_sync_locked()
            _append_log("Agy ACP runtime enabled")
        return self.status(verify_auth=True)

    def _require_workers_available_locked(self) -> None:
        if self._draining_workers:
            raise AgyProfileError(409, "Agy 正在关闭旧会话，请稍后重试")
        if self._switching_profile:
            raise AgyProfileError(409, "正在切换 Agy 账号，请稍后重试")

    def stop(self, *, force: bool = False) -> AntiDaemonStatus:
        return self._stop_or_restart(restart=False, force=force)

    def restart(self, *, force: bool = False) -> AntiDaemonStatus:
        return self._stop_or_restart(restart=True, force=force)

    def _stop_or_restart(self, *, restart: bool, force: bool = False) -> AntiDaemonStatus:
        with self._lifecycle_lock:
            with self._lock:
                # Include registered runs, background watchers, pending approvals, and busy subagents.
                if not force and self._has_protected_workers_locked() is not None:
                    raise AgyProfileError(
                        409,
                        "当前有正在运行的 Anti 任务、后台子代理或待审批项，请先停止或等待任务结束",
                    )
                active_workers = list(dict.fromkeys(self._active_turns.values())) if force else []
                self._draining_workers = True
                workers = self._detach_workers_locked(list(self._workers))
                code_login = self._code_login
                self._code_login = None
            try:
                for active_worker in active_workers:
                    try:
                        active_worker.force_abort("Agy 运行时已强制重置" if restart else "Agy 运行时已强制停止")
                    except Exception:
                        log.debug("Failed to force_abort active worker", exc_info=True)
                try:
                    self._close_detached(workers, force=force)
                finally:
                    try:
                        agy_profile.sync_workspace_credentials_to_vault()
                    except Exception:
                        pass
                    if code_login is not None:
                        code_login.cancel()
            finally:
                with self._lock:
                    self._stopped_manually = not restart
                    if restart:
                        self._shutdown_event.clear()
                        self._cached_models.clear()
                        self._cached_commands.clear()
                        self._cached_version = None
                        self._version_checked = False
                        self._version_epoch += 1
                    self._draining_workers = False
            _append_log("Agy ACP runtime restarted" if restart else "Agy ACP runtime stopped")
        return self.status(verify_auth=restart)

    def _prune_retiring_locked(self) -> None:
        for key, (worker, closed) in list(self._retiring.items()):
            if closed.is_set() and not worker.exit_pending():
                del self._retiring[key]

    def _detach_workers_locked(self, keys: list[tuple[str, str, str]]) -> list[tuple[AgySessionWorker, threading.Event]]:
        detached = []
        for key in keys:
            worker = self._workers.pop(key)
            # Do not acquire the worker lock here: startup may call back into us.
            worker._retired = True
            entry = self._retiring[key] = (worker, threading.Event())
            detached.append(entry)
        return detached

    def _close_detached(
        self,
        workers: list[tuple[AgySessionWorker, threading.Event]],
        *,
        force: bool = False,
    ) -> None:
        first_error = None
        for worker, closed in workers:
            try:
                if force:
                    try:
                        worker.close(force=True)
                    except TypeError:
                        worker.force_abort()
                        worker.close()
                else:
                    worker.close()
            except Exception as exc:
                # Attempt force_abort and always mark closed so _retiring cannot stay locked forever.
                log.exception("Failed to close Agy session %s", worker.session_id)
                try:
                    worker.force_abort()
                except Exception:
                    pass
                if first_error is None:
                    first_error = exc
            finally:
                closed.set()
        with self._lock:
            self._prune_retiring_locked()
        if first_error is not None:
            raise first_error

    def _worker_protection_reason(self, worker: Any, *, refresh_disk: bool = False) -> str | None:
        if worker in self._active_turns.values() or getattr(worker, "active_turn", None) is not None:
            return "active_turn"
        fn = getattr(worker, "protection_reason", None)
        if callable(fn):
            try:
                reason = fn(refresh_disk=refresh_disk)
            except TypeError:
                reason = fn()
            return str(reason) if reason else None
        if getattr(worker, "_closed", False) or getattr(worker, "_dirty", False):
            return None
        if getattr(worker, "is_background_watching", lambda: False)():
            return "background_watching"
        approvals = getattr(worker, "approvals", None)
        if approvals is not None and getattr(approvals, "has_pending", lambda: False)():
            return "pending_approval"
        if refresh_disk:
            _, has_busy = self._worker_subagent_state(worker)
            if has_busy:
                return "subagent_working"
        return None

    def _has_protected_workers_locked(self, *, profile_id: str | None = None) -> str | None:
        if self._active_submissions > 0:
            return "submitting"
        for worker in self._active_turns.values():
            if profile_id is None or getattr(worker, "profile_id", None) == profile_id:
                return "active_turn"
        for key, worker in self._workers.items():
            if profile_id is not None and key[1] != profile_id:
                continue
            reason = self._worker_protection_reason(worker, refresh_disk=True)
            if reason is not None:
                return reason
        return None

    def _worker_subagent_state(self, worker: Any) -> tuple[bool, bool]:
        acp_sid = getattr(worker, "acp_session_id", None)
        if (
            not isinstance(acp_sid, str)
            or not acp_sid
            or getattr(worker, "_closed", False)
            or getattr(worker, "_dirty", False)
        ):
            return (False, False)
        tracker = getattr(worker, "subagent_tracker", None)
        if tracker is not None:
            summary = tracker.snapshot(agy_profile.workspace_app_data_dir(), acp_sid)
            return (summary.has_live, summary.has_busy)
        return inspect_session_subagents_on_disk(agy_profile.workspace_app_data_dir(), acp_sid)

    def _evict_excess_idle_workers(
        self,
        *,
        exclude: set[tuple[str, str, str]] | None = None,
    ) -> int:
        """Evict excess idle workers above _max_idle_workers while doing disk subagent checks outside self._lock."""
        protected = exclude or set()
        with self._lock:
            candidates: list[tuple[tuple[str, str, str], Any]] = []
            for key, worker in self._workers.items():
                if key in protected or getattr(worker, "_closed", False):
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                candidates.append((key, worker))
        if len(candidates) <= self._max_idle_workers:
            return 0
        # Perform disk subagent inspection OUTSIDE self._lock.
        disk_states: dict[tuple[str, str, str], tuple[bool, bool]] = {}
        for key, worker in candidates:
            try:
                disk_states[key] = self._worker_subagent_state(worker)
            except Exception:
                disk_states[key] = (False, False)
        with self._lock:
            plain_idle: list[tuple[float, tuple[str, str, str]]] = []
            standby_idle: list[tuple[float, tuple[str, str, str]]] = []
            for key, worker in candidates:
                if self._workers.get(key) is not worker or getattr(worker, "_closed", False):
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                has_live, has_busy = disk_states.get(key, (False, False))
                if has_busy:
                    continue
                if has_live:
                    standby_idle.append((worker.last_used, key))
                else:
                    plain_idle.append((worker.last_used, key))
            evict_keys: list[tuple[str, str, str]] = []
            if len(plain_idle) > self._max_idle_workers:
                plain_idle.sort(key=lambda item: item[0])
                evict_keys.extend(key for _, key in plain_idle[: len(plain_idle) - self._max_idle_workers])
            if len(standby_idle) > self._max_standby_idle_workers:
                standby_idle.sort(key=lambda item: item[0])
                evict_keys.extend(key for _, key in standby_idle[: len(standby_idle) - self._max_standby_idle_workers])
            if not evict_keys:
                return 0
            evicted = self._detach_workers_locked(evict_keys)
        if evicted:
            self._close_detached(evicted)
        return len(evicted)

    def reap_idle_workers(self, *, now: float | None = None) -> int:
        """Close idle ACP child workers exceeding IDLE_SESSION_TTL or MAX_IDLE_WORKERS without disk I/O under lock."""
        current = time.monotonic() if now is None else now
        with self._lock:
            self._prune_retiring_locked()
            candidates: list[tuple[tuple[str, str, str], Any]] = []
            closed_keys: list[tuple[str, str, str]] = []
            for key, worker in self._workers.items():
                if worker in self._active_turns.values() or getattr(worker, "active_turn", None) is not None:
                    continue
                if getattr(worker, "_closed", False):
                    closed_keys.append(key)
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                candidates.append((key, worker))

        # Inspect disk subagent state OUTSIDE self._lock so slow filesystems never stall API requests.
        disk_states: dict[tuple[str, str, str], tuple[bool, bool]] = {}
        for key, worker in candidates:
            try:
                disk_states[key] = self._worker_subagent_state(worker)
            except Exception:
                disk_states[key] = (False, False)

        with self._lock:
            self._prune_retiring_locked()
            stale_keys: list[tuple[str, str, str]] = []
            seen_stale: set[tuple[str, str, str]] = set()
            for key in closed_keys:
                w = self._workers.get(key)
                if w is not None and getattr(w, "_closed", False) and w not in self._active_turns.values() and getattr(w, "active_turn", None) is None:
                    stale_keys.append(key)
                    seen_stale.add(key)

            remaining_idle: list[tuple[float, tuple[str, str, str]]] = []
            remaining_standby: list[tuple[float, tuple[str, str, str]]] = []
            for key, worker in candidates:
                if key in seen_stale or self._workers.get(key) is not worker:
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                has_live_sub, has_busy_sub = disk_states.get(key, (False, False))
                if has_busy_sub:
                    # Hard ceiling so an abandoned/crashed RUNNING subagent cannot pin an agy.exe forever.
                    if STALE_PROTECTION_TTL > 0 and (current - worker.last_used) >= STALE_PROTECTION_TTL:
                        stale_keys.append(key)
                        seen_stale.add(key)
                    continue
                effective_ttl = (
                    max(self._standby_idle_ttl, self._idle_ttl)
                    if (self._idle_ttl > 0 and has_live_sub)
                    else self._idle_ttl
                )
                config_stale = getattr(worker, "_config_epoch", self._config_epoch) != self._config_epoch
                if (not has_live_sub and config_stale) or (effective_ttl > 0 and (current - worker.last_used) >= effective_ttl):
                    stale_keys.append(key)
                    seen_stale.add(key)
                elif has_live_sub:
                    remaining_standby.append((worker.last_used, key))
                else:
                    remaining_idle.append((worker.last_used, key))
            if len(remaining_idle) > self._max_idle_workers:
                remaining_idle.sort(key=lambda item: item[0])
                overflow = len(remaining_idle) - self._max_idle_workers
                stale_keys.extend(key for _, key in remaining_idle[:overflow] if key not in seen_stale)
            if len(remaining_standby) > self._max_standby_idle_workers:
                remaining_standby.sort(key=lambda item: item[0])
                overflow = len(remaining_standby) - self._max_standby_idle_workers
                stale_keys.extend(key for _, key in remaining_standby[:overflow] if key not in seen_stale)
            stale = self._detach_workers_locked(stale_keys)
        self._close_detached(stale)
        if stale:
            _append_log(f"Reaped {len(stale)} idle Agy ACP worker(s)")
        return len(stale)

    def patrol_background_watchers(self, *, now: float | None = None) -> int:
        """Patrol background-watching workers outside self._lock to surface state changes and exit orphaned watches."""
        current = time.monotonic() if now is None else now
        watchers: list[tuple[str, Any]] = []
        with self._lock:
            for (w_db, _, _), worker in list(self._workers.items()):
                if (
                    getattr(worker, "_closed", False)
                    or getattr(worker, "_dirty", False)
                    or getattr(worker, "active_turn", None) is not None
                ):
                    continue
                watch_lock = getattr(worker, "_watch_lock", None)
                if watch_lock is None:
                    continue
                with watch_lock:
                    if getattr(worker, "_watch_state", "none") == "watching":
                        watchers.append((w_db, worker))
        if not watchers:
            return 0

        app_data_dir = agy_profile.workspace_app_data_dir()
        transitions = 0
        for db_key, worker in watchers:
            acp_sid = getattr(worker, "acp_session_id", None)
            if not isinstance(acp_sid, str) or not acp_sid:
                continue
            tracker = getattr(worker, "subagent_tracker", None)
            if tracker is not None:
                summary = tracker.snapshot(app_data_dir, acp_sid, force=True)
            else:
                summary = summarize_session_subagents_on_disk(app_data_dir, acp_sid)
            sub_info = _serialize_subagent_summary(summary if summary.has_live else None)
            approvals = getattr(worker, "approvals", None)
            has_pending_approval = bool(approvals is not None and approvals.has_pending())
            entered_at = float(getattr(worker, "_watch_entered_at", current) or current)
            elapsed = max(0.0, current - entered_at)

            if (
                not summary.has_busy
                and not has_pending_approval
                and elapsed >= WATCH_ORPHAN_EXIT_GRACE
                and not has_pending_reply_on_disk(app_data_dir, acp_sid)
            ):
                exited = False
                with worker._watch_lock:
                    if (
                        worker._watch_state == "watching"
                        and not worker._watch_buffer
                        and worker.active_turn is None
                    ):
                        worker._watch_state = "none"
                        worker._watch_context = None
                        worker._last_watch_reported_state = None
                        worker._last_watch_reported_sig = None
                        worker._watch_attach_event.set()
                        exited = True
                if exited:
                    _append_log(
                        f"background watch orphan exit session={worker.session_id} acp_sid={acp_sid} "
                        f"elapsed={elapsed:.1f}s"
                    )
                    self._dispatch_watch_state_changed(
                        db_key,
                        worker,
                        {**sub_info, "background_watching": False, "orphan_exited": True},
                    )
                    transitions += 1
                continue

            new_state = summary.state if summary.has_live else "none"
            new_sig = (
                new_state,
                sub_info.get("subagent_count", 0),
                tuple(
                    (
                        item.get("conversation_id") or item.get("id"),
                        item.get("state"),
                        item.get("latest_activity"),
                        item.get("blocked_reason"),
                    )
                    for item in (sub_info.get("active_subagents") or ())
                ),
            )
            prev_sig = getattr(worker, "_last_watch_reported_sig", None)
            prev_state = getattr(worker, "_last_watch_reported_state", None)
            if new_sig != prev_sig or new_state != prev_state:
                still_watching = False
                with worker._watch_lock:
                    if worker._watch_state == "watching" and worker.active_turn is None:
                        worker._last_watch_reported_state = new_state
                        worker._last_watch_reported_sig = new_sig
                        still_watching = True
                if still_watching:
                    self._dispatch_watch_state_changed(
                        db_key,
                        worker,
                        {**sub_info, "background_watching": True, "orphan_exited": False},
                    )
                    transitions += 1
        return transitions

    def _reaper_loop(self) -> None:
        while True:
            with self._lock:
                has_watching = any(
                    getattr(w, "is_background_watching", lambda: False)()
                    for w in self._workers.values()
                )
            wait_sec = min(WATCH_PATROL_INTERVAL, self._reaper_interval) if has_watching else self._reaper_interval
            if self._shutdown_event.wait(wait_sec):
                return
            try:
                self.patrol_background_watchers()
            except Exception:
                log.debug("Agy background watch patrol failed", exc_info=True)
            try:
                self.reap_idle_workers()
            except Exception:
                log.debug("Agy idle reaper iteration failed", exc_info=True)
            with self._lock:
                if not self._workers:
                    self._reaper_thread = None
                    return

    def _ensure_reaper_locked(self) -> None:
        if self._idle_ttl <= 0 or self._shutdown_event.is_set():
            return
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop,
            name="agy-acp-reaper",
            daemon=True,
        )
        self._reaper_thread.start()
        self._ensure_model_sync_locked()

    def _sync_models_if_due(self) -> None:
        with self._lock:
            if self._stopped_manually:
                return
            active_id, _ = agy_profile.snapshot()
        if agy_profile.agy_executable_or_none() is None:
            return
        if not agy_models.is_profile_catalog_stale(active_id):
            return
        try:
            self.sync_models(active_id)
        except Exception:
            log.debug("Scheduled Agy upstream model sync failed", exc_info=True)

    def _model_sync_loop(self) -> None:
        while not self._shutdown_event.is_set():
            cfg = agy_models.load_models_config()
            if not cfg.get("sync", {}).get("auto_sync", True):
                if self._shutdown_event.wait(60.0):
                    return
                continue
            now = agy_models._local_now()
            hours = cfg.get("sync", {}).get("schedule_hours")
            target = agy_models.next_scheduled_slot(now, hours)
            wait_sec = max(1.0, (target - now).total_seconds())
            while wait_sec > 0 and not self._shutdown_event.is_set():
                step = min(60.0, wait_sec)
                if self._shutdown_event.wait(step):
                    return
                now = agy_models._local_now()
                wait_sec = (target - now).total_seconds()
            if self._shutdown_event.is_set():
                return
            self._sync_models_if_due()

    def _storage_gc_loop(self) -> None:
        # Delay initial check so app startup is never slowed down.
        if self._shutdown_event.wait(60.0):
            return
        from . import agy_storage_gc

        while not self._shutdown_event.is_set():
            wait_sec = 1800.0
            try:
                if agy_storage_gc.is_scheduled_gc_due():
                    with self._lock:
                        busy = (
                            self._has_protected_workers_locked() is not None
                            or self._switching_profile
                            or self._draining_workers
                        )
                    if busy:
                        wait_sec = 900.0
                    else:
                        res = agy_storage_gc.run_scheduled_gc(runtime=self)
                        if isinstance(res, dict) and res.get("reclaimed_bytes", 0) > 0:
                            mb = res["reclaimed_bytes"] / (1024 * 1024)
                            _append_log(
                                f"Scheduled Agy storage GC reclaimed {mb:.1f} MB "
                                f"({res.get('removed_entries', 0)} entries)"
                            )
            except Exception:
                log.debug("Scheduled Agy storage GC iteration failed", exc_info=True)
            if self._shutdown_event.wait(wait_sec):
                return

    def _ensure_storage_gc_locked(self) -> None:
        if self._idle_ttl <= 0 or self._shutdown_event.is_set():
            return
        if self._storage_gc_thread is not None and self._storage_gc_thread.is_alive():
            return
        self._storage_gc_thread = threading.Thread(
            target=self._storage_gc_loop,
            name="agy-storage-gc",
            daemon=True,
        )
        self._storage_gc_thread.start()

    def start_background_maintenance(self) -> None:
        """Start lightweight background storage GC loop on app startup."""
        with self._lock:
            self._ensure_storage_gc_locked()

    def _ensure_model_sync_locked(self) -> None:
        if self._idle_ttl <= 0 or self._shutdown_event.is_set():
            return
        self._ensure_storage_gc_locked()
        if self._model_sync_thread is not None and self._model_sync_thread.is_alive():
            return
        self._model_sync_thread = threading.Thread(
            target=self._model_sync_loop,
            name="agy-model-sync",
            daemon=True,
        )
        self._model_sync_thread.start()

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            self._shutdown()

    def _shutdown(self) -> None:
        self._shutdown_event.set()
        with self._lock:
            self._draining_workers = True
            workers = self._detach_workers_locked(list(self._workers))
            self._active_turns.clear()
            login, login_group, code_login = self._login, self._login_group, self._code_login
            self._login = self._login_group = self._code_login = None
            self._login_profile = None
            reaper = self._reaper_thread
            self._reaper_thread = None
            sync_thread = self._model_sync_thread
            self._model_sync_thread = None
            gc_thread = self._storage_gc_thread
            self._storage_gc_thread = None
        try:
            try:
                self._close_detached(workers)
            finally:
                try:
                    agy_profile.sync_workspace_credentials_to_vault()
                except Exception:
                    pass
                if code_login is not None:
                    code_login.cancel()
                if login is not None and login.poll() is None:
                    if login_group is not None:
                        login_group.terminate(login.pid)
                    else:
                        child_job.terminate_tree(login.pid)
                    child_job.forget(login.pid)
                elif login_group is not None:
                    login_group.close()
                if reaper is not None and reaper.is_alive() and threading.current_thread() is not reaper:
                    reaper.join(timeout=1.0)
                if sync_thread is not None and sync_thread.is_alive() and threading.current_thread() is not sync_thread:
                    sync_thread.join(timeout=1.0)
                if gc_thread is not None and gc_thread.is_alive() and threading.current_thread() is not gc_thread:
                    gc_thread.join(timeout=1.0)
        finally:
            with self._lock:
                self._stopped_manually = True
                self._draining_workers = False

    @staticmethod
    def _log_path() -> Path:
        return _log_path()

    def tail_logs(self, lines: int = 80) -> tuple[list[str], str]:
        from .file_tail import read_tail_lines

        path = _log_path()
        try:
            if not path.is_file():
                return [], str(path)
            return read_tail_lines(path, lines, max_limit=500), str(path)
        except OSError:
            return [], str(path)

    def _require_login_closed(self, *profiles: str) -> None:
        self._require_workers_available_locked()
        if any(profile in self._changing_profiles for profile in profiles):
            raise AgyProfileError(409, "Agy 账号正在更新，请稍后重试")
        # No profile filter when starting a new login: only one flow is tracked.
        if self._login is not None:
            if self._login.poll() is None:
                if not profiles or self._login_profile in profiles:
                    raise AgyProfileError(409, "请完成官方 agy 登录并关闭登录窗口后再操作")
            else:
                child_job.forget(self._login.pid)
                self._login = None
                self._login_profile = None
        if self._code_login is not None:
            st = self._code_login.public_state()
            if st["phase"] in ("starting", "waiting_code") and (not profiles or st["profile_id"] in profiles):
                raise AgyProfileError(409, "请先完成当前 Agy 授权码登录")

    def active_login_profile(self) -> str | None:
        with self._lock:
            if self._login is not None:
                if self._login.poll() is None:
                    return self._login_profile
                child_job.forget(self._login.pid)
                self._login = None
                self._login_profile = None
            if self._code_login is not None:
                st = self._code_login.public_state()
                if st["phase"] in ("starting", "waiting_code"):
                    return st["profile_id"]
            return None

    @contextmanager
    def submission(self, profile_id: str | None = None):
        with self._lock:
            active, profiles = agy_profile.snapshot()
            if profile_id is not None and not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到指定的 Agy 账号")
            target = active
            self._require_login_closed(target)
            if self._stopped_manually:
                raise AgyProfileError(409, "Agy 运行时已停止，请先在顶部状态栏重新启用")
            agy_profile.agy_executable()
            self._active_submissions += 1
        try:
            yield target
        finally:
            with self._lock:
                self._active_submissions = max(0, self._active_submissions - 1)

    _retire_wait_timeout: float = 1.2

    def _wait_session_retiring(self, db_key: str, profile_id: str, session_id: str) -> None:
        timeout = max(0.0, float(self._retire_wait_timeout))
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if (
                    self._stopped_manually
                    or self._draining_workers
                    or self._switching_profile
                    or profile_id in self._changing_profiles
                ):
                    return
                self._prune_retiring_locked()
                pending = [
                    (worker, closed)
                    for key, (worker, closed) in self._retiring.items()
                    if key[0] == db_key
                    and key[2] == session_id
                    and (worker._dirty or worker._abort_event.is_set())
                ]
            if not pending:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for worker, closed in pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return
                if not closed.is_set():
                    closed.wait(min(0.05, rem))
                exited = worker._exit_pending
                if exited is not None and not exited.is_set():
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return
                    exited.wait(min(0.05, rem))

    def _require_session_available_locked(self, db_key: str, profile_id: str, session_id: str) -> None:
        self._require_login_closed(profile_id)
        if self._stopped_manually:
            raise AgyProfileError(409, "Agy 运行时已停止，请先在顶部状态栏重新启用")
        self._prune_retiring_locked()
        if any(key[0] == db_key and key[2] == session_id for key in self._retiring):
            raise AgyProfileError(409, "Agy 正在关闭旧会话，请稍后重试")

    def get_worker(
        self,
        db_key: str,
        profile_id: str,
        session_id: str,
        workspace: Path,
        *,
        skip_permissions: bool = False,
    ) -> AgySessionWorker:
        key = (db_key, profile_id, session_id)
        want_skip = bool(skip_permissions)
        self._wait_session_retiring(db_key, profile_id, session_id)
        with self._lock:
            self._require_session_available_locked(*key)
            grants = self._session_grants.setdefault((db_key, session_id), RuntimeGrants())
            worker = self._workers.get(key)
            if (
                worker is not None
                and worker.workspace == workspace
                and bool(getattr(worker, "skip_permissions", False)) == want_skip
                and not worker._closed
                and not worker._dirty
                and not worker._retired
                and not worker._abort_event.is_set()
                and (
                    getattr(worker, "_config_epoch", self._config_epoch) == self._config_epoch
                    or self._worker_protection_reason(worker, refresh_disk=False) is not None
                )
            ):
                return worker
        executable = agy_profile.agy_executable()
        version = self._probe_version_once(executable)
        while True:
            self._wait_session_retiring(db_key, profile_id, session_id)
            with self._lock:
                self._require_session_available_locked(*key)
                grants = self._session_grants.setdefault((db_key, session_id), RuntimeGrants())
                worker = self._workers.get(key)
                if worker is None:
                    worker = AgySessionWorker(
                        profile_id=profile_id,
                        session_id=session_id,
                        workspace=workspace,
                        executable=executable,
                        version=version,
                        skip_permissions=want_skip,
                        grants=grants,
                        on_models=lambda models, pid=profile_id: self._record_models(pid, models),
                        on_commands=lambda cmds, pid=profile_id: self._record_commands(pid, cmds),
                        on_retire=lambda w, key_db=db_key: self.retire_worker(key_db, w),
                        on_async_wakeup=(
                            (lambda w, ctx, key_db=db_key: self._dispatch_async_wakeup(key_db, w, ctx))
                            if db_key in self._async_wakeup_handlers
                            else None
                        ),
                        on_async_disconnect=(
                            (lambda w, ctx, key_db=db_key: self._dispatch_async_disconnect(key_db, w, ctx))
                            if db_key in self._async_disconnect_handlers
                            else None
                        ),
                        on_approval_changed=(
                            (lambda w, key_db=db_key: self._dispatch_approval_changed(key_db, w))
                            if db_key in self._approval_changed_handlers
                            else None
                        ),
                        on_watch_state_changed=(
                            (lambda w, info, key_db=db_key: self._dispatch_watch_state_changed(key_db, w, info))
                            if db_key in self._watch_state_handlers
                            else None
                        ),
                        on_session_title=(
                            (lambda w, title, key_db=db_key: self._dispatch_session_title(key_db, w, title))
                            if db_key in self._session_title_handlers
                            else None
                        ),
                        on_session_mode=(
                            (lambda w, mode, key_db=db_key: self._dispatch_session_mode(key_db, w, mode))
                            if db_key in self._session_mode_handlers
                            else None
                        ),
                        on_session_context=(
                            (lambda w, used, size, key_db=db_key: self._dispatch_session_context(key_db, w, used, size))
                            if db_key in self._session_context_handlers
                            else None
                        ),
                    )
                    worker._config_epoch = self._config_epoch
                    self._workers[key] = worker
                    self._ensure_reaper_locked()
                    break
                if (
                    worker.workspace == workspace
                    and bool(getattr(worker, "skip_permissions", False)) == want_skip
                    and not worker._closed
                    and not worker._dirty
                    and not worker._retired
                    and not worker._abort_event.is_set()
                    and (
                        getattr(worker, "_config_epoch", self._config_epoch) == self._config_epoch
                        or self._worker_protection_reason(worker, refresh_disk=False) is not None
                    )
                ):
                    worker.last_used = time.monotonic()
                    return worker
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    # Asymmetric boundary rule:
                    # - Upgrading a restricted worker (`skip_permissions=False`) to `full-access`
                    #   (`want_skip=True`) while protected is safe because every tool call still
                    #   routes through GA-Hub's `evaluate_permission()`. Hot-upgrade in place so
                    #   active/background subagents and follow-up messages are never deadlocked.
                    # - Downgrading a `--dangerously-skip-permissions` worker while protected
                    #   MUST still be rejected because GA-Hub cannot intercept its tool calls.
                    if (
                        worker.workspace == workspace
                        and not worker._closed
                        and not worker._dirty
                        and not worker._retired
                        and not worker._abort_event.is_set()
                        and not getattr(worker, "skip_permissions", False)
                        and want_skip
                    ):
                        worker.last_used = time.monotonic()
                        upgraded_worker = worker
                    elif getattr(worker, "skip_permissions", False) and not want_skip:
                        raise AgyProfileError(
                            409,
                            "当前全放行进程仍有活跃任务、后台子代理或待审批项，无法直接降级权限，请先停止后台子代理或强制重连会话。",
                        )
                    else:
                        raise AgyProfileError(
                            409,
                            "当前会话仍有活跃任务、后台子代理或待审批项，无法切换运行进程，请等待完成或先停止。",
                        )
                else:
                    upgraded_worker = None
                    detached = self._detach_workers_locked([key])
            if upgraded_worker is not None:
                upgraded_worker.apply_live_policy("accept-edits", "full-access")
                return upgraded_worker
            self._close_detached(detached)
        try:
            evicted_count = self._evict_excess_idle_workers(exclude={key})
            if evicted_count:
                _append_log(f"Evicted {evicted_count} excess idle Agy ACP worker(s)")
        except Exception:
            log.debug("Failed closing evicted idle Agy ACP worker(s)", exc_info=True)
        return worker

    def _record_models(self, profile_id: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        try:
            saved = agy_models.save_profile_catalog(profile_id, items, source="acp", prune_missing=True)
        except OSError:
            saved = [dict(i) for i in items]
        with self._lock:
            if saved:
                self._cached_models[profile_id] = saved

    def _record_commands(self, profile_id: str, commands: list[dict[str, Any]]) -> None:
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for cmd in commands:
            if not isinstance(cmd, dict):
                continue
            name = str(cmd.get("name") or "").strip().lstrip("/")
            if not name or name in seen:
                continue
            seen.add(name)
            entry: dict[str, Any] = {"name": name}
            desc = str(cmd.get("description") or "").strip()
            if desc:
                entry["description"] = desc
            inp = cmd.get("input")
            if isinstance(inp, dict) and str(inp.get("hint") or "").strip():
                entry["hint"] = str(inp["hint"]).strip()
            cleaned.append(entry)
        with self._lock:
            self._cached_commands[profile_id] = cleaned

    def has_cached_commands(self, profile_id: str | None = None) -> bool:
        pid = profile_id or agy_profile.snapshot()[0]
        with self._lock:
            return pid in self._cached_commands

    def commands(self, profile_id: str | None = None) -> list[dict[str, Any]]:
        pid = profile_id or agy_profile.snapshot()[0]
        with self._lock:
            cached = self._cached_commands.get(pid)
            if cached is not None:
                return list(cached)
        return [
            {"name": "plan", "description": "先进行调研并生成结构化方案", "hint": "<目标>"},
            {"name": "compact", "description": "压缩当前对话上下文以节省额度"},
        ]

    def session_connected(self, db_key: str, session_id: str) -> bool:
        with self._lock:
            return any(
                k[0] == db_key and k[2] == session_id and w.is_alive()
                for k, w in self._workers.items()
            )

    def set_async_wakeup_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, dict[str, Any]], None] | None,
        *,
        on_disconnect: Callable[[AgySessionWorker, dict[str, Any]], None] | None = None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._async_wakeup_handlers.pop(db_key, None)
            else:
                self._async_wakeup_handlers[db_key] = handler
            if on_disconnect is None:
                self._async_disconnect_handlers.pop(db_key, None)
            else:
                self._async_disconnect_handlers[db_key] = on_disconnect
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_async_wakeup = (
                    (lambda w, ctx, key_db=db_key: self._dispatch_async_wakeup(key_db, w, ctx))
                    if handler is not None
                    else None
                )
                worker._on_async_disconnect = (
                    (lambda w, ctx, key_db=db_key: self._dispatch_async_disconnect(key_db, w, ctx))
                    if on_disconnect is not None
                    else None
                )

    def _dispatch_async_wakeup(self, db_key: str, worker: AgySessionWorker, ctx: dict[str, Any]) -> None:
        with self._lock:
            handler = self._async_wakeup_handlers.get(db_key)
        if handler is None:
            worker.abort_watch_waking()
            return
        try:
            handler(worker, ctx)
        except Exception:
            log.exception("Async subagent wakeup handler failed for session %s", worker.session_id)
            worker.abort_watch_waking()

    def set_approval_changed_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._approval_changed_handlers.pop(db_key, None)
            else:
                self._approval_changed_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_approval_changed = (
                    (lambda w, key_db=db_key: self._dispatch_approval_changed(key_db, w))
                    if handler is not None
                    else None
                )

    def _dispatch_approval_changed(self, db_key: str, worker: AgySessionWorker) -> None:
        with self._lock:
            handler = self._approval_changed_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker)
            except Exception:
                log.debug("Approval changed handler failed for session %s", worker.session_id, exc_info=True)

    def set_session_title_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, str], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._session_title_handlers.pop(db_key, None)
            else:
                self._session_title_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_session_title = (
                    (lambda w, title, key_db=db_key: self._dispatch_session_title(key_db, w, title))
                    if handler is not None
                    else None
                )

    def _dispatch_session_title(self, db_key: str, worker: AgySessionWorker, title: str) -> None:
        with self._lock:
            handler = self._session_title_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, title)
            except Exception:
                log.debug("Session title handler failed for session %s", worker.session_id, exc_info=True)

    def set_session_mode_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, str], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._session_mode_handlers.pop(db_key, None)
            else:
                self._session_mode_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_session_mode = (
                    (lambda w, mode, key_db=db_key: self._dispatch_session_mode(key_db, w, mode))
                    if handler is not None
                    else None
                )

    def _dispatch_session_mode(self, db_key: str, worker: AgySessionWorker, mode: str) -> None:
        with self._lock:
            handler = self._session_mode_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, mode)
            except Exception:
                log.debug("Session mode handler failed for session %s", worker.session_id, exc_info=True)

    def set_session_context_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, int, int], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._session_context_handlers.pop(db_key, None)
            else:
                self._session_context_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_session_context = (
                    (lambda w, used, size, key_db=db_key: self._dispatch_session_context(key_db, w, used, size))
                    if handler is not None
                    else None
                )

    def _dispatch_session_context(
        self,
        db_key: str,
        worker: AgySessionWorker,
        used: int,
        size: int,
    ) -> None:
        with self._lock:
            handler = self._session_context_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, used, size)
            except Exception:
                log.debug("Session context handler failed for session %s", worker.session_id, exc_info=True)

    def set_watch_state_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, dict[str, Any]], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._watch_state_handlers.pop(db_key, None)
            else:
                self._watch_state_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_watch_state_changed = (
                    (lambda w, info, key_db=db_key: self._dispatch_watch_state_changed(key_db, w, info))
                    if handler is not None
                    else None
                )

    def _dispatch_watch_state_changed(
        self,
        db_key: str,
        worker: AgySessionWorker,
        info: dict[str, Any],
    ) -> None:
        with self._lock:
            handler = self._watch_state_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, info)
            except Exception:
                log.debug("Watch state handler failed for session %s", worker.session_id, exc_info=True)

    def _dispatch_async_disconnect(self, db_key: str, worker: AgySessionWorker, ctx: dict[str, Any]) -> None:
        with self._lock:
            handler = self._async_disconnect_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, ctx)
            except Exception:
                log.debug("Async disconnect handler failed for session %s", worker.session_id, exc_info=True)

    def session_subagent_summary(self, db_key: str, session_id: str) -> dict[str, Any]:
        target_worker: AgySessionWorker | None = None
        acp_sid: str | None = None
        watching = False
        with self._lock:
            for (w_db, _, w_sid), worker in self._workers.items():
                if w_db == db_key and w_sid == session_id and worker.is_alive() and not worker._dirty:
                    watching = worker.is_background_watching()
                    target_worker = worker
                    if isinstance(worker.acp_session_id, str) and worker.acp_session_id:
                        acp_sid = worker.acp_session_id
                        break
        if not acp_sid:
            out = _serialize_subagent_summary(None)
            out["background_watching"] = watching
            return out
        tracker = getattr(target_worker, "subagent_tracker", None) if target_worker is not None else None
        summary = (
            tracker.snapshot(agy_profile.workspace_app_data_dir(), acp_sid)
            if tracker is not None
            else summarize_session_subagents_on_disk(agy_profile.workspace_app_data_dir(), acp_sid)
        )
        out = _serialize_subagent_summary(summary if summary.has_live else None)
        out["background_watching"] = watching
        return out

    def session_grants(self, db_key: str, session_id: str) -> list[str]:
        grants: set[str] = set()
        with self._lock:
            stored = self._session_grants.get((db_key, session_id))
            if stored is not None:
                snap = stored.snapshot()
                if "*" in snap:
                    return ["*"]
                grants.update(snap)
            for (w_db, _, w_sid), worker in self._workers.items():
                if w_db == db_key and w_sid == session_id:
                    snap = worker.grants.snapshot()
                    if "*" in snap:
                        return ["*"]
                    grants.update(snap)
        return sorted(grants)

    def clear_session_grants(self, db_key: str, session_id: str, kind: str | None = None) -> list[str]:
        with self._lock:
            stored = self._session_grants.get((db_key, session_id))
            if stored is not None:
                stored.clear(kind)
            for (w_db, _, w_sid), worker in self._workers.items():
                if w_db == db_key and w_sid == session_id:
                    worker.grants.clear(kind)
        return self.session_grants(db_key, session_id)

    def forget_session_grants(self, db_key: str, session_id: str) -> None:
        with self._lock:
            self._session_grants.pop((db_key, session_id), None)

    def register_turn(self, db_path: Path, run_id: str, worker: AgySessionWorker) -> None:
        with self._lock:
            self._require_workers_available_locked()
            if self._workers.get((str(db_path), worker.profile_id, worker.session_id)) is not worker:
                raise AgyProfileError(409, "Agy 会话已关闭，请重试")
            self._active_turns[(db_path, run_id)] = worker

    def unregister_turn(self, db_path: Path, run_id: str) -> None:
        with self._lock:
            self._active_turns.pop((db_path, run_id), None)

    def active_turn_approval(self, db_path: Path, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
            if worker is None:
                return None
            approvals = getattr(worker, "approvals", None)
            if approvals is not None:
                return approvals.first_view()
            turn = worker.active_turn
            return turn.current_approval() if turn else None

    def session_pending_approvals(self, db_key: str, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            workers = [
                w
                for (w_db, _, w_sid), w in self._workers.items()
                if w_db == db_key and w_sid == session_id and not getattr(w, "_closed", False)
            ]
        views: list[dict[str, Any]] = []
        for worker in workers:
            approvals = getattr(worker, "approvals", None)
            if approvals is not None:
                views.extend(approvals.list_views())
            elif worker.active_turn is not None:
                single = worker.active_turn.current_approval()
                if single is not None:
                    views.append(single)
        return views

    def update_session_policy(
        self,
        db_key: str,
        session_id: str,
        *,
        mode: str | None = None,
        permission_mode: str | None = None,
    ) -> dict[str, Any]:
        """Synchronize updated session execution/permission policy onto live worker(s)."""
        with self._lock:
            workers = [
                w
                for (w_db, _, w_sid), w in self._workers.items()
                if w_db == db_key and w_sid == session_id and not getattr(w, "_closed", False)
            ]
        applied = False
        requires_restart = False
        auto_approved = 0
        for worker in workers:
            fn = getattr(worker, "apply_live_policy", None)
            if not callable(fn):
                continue
            res = fn(mode, permission_mode)
            if res.get("applied"):
                applied = True
            if res.get("requires_restart"):
                requires_restart = True
            auto_approved += int(res.get("auto_approved") or 0)
        return {
            "applied": applied,
            "requires_restart": requires_restart,
            "auto_approved": auto_approved,
        }

    def approve_session(
        self,
        db_key: str,
        session_id: str,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> bool:
        with self._lock:
            workers = [
                w
                for (w_db, _, w_sid), w in self._workers.items()
                if w_db == db_key and w_sid == session_id and not getattr(w, "_closed", False)
            ]
        for worker in workers:
            approvals = getattr(worker, "approvals", None)
            if approvals is not None and approvals.decide(approval_id, decision, option_id=option_id, persist=persist):
                return True
            if worker.active_turn is not None and worker.active_turn.decide(approval_id, decision, option_id=option_id):
                return True
        return False

    def approve_turn(
        self,
        db_path: Path,
        run_id: str,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> bool:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
        if worker is None:
            return False
        approvals = getattr(worker, "approvals", None)
        if approvals is not None and approvals.decide(approval_id, decision, option_id=option_id, persist=persist):
            return True
        turn = worker.active_turn
        if turn is None:
            return False
        return turn.decide(approval_id, decision, option_id=option_id)

    def retire_worker(self, db_key: str, worker: AgySessionWorker, *, force: bool = True) -> None:
        key = (db_key, worker.profile_id, worker.session_id)
        _append_log(
            f"manager retire_worker session={worker.session_id} acp_sid={worker.acp_session_id} "
            f"force={force} dirty={worker._dirty}"
        )
        with self._lock:
            detached = self._detach_workers_locked([key]) if self._workers.get(key) is worker else []
        if detached:
            self._close_detached(detached, force=force)
        else:
            if force:
                try:
                    worker.close(force=True)
                except TypeError:
                    worker.force_abort()
                    worker.close()
            else:
                worker.close()

    def cancel_turn(self, db_path: Path, run_id: str, *, force: bool = False) -> bool:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
            if worker is None:
                return False
            key = (str(db_path), worker.profile_id, worker.session_id)
            detached = (
                self._detach_workers_locked([key])
                if force and self._workers.get(key) is worker
                else []
            )
        if force:
            worker.force_abort("Agy 任务已强制终止")
            if detached:
                self._close_detached(detached, force=True)
            else:
                self.retire_worker(str(db_path), worker, force=True)
            return True
        worker.cancel_turn(force=False)
        if worker._dirty:
            threading.Thread(
                target=self.retire_worker,
                args=(str(db_path), worker),
                kwargs={"force": True},
                daemon=True,
            ).start()
        return True

    def close_session(self, db_key: str, session_id: str, *, force: bool = False) -> None:
        with self._lock:
            keys = [k for k in self._workers if k[0] == db_key and k[2] == session_id]
            protected_workers = [
                self._workers[k]
                for k in keys
                if self._worker_protection_reason(self._workers[k], refresh_disk=False) is not None
            ]
            if protected_workers and not force:
                raise AgyProfileError(409, "当前有正在运行的任务、后台子代理或待审批项，请先停止后再重连会话。")
            workers = self._detach_workers_locked(keys)
        if force:
            for protected_worker in protected_workers:
                protected_worker.force_abort("Agy 会话已强制重连")
        self._close_detached(workers, force=force)

    def steer_turn(
        self,
        db_path: Path,
        run_id: str,
        *,
        prompt_text: str,
        staged_paths: list[Path],
        attachments: list[dict[str, Any]],
        allowed_roots: list[Path],
    ) -> dict[str, Any]:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
        if worker is None:
            raise AgyProfileError(409, "当前任务已结束，请直接发送新消息。")
        return worker.steer_turn(
            prompt_text=prompt_text,
            staged_paths=staged_paths,
            attachments=attachments,
            allowed_roots=allowed_roots,
        )

    def list_workers(self, db_key: str | None = None, *, now: float | None = None) -> list[dict[str, Any]]:
        current = time.monotonic() if now is None else now
        candidates: list[tuple[AgySessionWorker, bool]] = []
        seen_workers: set[int] = set()
        idle_ttl = int(self._idle_ttl)
        with self._lock:
            self._prune_retiring_locked()
            for (w_db, _, _), worker in list(self._workers.items()):
                if db_key is not None and w_db != db_key:
                    continue
                seen_workers.add(id(worker))
                candidates.append((worker, False))
            for (w_db, _, _), (worker, _) in list(self._retiring.items()):
                if db_key is not None and w_db != db_key:
                    continue
                if id(worker) in seen_workers:
                    continue
                candidates.append((worker, True))
        items: list[dict[str, Any]] = []
        for worker, is_retiring in candidates:
            snap = worker.snapshot(now=current)
            if is_retiring:
                snap["state"] = "retiring"
            snap["idle_ttl"] = idle_ttl
            items.append(snap)
        order = {"running": 0, "retiring": 1, "idle": 2, "stopped": 3}
        items.sort(key=lambda item: (order.get(item["state"], 9), -item["idle_seconds"]))
        return items

    @staticmethod
    def _parse_models_output(stdout: str) -> list[dict[str, Any]]:
        stripped = (stdout or "").strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            upstream = json.loads(stripped)
            if not isinstance(upstream, list):
                raise AgyProfileError(502, "Agy 返回了无效的模型目录")
            rows: list[tuple[str, str]] = []
            for row in upstream:
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                    rows.append((row["id"], str(row.get("display_name") or row["id"])))
        else:
            rows = []
            for raw_line in stripped.splitlines():
                line = raw_line.strip()
                if not line or line.lower().startswith("fetching available models"):
                    continue
                if "\t" in line:
                    mid, _, label = line.partition("\t")
                else:
                    parts = line.split(None, 1)
                    mid = parts[0]
                    label = parts[1] if len(parts) > 1 else mid
                mid = mid.strip()
                label = label.strip() or mid
                if mid:
                    rows.append((mid, label))
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for mid, label in rows:
            if mid not in seen:
                seen.add(mid)
                entry: dict[str, Any] = {"id": mid, "display_name": label}
                if agy_models.is_orchestrator_model(mid):
                    entry["is_orchestrator"] = True
                items.append(entry)
        return items

    def _fetch_acp_models(self, pid: str) -> list[dict[str, Any]]:
        """Probe official `agy acp` `session/new` for the curated runtime model catalog."""
        executable = agy_profile.agy_executable()
        agy_profile.require_agy_proxy()
        if pid == agy_profile.DEFAULT:
            agy_profile._seed_default_vault_if_empty()
        agy_profile.prepare_profile(pid)
        temp_dir = agy_profile.make_runtime_temp_dir(pid)
        agy_profile.register_runtime_temp_dir(temp_dir)
        probe_ws = temp_dir / "ws"
        probe_ws.mkdir(parents=True, exist_ok=True)
        proc: subprocess.Popen | None = None
        group: child_job.ProcessGroupHandle | None = None
        incoming: queue.Queue[dict[str, Any] | None] = queue.Queue()
        stderr_lines: list[str] = []
        with self._lock:
            known_version = self._cached_version
        try:
            env = agy_profile.clean_agy_env(pid, temp_dir=temp_dir, vault_only=True)
            cmd = [
                executable,
                "acp",
                "--gemini-dir",
                str(agy_profile.profile_vault_gemini_dir(pid)),
                "--app-data-dir",
                agy_profile.APP_DATA_DIR_NAME,
            ]
            proc = child_job.spawn(
                cmd,
                kind="agy-acp-probe",
                marker=executable,
                cwd=str(probe_ws),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **hidden_process_kwargs(),
            )
            group = child_job.create_process_group(proc)

            def _read_stdout() -> None:
                try:
                    if proc is None or proc.stdout is None:
                        return
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            frame = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(frame, dict):
                            incoming.put(frame)
                except OSError:
                    pass
                finally:
                    incoming.put(None)

            def _read_stderr() -> None:
                try:
                    if proc is None or proc.stderr is None:
                        return
                    for raw_line in proc.stderr:
                        text = raw_line.strip()
                        if text and len(stderr_lines) < 32:
                            stderr_lines.append(text)
                except OSError:
                    pass

            t_out = threading.Thread(target=_read_stdout, name="agy-acp-probe-out", daemon=True)
            t_err = threading.Thread(target=_read_stderr, name="agy-acp-probe-err", daemon=True)
            t_out.start()
            t_err.start()

            def _rpc_once(req_id: int, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
                if proc is None or proc.stdin is None:
                    raise AgyProfileError(503, "Agy ACP 探测通道不可用")
                frame = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False)
                try:
                    proc.stdin.write(frame + "\n")
                    proc.stdin.flush()
                except OSError as exc:
                    raise AgyProfileError(503, f"发送 Agy ACP 探测请求失败: {exc}") from exc
                deadline = time.monotonic() + timeout
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise AgyProfileError(503, f"Agy ACP {method} 探测超时")
                    try:
                        msg = incoming.get(timeout=rem)
                    except queue.Empty as exc:
                        raise AgyProfileError(503, f"Agy ACP {method} 探测超时") from exc
                    if msg is None:
                        detail = "；".join(stderr_lines[-3:]) if stderr_lines else "ACP 进程提前退出"
                        if re.search(r"please sign in|not logged in|login required|authentication required", detail, re.I):
                            raise AgyProfileError(409, "Agy 账号尚未登录，请先完成官方登录后重试")
                        raise AgyProfileError(503, f"Agy ACP 模型探测失败: {detail}")
                    if msg.get("id") != req_id:
                        continue
                    err = msg.get("error")
                    if isinstance(err, dict):
                        err_msg = str(err.get("message") or err)
                        err_code = err.get("code")
                        if err_code in (-32000, -32603) or is_auth_error_text(err_msg):
                            raise AgyProfileError(409, "Agy 账号尚未登录，请先完成官方登录后重试")
                        raise AgyProfileError(503, f"Agy ACP {method} 返回错误: {err_msg}")
                    res = msg.get("result")
                    return res if isinstance(res, dict) else {}

            _rpc_once(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": client_info_for_version(known_version),
                },
                timeout=8.0,
            )
            try:
                _rpc_once(2, "authenticate", {"methodId": "oauth-personal"}, timeout=10.0)
            except AgyProfileError as exc:
                if exc.status == 409:
                    raise
            started = _rpc_once(
                3,
                "session/new",
                {"cwd": str(probe_ws), "mcpServers": []},
                timeout=12.0,
            )
            _sync_profile_tier_from_setup(pid, started)
            items = extract_enriched_model_catalog_from_setup(started)
        except AgyProfileError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise AgyProfileError(503, f"Agy ACP 模型探测失败: {exc}") from exc
        finally:
            if proc is not None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                if group is not None:
                    group.terminate(proc.pid)
                    group.close()
                else:
                    child_job.terminate_tree(proc.pid)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                child_job.forget(proc.pid)
            elif group is not None:
                group.close()
            agy_profile.retire_runtime_temp_dir(temp_dir)
        if not items:
            raise AgyProfileError(502, "Agy ACP 未返回模型目录")
        return items

    def _fetch_cli_models(self, pid: str) -> list[dict[str, Any]]:
        executable = agy_profile.agy_executable()
        agy_profile.require_agy_proxy()
        if pid == agy_profile.DEFAULT:
            agy_profile._seed_default_vault_if_empty()
        agy_profile.prepare_profile(pid)
        temp_dir = agy_profile.make_runtime_temp_dir(pid)
        agy_profile.register_runtime_temp_dir(temp_dir)
        try:
            env = agy_profile.clean_agy_env(pid, temp_dir=temp_dir, vault_only=True)
            result = subprocess.run(
                [executable, "models"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=24,
                check=False,
                **hidden_process_kwargs(),
                env=env,
            )
            if result.returncode != 0:
                combined = f"{result.stdout or ''}\n{getattr(result, 'stderr', '') or ''}"
                if re.search(r"please sign in|not logged in|login required|authentication required", combined, re.I):
                    raise AgyProfileError(409, "Agy 账号尚未登录，请先完成官方登录后重试")
                raise AgyProfileError(503, "读取 Agy 模型目录失败，请检查 agy 安装和登录状态")
            items = self._parse_models_output(result.stdout)
        except AgyProfileError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise AgyProfileError(503, "读取 Agy 模型目录失败，请检查 agy 安装和登录状态") from exc
        finally:
            agy_profile.retire_runtime_temp_dir(temp_dir)
        if not items:
            raise AgyProfileError(502, "Agy 返回了空的模型目录")
        return items

    def models(
        self,
        profile_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        pid = profile_id or agy_profile.snapshot()[0]
        with self._lock:
            self._require_login_closed(pid)
            self._ensure_model_sync_locked()
            cached = self._cached_models.get(pid)
        disk_items, meta = agy_models.profile_catalog(pid)
        if not force_refresh:
            if disk_items and not meta["stale"]:
                with self._lock:
                    self._cached_models[pid] = list(agy_models.profile_catalog(pid, apply_legacy_filter=False)[0])
                return list(disk_items)
            if cached and not disk_items:
                filtered_cached, _ = agy_models.filter_legacy_catalog_items(cached)
                return filtered_cached

        acp_items: list[dict[str, Any]] = []
        acp_error: AgyProfileError | None = None
        try:
            acp_items = self._fetch_acp_models(pid)
        except AgyProfileError as exc:
            acp_error = exc

        if acp_items:
            try:
                saved = agy_models.save_profile_catalog(pid, acp_items, source="acp", prune_missing=True)
            except OSError:
                saved = list(acp_items)
            with self._lock:
                self._cached_models[pid] = list(saved)
            filtered, _ = agy_models.filter_legacy_catalog_items(saved)
            return filtered

        cli_items: list[dict[str, Any]] = []
        cli_error: AgyProfileError | None = None
        try:
            cli_items = self._fetch_cli_models(pid)
        except AgyProfileError as exc:
            cli_error = exc

        if cli_items:
            try:
                saved = agy_models.save_profile_catalog(pid, cli_items, source="cli", prune_missing=True)
            except OSError:
                saved = list(cli_items)
            with self._lock:
                self._cached_models[pid] = list(saved)
            filtered, _ = agy_models.filter_legacy_catalog_items(saved)
            return filtered

        chosen_error = (
            acp_error
            if (acp_error is not None and acp_error.status == 409)
            else (cli_error or acp_error)
        )
        if chosen_error is not None:
            try:
                agy_models.record_sync_error(str(chosen_error))
            except OSError:
                pass
            if not force_refresh and disk_items:
                with self._lock:
                    self._cached_models[pid] = list(agy_models.profile_catalog(pid, apply_legacy_filter=False)[0])
                return list(disk_items)
            raise chosen_error
        raise AgyProfileError(502, "Agy 返回了空的模型目录")

    def models_catalog_info(
        self,
        profile_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        pid = profile_id or agy_profile.snapshot()[0]
        items = self.models(pid, force_refresh=force_refresh)
        _, meta = agy_models.profile_catalog(pid)
        return {
            "items": items,
            "synced_at": meta.get("synced_at"),
            "next_sync_at": meta.get("next_sync_at"),
            "stale": bool(meta.get("stale")),
            "source": meta.get("source"),
            "filtered_legacy_count": int(meta.get("filtered_legacy_count") or 0),
            "default_model": meta.get("default_model"),
            "default_effort": meta.get("default_effort"),
        }

    def sync_models(self, profile_id: str | None = None) -> dict[str, Any]:
        pid = profile_id or agy_profile.snapshot()[0]
        return self.models_catalog_info(pid, force_refresh=True)

    # ── Profile management operations ──

    def add_profile(self, name: str):
        with self._lock:
            return agy_profile.add(name)

    def capture_profile(self, name: str):
        with self._lock:
            self._require_login_closed(agy_profile.DEFAULT)
            return agy_profile.capture_default(name)

    def rename_profile(self, profile_id: str, name: str):
        with self._lock:
            return agy_profile.rename(profile_id, name)

    def set_profile_tier(self, profile_id: str, account_tier: str | None) -> dict[str, Any]:
        with self._lock:
            return agy_profile.set_account_tier(profile_id, account_tier)

    @contextmanager
    def _profile_change(self, profile_id: str):
        with self._lock:
            self._require_login_closed(profile_id)
            if self._has_protected_workers_locked(profile_id=profile_id) is not None:
                raise AgyProfileError(409, "请先等待该 Agy 账号的任务或后台子代理结束")
            self._changing_profiles.add(profile_id)
            workers = self._detach_workers_locked([k for k in self._workers if k[1] == profile_id])
        try:
            self._close_detached(workers)
            with self._lock:
                self._require_workers_available_locked()
                self._require_profile_exited_locked(profile_id)
                self._cached_models.pop(profile_id, None)
                self._cached_commands.pop(profile_id, None)
                yield
        finally:
            with self._lock:
                self._changing_profiles.discard(profile_id)

    def _require_profile_exited_locked(self, profile_id: str) -> None:
        self._prune_retiring_locked()
        if any(key[1] == profile_id for key in self._retiring):
            raise AgyProfileError(409, "Agy 账号的旧进程仍在退出，请稍后重试")

    def delete_profile(self, profile_id: str) -> None:
        with self._profile_change(profile_id):
            agy_profile.delete(profile_id)
        try:
            agy_models.clear_profile_catalog(profile_id)
        except OSError:
            pass

    def set_profile_orchestrator(
        self,
        profile_id: str,
        *,
        planner: str | None = None,
        executor: str | None = None,
    ) -> dict[str, str | None]:
        saved = agy_profile.set_orchestrator_settings(profile_id, planner=planner, executor=executor)
        with self._lock:
            idle_keys = [
                k for k, w in self._workers.items()
                if self._worker_protection_reason(w, refresh_disk=False) is None
            ]
            workers = self._detach_workers_locked(idle_keys)
        self._close_detached(workers)
        return saved

    def ensure_orchestrator_roles(
        self,
        db_key: str,
        profile_id: str,
        session_id: str,
        *,
        planner: str | None,
        executor: str | None,
    ) -> None:
        clean_planner = planner.strip() if isinstance(planner, str) and planner.strip() else None
        clean_executor = executor.strip() if isinstance(executor, str) and executor.strip() else None
        target = (clean_planner, clean_executor)
        current = agy_profile.get_orchestrator_settings(profile_id)
        current_roles = (current.get("planner"), current.get("executor"))
        if current_roles != target:
            agy_profile.set_orchestrator_settings(profile_id, planner=clean_planner, executor=clean_executor)
        target_key = (db_key, profile_id, session_id)
        with self._lock:
            worker = self._workers.get(target_key)
            stale_keys = (
                [target_key]
                if (
                    worker is not None
                    and self._worker_protection_reason(worker, refresh_disk=False) is None
                    and getattr(worker, "proc", None) is not None
                    and getattr(worker, "loaded_orchestrator", None) != target
                )
                else []
            )
            workers = self._detach_workers_locked(stale_keys)
        self._close_detached(workers)

    def clear_profile_credentials(self, profile_id: str) -> dict[str, Any]:
        with self._profile_change(profile_id):
            return agy_profile.clear_credentials(profile_id)

    def switch_profile(self, profile_id: str) -> None:
        with self._lock:
            active, profiles = agy_profile.snapshot()
            if not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到 Agy 账号")
            if active == profile_id:
                return
            self._require_login_closed(active, profile_id)
            if self._has_protected_workers_locked() is not None:
                raise AgyProfileError(409, "当前有正在运行的任务、后台子代理或待审批项，请等待结束或先停止后再切换账号")
            self._switching_profile = True
            workers = self._detach_workers_locked(list(self._workers))
        try:
            self._close_detached(workers)
            with self._lock:
                self._prune_retiring_locked()
                if self._retiring:
                    raise AgyProfileError(409, "Agy 旧会话进程仍在退出，请稍后重试")
                try:
                    agy_profile.sync_workspace_credentials_to_vault(active)
                except Exception:
                    log.debug("Failed syncing previous account credentials before switch", exc_info=True)
                # Activate workspace credentials BEFORE persisting selection so a Windows lock failure
                # never tears profiles.json away from the active workspace credentials.
                agy_profile.activate_profile_in_workspace(profile_id)
                try:
                    agy_profile.select(profile_id)
                except Exception:
                    try:
                        agy_profile.activate_profile_in_workspace(active, force_reload=True)
                    except Exception:
                        log.warning("Failed rolling back workspace credentials to %s after select error", active, exc_info=True)
                    raise
                self._cached_models.pop(profile_id, None)
                self._cached_commands.clear()
        finally:
            with self._lock:
                self._switching_profile = False
        _append_log(f"Switched active Agy account to {profile_id}")

    @staticmethod
    def _watch_login_process(
        profile_id: str,
        proc: subprocess.Popen,
        flow: CodeLoginFlow | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        # Do not tie lock ownership to manager bookkeeping: cancellation and
        # shutdown may clear their references before the child actually exits.
        def watch() -> None:
            try:
                if flow is not None:
                    flow.watch()
            finally:
                proc.wait()
                child_job.forget(proc.pid)
                try:
                    if on_exit is not None:
                        on_exit()
                except Exception:
                    log.debug("Login post-exit workspace sync skipped", exc_info=True)
                finally:
                    agy_profile.release_profile_lock(profile_id)

        try:
            threading.Thread(target=watch, daemon=True).start()
        except RuntimeError:
            child_job.terminate_tree(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.error("Agy login did not exit; retaining profile lock for %s", profile_id)
            else:
                child_job.forget(proc.pid)
                if flow is not None and flow.temp_dir is not None:
                    agy_profile.retire_runtime_temp_dir(flow.temp_dir)
                agy_profile.release_profile_lock(profile_id)
            raise

    def _on_profile_login_finished(self, profile_id: str) -> None:
        if not agy_profile.has_local_credentials(profile_id):
            return
        agy_profile.record_auth_state(profile_id, "authenticated")
        idle_workers: list[tuple[AgySessionWorker, threading.Event]] = []
        with self._lock:
            active, _ = agy_profile.snapshot()
            can_activate = active == profile_id and self._has_protected_workers_locked() is None
            if can_activate:
                idle_keys = [
                    k for k, w in self._workers.items()
                    if k[1] == profile_id and self._worker_protection_reason(w, refresh_disk=False) is None
                ]
                idle_workers = self._detach_workers_locked(idle_keys)
        if idle_workers:
            try:
                self._close_detached(idle_workers)
            except Exception:
                log.warning("Failed retiring idle Agy workers after profile %s login", profile_id, exc_info=True)
        if can_activate:
            agy_profile.activate_profile_in_workspace(profile_id, force_reload=True)

    def login_profile(self, profile_id: str) -> None:
        with self._lock:
            if os.name != "nt":
                raise AgyProfileError(501, "从 GA-Hub 打开独立窗口仅支持 Windows，请使用应用内 Google 授权码登录")
            _, profiles = agy_profile.snapshot()
            if not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到 Agy 账号")
            self._require_login_closed()
            self._require_login_closed(profile_id)
            self._require_profile_exited_locked(profile_id)
            if self._has_protected_workers_locked() is not None:
                raise AgyProfileError(409, "请等当前任务或后台子代理结束后再打开官方登录窗口")
            executable = agy_profile.agy_executable()
            agy_profile.require_agy_proxy()
            agy_profile.clear_host_import_disabled(profile_id)
            agy_profile.claim_profile_lock(profile_id)
            try:
                agy_profile.prepare_profile(profile_id)
                env = agy_profile.clean_agy_env(profile_id, vault_only=True)
                cwd = agy_profile.profile_vault_home(profile_id)
                proc = child_job.spawn(
                    [executable],
                    kind="agy-login",
                    marker=executable,
                    cwd=str(cwd),
                    env=env,
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
                login_group = child_job.create_process_group(proc)
            except BaseException as exc:
                agy_profile.release_profile_lock(profile_id)
                if isinstance(exc, OSError):
                    raise AgyProfileError(503, "无法打开官方 agy 登录窗口") from exc
                raise
            self._watch_login_process(
                profile_id,
                proc,
                on_exit=lambda pid=profile_id, grp=login_group: (grp.close(), self._on_profile_login_finished(pid)),
            )
            self._login = proc
            self._login_group = login_group
            self._login_profile = profile_id

    def start_code_login(self, profile_id: str) -> dict[str, Any]:
        """Start T3 Code's cross-platform `agy acp --login` flow."""
        with self._lock:
            active, profiles = agy_profile.snapshot()
            if not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到 Agy 账号")
            if active == profile_id and self._has_protected_workers_locked(profile_id=profile_id) is not None:
                raise AgyProfileError(409, "请先等待当前任务或后台子代理结束后再重新登录当前账号")
            self._require_login_closed()
            self._require_login_closed(profile_id)
            self._require_profile_exited_locked(profile_id)
            executable = agy_profile.agy_executable()
            agy_profile.require_agy_proxy()
            agy_profile.clear_host_import_disabled(profile_id)
            agy_profile.claim_profile_lock(profile_id)
            temp_dir = None
            try:
                agy_profile.prepare_profile(profile_id)
                temp_dir = agy_profile.make_runtime_temp_dir(profile_id)
                agy_profile.register_runtime_temp_dir(temp_dir)
                env = agy_profile.clean_agy_env(profile_id, temp_dir=temp_dir, headless_login=True)
                cmd = agy_profile.acp_spawn_command(executable, profile_id, login=True)
                proc = child_job.spawn(
                    cmd,
                    kind="agy-code-login",
                    marker=executable,
                    cwd=str(agy_profile.profile_vault_gemini_dir(profile_id)),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **hidden_process_kwargs(),
                )
            except BaseException as exc:
                if temp_dir is not None:
                    agy_profile.retire_runtime_temp_dir(temp_dir)
                agy_profile.release_profile_lock(profile_id)
                if isinstance(exc, OSError):
                    raise AgyProfileError(503, "无法启动 agy 登录流程") from exc
                raise
            code_group = child_job.create_process_group(proc)
            flow = CodeLoginFlow(
                flow_id=uuid4().hex,
                profile_id=profile_id,
                process=proc,
                temp_dir=temp_dir,
                process_group=code_group,
            )
            self._watch_login_process(
                profile_id,
                proc,
                flow,
                on_exit=lambda pid=profile_id: self._on_profile_login_finished(pid),
            )
            self._code_login = flow

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            state = flow.public_state()
            if state["authorization_url"] or state["phase"] in ("failed", "cancelled", "completed"):
                return state
            time.sleep(0.1)
        return flow.public_state()

    def code_login_status(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            flow = self._code_login
        if flow is None or flow.flow_id != flow_id:
            raise AgyProfileError(404, "登录流程不存在或已失效")
        return flow.public_state()

    def submit_code_login(self, flow_id: str, code: str) -> dict[str, Any]:
        with self._lock:
            flow = self._code_login
        if flow is None or flow.flow_id != flow_id:
            raise AgyProfileError(404, "登录流程不存在或已失效")
        flow.submit_code(code)
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            state = flow.public_state()
            if state["phase"] in ("completed", "failed", "cancelled"):
                return state
            time.sleep(0.15)
        return flow.public_state()

    def cancel_code_login(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            flow = self._code_login
            if flow is None or flow.flow_id != flow_id:
                raise AgyProfileError(404, "登录流程不存在或已失效")
            self._code_login = None
        flow.cancel(reason="已取消 Google 授权码登录")
        return flow.public_state()


runtime = AgyRuntimeManager()
