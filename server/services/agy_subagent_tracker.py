"""Session-scoped, recursive descendant subagent tracker with mtime-throttled caching.

Provides a single source of truth across initial turns, follow-up turns,
continuation wakeups, background watch patrols, and idle/management guards.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Literal

from .agy_protocol import (
    SubagentDiskItem,
    SubagentDiskSummary,
    _MAX_MESSAGE_FILES,
    _MAX_STEP_BYTES,
    _MAX_TRACKED_DESCENDANTS,
    _NATIVE_ID_RE,
    _TRANSCRIPT_BYTE_CAP,
    _apply_subagent_transcript_step,
    _extract_idle_without_report_subagents,
    _extract_subagent_descriptor,
    _inspect_child_waiting_for_user,
    _iter_live_subagent_records,
    _iter_managed_dir_files,
    _read_cached_managed_json,
    _read_inbox_messages,
    _read_tail_transcript_step,
    _resolve_managed_path,
    _scan_transcript_subagent_state,
    _stat_sig,
)

_ACTIVE_CHILD_STEP_STATUSES = frozenset({"RUNNING", "PENDING", "IN_PROGRESS", "CORTEX_STEP_STATUS_RUNNING"})
_MAX_DESCENDANT_DEPTH = 4

_CHILD_TOOL_ACTIVITY_LABELS: dict[str, str] = {
    "run_command": "执行命令",
    "command_status": "等待命令输出",
    "read_file": "读取文件",
    "view_file": "读取文件",
    "view_file_outline": "查看文件结构",
    "view_code_item": "查看代码定义",
    "edit_file": "修改文件",
    "replace_file_content": "修改文件",
    "multi_replace_file_content": "批量修改文件",
    "write_file": "写入文件",
    "write_to_file": "写入文件",
    "grep_search": "搜索代码",
    "find_by_name": "查找文件",
    "list_dir": "查看目录",
    "search_web": "检索网页",
    "invoke_subagent": "派发子代理",
    "start_subagent": "派发子代理",
    "send_message": "子代理通信",
    "run_workflow": "执行工作流",
    "swarm": "协同调度",
    "update_steps": "更新进度",
    "update_focus": "更新焦点",
}


def _describe_child_latest_activity(
    last_step: dict[str, Any] | None,
    item_state: Literal["working", "standby", "blocked"],
    blocked_reason: str | None,
) -> str | None:
    if item_state == "blocked":
        return blocked_reason or "等待确认或输入"
    if isinstance(last_step, dict):
        step_type = str(last_step.get("type") or "").strip().upper()
        if step_type == "PLANNER_RESPONSE":
            tool_calls = last_step.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                last_tc = tool_calls[-1] if isinstance(tool_calls[-1], dict) else {}
                tc_name = str(last_tc.get("name") or "").strip()
                if tc_name:
                    return _CHILD_TOOL_ACTIVITY_LABELS.get(tc_name, f"调用 {tc_name}")[:60]
            return "思考与整理中" if item_state == "working" else "已汇报待命"
        if step_type in ("RUN_COMMAND", "COMMAND_STATUS"):
            return "执行命令"
        if step_type == "USER_INPUT":
            return "处理新指令"
        if step_type in ("VIEW_FILE", "READ_FILE", "GREP_SEARCH", "FIND_BY_NAME", "LIST_DIR"):
            return "检索与阅读代码"
        if step_type in ("WRITE_TO_FILE", "REPLACE_FILE_CONTENT", "MULTI_REPLACE_FILE_CONTENT"):
            return "编辑文件"
    return "执行中" if item_state == "working" else "已汇报待命"


def _child_is_actively_running(app_data_dir: Path, child_id: str, last_step: dict[str, Any] | None) -> bool:
    """Return True when a child's own transcript indicates it is mid-turn despite earlier progress messages."""
    if not isinstance(last_step, dict):
        return False
    raw_status = str(last_step.get("status") or "").strip().upper()
    if raw_status in _ACTIVE_CHILD_STEP_STATUSES:
        return True
    step_type = str(last_step.get("type") or "").strip().upper()
    if step_type == "PLANNER_RESPONSE":
        tool_calls = last_step.get("tool_calls")
        if isinstance(tool_calls, list) and len(tool_calls) > 0:
            return True
    if step_type == "USER_INPUT":
        return True
    return False


def _latest_inbox_mtime_ns_from_sender(app_data_dir: Path, parent_id: str, sender_id: str) -> int:
    msg_dir = ("brain", parent_id, ".system_generated", "messages")
    rows = _iter_managed_dir_files(
        app_data_dir,
        msg_dir,
        suffix=".json",
        exclude_names={"read.json"},
        limit=_MAX_MESSAGE_FILES,
    )
    if not rows:
        return 0
    latest_ns = 0
    for _, m_path, m_st in rows:
        ok, data = _read_cached_managed_json(m_path, m_st)
        if not ok or not isinstance(data, dict):
            continue
        if data.get("sender") == sender_id:
            ns = _stat_sig(m_st)[1]
            if ns > latest_ns:
                latest_ns = ns
    return latest_ns


def summarize_descendant_subagents_on_disk(
    app_data_dir: Path,
    root_session_id: str,
    *,
    extra_reported_senders: set[str] | frozenset[str] | None = None,
    extra_awakened_subagents: set[str] | frozenset[str] | None = None,
    killed_subagents: set[str] | frozenset[str] | None = None,
    stop_before_step: int | None = None,
    max_depth: int = _MAX_DESCENDANT_DEPTH,
) -> SubagentDiskSummary:
    """Recursively inspect live subagents (direct children + grandchildren) for `root_session_id`.

    Fixes:
    - Cross-turn amnesia: discovers all unreported live descendants regardless of which turn spawned them.
    - Grandchild blindspot: traverses multi-level hierarchies (e.g. teamwork/DeepInvestigator -> workers)
      so `WAITING_FOR_USER` stalls at depth >= 2 are surfaced immediately.
    - Non-busy blocked checks: checks `WAITING_FOR_USER` on ALL live descendants, not only `is_busy`.
    - Intermediate progress messages: if a child's own transcript is actively mid-step (RUNNING /
      PLANNER_RESPONSE with tool_calls), it stays `working` instead of prematurely flipping to `standby`.
    """
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return SubagentDiskSummary()

    direct_records = _iter_live_subagent_records(app_data_dir, root_session_id)
    if not direct_records:
        return SubagentDiskSummary()

    stop_step: int | None = stop_before_step
    killed_cids: set[str] = set(killed_subagents) if killed_subagents else set()
    reported_senders: set[str] = set()
    awakened_cids: set[str] = set()
    revived_cids: set[str] = set()

    parent_inbox = _read_inbox_messages(app_data_dir, root_session_id) or []
    for msg in parent_inbox:
        sender = msg.get("sender")
        if isinstance(sender, str) and sender:
            reported_senders.add(sender)
        m_content = msg.get("content")
        if isinstance(m_content, str) and m_content:
            for idle_cid in _extract_idle_without_report_subagents(m_content, root_session_id):
                reported_senders.add(idle_cid)

    t_res = _resolve_managed_path(
        app_data_dir,
        ("brain", root_session_id, ".system_generated", "logs", "transcript.jsonl"),
        "file",
    )
    transcript_mtime_ns = 0
    if t_res is not None and t_res[1].st_size > 0:
        t_path, t_st = t_res
        transcript_mtime_ns, scanned_stop, scanned_reported, scanned_awakened, scanned_revived, scanned_killed = (
            _scan_transcript_subagent_state(t_path, t_st, root_session_id)
        )
        if scanned_stop is not None and (stop_step is None or scanned_stop > stop_step):
            stop_step = scanned_stop
        reported_senders.update(scanned_reported)
        awakened_cids.update(scanned_awakened)
        revived_cids.update(scanned_revived)
        killed_cids.update(scanned_killed)

    if awakened_cids and transcript_mtime_ns > 0:
        msg_dir = ("brain", root_session_id, ".system_generated", "messages")
        msg_rows = _iter_managed_dir_files(
            app_data_dir,
            msg_dir,
            suffix=".json",
            exclude_names={"read.json"},
            limit=_MAX_MESSAGE_FILES,
        )
        for _, m_path, m_st in msg_rows or ():
            m_mtime = _stat_sig(m_st)[1]
            if m_mtime <= transcript_mtime_ns:
                continue
            ok, m_data = _read_cached_managed_json(m_path, m_st)
            if not ok or not isinstance(m_data, dict):
                continue
            sender = m_data.get("sender")
            if isinstance(sender, str) and sender in awakened_cids:
                awakened_cids.discard(sender)
                reported_senders.add(sender)
            m_content = m_data.get("content")
            if isinstance(m_content, str) and m_content:
                for idle_cid in _extract_idle_without_report_subagents(m_content, root_session_id):
                    awakened_cids.discard(idle_cid)
                    reported_senders.add(idle_cid)

    if extra_reported_senders:
        reported_senders.update(extra_reported_senders)
        awakened_cids.difference_update(extra_reported_senders)
    if extra_awakened_subagents:
        for cid in extra_awakened_subagents:
            if cid not in killed_cids:
                awakened_cids.add(cid)
                revived_cids.add(cid)

    # BFS over direct children (depth 1) and grandchildren (depth 2..max_depth).
    items: list[SubagentDiskItem] = []
    seen_cids: set[str] = {root_session_id}
    queue: deque[tuple[str, str, dict[str, Any], int]] = deque()
    for child_id, record in direct_records:
        if child_id in killed_cids or child_id in seen_cids:
            continue
        alive_after_stop = True
        if stop_step is not None and child_id not in revived_cids:
            spawn_step = record.get("spawnStepIndex")
            alive_after_stop = isinstance(spawn_step, int) and not isinstance(spawn_step, bool) and spawn_step > stop_step
        if not alive_after_stop:
            continue
        seen_cids.add(child_id)
        queue.append((root_session_id, child_id, record, 1))

    # Per-parent reported/awakened caches for descendants (depth >= 1).
    parent_reported_cache: dict[str, set[str]] = {root_session_id: reported_senders}
    parent_awakened_cache: dict[str, set[str]] = {root_session_id: awakened_cids}

    while queue and len(items) < _MAX_TRACKED_DESCENDANTS:
        parent_id, cid, record, depth = queue.popleft()
        role, type_name = _extract_subagent_descriptor(record)
        p_reported = parent_reported_cache.get(parent_id)
        if p_reported is None:
            p_inbox = _read_inbox_messages(app_data_dir, parent_id) or []
            p_reported = set()
            for m in p_inbox:
                s_val = m.get("sender")
                if isinstance(s_val, str) and s_val:
                    p_reported.add(s_val)
                mc = m.get("content")
                if isinstance(mc, str) and mc:
                    p_reported.update(_extract_idle_without_report_subagents(mc, parent_id))
            parent_reported_cache[parent_id] = p_reported
        p_awakened = parent_awakened_cache.get(parent_id) or set()

        is_busy = cid in p_awakened
        if cid not in p_reported:
            is_busy = True

        last_step, last_tail_mtime = _read_tail_transcript_step(app_data_dir, cid)
        if not is_busy and _child_is_actively_running(app_data_dir, cid, last_step):
            is_busy = True

        # Check WAITING_FOR_USER on ALL live descendants (not gated behind is_busy).
        blocked_reason, last_activity_at = _inspect_child_waiting_for_user(
            app_data_dir,
            cid,
            check_blocked=True,
            tail_step_hint=(last_step, last_tail_mtime),
        )
        if blocked_reason:
            item_state: Literal["working", "standby", "blocked"] = "blocked"
        elif is_busy:
            item_state = "working"
        else:
            item_state = "standby"

        items.append(
            SubagentDiskItem(
                conversation_id=cid,
                role=role,
                type_name=type_name,
                state=item_state,
                blocked_reason=blocked_reason,
                last_activity_at=last_activity_at,
                depth=depth,
                parent_conversation_id=parent_id if depth > 1 else None,
                latest_activity=_describe_child_latest_activity(last_step, item_state, blocked_reason),
            )
        )

        # Recurse into grandchildren only when depth < max_depth and parent isn't killed.
        if depth < max_depth:
            grand_killed: set[str] = set(killed_cids)
            grand_revived: set[str] = set()
            grand_reported: set[str] = set()
            grand_awakened: set[str] = set()
            grand_stop_step: int | None = None
            c_inbox = _read_inbox_messages(app_data_dir, cid) or []
            for m in c_inbox:
                s_val = m.get("sender")
                if isinstance(s_val, str) and s_val:
                    grand_reported.add(s_val)
                mc = m.get("content")
                if isinstance(mc, str) and mc:
                    grand_reported.update(_extract_idle_without_report_subagents(mc, cid))
            pt_res = _resolve_managed_path(
                app_data_dir,
                ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            pt_mtime_ns = 0
            if pt_res is not None and pt_res[1].st_size > 0:
                pt_path, pt_st = pt_res
                pt_mtime_ns, grand_stop_step, g_reported, g_awakened, g_revived, g_killed = _scan_transcript_subagent_state(pt_path, pt_st, cid)
                grand_reported.update(g_reported)
                grand_awakened.update(g_awakened)
                grand_revived.update(g_revived)
                grand_killed.update(g_killed)
            if grand_awakened and pt_mtime_ns > 0:
                c_msg_rows = _iter_managed_dir_files(
                    app_data_dir,
                    ("brain", cid, ".system_generated", "messages"),
                    suffix=".json",
                    exclude_names={"read.json"},
                    limit=_MAX_MESSAGE_FILES,
                )
                for _, cm_path, cm_st in c_msg_rows or ():
                    if _stat_sig(cm_st)[1] <= pt_mtime_ns:
                        continue
                    ok, cm_data = _read_cached_managed_json(cm_path, cm_st)
                    if not ok or not isinstance(cm_data, dict):
                        continue
                    cm_sender = cm_data.get("sender")
                    if isinstance(cm_sender, str) and cm_sender in grand_awakened:
                        grand_awakened.discard(cm_sender)
                        grand_reported.add(cm_sender)
                    cm_content = cm_data.get("content")
                    if isinstance(cm_content, str) and cm_content:
                        for idle_gcid in _extract_idle_without_report_subagents(cm_content, cid):
                            grand_awakened.discard(idle_gcid)
                            grand_reported.add(idle_gcid)
            parent_reported_cache[cid] = grand_reported
            parent_awakened_cache[cid] = grand_awakened
            for grand_id, grand_rec in _iter_live_subagent_records(app_data_dir, cid, grand_killed):
                if grand_id in seen_cids or grand_id in grand_killed:
                    continue
                if grand_stop_step is not None and grand_id not in grand_revived:
                    g_spawn = grand_rec.get("spawnStepIndex")
                    if not (isinstance(g_spawn, int) and not isinstance(g_spawn, bool) and g_spawn > grand_stop_step):
                        continue
                seen_cids.add(grand_id)
                queue.append((cid, grand_id, grand_rec, depth + 1))

    if not items:
        return SubagentDiskSummary()
    order = {"blocked": 0, "working": 1, "standby": 2}
    items.sort(key=lambda it: (order.get(it.state, 9), it.conversation_id))
    if any(it.state == "blocked" for it in items):
        overall: Literal["none", "working", "standby", "blocked"] = "blocked"
    elif any(it.state == "working" for it in items):
        overall = "working"
    else:
        overall = "standby"
    return SubagentDiskSummary(state=overall, items=tuple(items))


def _safe_lstat_sig(path: Path) -> tuple[int, int] | None:
    try:
        return _stat_sig(os.lstat(path))
    except OSError:
        return None


def _dir_files_sig(
    app_data_dir: Path,
    segs: tuple[str, ...],
    *,
    suffix: str = ".json",
    exclude_names: set[str] | frozenset[str] = frozenset(),
) -> tuple[tuple[str, int, int], ...] | None:
    try:
        os.lstat(app_data_dir.joinpath(*segs))
    except OSError:
        return None
    rows = _iter_managed_dir_files(
        app_data_dir,
        segs,
        suffix=suffix,
        exclude_names=exclude_names,
        sort=True,
        limit=_MAX_MESSAGE_FILES,
    )
    if rows is None:
        return None
    return tuple((name, *_stat_sig(st)) for name, _, st in rows)


def _compute_subagent_disk_fingerprint(
    app_data_dir: Path,
    root_session_id: str,
    tracked_cids: tuple[str, ...],
) -> tuple[Any, ...] | None:
    """Cheap metadata-only fingerprint over all files inspected by subagent tracking.

    Returns `None` when `subagents/` does not exist or has no `.json` files (zero live subagents).
    """
    sub_sig = _dir_files_sig(app_data_dir, ("brain", root_session_id, ".system_generated", "subagents"))
    if not sub_sig:
        return None
    root_t_sig = _safe_lstat_sig(
        app_data_dir / "brain" / root_session_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    root_msg_sig = _dir_files_sig(
        app_data_dir,
        ("brain", root_session_id, ".system_generated", "messages"),
        exclude_names={"read.json"},
    )
    child_sigs: list[tuple[Any, ...]] = []
    for cid in tracked_cids:
        child_sigs.append(
            (
                cid,
                _safe_lstat_sig(app_data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"),
                _safe_lstat_sig(app_data_dir / "conversations" / f"{cid}.db"),
                _safe_lstat_sig(app_data_dir / "conversations" / f"{cid}.db-wal"),
                _dir_files_sig(app_data_dir, ("brain", cid, ".system_generated", "tasks"), suffix=".log"),
                _dir_files_sig(app_data_dir, ("brain", cid, ".system_generated", "subagents")),
                _dir_files_sig(
                    app_data_dir,
                    ("brain", cid, ".system_generated", "messages"),
                    exclude_names={"read.json"},
                ),
            )
        )
    return (str(app_data_dir), sub_sig, root_t_sig, root_msg_sig, tuple(child_sigs))


class SubagentSessionTracker:
    """Worker-scoped, lock-free-friendly recursive subagent tracker with TTL + disk-fingerprint caching."""

    def __init__(self, *, cache_ttl: float = 2.0) -> None:
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._cached_summary: SubagentDiskSummary = SubagentDiskSummary()
        self._cached_at: float = -1e9
        self._cached_session_id: str | None = None
        self._cached_fingerprint: tuple[Any, ...] | None = None

    def cached_summary(self) -> SubagentDiskSummary:
        """Fast in-memory read safe to call under `AgyRuntimeManager._lock` (zero disk I/O)."""
        with self._lock:
            return self._cached_summary

    def invalidate(self) -> None:
        with self._lock:
            self._cached_at = -1e9
            self._cached_fingerprint = None

    def reset(self) -> None:
        with self._lock:
            self._cached_summary = SubagentDiskSummary()
            self._cached_at = -1e9
            self._cached_session_id = None
            self._cached_fingerprint = None

    def snapshot(
        self,
        app_data_dir: Path,
        root_session_id: str | None,
        *,
        extra_reported_senders: set[str] | frozenset[str] | None = None,
        extra_awakened_subagents: set[str] | frozenset[str] | None = None,
        killed_subagents: set[str] | frozenset[str] | None = None,
        stop_before_step: int | None = None,
        force: bool = False,
    ) -> SubagentDiskSummary:
        if not root_session_id or not _NATIVE_ID_RE.fullmatch(root_session_id):
            self.reset()
            return SubagentDiskSummary()
        now = time.monotonic()
        has_hints = bool(extra_reported_senders or extra_awakened_subagents or killed_subagents or stop_before_step is not None)
        if not force and not has_hints and self._cache_ttl > 0:
            with self._lock:
                if self._cached_session_id == root_session_id and (now - self._cached_at) < self._cache_ttl:
                    return self._cached_summary
        hints_sig = (
            frozenset(extra_reported_senders) if extra_reported_senders else (),
            frozenset(extra_awakened_subagents) if extra_awakened_subagents else (),
            frozenset(killed_subagents) if killed_subagents else (),
            stop_before_step,
        )
        with self._scan_lock:
            if not force and not has_hints and self._cache_ttl > 0:
                now = time.monotonic()
                with self._lock:
                    if self._cached_session_id == root_session_id and (now - self._cached_at) < self._cache_ttl:
                        return self._cached_summary
            with self._lock:
                prev_sid = self._cached_session_id
                prev_fp = self._cached_fingerprint
                prev_summary = self._cached_summary
            tracked_cids = tuple(item.conversation_id for item in prev_summary.items) if prev_sid == root_session_id else ()
            disk_fp = _compute_subagent_disk_fingerprint(app_data_dir, root_session_id, tracked_cids)
            if disk_fp is None:
                empty = SubagentDiskSummary()
                with self._lock:
                    self._cached_summary = empty
                    self._cached_at = time.monotonic()
                    self._cached_session_id = root_session_id
                    self._cached_fingerprint = None
                return empty
            full_fp = (root_session_id, disk_fp, hints_sig)
            if prev_sid == root_session_id and prev_fp == full_fp:
                with self._lock:
                    self._cached_at = time.monotonic()
                return prev_summary

            summary = summarize_descendant_subagents_on_disk(
                app_data_dir,
                root_session_id,
                extra_reported_senders=extra_reported_senders,
                extra_awakened_subagents=extra_awakened_subagents,
                killed_subagents=killed_subagents,
                stop_before_step=stop_before_step,
            )
            new_tracked_cids = tuple(item.conversation_id for item in summary.items)
            if new_tracked_cids != tracked_cids:
                disk_fp = _compute_subagent_disk_fingerprint(app_data_dir, root_session_id, new_tracked_cids)
            with self._lock:
                self._cached_summary = summary
                self._cached_at = time.monotonic()
                self._cached_session_id = root_session_id
                self._cached_fingerprint = (root_session_id, disk_fp, hints_sig) if disk_fp is not None else None
            return summary
