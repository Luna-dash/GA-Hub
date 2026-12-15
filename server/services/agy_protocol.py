"""ACP protocol facade, managed profile-path safety, turn outcome watcher, and disk activity tracking.

Sub-modules:
- `agy_acp_models`: version helpers, prompt attachment builder, model catalog & selection
- `agy_acp_tools`: permissions, client file read, edit diffs, ReadRepair, terminal/tool sanitization
- `agy_acp_normalizer`: `SessionUpdateNormalizer` for streaming ACP session/update frames
- `agy_acp_proto`: error classifiers, turn outcome evaluation, protobuf/SQLite/transcript decoders

All public and compatibility symbols are re-exported here so callers and tests
keep a single stable import path.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .agy_approvals import (  # noqa: F401
    ApprovalBroker,
    PERMISSION_MODES,
    PendingApproval,
    RuntimeGrants,
    build_persistent_permission_rule,
    default_permission_mode,
    evaluate_permission,
    is_catastrophic_command,
    is_destructive_command,
    is_safe_readonly_command,
    is_user_input_request,
    parse_subagent_source_id,
    resolve_subagent_label,
    session_mode_for_policy,
    should_skip_permissions,
)
from .agy_profile import AgyProfileError  # noqa: F401
from .agy_acp_models import (  # noqa: F401
    EFFORT_VARIANTS,
    AgyModelSelectionError,
    _AUDIO_EXT_MIMES,
    _AUDIO_MIME_TYPES,
    _IMAGE_EXT_MIMES,
    _IMAGE_MIME_TYPES,
    _MAX_AUDIO_ATTACHMENT_BYTES,
    _MAX_IMAGE_BYTES,
    _MAX_TEXT_ATTACHMENT_BYTES,
    _MAX_TOTAL_ATTACHMENT_BYTES,
    _TEXT_EXTENSIONS,
    _TEXT_EXT_MIMES,
    _TEXT_MIME_TYPES,
    _advertised_model_config_values,
    _extract_concrete_efforts_by_family,
    _is_entry_deprecated,
    _match_in_available,
    build_prompt_blocks,
    client_info_for_version,
    extract_enriched_model_catalog_from_setup,
    extract_model_catalog_from_setup,
    find_model_config_option,
    find_thought_level_option,
    is_orchestrator_model_id,
    parse_version,
    resolve_model_target,
    select_effort_call_for_config,
    select_model_and_effort_calls,
    supports_prompt_steering,
)
from .agy_acp_tools import (  # noqa: F401
    ReadRepair,
    _BACKGROUND_TOOL_MARKERS,
    _BG_NO_RUNNING_TASKS_RE,
    _BG_SENDER_RE,
    _BG_TASK_DONE_TEXT_RE,
    _BG_TASK_FINISH_MSG_RE,
    _BG_TASK_ID_ONLY_RE,
    _BG_TASK_RUNNING_STATUS_RE,
    _BG_TASK_START_RE,
    _BG_TASK_STATUS_HEADER_RE,
    _BG_TASK_STILL_RUNNING_PREFIX_RE,
    _BG_TASK_TERMINAL_STATUS_RE,
    _BG_TIMER_DESC_RE,
    _CLIENT_FILE_MAX_BYTES,
    _CLIENT_READ_TITLES,
    _DEFAULT_CRON_WAIT_WINDOW_SECONDS,
    _MAX_SCHEDULE_WAIT_WINDOW_SECONDS,
    _MAX_TERMINAL_FRAME_BYTES,
    _MAX_TERMINAL_OUTPUT_BYTES,
    _MUTATION_KINDS,
    _NATIVE_ID_RE,
    _PRE_EDIT_FILE_LIMIT,
    _READ_FILE_OUTPUT_RE,
    _READ_KINDS,
    _SCHEDULE_WAIT_GRACE_SECONDS,
    _SECURITY_WARNING_META_KEY,
    _SYS_MSG_CONTENT_RE,
    _SYS_MSG_SENDER_ANY_RE,
    _SYS_MSG_SPLIT_RE,
    _TERMINAL_EMIT_INTERVAL,
    _TOOL_TEXT_LIMIT,
    _TOOL_TEXT_TRUNCATED,
    _UNSET,
    _bound_text,
    _decode_terminal_chunk,
    _embedded_terminal_ids,
    _extract_checklist_tool_update,
    _extract_command,
    _extract_cwd,
    _extract_diff_from_content,
    _extract_edit_operations,
    _extract_step_detail,
    _extract_target_path,
    _extract_terminal_exit_code,
    _extract_tool_output_text,
    _extract_update_text,
    _get_edit_pair,
    _has_truncated_text,
    _is_manage_task_tool,
    _is_mcp_tool_call,
    _is_non_background_action_snapshot,
    _is_schedule_tool,
    _is_truthy_arg,
    _is_within_roots,
    _map_tool_status,
    _matches_builtin_tool,
    _norm_path_key,
    _normalize_tool_label,
    _parse_positive_float,
    _resolve_permission_path,
    _security_warning,
    _trailing_incomplete_utf8_start,
    _trim_utf8_tail,
    _unique_start_line,
    _unquote_transcript_arg,
    build_edit_patch,
    build_edit_patch_with_status,
    extract_local_image_path,
    extract_permission_prompt,
    extract_usage_fields,
    handle_read_text_file,
    is_background_outliving_tool,
    make_pre_edit_reader,
    map_acp_mode_to_hub_mode,
    normalize_task_steps,
    normalize_usage_payload,
    read_pre_edit_file,
    sanitize_tool_payload,
)
from .agy_acp_normalizer import (  # noqa: F401
    PROMPT_ACTIVITY_UPDATES,
    SessionUpdateNormalizer,
)
from .agy_acp_proto import (  # noqa: F401
    _API_ERROR_RE,
    _ERROR_STEP_TYPE,
    _GO_DURATION_PART_RE,
    _GO_DURATION_UNITS,
    _INVALID_THINKING_SIGNATURE_RE,
    _LAST_MODEL_TAIL_BYTES,
    _MAX_ERROR_PAYLOAD_BYTES,
    _MAX_PLANNER_STEP_DURATION_SEC,
    _PLANNER_RESPONSE_STEP_TYPE,
    _PROTO_TS_MAX_SEC,
    _PROTO_TS_MIN_SEC,
    _QUOTA_EXHAUSTED_RE,
    _RESET_DELAY_RE,
    _RESET_TIMESTAMP_RE,
    _RETRY_DELAY_RE,
    _STATUS_ERROR_RE,
    _UNSUPPORTED_FUNCTION_MIME_RE,
    _decode_proto_timestamp,
    _extract_gen_metadata_entry,
    _extract_planner_step_duration_ms,
    _extract_step_meta_model_refs,
    _iter_proto_fields,
    _nonneg_int,
    _normalize_utc_iso,
    _parse_reset_seconds,
    _parse_transcript_usage_line,
    _read_db_step_model_map,
    _read_steps_readonly,
    _read_transcript_last_model,
    _read_transcript_step_usages,
    _read_transcript_step_usages_incremental,
    _read_varint,
    classify_poisoned_thread_error,
    evaluate_turn_outcome,
    is_auth_error_text,
    is_rate_limit_error_text,
    parse_reset_seconds,
)

# ---------------------------------------------------------------------------
# Managed profile-path safety, turn-outcome watcher, and detached child work
# (mirrors T3 Code's AntigravityProfilePaths, AntigravityTurnOutcome, AntigravityChildWork)
# ---------------------------------------------------------------------------

_PENDING_REPLY_TAIL_BYTES = 64 * 1024
_TRANSCRIPT_BYTE_CAP = 1024 * 1024
_MAX_STEP_BYTES = 1024 * 1024
_PLANNER_META_PREFIX_BYTES = 4096
_MAX_MESSAGE_FILES = 500
_MAX_DETACHED_CHILDREN = 256
_MAX_DESCENDANT_CONVERSATIONS = 256
_HIGH_PRIORITY_MESSAGE = "MESSAGE_PRIORITY_HIGH"
_LOW_PRIORITY_MESSAGE = "MESSAGE_PRIORITY_LOW"

def _resolve_managed_path(
    app_data_dir: Path,
    segments: tuple[str, ...],
    kind: Literal["file", "directory"],
) -> tuple[Path, os.stat_result] | None:
    """Prove `app_data_dir / segments` exists with the expected type and no symlinks/junctions."""
    try:
        root_st = app_data_dir.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return None
    cur = app_data_dir
    st: os.stat_result | None = None
    for idx, seg in enumerate(segments):
        if not seg or "/" in seg or "\\" in seg or seg in (".", ".."):
            return None
        cur = cur / seg
        try:
            st = cur.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
        expect_file = kind == "file" and idx == len(segments) - 1
        if expect_file and not stat.S_ISREG(st.st_mode):
            return None
        if not expect_file and not stat.S_ISDIR(st.st_mode):
            return None
    if st is None:
        return None
    root_real = os.path.normcase(os.path.realpath(app_data_dir))
    expected_real = os.path.normcase(os.path.join(root_real, *segments))
    if os.path.normcase(os.path.realpath(cur)) != expected_real:
        return None
    return cur, st


_MANAGED_JSON_CACHE_LOCK = threading.Lock()
_MANAGED_JSON_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_MANAGED_JSON_CACHE_MAX = 1024

_TRANSCRIPT_SCAN_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_SCAN_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_TRANSCRIPT_SCAN_CACHE_MAX = 64
_TRANSCRIPT_ANCHOR_BYTES = 64


def _stat_sig(st: os.stat_result) -> tuple[int, int]:
    return (int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))


def _iter_managed_dir_files(
    app_data_dir: Path,
    dir_segs: tuple[str, ...],
    *,
    suffix: str = "",
    exclude_names: set[str] | frozenset[str] = frozenset(),
    sort: bool = False,
    sort_by: Literal["name", "mtime_desc"] = "name",
    priority_names: set[str] | frozenset[str] = frozenset(),
    limit: int | None = None,
    strict: bool = False,
) -> list[tuple[str, Path, os.stat_result]] | None:
    """List verified regular (non-symlink) files directly under managed directory `dir_segs`.

    Validates the parent directory chain once with `_resolve_managed_path`, then uses
    `os.scandir` + `follow_symlinks=False` to avoid per-file `realpath` syscalls.
    When `strict=True`, any symlink / non-regular matching entry fails closed (`None`).
    """
    resolved = _resolve_managed_path(app_data_dir, dir_segs, "directory")
    if resolved is None:
        return None
    dir_path, _ = resolved
    rows: list[tuple[str, Path, os.stat_result]] = []
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                name = entry.name
                if suffix and not name.endswith(suffix):
                    continue
                if name in exclude_names or not name or "/" in name or "\\" in name or name in (".", ".."):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    if strict:
                        return None
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    if strict:
                        return None
                    continue
                rows.append((name, Path(entry.path), st))
    except OSError:
        return None
    if sort:
        if sort_by == "mtime_desc":
            if priority_names:
                rows.sort(key=lambda r: (0 if r[0] in priority_names else 1, -_stat_sig(r[2])[1], r[0]))
            else:
                rows.sort(key=lambda r: (-_stat_sig(r[2])[1], r[0]))
        elif priority_names:
            rows.sort(key=lambda r: (0 if r[0] in priority_names else 1, r[0]))
        else:
            rows.sort(key=lambda r: r[0])
    if limit is not None and len(rows) > limit:
        rows = rows[:limit]
    return rows


def _read_cached_managed_json(path: Path, st: os.stat_result) -> tuple[bool, dict[str, Any] | None]:
    """Read and parse a managed JSON dict with `(size, mtime_ns)` memoization.

    Returns `(ok, data)`: `ok=False` on oversize/IO/parse error; `ok=True, data=None` if valid non-dict JSON.
    """
    if st.st_size > _MAX_STEP_BYTES:
        return False, None
    key = str(path)
    sig = _stat_sig(st)
    with _MANAGED_JSON_CACHE_LOCK:
        hit = _MANAGED_JSON_CACHE.get(key)
        if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
            return True, hit[2]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False, None
    if not isinstance(data, dict):
        return True, None
    with _MANAGED_JSON_CACHE_LOCK:
        if len(_MANAGED_JSON_CACHE) >= _MANAGED_JSON_CACHE_MAX:
            _MANAGED_JSON_CACHE.clear()
        _MANAGED_JSON_CACHE[key] = (sig[0], sig[1], data)
    return True, data


def _scan_transcript_subagent_state(
    t_path: Path,
    t_st: os.stat_result,
    session_id: str,
) -> tuple[int, int | None, frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
    """Incrementally extract subagent lifecycle markers from a managed `transcript.jsonl`."""
    size, mtime_ns = _stat_sig(t_st)
    if size <= 0:
        return mtime_ns, None, frozenset(), frozenset(), frozenset(), frozenset()

    cache_key = (str(t_path), session_id)
    with _TRANSCRIPT_SCAN_CACHE_LOCK:
        cached = _TRANSCRIPT_SCAN_CACHE.get(cache_key)
        if cached is not None and cached["size"] == size and cached["mtime_ns"] == mtime_ns:
            return (
                mtime_ns,
                cached["stop_step"],
                cached["reported"],
                cached["awakened"],
                cached["revived"],
                cached["killed"],
            )
        prev = dict(cached) if cached is not None else None

    # Try O(delta) incremental read when the file grew cleanly from the last anchor.
    if (
        prev is not None
        and prev["size"] > 0
        and size > prev["size"]
        and (size - prev["size"]) <= _TRANSCRIPT_BYTE_CAP
    ):
        anchor: bytes = prev["anchor"]
        anchor_start = max(0, prev["size"] - len(anchor))
        try:
            with t_path.open("rb") as fh:
                fh.seek(anchor_start)
                buf = fh.read(len(anchor) + (size - prev["size"]))
            if len(buf) >= len(anchor) and buf[: len(anchor)] == anchor:
                delta = buf[len(anchor) :]
                combined = prev["partial"] + delta
                lines = combined.splitlines(keepends=True)
                if lines and not lines[-1].endswith((b"\n", b"\r")):
                    next_partial = lines.pop()
                else:
                    next_partial = b""
                stop_step = prev["stop_step"]
                reported = set(prev["reported"])
                awakened = set(prev["awakened"])
                revived = set(prev["revived"])
                killed = set(prev["killed"])
                for raw_line in lines:
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stop_step, _ = _apply_subagent_transcript_step(
                        obj,
                        session_id,
                        reported=reported,
                        turn_reported=None,
                        awakened=awakened,
                        revived=revived,
                        killed=killed,
                        stop_step=stop_step,
                    )
                next_anchor = buf[-_TRANSCRIPT_ANCHOR_BYTES:]
                entry = {
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "anchor": next_anchor,
                    "partial": next_partial,
                    "stop_step": stop_step,
                    "reported": frozenset(reported),
                    "awakened": frozenset(awakened),
                    "revived": frozenset(revived),
                    "killed": frozenset(killed),
                }
                with _TRANSCRIPT_SCAN_CACHE_LOCK:
                    if len(_TRANSCRIPT_SCAN_CACHE) >= _TRANSCRIPT_SCAN_CACHE_MAX:
                        _TRANSCRIPT_SCAN_CACHE.clear()
                    _TRANSCRIPT_SCAN_CACHE[cache_key] = entry
                return (
                    mtime_ns,
                    entry["stop_step"],
                    entry["reported"],
                    entry["awakened"],
                    entry["revived"],
                    entry["killed"],
                )
        except OSError:
            pass

    # Full bounded tail scan (first visit, truncation, in-place rewrite, or large jump).
    read_start = max(0, size - _TRANSCRIPT_BYTE_CAP)
    stop_step = None
    reported: set[str] = set()
    awakened: set[str] = set()
    revived: set[str] = set()
    killed: set[str] = set()
    next_anchor = b""
    next_partial = b""
    try:
        with t_path.open("rb") as fh:
            if read_start > 0:
                fh.seek(read_start)
            chunk = fh.read(_TRANSCRIPT_BYTE_CAP)
        next_anchor = chunk[-_TRANSCRIPT_ANCHOR_BYTES:]
        lines = chunk.splitlines(keepends=True)
        if read_start > 0 and lines:
            lines = lines[1:]
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            next_partial = lines.pop()
        for raw_line in lines:
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            stop_step, _ = _apply_subagent_transcript_step(
                obj,
                session_id,
                reported=reported,
                turn_reported=None,
                awakened=awakened,
                revived=revived,
                killed=killed,
                stop_step=stop_step,
            )
        # Also inspect trailing unterminated JSON line if valid (preserves exact behavior on non-newline-terminated files).
        if next_partial:
            text = next_partial.decode("utf-8", errors="replace").strip()
            if text:
                try:
                    obj = json.loads(text)
                except ValueError:
                    obj = None
                if isinstance(obj, dict):
                    stop_step, _ = _apply_subagent_transcript_step(
                        obj,
                        session_id,
                        reported=reported,
                        turn_reported=None,
                        awakened=awakened,
                        revived=revived,
                        killed=killed,
                        stop_step=stop_step,
                    )
                    next_partial = b""
    except OSError:
        return mtime_ns, None, frozenset(), frozenset(), frozenset(), frozenset()

    entry = {
        "size": read_start + len(chunk),
        "mtime_ns": mtime_ns,
        "anchor": next_anchor,
        "partial": next_partial,
        "stop_step": stop_step,
        "reported": frozenset(reported),
        "awakened": frozenset(awakened),
        "revived": frozenset(revived),
        "killed": frozenset(killed),
    }
    with _TRANSCRIPT_SCAN_CACHE_LOCK:
        if len(_TRANSCRIPT_SCAN_CACHE) >= _TRANSCRIPT_SCAN_CACHE_MAX:
            _TRANSCRIPT_SCAN_CACHE.clear()
        _TRANSCRIPT_SCAN_CACHE[cache_key] = entry
    return (
        mtime_ns,
        entry["stop_step"],
        entry["reported"],
        entry["awakened"],
        entry["revived"],
        entry["killed"],
    )



def _discover_subagent_json_children(app_data_dir: Path, parent_id: str) -> list[str]:
    if not _NATIVE_ID_RE.fullmatch(parent_id):
        return []
    sub_dir = ("brain", parent_id, ".system_generated", "subagents")
    try:
        os.lstat(app_data_dir.joinpath(*sub_dir))
    except OSError:
        return []
    rows = _iter_managed_dir_files(app_data_dir, sub_dir, suffix=".json", sort=True)
    if not rows:
        return []
    matched = [
        (name[:-5], path, st)
        for name, path, st in rows
        if _NATIVE_ID_RE.fullmatch(name[:-5]) and name[:-5] != parent_id
    ]
    if not matched or len(matched) > _MAX_DETACHED_CHILDREN:
        return []
    valid: list[str] = []
    for child_id, sub_path, sub_st in matched:
        if sub_st.st_size > _MAX_STEP_BYTES:
            continue
        ok, record = _read_cached_managed_json(sub_path, sub_st)
        if not ok:
            valid.append(child_id)
            continue
        if isinstance(record, dict):
            rec_cid = record.get("conversationId")
            if rec_cid is not None and rec_cid != child_id:
                continue
        valid.append(child_id)
    return valid


def discover_descendant_conversations(
    app_data_dir: Path,
    root_session_id: str,
    *,
    max_descendants: int = _MAX_DESCENDANT_CONVERSATIONS,
) -> list[str]:
    """Discover descendant conversation IDs rooted at `root_session_id` via summaries DB + subagent JSONs."""
    if max_descendants <= 0 or not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    children_by_parent: dict[str, list[str]] = {}
    resolved = _resolve_managed_path(app_data_dir, ("conversation_summaries.db",), "file")
    if resolved is not None:
        db_path, _ = resolved
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        except (OSError, sqlite3.Error):
            conn = None
        if conn is not None:
            try:
                conn.execute("PRAGMA busy_timeout = 100")
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'conversation_summaries'"
                ).fetchone()
                if has_table is not None:
                    cols = {
                        row[1]
                        for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                        if len(row) > 1
                    }
                    if "conversation_id" in cols and "parent_conversation_id" in cols:
                        rows = conn.execute(
                            "SELECT conversation_id, parent_conversation_id FROM conversation_summaries"
                        ).fetchall()
                        for row in rows:
                            if len(row) < 2:
                                continue
                            cid = str(row[0] or "").strip()
                            pid = str(row[1] or "").strip()
                            if (
                                not cid
                                or not pid
                                or cid == pid
                                or not _NATIVE_ID_RE.fullmatch(cid)
                                or not _NATIVE_ID_RE.fullmatch(pid)
                            ):
                                continue
                            children_by_parent.setdefault(pid, []).append(cid)
            except sqlite3.Error:
                pass
            finally:
                conn.close()

    descendants: list[str] = []
    seen: set[str] = {root_session_id}
    queue: list[str] = [root_session_id]
    q_idx = 0
    while q_idx < len(queue) and len(descendants) < max_descendants:
        cur = queue[q_idx]
        q_idx += 1
        candidates = set(children_by_parent.get(cur, ()))
        candidates.update(_discover_subagent_json_children(app_data_dir, cur))
        for child_id in sorted(candidates):
            if child_id in seen:
                continue
            seen.add(child_id)
            descendants.append(child_id)
            queue.append(child_id)
            if len(descendants) >= max_descendants:
                break
    return descendants


class PromptOutcomeWatcher:
    """Ports T3 Code's `watchAntigravityPromptOutcome` against `<app_data_dir>/conversations/<sid>.db`."""

    def __init__(self, app_data_dir: Path, session_id: str) -> None:
        self.app_data_dir = app_data_dir
        self.session_id = session_id
        self._untrusted = False
        self._identity: tuple[int, int] | None = None
        self._start_index: int = -1
        self._turn_start_index: int = -1
        self._turn_transcript_offset: int = 0
        self._turn_descendant_offsets: dict[str, int] = {}
        self._consumed_step_index: int = -1
        self._consumed_transcript_offset: int = 0
        self._consumed_descendant_offsets: dict[str, int] = {}
        self._transcript_cache: dict[str, dict[str, Any]] = {}
        self._known_descendants: set[str] = set()
        self._descendant_lookback_model: dict[str, str] = {}
        self._metrics_cache: tuple[tuple[int, int, int, int, int, int], tuple[int, int]] | None = None
        self._step_model_meta_cache: dict[str, tuple[tuple[int, int, int, int, int, int, tuple[int, ...]], dict[int, dict[str, Any]]]] = {}

    def prepare(self, *, reset_turn: bool = True) -> None:
        self._untrusted = False
        self._identity = None
        self._start_index = -1
        if reset_turn:
            self._turn_start_index = -1
            self._turn_transcript_offset = 0
            self._turn_descendant_offsets = {}
            self._consumed_step_index = -1
            self._consumed_transcript_offset = 0
            self._consumed_descendant_offsets = {}
            self._transcript_cache.clear()
            self._known_descendants.clear()
            self._descendant_lookback_model.clear()
            self._metrics_cache = None
            self._step_model_meta_cache.clear()
        if not _NATIVE_ID_RE.fullmatch(self.session_id):
            self._untrusted = True
            return
        if reset_turn:
            t_resolved = _resolve_managed_path(
                self.app_data_dir,
                ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if t_resolved is not None:
                self._turn_transcript_offset = int(t_resolved[1].st_size)
                self._consumed_transcript_offset = self._turn_transcript_offset
            for cid in discover_descendant_conversations(self.app_data_dir, self.session_id):
                c_resolved = _resolve_managed_path(
                    self.app_data_dir,
                    ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                    "file",
                )
                off = int(c_resolved[1].st_size) if c_resolved is not None else 0
                self._turn_descendant_offsets[cid] = off
                self._consumed_descendant_offsets[cid] = off
        if _resolve_managed_path(self.app_data_dir, ("conversations",), "directory") is None:
            return
        seg = ("conversations", f"{self.session_id}.db")
        resolved = _resolve_managed_path(self.app_data_dir, seg, "file")
        if resolved is None:
            # Fail closed if a symlink/foreign entry sits at the DB path.
            try:
                (self.app_data_dir / seg[0] / seg[1]).lstat()
                self._untrusted = True
            except OSError:
                pass
            return
        db_path, st = resolved
        self._identity = (st.st_dev, st.st_ino)
        idx = _read_steps_readonly(db_path, lambda conn: conn.execute("SELECT max(idx) FROM steps").fetchone())
        if isinstance(idx, tuple) and isinstance(idx[0], int):
            self._start_index = idx[0]
            if reset_turn:
                self._turn_start_index = idx[0]
                self._consumed_step_index = idx[0]

    def export_cursor(self) -> dict[str, Any]:
        """Serialize incremental turn start cursors so orphaned runs can recover usage after restart."""
        return {
            "conversation_id": self.session_id,
            "turn_start_index": self._turn_start_index,
            "transcript_offset": self._turn_transcript_offset,
            "descendant_offsets": dict(self._turn_descendant_offsets),
        }

    def export_handoff_cursor(self) -> dict[str, Any]:
        """Serialize advanced high-water cursors for continuation turns so previous-turn usage is never double-billed."""
        next_step_index = max(self._turn_start_index, self._start_index, self._consumed_step_index)
        if not self._untrusted and _NATIVE_ID_RE.fullmatch(self.session_id):
            db_res = _resolve_managed_path(self.app_data_dir, ("conversations", f"{self.session_id}.db"), "file")
            if db_res is not None:
                idx = _read_steps_readonly(db_res[0], lambda conn: conn.execute("SELECT max(idx) FROM steps").fetchone())
                if isinstance(idx, tuple) and isinstance(idx[0], int) and idx[0] > next_step_index:
                    next_step_index = idx[0]

        next_transcript_offset = max(self._turn_transcript_offset, self._consumed_transcript_offset)
        if self.session_id in self._transcript_cache:
            cached_off = self._transcript_cache[self.session_id].get("consumed_offset")
            if isinstance(cached_off, int) and cached_off > next_transcript_offset:
                next_transcript_offset = cached_off
        elif not self._untrusted and _NATIVE_ID_RE.fullmatch(self.session_id):
            t_res = _resolve_managed_path(
                self.app_data_dir,
                ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if t_res is not None and int(t_res[1].st_size) > next_transcript_offset:
                next_transcript_offset = int(t_res[1].st_size)

        descendant_offsets = dict(self._turn_descendant_offsets)
        for cid, off in self._consumed_descendant_offsets.items():
            if off > descendant_offsets.get(cid, 0):
                descendant_offsets[cid] = off
        all_descendants = set(descendant_offsets.keys()) | set(self._known_descendants)
        if not self._untrusted and _NATIVE_ID_RE.fullmatch(self.session_id):
            all_descendants.update(discover_descendant_conversations(self.app_data_dir, self.session_id))
        for cid in sorted(all_descendants):
            if cid in self._transcript_cache:
                cached_off = self._transcript_cache[cid].get("consumed_offset")
                if isinstance(cached_off, int) and cached_off >= descendant_offsets.get(cid, 0):
                    descendant_offsets[cid] = cached_off
            elif cid not in descendant_offsets:
                c_res = _resolve_managed_path(
                    self.app_data_dir,
                    ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                    "file",
                )
                descendant_offsets[cid] = int(c_res[1].st_size) if c_res is not None else 0

        return {
            "conversation_id": self.session_id,
            "turn_start_index": next_step_index,
            "transcript_offset": next_transcript_offset,
            "descendant_offsets": descendant_offsets,
        }

    @classmethod
    def from_cursor(cls, app_data_dir: Path, cursor: dict[str, Any]) -> "PromptOutcomeWatcher | None":
        """Reconstruct a watcher from a persisted cursor dict, failing closed on invalid inputs."""
        if not isinstance(cursor, dict):
            return None
        cid = str(cursor.get("conversation_id") or "").strip()
        if not cid or not _NATIVE_ID_RE.fullmatch(cid):
            return None
        watcher = cls(app_data_dir, cid)
        watcher._untrusted = False
        watcher._identity = None

        raw_start_idx = cursor.get("turn_start_index")
        start_idx = (
            raw_start_idx
            if isinstance(raw_start_idx, int) and not isinstance(raw_start_idx, bool)
            else -1
        )
        raw_transcript_off = cursor.get("transcript_offset")
        transcript_off = (
            raw_transcript_off
            if isinstance(raw_transcript_off, int) and not isinstance(raw_transcript_off, bool) and raw_transcript_off >= 0
            else 0
        )
        cleaned_descendants: dict[str, int] = {}
        raw_descendants = cursor.get("descendant_offsets")
        if isinstance(raw_descendants, dict):
            for k, v in raw_descendants.items():
                if (
                    isinstance(k, str)
                    and _NATIVE_ID_RE.fullmatch(k)
                    and isinstance(v, int)
                    and not isinstance(v, bool)
                    and v >= 0
                ):
                    cleaned_descendants[k] = v

        watcher._start_index = start_idx
        watcher._turn_start_index = start_idx
        watcher._turn_transcript_offset = transcript_off
        watcher._turn_descendant_offsets = cleaned_descendants
        watcher._consumed_step_index = start_idx
        watcher._consumed_transcript_offset = transcript_off
        watcher._consumed_descendant_offsets = dict(cleaned_descendants)
        return watcher

    def check(self, prompt_result: dict[str, Any] | None) -> dict[str, Any] | None:
        stop_reason = prompt_result.get("stopReason") if isinstance(prompt_result, dict) else None
        if not isinstance(stop_reason, str):
            stop_reason = None
        if self._untrusted:
            return evaluate_turn_outcome(stop_reason, None, None, False)

        seg = ("conversations", f"{self.session_id}.db")
        after = _resolve_managed_path(self.app_data_dir, seg, "file")
        step_type: int | None = None
        payload: bytes | None = None
        reached_model = False
        if after is not None:
            after_path, after_st = after
            same_file = self._identity is None or (after_st.st_dev, after_st.st_ino) == self._identity
            if same_file:
                start_idx = self._start_index

                def _query(conn: sqlite3.Connection) -> tuple[int | None, bytes | None, bool]:
                    row = conn.execute(
                        "SELECT step_type, substr(step_payload, 1, ?) FROM steps WHERE idx > ? ORDER BY idx DESC LIMIT 1",
                        (_MAX_ERROR_PAYLOAD_BYTES, start_idx),
                    ).fetchone()
                    if not row or not isinstance(row[0], int):
                        return None, None, False
                    reached = (
                        conn.execute(
                            "SELECT 1 FROM steps WHERE idx > ? AND step_type = ? LIMIT 1",
                            (start_idx, _PLANNER_RESPONSE_STEP_TYPE),
                        ).fetchone()
                        is not None
                    )
                    raw_payload = bytes(row[1]) if isinstance(row[1], (bytes, bytearray, memoryview)) else (
                        row[1].encode("utf-8", errors="replace") if isinstance(row[1], str) else None
                    )
                    return row[0], raw_payload, reached

                res = _read_steps_readonly(after_path, _query)
                if isinstance(res, tuple):
                    step_type, payload, reached_model = res

        return evaluate_turn_outcome(stop_reason, step_type, payload, reached_model)

    def turn_model_metrics(self) -> tuple[int, int]:
        """Return `(model_calls, generation_ms)` for planner steps recorded during this turn."""
        if self._untrusted:
            return 0, 0
        seg = ("conversations", f"{self.session_id}.db")
        resolved = _resolve_managed_path(self.app_data_dir, seg, "file")
        if resolved is None:
            return 0, 0
        db_path, st = resolved
        if self._identity is not None and (st.st_dev, st.st_ino) != self._identity:
            return 0, 0
        wal_res = _resolve_managed_path(self.app_data_dir, ("conversations", f"{self.session_id}.db-wal"), "file")
        sig = (
            st.st_dev,
            st.st_ino,
            int(st.st_mtime_ns),
            int(st.st_size),
            int(wal_res[1].st_mtime_ns) if wal_res is not None else 0,
            int(wal_res[1].st_size) if wal_res is not None else 0,
        )
        if self._metrics_cache is not None and self._metrics_cache[0] == sig:
            return self._metrics_cache[1]
        start_idx = self._turn_start_index

        def _query(conn: sqlite3.Connection) -> tuple[int, int]:
            rows = conn.execute(
                "SELECT idx, substr(step_payload, 1, ?), length(step_payload) "
                "FROM steps WHERE idx > ? AND step_type = ? ORDER BY idx",
                (_PLANNER_META_PREFIX_BYTES, start_idx, _PLANNER_RESPONSE_STEP_TYPE),
            ).fetchall()
            model_calls = len(rows)
            if model_calls == 0:
                return 0, 0
            total_ms = 0
            timed_calls = 0
            for idx, prefix, full_len in rows:
                raw = (
                    bytes(prefix)
                    if isinstance(prefix, (bytes, bytearray, memoryview))
                    else (prefix.encode("utf-8", errors="replace") if isinstance(prefix, str) else b"")
                )
                dur_ms = _extract_planner_step_duration_ms(raw)
                if (
                    dur_ms is None
                    and isinstance(full_len, int)
                    and _PLANNER_META_PREFIX_BYTES < full_len <= _MAX_STEP_BYTES
                ):
                    full_row = conn.execute("SELECT step_payload FROM steps WHERE idx = ?", (idx,)).fetchone()
                    if full_row and isinstance(full_row[0], (bytes, bytearray, memoryview)):
                        dur_ms = _extract_planner_step_duration_ms(bytes(full_row[0]))
                if dur_ms is not None:
                    total_ms += dur_ms
                    timed_calls += 1
            return model_calls, total_ms if timed_calls == model_calls else 0

        res = _read_steps_readonly(db_path, _query)
        if isinstance(res, tuple):
            self._metrics_cache = (sig, res)
            return res
        return 0, 0

    def model_call_count(self) -> int:
        """Count planner/model generation steps recorded in local `steps` during this turn."""
        return self.turn_model_metrics()[0]

    def _enrich_steps_from_db(self, cid: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._untrusted or not steps or not _NATIVE_ID_RE.fullmatch(cid):
            return steps
        indices = tuple(
            sorted({
                int(s["step_index"])
                for s in steps
                if isinstance(s, dict) and isinstance(s.get("step_index"), int) and not isinstance(s.get("step_index"), bool)
            })
        )
        if not indices:
            return steps
        resolved = _resolve_managed_path(self.app_data_dir, ("conversations", f"{cid}.db"), "file")
        if resolved is None:
            return steps
        db_path, st = resolved
        if cid == self.session_id and self._identity is not None and (st.st_dev, st.st_ino) != self._identity:
            return steps
        wal_res = _resolve_managed_path(self.app_data_dir, ("conversations", f"{cid}.db-wal"), "file")
        sig = (
            st.st_dev,
            st.st_ino,
            int(st.st_mtime_ns),
            int(st.st_size),
            int(wal_res[1].st_mtime_ns) if wal_res is not None else 0,
            int(wal_res[1].st_size) if wal_res is not None else 0,
            indices,
        )
        cached = self._step_model_meta_cache.get(cid)
        if cached is not None and cached[0] == sig:
            meta_map = cached[1]
        else:
            meta_map = _read_db_step_model_map(db_path, list(indices))
            self._step_model_meta_cache[cid] = (sig, meta_map)
        if not meta_map:
            return steps
        for step in steps:
            if not isinstance(step, dict):
                continue
            sidx = step.get("step_index")
            info = meta_map.get(sidx) if isinstance(sidx, int) else None
            if not info:
                continue
            if info.get("model_enum"):
                step["model_enum"] = info["model_enum"]
            if info.get("gen_model"):
                step["gen_model"] = info["gen_model"]
            if not step.get("model"):
                step["model"] = str(info.get("gen_model") or info.get("model_enum") or "").strip()
        return steps

    def turn_step_usages(self) -> list[dict[str, Any]]:
        """Read incremental PLANNER_RESPONSE and CHECKPOINT usage steps from transcript.jsonl for this turn."""
        if self._untrusted or not _NATIVE_ID_RE.fullmatch(self.session_id):
            return []
        seg = ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl")
        resolved = _resolve_managed_path(self.app_data_dir, seg, "file")
        if resolved is None:
            return []
        path, st = resolved
        steps, cache_entry = _read_transcript_step_usages_incremental(
            path,
            st,
            self._turn_transcript_offset,
            self._transcript_cache.get(self.session_id),
        )
        self._transcript_cache[self.session_id] = cache_entry
        consumed = cache_entry.get("consumed_offset")
        if isinstance(consumed, int) and consumed > self._consumed_transcript_offset:
            self._consumed_transcript_offset = consumed
        return self._enrich_steps_from_db(self.session_id, steps)

    def turn_subagent_step_usages(self) -> list[dict[str, Any]]:
        """Read incremental usage steps from all descendant conversations spawned/used during this turn."""
        if self._untrusted or not _NATIVE_ID_RE.fullmatch(self.session_id):
            return []
        for cid in discover_descendant_conversations(self.app_data_dir, self.session_id):
            if len(self._known_descendants) >= _MAX_DESCENDANT_CONVERSATIONS:
                break
            self._known_descendants.add(cid)
        collected: list[dict[str, Any]] = []
        for cid in sorted(self._known_descendants):
            resolved = _resolve_managed_path(
                self.app_data_dir,
                ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if resolved is None:
                continue
            path, st = resolved
            raw_start = self._turn_descendant_offsets.get(cid, 0)
            start_offset = raw_start if 0 <= raw_start <= st.st_size else 0
            steps, cache_entry = _read_transcript_step_usages_incremental(
                path,
                st,
                start_offset,
                self._transcript_cache.get(cid),
            )
            self._transcript_cache[cid] = cache_entry
            consumed = cache_entry.get("consumed_offset")
            if isinstance(consumed, int) and consumed >= self._consumed_descendant_offsets.get(cid, 0):
                self._consumed_descendant_offsets[cid] = consumed
            if not steps:
                continue
            steps = self._enrich_steps_from_db(cid, steps)
            prev_model = ""
            looked_back = False
            for step in steps:
                if step["model"]:
                    prev_model = step["model"]
                else:
                    if not prev_model and not looked_back and start_offset > 0:
                        looked_back = True
                        if cid not in self._descendant_lookback_model:
                            self._descendant_lookback_model[cid] = _read_transcript_last_model(path, st, start_offset)
                        prev_model = self._descendant_lookback_model[cid]
                    if prev_model:
                        step["model"] = prev_model
                step["role"] = "subagent"
                step["conversation_id"] = cid
            collected.extend(steps)
        return collected


def _read_inbox_messages(app_data_dir: Path, conversation_id: str) -> list[dict[str, Any]] | None:
    if not _NATIVE_ID_RE.fullmatch(conversation_id):
        return None
    directory = ("brain", conversation_id, ".system_generated", "messages")
    try:
        os.lstat(app_data_dir.joinpath(*directory))
    except OSError:
        return []
    rows = _iter_managed_dir_files(
        app_data_dir,
        directory,
        suffix=".json",
        exclude_names={"read.json"},
        strict=True,
    )
    if rows is None:
        return None
    if len(rows) > _MAX_MESSAGE_FILES:
        return None
    out: list[dict[str, Any]] = []
    for _, msg_path, msg_st in rows:
        ok, data = _read_cached_managed_json(msg_path, msg_st)
        if not ok:
            return None
        if isinstance(data, dict):
            out.append(data)
    return out


def _is_wake_system_message(step: dict[str, Any]) -> bool:
    """Return True when a transcript `SYSTEM_MESSAGE` represents a real wake/reply signal."""
    if not isinstance(step, dict) or step.get("type") != "SYSTEM_MESSAGE":
        return False
    if str(step.get("source") or "").strip().upper() == "SYSTEM_SDK":
        return False
    content = step.get("content")
    if content is None:
        return True
    if not isinstance(content, str):
        return False
    if f"priority={_LOW_PRIORITY_MESSAGE}" in content or _SERVER_RESTART_STOPPED_MARKER in content:
        return False
    if f"priority={_HIGH_PRIORITY_MESSAGE}" in content:
        return True
    if "Reminder:" in content or "periodic system reminder" in content.lower():
        return False
    return bool(
        "[Message]" in content
        or "sender=" in content
        or "timer has expired" in content.lower()
        or _BG_TASK_FINISH_MSG_RE.search(content)
    )


def has_pending_reply_on_disk(app_data_dir: Path, session_id: str) -> bool:
    """Mirror `readAntigravityPendingReply`: unread high-priority inbox wake or trailing SYSTEM_MESSAGE."""
    if not _NATIVE_ID_RE.fullmatch(session_id):
        return False

    msg_dir = ("brain", session_id, ".system_generated", "messages")
    inbox = _resolve_managed_path(app_data_dir, msg_dir, "directory")
    if inbox is not None:
        inbox_path, _ = inbox
        try:
            entries = os.listdir(inbox_path)
        except OSError:
            entries = []
        msg_names = [e for e in entries if e.endswith(".json") and e != "read.json"]
        if 0 < len(msg_names) <= _MAX_MESSAGE_FILES:
            read_receipts: dict[str, bool] = {}
            if "read.json" in entries:
                rf = _resolve_managed_path(app_data_dir, (*msg_dir, "read.json"), "file")
                if rf is not None and rf[1].st_size <= _MAX_STEP_BYTES:
                    try:
                        parsed_rcpts = json.loads(rf[0].read_text(encoding="utf-8"))
                        if isinstance(parsed_rcpts, dict):
                            read_receipts = {str(k): bool(v) for k, v in parsed_rcpts.items()}
                    except (OSError, UnicodeDecodeError, ValueError):
                        read_receipts = {}
            for name in msg_names:
                file_id = name[:-5]
                if read_receipts.get(file_id) is True:
                    continue
                mf = _resolve_managed_path(app_data_dir, (*msg_dir, name), "file")
                if mf is None or mf[1].st_size > _MAX_STEP_BYTES:
                    continue
                try:
                    msg = json.loads(mf[0].read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                if isinstance(mid, str) and read_receipts.get(mid) is True:
                    continue
                if msg.get("priority") == _HIGH_PRIORITY_MESSAGE:
                    return True

    transcript = _resolve_managed_path(
        app_data_dir,
        ("brain", session_id, ".system_generated", "logs", "transcript.jsonl"),
        "file",
    )
    if transcript is None or transcript[1].st_size == 0:
        return False
    t_path, t_st = transcript
    try:
        with open(t_path, "rb") as fp:
            for byte_cap in (_PENDING_REPLY_TAIL_BYTES, _TRANSCRIPT_BYTE_CAP):
                start = max(0, t_st.st_size - byte_cap)
                fp.seek(start)
                raw = fp.read(t_st.st_size - start).rstrip(b"\r\n")
                if not raw:
                    if start == 0:
                        return False
                    continue
                nl = raw.rfind(b"\n")
                if nl == -1 and start > 0:
                    continue
                line = raw[nl + 1 :].decode("utf-8", errors="replace")
                try:
                    step = json.loads(line)
                except ValueError:
                    return False
                return _is_wake_system_message(step)
    except OSError:
        return False
    return False


def _iter_live_subagent_records(
    app_data_dir: Path,
    root_session_id: str,
    killed_set: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, dict[str, Any]]]:
    """Load non-terminal subagent metadata records for `root_session_id`."""
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    sub_dir = ("brain", root_session_id, ".system_generated", "subagents")
    # Fast single-syscall short-circuit when this session has never spawned subagents.
    try:
        os.lstat(app_data_dir.joinpath(*sub_dir))
    except OSError:
        return []
    rows = _iter_managed_dir_files(app_data_dir, sub_dir, suffix=".json")
    if not rows:
        return []
    matched = [
        (name[:-5], path, st)
        for name, path, st in rows
        if _NATIVE_ID_RE.fullmatch(name[:-5])
    ]
    if not matched or len(matched) > _MAX_DETACHED_CHILDREN:
        return []
    records: list[tuple[str, dict[str, Any]]] = []
    for child_id, sub_path, sub_st in matched:
        if child_id in killed_set:
            continue
        ok, record = _read_cached_managed_json(sub_path, sub_st)
        if not ok or not isinstance(record, dict):
            continue
        rec_cid = record.get("conversationId")
        if rec_cid is not None and rec_cid != child_id:
            continue
        state = record.get("state")
        if state is not None and state not in ("", "SUBAGENT_STATE_ALIVE", "SUBAGENT_STATE_RUNNING"):
            continue
        records.append((child_id, record))
    return records


def read_detached_children_at_work(
    app_data_dir: Path,
    root_session_id: str,
    tool_call_ids: set[str] | list[str] | tuple[str, ...],
    *,
    extra_reported_senders: set[str] | frozenset[str] | None = None,
    killed_subagents: set[str] | frozenset[str] | None = None,
    stop_before_step: int | None = None,
) -> list[str]:
    """Mirror `readAntigravityChildrenAtWork`: return subagent call IDs with live unreported children."""
    if not tool_call_ids or not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    target_ids = set(tool_call_ids)
    killed_set = set(killed_subagents) if killed_subagents else set()
    live_records = _iter_live_subagent_records(app_data_dir, root_session_id, killed_set)
    if not live_records:
        return []
    parent_inbox = _read_inbox_messages(app_data_dir, root_session_id)
    if parent_inbox is None:
        return []
    reported_senders = {str(m.get("sender")) for m in parent_inbox if isinstance(m.get("sender"), str)}
    for m in parent_inbox:
        m_text = str(m.get("content") or m.get("message") or "")
        for idle_cid in _extract_idle_without_report_subagents(m_text, root_session_id):
            reported_senders.add(idle_cid)
    if extra_reported_senders:
        reported_senders.update(extra_reported_senders)
    at_work: list[str] = []
    for child_id, record in live_records:
        if child_id in reported_senders:
            continue
        if stop_before_step is not None:
            spawn_step = record.get("spawnStepIndex")
            if not (isinstance(spawn_step, int) and not isinstance(spawn_step, bool) and spawn_step > stop_before_step):
                continue
        child_inbox = _read_inbox_messages(app_data_dir, child_id)
        if not child_inbox:
            continue
        for msg in child_inbox:
            if msg.get("sender") != root_session_id:
                continue
            tool_meta = (msg.get("sourceMetadata") or {}).get("tool") if isinstance(msg.get("sourceMetadata"), dict) else None
            if not isinstance(tool_meta, dict):
                continue
            meta_cid = tool_meta.get("conversationId")
            if meta_cid is not None and meta_cid != root_session_id:
                continue
            call = tool_meta.get("toolCall")
            if isinstance(call, dict) and call.get("name") in ("invoke_subagent", "start_subagent", "run_workflow", "swarm"):
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id in target_ids:
                    at_work.append(call_id)
    return at_work


def read_awakened_subagents_at_work(
    app_data_dir: Path,
    root_session_id: str,
    *,
    send_tool_call_ids: set[str] | list[str] | tuple[str, ...] = (),
    send_recipients: set[str] | frozenset[str] = frozenset(),
    disk_awakened: set[str] | frozenset[str] = frozenset(),
    turn_reported_senders: set[str] | frozenset[str] = frozenset(),
    killed_subagents: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """Return live subagent conversationIds currently awakened by `send_message` and awaiting reply."""
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    if not (send_tool_call_ids or send_recipients or disk_awakened):
        return []
    killed_set = set(killed_subagents) if killed_subagents else set()
    live_records = _iter_live_subagent_records(app_data_dir, root_session_id, killed_set)
    if not live_records:
        return []
    send_tid_set = set(send_tool_call_ids)
    reported_set = set(turn_reported_senders)
    disk_set = set(disk_awakened)
    acp_recip_set = set(send_recipients)
    working: list[str] = []
    for child_id, _ in live_records:
        if child_id in disk_set:
            working.append(child_id)
            continue
        if child_id in reported_set:
            continue
        if child_id in acp_recip_set:
            working.append(child_id)
            continue
        if not send_tid_set:
            continue
        child_inbox = _read_inbox_messages(app_data_dir, child_id)
        if not child_inbox:
            continue
        for msg in child_inbox:
            if msg.get("sender") != root_session_id:
                continue
            tool_meta = (msg.get("sourceMetadata") or {}).get("tool") if isinstance(msg.get("sourceMetadata"), dict) else None
            if not isinstance(tool_meta, dict):
                continue
            meta_cid = tool_meta.get("conversationId")
            if meta_cid is not None and meta_cid != root_session_id:
                continue
            call = tool_meta.get("toolCall")
            if isinstance(call, dict) and call.get("name") == "send_message":
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id in send_tid_set:
                    working.append(child_id)
                    break
    return working


def _apply_subagent_transcript_step(
    obj: dict[str, Any],
    root_session_id: str,
    *,
    reported: set[str],
    turn_reported: set[str] | None,
    awakened: set[str],
    revived: set[str] | None = None,
    killed: set[str],
    stop_step: int | None,
) -> tuple[int | None, bool]:
    """Update subagent tracking sets from one parsed transcript step.

    Returns `(updated_stop_step, is_server_restart_marker)`.
    """
    step_type = obj.get("type")
    raw_step = obj.get("step_index")
    step_idx = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
    content = obj.get("content") or ""
    if step_type == "SYSTEM_MESSAGE" and isinstance(content, str):
        if _SERVER_RESTART_STOPPED_MARKER in content:
            awakened.clear()
            if revived is not None:
                revived.clear()
            next_stop = step_idx if step_idx is not None else (stop_step if stop_step is not None else 0)
            return next_stop, True
        matches = list(_SUBAGENT_SENDER_RE.finditer(content))
        for idx_m, m in enumerate(matches):
            sender = m.group(1)
            seg_start = m.start()
            seg_end = matches[idx_m + 1].start() if (idx_m + 1) < len(matches) else len(content)
            segment = content[seg_start:seg_end]
            if (
                sender != root_session_id
                and sender != "system"
                and _NATIVE_ID_RE.fullmatch(sender)
                and f"{sender}/task-" not in segment
            ):
                reported.add(sender)
                if turn_reported is not None:
                    turn_reported.add(sender)
                awakened.discard(sender)
        for idle_cid in _extract_idle_without_report_subagents(content, root_session_id):
            reported.add(idle_cid)
            if turn_reported is not None:
                turn_reported.add(idle_cid)
            awakened.discard(idle_cid)
        return stop_step, False
    if step_type == "PLANNER_RESPONSE":
        for call in obj.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "").strip().lower()
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            if name == "manage_subagents":
                action = str(_unquote_transcript_arg(args.get("Action") or args.get("action") or "") or "").strip().lower()
                if action == "kill_all":
                    awakened.clear()
                    if revived is not None:
                        revived.clear()
                    stop_step = step_idx if step_idx is not None else (stop_step if stop_step is not None else 0)
                elif action == "kill":
                    raw_cids = _unquote_transcript_arg(args.get("ConversationIds") or args.get("conversationIds"))
                    if isinstance(raw_cids, list):
                        for item in raw_cids:
                            cid_str = str(item or "").strip()
                            if cid_str and _NATIVE_ID_RE.fullmatch(cid_str):
                                killed.add(cid_str)
                                awakened.discard(cid_str)
                                if revived is not None:
                                    revived.discard(cid_str)
            elif name == "send_message":
                recip = str(_unquote_transcript_arg(args.get("Recipient") or args.get("recipient") or "") or "").strip()
                if recip and _NATIVE_ID_RE.fullmatch(recip) and recip != root_session_id:
                    awakened.add(recip)
                    if revived is not None:
                        revived.add(recip)
                    reported.discard(recip)
                    if turn_reported is not None:
                        turn_reported.discard(recip)
    return stop_step, False


_WAITING_USER_STEP_STATUSES = frozenset({
    "WAITING",
    "WAITING_FOR_USER",
    "CORTEX_STEP_STATUS_WAITING",
    "PENDING_APPROVAL",
})
_WAITING_USER_STEP_STATUS_INT = 6


@dataclass(frozen=True)
class SubagentDiskItem:
    conversation_id: str
    role: str = ""
    type_name: str = ""
    state: Literal["working", "standby", "blocked"] = "standby"
    blocked_reason: str | None = None
    last_activity_at: float | None = None
    depth: int = 1
    parent_conversation_id: str | None = None
    latest_activity: str | None = None

    def label(self) -> str:
        return self.role or self.type_name or self.conversation_id[:8]


@dataclass(frozen=True)
class SubagentDiskSummary:
    state: Literal["none", "working", "standby", "blocked"] = "none"
    items: tuple[SubagentDiskItem, ...] = ()

    @property
    def has_live(self) -> bool:
        return bool(self.items)

    @property
    def has_busy(self) -> bool:
        return self.state in ("working", "blocked")

    @property
    def working_count(self) -> int:
        return sum(1 for item in self.items if item.state == "working")

    @property
    def standby_count(self) -> int:
        return sum(1 for item in self.items if item.state == "standby")

    @property
    def blocked_count(self) -> int:
        return sum(1 for item in self.items if item.state == "blocked")


def _extract_subagent_descriptor(record: dict[str, Any]) -> tuple[str, str]:
    desc = record.get("subagentDescriptor")
    if isinstance(desc, dict):
        role = str(desc.get("role") or "").strip()
        type_name = str(desc.get("typeName") or desc.get("type_name") or "").strip()
        if role or type_name:
            return role, type_name
    role = str(record.get("role") or "").strip()
    type_name = str(record.get("typeName") or record.get("type_name") or "").strip()
    return role, type_name


def _read_tail_transcript_step(app_data_dir: Path, session_id: str) -> tuple[dict[str, Any] | None, float | None]:
    t_res = _resolve_managed_path(
        app_data_dir,
        ("brain", session_id, ".system_generated", "logs", "transcript.jsonl"),
        "file",
    )
    if t_res is None:
        return None, None
    t_path, t_st = t_res
    mtime = float(t_st.st_mtime)
    if t_st.st_size <= 0:
        return None, mtime
    try:
        with t_path.open("rb") as fh:
            for byte_cap in (_PENDING_REPLY_TAIL_BYTES, _TRANSCRIPT_BYTE_CAP):
                start = max(0, int(t_st.st_size) - byte_cap)
                fh.seek(start)
                raw = fh.read(int(t_st.st_size) - start).rstrip(b"\r\n")
                if not raw:
                    if start == 0:
                        return None, mtime
                    continue
                nl = raw.rfind(b"\n")
                if nl == -1 and start > 0:
                    continue
                line = raw[nl + 1 :].decode("utf-8", errors="replace").strip()
                if not line:
                    return None, mtime
                try:
                    parsed = json.loads(line)
                except ValueError:
                    return None, mtime
                return (parsed if isinstance(parsed, dict) else None), mtime
    except OSError:
        return None, mtime
    return None, mtime


def _max_activity_mtime(current: float | None, candidate: float | None) -> float | None:
    if candidate is None:
        return current
    return candidate if current is None or candidate > current else current


def _collect_child_activity_mtime(
    app_data_dir: Path,
    child_id: str,
    last_activity_at: float | None,
    *,
    db_stat: os.stat_result | None = None,
) -> float | None:
    if db_stat is not None:
        last_activity_at = _max_activity_mtime(last_activity_at, float(db_stat.st_mtime))
    else:
        db_res = _resolve_managed_path(app_data_dir, ("conversations", f"{child_id}.db"), "file")
        if db_res is not None:
            last_activity_at = _max_activity_mtime(last_activity_at, float(db_res[1].st_mtime))
    wal_res = _resolve_managed_path(app_data_dir, ("conversations", f"{child_id}.db-wal"), "file")
    if wal_res is not None:
        last_activity_at = _max_activity_mtime(last_activity_at, float(wal_res[1].st_mtime))
    for segs, suffix, excl in (
        (("brain", child_id, ".system_generated", "tasks"), ".log", frozenset()),
        (("brain", child_id, ".system_generated", "messages"), ".json", frozenset({"read.json"})),
    ):
        rows = _iter_managed_dir_files(
            app_data_dir,
            segs,
            suffix=suffix,
            exclude_names=excl,
            sort=True,
            sort_by="mtime_desc",
            limit=_MAX_MESSAGE_FILES,
        )
        if rows:
            last_activity_at = _max_activity_mtime(last_activity_at, float(rows[0][2].st_mtime))
    return last_activity_at


def _inspect_child_waiting_for_user(
    app_data_dir: Path,
    child_id: str,
    *,
    check_blocked: bool = True,
    tail_step_hint: tuple[dict[str, Any] | None, float | None] | None = None,
) -> tuple[str | None, float | None]:
    """Check whether a child subagent is stalled in `WAITING_FOR_USER` on disk."""
    if tail_step_hint is not None:
        last_step, last_activity_at = tail_step_hint
    else:
        last_step, last_activity_at = _read_tail_transcript_step(app_data_dir, child_id)
    if not check_blocked:
        return None, _collect_child_activity_mtime(app_data_dir, child_id, last_activity_at)

    if isinstance(last_step, dict):
        raw_status = str(last_step.get("status") or "").strip().upper()
        if raw_status in _WAITING_USER_STEP_STATUSES:
            step_type = str(last_step.get("type") or "").strip()
            detail = f"等待用户审批或输入（{step_type}）" if step_type else "等待用户审批或输入"
            return detail, _collect_child_activity_mtime(app_data_dir, child_id, last_activity_at)

    db_res = _resolve_managed_path(app_data_dir, ("conversations", f"{child_id}.db"), "file")
    last_activity_at = _collect_child_activity_mtime(
        app_data_dir,
        child_id,
        last_activity_at,
        db_stat=db_res[1] if db_res is not None else None,
    )
    if db_res is not None:
        db_path, _ = db_res

        def _query_latest_status(conn: sqlite3.Connection) -> Any:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(steps)").fetchall()
                if len(row) > 1
            }
            if "status" not in cols:
                return None
            row = conn.execute("SELECT status FROM steps ORDER BY idx DESC LIMIT 1").fetchone()
            return row[0] if row else None

        latest_status = _read_steps_readonly(db_path, _query_latest_status)
        if latest_status == _WAITING_USER_STEP_STATUS_INT or (
            isinstance(latest_status, str) and latest_status.strip().upper() in _WAITING_USER_STEP_STATUSES
        ):
            return "等待用户审批或输入", last_activity_at
    return None, last_activity_at


def summarize_session_subagents_on_disk(
    app_data_dir: Path,
    root_session_id: str,
    *,
    extra_reported_senders: set[str] | frozenset[str] | None = None,
    extra_awakened_subagents: set[str] | frozenset[str] | None = None,
    killed_subagents: set[str] | frozenset[str] | None = None,
    stop_before_step: int | None = None,
) -> SubagentDiskSummary:
    """Inspect live subagents for `root_session_id`, classifying working, standby, and blocked states."""
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return SubagentDiskSummary()
    live_records = _iter_live_subagent_records(app_data_dir, root_session_id)
    if not live_records:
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
        m_text = str(msg.get("content") or msg.get("message") or "")
        for idle_cid in _extract_idle_without_report_subagents(m_text, root_session_id):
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
            sort=True,
            sort_by="mtime_desc",
            limit=_MAX_MESSAGE_FILES,
        )
        for _, m_path, m_st in msg_rows or ():
            if m_st.st_size > _MAX_STEP_BYTES:
                continue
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
            m_text = str(m_data.get("content") or m_data.get("message") or "")
            for idle_cid in _extract_idle_without_report_subagents(m_text, root_session_id):
                if idle_cid in awakened_cids:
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

    items: list[SubagentDiskItem] = []
    for child_id, record in live_records:
        if child_id in killed_cids:
            continue
        alive_after_stop = True
        if stop_step is not None and child_id not in revived_cids:
            spawn_step = record.get("spawnStepIndex")
            alive_after_stop = isinstance(spawn_step, int) and not isinstance(spawn_step, bool) and spawn_step > stop_step
        if not alive_after_stop:
            continue
        role, type_name = _extract_subagent_descriptor(record)
        is_busy = child_id in awakened_cids or child_id not in reported_senders
        blocked_reason, last_activity_at = _inspect_child_waiting_for_user(
            app_data_dir,
            child_id,
            check_blocked=is_busy,
        )
        if is_busy and blocked_reason:
            item_state: Literal["working", "standby", "blocked"] = "blocked"
        elif is_busy:
            item_state = "working"
        else:
            item_state = "standby"
        items.append(
            SubagentDiskItem(
                conversation_id=child_id,
                role=role,
                type_name=type_name,
                state=item_state,
                blocked_reason=blocked_reason,
                last_activity_at=last_activity_at,
            )
        )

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


def inspect_session_subagents_on_disk(
    app_data_dir: Path,
    root_session_id: str,
) -> tuple[bool, bool]:
    """Return `(has_live_subagents, has_busy_subagents)` for idle reaper safety checks."""
    summary = summarize_session_subagents_on_disk(app_data_dir, root_session_id)
    return (summary.has_live, summary.has_busy)



_SUBAGENT_SENDER_RE = re.compile(r"\bsender=([A-Za-z0-9_-]+)(?=\s|$)")
_SUBAGENT_IDLE_WITHOUT_REPORT_RE = re.compile(
    r"\bSubagent\s+([A-Za-z0-9_-]+)\s+went\s+idle\s+without\s+reporting\b"
)
_SERVER_RESTART_STOPPED_MARKER = "All your subagents and background tasks have been stopped"


def _is_bg_task_still_running_content(text: str) -> bool:
    """Return True when a task message body is a non-terminal 'still running' heartbeat."""
    return bool(text and _BG_TASK_STILL_RUNNING_PREFIX_RE.search(text))


def _parse_system_message_entries(content: str) -> list[tuple[str | None, bool, str]]:
    """Split a transcript `SYSTEM_MESSAGE` into `(sender, is_high_priority, body)` entries."""
    if not content:
        return []
    inner = content
    start_tag = inner.find("<SYSTEM_MESSAGE>")
    if start_tag >= 0:
        inner = inner[start_tag + len("<SYSTEM_MESSAGE>") :]
        end_tag = inner.rfind("</SYSTEM_MESSAGE>")
        if end_tag >= 0:
            inner = inner[:end_tag]
    inner = inner.strip()
    if not inner:
        return []
    parts = [p.strip() for p in _SYS_MSG_SPLIT_RE.split(inner) if p.strip()]
    if not parts:
        parts = [inner]
    entries: list[tuple[str | None, bool, str]] = []
    for seg in parts:
        # Restrict header parsing to the prefix before `content=` so quoted logs inside body cannot spoof sender/priority.
        content_match = _SYS_MSG_CONTENT_RE.search(seg)
        header = seg[: content_match.start()] if content_match else seg
        body = content_match.group(1).strip() if content_match else seg
        sender_match = _SYS_MSG_SENDER_ANY_RE.search(header)
        sender = sender_match.group(1).strip() if sender_match else None
        is_high = _HIGH_PRIORITY_MESSAGE in header
        entries.append((sender, is_high, body))
    return entries


def _extract_idle_without_report_subagents(text: str, root_session_id: str) -> list[str]:
    if not text or "went idle without reporting" not in text:
        return []
    out: list[str] = []
    for m in _SUBAGENT_IDLE_WITHOUT_REPORT_RE.finditer(text):
        cid = m.group(1)
        if cid != root_session_id and cid != "system" and _NATIVE_ID_RE.fullmatch(cid):
            out.append(cid)
    return out
_MAX_DISK_TASKS_FILES = 256
_MAX_TRACKED_DESCENDANTS = 64



@dataclass(frozen=True)
class DiskActivitySnapshot:
    progressed: bool
    has_running_tasks: bool
    wait_remaining_seconds: float | None = None
    running_task_count: int = 0
    wait_duration_seconds: float | None = None
    terminal_reply_observed: bool = False
    root_transcript_progressed: bool = False
    timer_clear_seq: int = 0
    reported_subagents: frozenset[str] = frozenset()
    killed_subagents: frozenset[str] = frozenset()
    subagent_stop_step: int | None = None
    awakened_subagents: frozenset[str] = frozenset()
    turn_reported_subagents: frozenset[str] = frozenset()
    has_running_command_tasks: bool = False


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class DiskTaskActivityTracker:
    """Tracks Agy `.system_generated` task logs, timers, messages, and subagent progress."""

    def __init__(self, app_data_dir: Path, session_id: str, *, wall_clock: Any = None) -> None:
        self.app_data_dir = app_data_dir
        self.session_id = session_id
        self._wall_clock = wall_clock or time.time
        self._valid_session = bool(_NATIVE_ID_RE.fullmatch(session_id))
        self._baseline_ready = False
        self._file_sigs: dict[str, tuple[int, int]] = {}
        self._transcript_offset = 0
        self._partial_line = b""
        self._tasks: dict[str, dict[str, Any]] = {}
        self._descendants: list[str] = []
        self._last_descendant_scan = -1e9
        self._terminal_reply_observed = False
        self._last_terminal_reply_step: int | None = None
        self._last_terminal_reply_text: str | None = None
        self._last_terminal_reply_truncated = False
        self._saw_system_wake = False
        self._terminal_reply_after_wake = False
        self._timer_clear_seq = 0
        self._daemon_task_ids: set[str] = set()
        self._finished_task_ids: set[str] = set()
        self._task_terminal_ts: dict[str, float] = {}
        self._pending_daemon_commands: list[tuple[str, str]] = []
        self._pending_schedules: list[dict[str, Any]] = []
        self._wire_timer_hints: dict[str, dict[str, Any]] = {}
        self._prompt_settled: bool = False
        self._reported_subagents: set[str] = set()
        self._turn_reported_subagents: set[str] = set()
        self._awakened_subagents: set[str] = set()
        self._killed_subagents: set[str] = set()
        self._subagent_stop_step: int | None = None
        self._last_root_transcript_sig: tuple[int, int] | None = None

    def reset_terminal_reply(self) -> None:
        self._terminal_reply_observed = False
        self._last_terminal_reply_step = None
        self._last_terminal_reply_text = None
        self._last_terminal_reply_truncated = False
        self._saw_system_wake = False
        self._terminal_reply_after_wake = False

    @property
    def saw_system_wake(self) -> bool:
        return self._saw_system_wake

    @property
    def terminal_reply_after_wake(self) -> bool:
        return self._terminal_reply_after_wake

    def read_terminal_reply(self) -> str | None:
        """Return the latest terminal PLANNER_RESPONSE content observed this turn, upgrading from transcript_full.jsonl if truncated."""
        if not self._terminal_reply_observed or self._last_terminal_reply_text is None:
            return None
        if not self._last_terminal_reply_truncated or not self._valid_session:
            return self._last_terminal_reply_text
        full_res = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript_full.jsonl"),
            "file",
        )
        if full_res is None:
            return self._last_terminal_reply_text
        full_path, full_st = full_res
        full_size = int(full_st.st_size)
        if full_size <= 0:
            return self._last_terminal_reply_text
        tail_cap = max(_TRANSCRIPT_BYTE_CAP, 2 * 1024 * 1024)
        try:
            with full_path.open("rb") as fh:
                if full_size > tail_cap:
                    fh.seek(full_size - tail_cap)
                    # Discard the first partial line when seeking mid-file.
                    fh.readline()
                raw_tail = fh.read()
        except OSError:
            return self._last_terminal_reply_text
        target_step = self._last_terminal_reply_step
        fallback_match: str | None = None
        for raw_line in reversed(raw_tail.splitlines()):
            line_text = raw_line.decode("utf-8", errors="replace").strip()
            if not line_text:
                continue
            try:
                obj = json.loads(line_text)
            except ValueError:
                continue
            if not isinstance(obj, dict) or str(obj.get("type") or "") != "PLANNER_RESPONSE":
                continue
            status = str(obj.get("status") or "").upper()
            raw_tc = obj.get("tool_calls")
            has_tc = isinstance(raw_tc, list) and len(raw_tc) > 0
            if status != "DONE" or has_tc:
                continue
            full_content = str(obj.get("content") or "")
            obj_step = obj.get("step_index")
            if target_step is not None and isinstance(obj_step, int) and not isinstance(obj_step, bool):
                if obj_step == target_step:
                    return full_content
                continue
            if fallback_match is None:
                fallback_match = full_content
                if target_step is None:
                    return fallback_match
        return fallback_match if fallback_match is not None else self._last_terminal_reply_text

    def prepare(self) -> None:
        self._baseline_ready = False
        self._file_sigs.clear()
        self._tasks.clear()
        self._partial_line = b""
        self._transcript_offset = 0
        self._descendants = []
        self._last_descendant_scan = -1e9
        self._terminal_reply_observed = False
        self._last_terminal_reply_step = None
        self._last_terminal_reply_text = None
        self._last_terminal_reply_truncated = False
        self._saw_system_wake = False
        self._terminal_reply_after_wake = False
        self._timer_clear_seq = 0
        self._daemon_task_ids.clear()
        self._finished_task_ids.clear()
        self._task_terminal_ts.clear()
        self._pending_daemon_commands.clear()
        self._pending_schedules.clear()
        self._wire_timer_hints.clear()
        self._prompt_settled = False
        self._reported_subagents.clear()
        self._turn_reported_subagents.clear()
        self._awakened_subagents.clear()
        self._killed_subagents.clear()
        self._subagent_stop_step = None
        self._last_root_transcript_sig = None
        if not self._valid_session:
            return
        t_res = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
            "file",
        )
        if t_res is not None:
            self._transcript_offset = int(t_res[1].st_size)
        self.poll()

    def _collect_dir_sigs(
        self,
        segs: tuple[str, ...],
        suffix: str,
        out: dict[str, tuple[int, int]],
        *,
        exclude_names: set[str] | frozenset[str] = frozenset(),
        priority_names: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        rows = _iter_managed_dir_files(
            self.app_data_dir,
            segs,
            suffix=suffix,
            exclude_names=exclude_names,
            sort=True,
            sort_by="mtime_desc",
            priority_names=priority_names,
            limit=_MAX_DISK_TASKS_FILES,
        )
        if not rows:
            return
        prefix = "/".join(segs)
        for name, _, st in rows:
            out[f"{prefix}/{name}"] = _stat_sig(st)

    def mark_prompt_settled(self) -> None:
        self._prompt_settled = True

    def mark_prompt_unsettled(self) -> None:
        self._prompt_settled = False

    def _pop_task(self, task_id: str, *, terminal_ts: float | None = None) -> None:
        info = self._tasks.pop(task_id, None)
        self._wire_timer_hints.pop(task_id, None)
        self._finished_task_ids.add(task_id)
        ts = float(self._wall_clock()) if terminal_ts is None else float(terminal_ts)
        prev = self._task_terminal_ts.get(task_id)
        if prev is None or ts > prev:
            self._task_terminal_ts[task_id] = ts
        if info is not None and info.get("kind") == "timer":
            self._timer_clear_seq += 1

    def _ensure_command_task_running(self, task_id: str, event_ts: float) -> bool:
        """Keep or restore a live background command task when a non-terminal heartbeat/status arrives."""
        if not task_id or task_id in self._daemon_task_ids:
            return False
        if task_id in self._finished_task_ids:
            term_ts = self._task_terminal_ts.get(task_id)
            if term_ts is not None and event_ts <= term_ts:
                return False
            self._finished_task_ids.discard(task_id)
        if task_id not in self._tasks:
            self._tasks[task_id] = {"kind": "command", "created_ts": float(event_ts)}
            return True
        return False

    def _pop_tasks_from_text(self, text: str, *, terminal_ts: float | None = None) -> bool:
        if not text:
            return False
        popped = False
        for pat in (_BG_TASK_FINISH_MSG_RE, _BG_TASK_DONE_TEXT_RE):
            for m in pat.finditer(text):
                if m.group(1) == self.session_id:
                    self._pop_task(m.group(2), terminal_ts=terminal_ts)
                    popped = True
        return popped

    def _process_inbox_message(
        self,
        sender: str | None,
        msg_content: str,
        *,
        is_high_priority: bool,
        msg_ts: float,
    ) -> bool:
        """Apply task/timer lifecycle updates for a single inbox or transcript message.

        Returns True when this message is a non-heartbeat high-priority or timer-expired signal.
        """
        is_still_running = _is_bg_task_still_running_content(msg_content)
        if isinstance(sender, str) and "/" in sender:
            s_sid, _, s_tid = sender.partition("/")
            if s_sid == self.session_id and _BG_TASK_ID_ONLY_RE.fullmatch(s_tid):
                if is_still_running:
                    self._ensure_command_task_running(s_tid, msg_ts)
                else:
                    self._pop_task(s_tid, terminal_ts=msg_ts)
        if not is_still_running and msg_content:
            self._pop_tasks_from_text(msg_content, terminal_ts=msg_ts)

        is_expired = "timer has expired" in msg_content.lower()
        if is_still_running:
            # Progress heartbeats carry MESSAGE_PRIORITY_HIGH in agy, but must only cancel timers
            # whose TimerCondition explicitly matches this sender (or "any"), never "never" timers.
            if isinstance(sender, str) and sender and sender != self.session_id:
                self._clear_timers_for_sender(sender, msg_ts, is_high_priority=False)
            return False

        is_high_or_expired = bool(is_high_priority or is_expired)
        if isinstance(sender, str) and sender and sender != self.session_id:
            self._clear_timers_for_sender(sender, msg_ts, is_high_priority=is_high_or_expired)
        elif is_high_or_expired:
            cleared = False
            for tid, info in list(self._tasks.items()):
                if info.get("kind") == "timer" and float(info.get("created_ts", 0.0)) <= msg_ts:
                    self._tasks.pop(tid, None)
                    self._finished_task_ids.add(tid)
                    self._task_terminal_ts[tid] = msg_ts
                    cleared = True
            if cleared:
                self._timer_clear_seq += 1
        return is_high_or_expired

    def _clear_all_tasks(
        self,
        *,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
        terminal_ts: float | None = None,
    ) -> bool:
        cleared_any = False
        cleared_timer = False
        ts = float(self._wall_clock()) if terminal_ts is None else float(terminal_ts)
        for tid, info in list(self._tasks.items()):
            if tid in exclude_ids:
                continue
            self._tasks.pop(tid, None)
            self._wire_timer_hints.pop(tid, None)
            self._finished_task_ids.add(tid)
            prev = self._task_terminal_ts.get(tid)
            if prev is None or ts > prev:
                self._task_terminal_ts[tid] = ts
            cleared_any = True
            if info.get("kind") == "timer":
                cleared_timer = True
        for tid in list(self._wire_timer_hints):
            if tid not in exclude_ids:
                self._wire_timer_hints.pop(tid, None)
                self._finished_task_ids.add(tid)
                prev = self._task_terminal_ts.get(tid)
                if prev is None or ts > prev:
                    self._task_terminal_ts[tid] = ts
        if cleared_timer:
            self._timer_clear_seq += 1
        return cleared_any

    def _clear_all_timers(self) -> None:
        cleared = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") == "timer":
                self._tasks.pop(tid, None)
                self._finished_task_ids.add(tid)
                cleared = True
        if cleared:
            self._timer_clear_seq += 1

    def _clear_timers_for_sender(self, sender: str, msg_ts: float, *, is_high_priority: bool = False) -> bool:
        sender_low = sender.strip().lower()
        cleared = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") != "timer":
                continue
            created = float(info.get("created_ts", 0.0))
            if created > msg_ts:
                continue
            cond = str(info.get("timer_condition") or "").strip().lower()
            matched_cond = bool(
                sender_low
                and sender_low != "system"
                and (cond == "any" or (cond and cond != "never" and cond == sender_low))
            )
            if is_high_priority or matched_cond:
                self._tasks.pop(tid, None)
                self._finished_task_ids.add(tid)
                cleared = True
        if cleared:
            self._timer_clear_seq += 1
        return cleared

    def clear_timers_after_prompt_wake(self, *, only_cancel_on_wake: bool = True) -> bool:
        cleared = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") != "timer":
                continue
            if not info.get("armed_in_prompt", True):
                continue
            if only_cancel_on_wake and not info.get("cancel_on_wake", False):
                continue
            self._tasks.pop(tid, None)
            self._finished_task_ids.add(tid)
            cleared = True
        if cleared:
            self._timer_clear_seq += 1
        return cleared

    def reconcile_wire_events(self, events: list[tuple[int, str, dict[str, Any]]]) -> bool:
        """Apply authoritative wire-side task lifecycle events into the disk tracker."""
        if not events:
            return False
        changed = False
        now_wall = float(self._wall_clock())
        for idx, (seq, kind, payload) in enumerate(events):
            ev_sid = payload.get("session_id")
            if isinstance(ev_sid, str) and ev_sid and ev_sid != self.session_id:
                continue
            if kind == "daemon":
                task_id = str(payload.get("task_id") or "")
                if task_id:
                    self._daemon_task_ids.add(task_id)
                    self._wire_timer_hints.pop(task_id, None)
                    if self._tasks.pop(task_id, None) is not None:
                        changed = True
            elif kind == "timer":
                task_id = str(payload.get("task_id") or "")
                if not task_id or task_id in self._daemon_task_ids or task_id in self._finished_task_ids:
                    continue
                dur = float(payload.get("duration") or _DEFAULT_CRON_WAIT_WINDOW_SECONDS)
                window = min(max(0.0, dur), _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                cancel_on_wake = bool(payload.get("cancel_on_wake", False))
                timer_cond = str(payload.get("timer_condition") or "").strip().lower()
                armed_in_prompt = bool(payload.get("armed_in_prompt", not self._prompt_settled))
                existing = self._tasks.get(task_id)
                if existing is not None:
                    created_ts = float(existing.get("created_ts", now_wall))
                    self._tasks[task_id] = {
                        "kind": "timer",
                        "created_ts": created_ts,
                        "deadline_wall": created_ts + window,
                        "duration": window,
                        "cancel_on_wake": cancel_on_wake,
                        "timer_condition": timer_cond,
                        "armed_in_prompt": armed_in_prompt,
                    }
                    changed = True
                else:
                    self._wire_timer_hints[task_id] = {
                        "duration": window,
                        "cancel_on_wake": cancel_on_wake,
                        "timer_condition": timer_cond,
                        "armed_in_prompt": armed_in_prompt,
                    }
            elif kind == "running":
                task_id = str(payload.get("task_id") or "")
                if task_id and self._ensure_command_task_running(task_id, now_wall):
                    changed = True
            elif kind == "finish":
                task_id = str(payload.get("task_id") or "")
                if task_id:
                    had = task_id in self._tasks
                    self._pop_task(task_id, terminal_ts=now_wall)
                    if had:
                        changed = True
            elif kind == "clear_timers":
                protected_timers: set[str] = set()
                for later_seq, later_kind, later_payload in events[idx + 1 :]:
                    if later_seq > seq and later_kind == "timer":
                        l_sid = later_payload.get("session_id")
                        if isinstance(l_sid, str) and l_sid and l_sid != self.session_id:
                            continue
                        l_tid = str(later_payload.get("task_id") or "")
                        if l_tid:
                            protected_timers.add(l_tid)
                cleared_timer = False
                for t_id, info in list(self._tasks.items()):
                    if info.get("kind") == "timer" and t_id not in protected_timers:
                        self._tasks.pop(t_id, None)
                        self._finished_task_ids.add(t_id)
                        cleared_timer = True
                for t_id in list(self._wire_timer_hints):
                    if t_id not in protected_timers:
                        self._wire_timer_hints.pop(t_id, None)
                        self._finished_task_ids.add(t_id)
                if cleared_timer:
                    self._timer_clear_seq += 1
                    changed = True
            elif kind == "clear_all":
                protected: set[str] = set()
                for later_seq, later_kind, later_payload in events[idx + 1 :]:
                    if later_seq > seq and later_kind in ("start", "timer", "running"):
                        l_sid = later_payload.get("session_id")
                        if isinstance(l_sid, str) and l_sid and l_sid != self.session_id:
                            continue
                        l_tid = str(later_payload.get("task_id") or "")
                        if l_tid:
                            protected.add(l_tid)
                if self._clear_all_tasks(exclude_ids=protected, terminal_ts=now_wall):
                    changed = True
                seen = payload.get("seen_task_ids")
                if isinstance(seen, (set, frozenset)):
                    for seen_tid in seen:
                        if isinstance(seen_tid, str) and seen_tid and seen_tid not in protected:
                            self._finished_task_ids.add(seen_tid)
                            prev = self._task_terminal_ts.get(seen_tid)
                            if prev is None or now_wall > prev:
                                self._task_terminal_ts[seen_tid] = now_wall
        return changed

    def _match_pending_schedule(self, content: str) -> dict[str, Any] | None:
        if not self._pending_schedules:
            return None
        desc_idx = content.find("Task Description:")
        if desc_idx >= 0:
            desc_text = content[desc_idx + len("Task Description:") :].strip()
            desc_low = desc_text.lower()
            for idx, entry in enumerate(self._pending_schedules):
                cron = str(entry.get("cron") or "")
                prompt = str(entry.get("prompt") or "")
                if (
                    desc_low.startswith(("timer:", "cron:", "schedule:"))
                    or "timer" in desc_low
                    or "cron" in desc_low
                    or (cron and cron in desc_text)
                    or (prompt and prompt[:40] in desc_text)
                ):
                    return self._pending_schedules.pop(idx)
            return None
        # No Task Description line (e.g. concise schedule background ack): only claim when unambiguous.
        for idx, entry in enumerate(self._pending_schedules):
            if not entry.get("had_concurrent_cmd", False):
                return self._pending_schedules.pop(idx)
        return None

    def _match_pending_daemon(self, content: str) -> bool:
        if not self._pending_daemon_commands:
            return False
        desc_idx = content.find("Task Description:")
        desc_text = content[desc_idx + len("Task Description:") :] if desc_idx >= 0 else content
        is_timer_entry = bool(_BG_TIMER_DESC_RE.search(content))
        for idx, (kind_hint, pattern) in enumerate(self._pending_daemon_commands):
            if kind_hint == "schedule":
                if is_timer_entry:
                    continue
                if not pattern or pattern in desc_text or "cron" in desc_text.lower() or "daemon" in desc_text.lower():
                    self._pending_daemon_commands.pop(idx)
                    return True
            else:
                if not pattern or pattern in desc_text:
                    self._pending_daemon_commands.pop(idx)
                    return True
        return False

    def _ingest_transcript_line(self, line: str, now_wall: float) -> None:
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        step_type = str(obj.get("type") or "")
        status = str(obj.get("status") or "").upper()
        content = str(obj.get("content") or "")
        created_ts = _parse_iso_epoch(obj.get("created_at")) or now_wall
        raw_step_idx = obj.get("step_index")
        step_idx = raw_step_idx if isinstance(raw_step_idx, int) and not isinstance(raw_step_idx, bool) else None

        if step_type == "USER_INPUT":
            self._terminal_reply_observed = False
            self._last_terminal_reply_step = None
            self._last_terminal_reply_text = None
            self._last_terminal_reply_truncated = False
            self._terminal_reply_after_wake = False
            return

        if step_type == "GENERIC" and status == "RUNNING":
            match = _BG_TASK_START_RE.search(content)
            if match and match.group(1) == self.session_id:
                task_id = match.group(2)
                if task_id in self._daemon_task_ids or task_id in self._finished_task_ids:
                    return
                if self._match_pending_daemon(content):
                    self._daemon_task_ids.add(task_id)
                    return
                self._terminal_reply_observed = False
                self._last_terminal_reply_step = None
                self._last_terminal_reply_text = None
                self._last_terminal_reply_truncated = False
                self._terminal_reply_after_wake = False
                wire_hint = self._wire_timer_hints.pop(task_id, None)
                if wire_hint is not None:
                    window = float(wire_hint["duration"])
                    self._tasks[task_id] = {
                        "kind": "timer",
                        "created_ts": created_ts,
                        "deadline_wall": created_ts + window,
                        "duration": window,
                        "cancel_on_wake": bool(wire_hint.get("cancel_on_wake", False)),
                        "timer_condition": str(wire_hint.get("timer_condition") or ""),
                        "armed_in_prompt": bool(wire_hint.get("armed_in_prompt", not self._prompt_settled)),
                    }
                    return
                timer_match = _BG_TIMER_DESC_RE.search(content)
                if timer_match:
                    dur = _parse_positive_float(timer_match.group(1))
                    if dur is not None:
                        sched_hint = self._match_pending_schedule(content)
                        window = min(dur, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                        self._tasks[task_id] = {
                            "kind": "timer",
                            "created_ts": created_ts,
                            "deadline_wall": created_ts + window,
                            "duration": window,
                            "cancel_on_wake": bool(sched_hint.get("cancel_on_wake", False)) if sched_hint else False,
                            "timer_condition": str(sched_hint.get("timer_condition") or "") if sched_hint else "",
                            "armed_in_prompt": not self._prompt_settled,
                        }
                        return
                sched_hint = self._match_pending_schedule(content)
                if sched_hint is not None:
                    window = float(sched_hint["duration"])
                    self._tasks[task_id] = {
                        "kind": "timer",
                        "created_ts": created_ts,
                        "deadline_wall": created_ts + window,
                        "duration": window,
                        "cancel_on_wake": bool(sched_hint.get("cancel_on_wake", False)),
                        "timer_condition": str(sched_hint.get("timer_condition") or ""),
                        "armed_in_prompt": not self._prompt_settled,
                    }
                else:
                    self._tasks[task_id] = {"kind": "command", "created_ts": created_ts}
            return

        if step_type == "GENERIC" and status in ("DONE", "ERROR", "INVALID"):
            status_hdr = _BG_TASK_STATUS_HEADER_RE.search(content)
            if status_hdr and status_hdr.group(1) == self.session_id:
                s_tid = status_hdr.group(2)
                if _BG_TASK_RUNNING_STATUS_RE.search(content):
                    self._ensure_command_task_running(s_tid, created_ts)
                    return
                if _BG_TASK_TERMINAL_STATUS_RE.search(content):
                    self._pop_task(s_tid, terminal_ts=created_ts)
            if not _READ_FILE_OUTPUT_RE.match(content):
                self._pop_tasks_from_text(content, terminal_ts=created_ts)
                if status == "DONE" and _BG_NO_RUNNING_TASKS_RE.search(content):
                    self._clear_all_tasks(terminal_ts=created_ts)
            return

        if step_type == "SYSTEM_MESSAGE":
            self._subagent_stop_step, restart_stopped = _apply_subagent_transcript_step(
                obj,
                self.session_id,
                reported=self._reported_subagents,
                turn_reported=self._turn_reported_subagents,
                awakened=self._awakened_subagents,
                killed=self._killed_subagents,
                stop_step=self._subagent_stop_step,
            )
            if restart_stopped:
                for tid in list(self._tasks):
                    self._finished_task_ids.add(tid)
                    self._task_terminal_ts[tid] = created_ts
                self._tasks.clear()
                self._wire_timer_hints.clear()
                self._timer_clear_seq += 1
                return
            seq_before = self._timer_clear_seq
            any_high_wake = False
            for entry_sender, entry_high, entry_body in _parse_system_message_entries(content):
                if self._process_inbox_message(
                    entry_sender,
                    entry_body,
                    is_high_priority=entry_high,
                    msg_ts=created_ts,
                ):
                    any_high_wake = True
            if any_high_wake and self._timer_clear_seq == seq_before:
                self._timer_clear_seq += 1
            if _is_wake_system_message(obj):
                self._terminal_reply_observed = False
                self._saw_system_wake = True
                self._last_terminal_reply_step = None
                self._last_terminal_reply_text = None
                self._last_terminal_reply_truncated = False
                self._terminal_reply_after_wake = False
            return

        if step_type == "PLANNER_RESPONSE":
            raw_tool_calls = obj.get("tool_calls")
            has_tool_calls = isinstance(raw_tool_calls, list) and len(raw_tool_calls) > 0
            is_terminal = (status == "DONE" and not has_tool_calls)
            self._terminal_reply_observed = is_terminal
            if is_terminal:
                self._last_terminal_reply_step = step_idx
                self._last_terminal_reply_text = content
                raw_trunc = obj.get("truncated_fields")
                self._last_terminal_reply_truncated = isinstance(raw_trunc, list) and "content" in raw_trunc
                self._terminal_reply_after_wake = self._saw_system_wake
            else:
                self._last_terminal_reply_step = None
                self._last_terminal_reply_text = None
                self._last_terminal_reply_truncated = False
                self._terminal_reply_after_wake = False
            self._subagent_stop_step, _ = _apply_subagent_transcript_step(
                obj,
                self.session_id,
                reported=self._reported_subagents,
                turn_reported=self._turn_reported_subagents,
                awakened=self._awakened_subagents,
                killed=self._killed_subagents,
                stop_step=self._subagent_stop_step,
            )
            has_non_daemon_cmd = any(
                isinstance(call, dict)
                and str(call.get("name") or "").strip().lower() == "run_command"
                and not _is_truthy_arg(
                    (call.get("args") if isinstance(call.get("args"), dict) else {}).get("IsDaemon")
                    or (call.get("args") if isinstance(call.get("args"), dict) else {}).get("isDaemon")
                )
                for call in raw_tool_calls or ()
            )
            for call in raw_tool_calls or ():
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "").strip().lower()
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                if name == "run_command" and _is_truthy_arg(args.get("IsDaemon") or args.get("isDaemon")):
                    cmd = str(_unquote_transcript_arg(args.get("CommandLine") or args.get("commandLine") or "") or "").strip()
                    self._pending_daemon_commands.append(("command", cmd))
                    if len(self._pending_daemon_commands) > 16:
                        self._pending_daemon_commands = self._pending_daemon_commands[-16:]
                elif name == "schedule" and _is_truthy_arg(args.get("IsDaemon") or args.get("isDaemon")):
                    cron = str(_unquote_transcript_arg(args.get("CronExpression") or args.get("cronExpression") or "") or "").strip()
                    self._pending_daemon_commands.append(("schedule", cron))
                    if len(self._pending_daemon_commands) > 16:
                        self._pending_daemon_commands = self._pending_daemon_commands[-16:]
                elif name == "schedule":
                    dur = _parse_positive_float(_unquote_transcript_arg(args.get("DurationSeconds") or args.get("durationSeconds")))
                    cron = str(_unquote_transcript_arg(args.get("CronExpression") or args.get("cronExpression") or "") or "").strip()
                    prompt_hint = str(_unquote_transcript_arg(args.get("Prompt") or args.get("prompt") or "") or "").strip()
                    timer_cond = str(_unquote_transcript_arg(args.get("TimerCondition") or args.get("timerCondition") or "") or "").strip().lower()
                    window = min(dur, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS) if dur is not None else _DEFAULT_CRON_WAIT_WINDOW_SECONDS
                    self._pending_schedules.append({
                        "duration": window,
                        "cron": cron,
                        "prompt": prompt_hint,
                        "timer_condition": timer_cond,
                        "cancel_on_wake": bool(timer_cond and timer_cond != "never"),
                        "had_concurrent_cmd": has_non_daemon_cmd,
                    })
                    if len(self._pending_schedules) > 16:
                        self._pending_schedules = self._pending_schedules[-16:]
                elif name == "manage_task":
                    self._clear_all_timers()
                    action = str(_unquote_transcript_arg(args.get("Action") or args.get("action") or "") or "").strip().lower()
                    if action == "kill":
                        raw_tid = str(_unquote_transcript_arg(args.get("TaskId") or args.get("taskId") or "") or "").strip()
                        if "/" in raw_tid:
                            raw_tid = raw_tid.rsplit("/", 1)[-1]
                        tid_match = _BG_TASK_ID_ONLY_RE.search(raw_tid)
                        if tid_match:
                            self._pop_task(tid_match.group(1))

    def _poll_transcript(self, now_wall: float) -> None:
        t_res = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
            "file",
        )
        if t_res is None:
            return
        path, st = t_res
        size = int(st.st_size)
        if size < self._transcript_offset:
            self._transcript_offset = 0
            self._partial_line = b""
        if size == self._transcript_offset:
            return
        max_bytes_per_poll = _TRANSCRIPT_BYTE_CAP * 16
        chunks: list[bytes] = []
        total_read = 0
        try:
            with path.open("rb") as fh:
                if self._transcript_offset > 0:
                    fh.seek(self._transcript_offset)
                while total_read < max_bytes_per_poll:
                    part = fh.read(min(_TRANSCRIPT_BYTE_CAP, max_bytes_per_poll - total_read))
                    if not part:
                        break
                    chunks.append(part)
                    total_read += len(part)
                self._transcript_offset += total_read
        except OSError:
            return
        if not chunks:
            return
        chunk = b"".join(chunks)
        buf = self._partial_line + chunk
        lines = buf.splitlines(keepends=True)
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            self._partial_line = lines.pop()
        else:
            self._partial_line = b""
        for raw_line in lines:
            text = raw_line.decode("utf-8", errors="replace").strip()
            if text:
                self._ingest_transcript_line(text, now_wall)

    def poll(self) -> DiskActivitySnapshot:
        if not self._valid_session:
            return DiskActivitySnapshot(progressed=False, has_running_tasks=False)
        now_wall = float(self._wall_clock())
        self._poll_transcript(now_wall)

        # Prune expired timer markers after grace window so stale entries cannot hold indefinitely.
        expired_timers = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") == "timer" and now_wall > float(info["deadline_wall"]) + _SCHEDULE_WAIT_GRACE_SECONDS:
                self._tasks.pop(tid, None)
                self._finished_task_ids.add(tid)
                expired_timers = True
        if expired_timers:
            self._timer_clear_seq += 1

        ignored_task_logs = {f"{tid}.log" for tid in (self._daemon_task_ids | self._finished_task_ids)}
        active_task_logs = {f"{tid}.log" for tid in self._tasks}
        cur_sigs: dict[str, tuple[int, int]] = {}
        self._collect_dir_sigs(
            ("brain", self.session_id, ".system_generated", "tasks"),
            ".log",
            cur_sigs,
            exclude_names=ignored_task_logs,
            priority_names=active_task_logs,
        )
        self._collect_dir_sigs(
            ("brain", self.session_id, ".system_generated", "messages"),
            ".json",
            cur_sigs,
            exclude_names={"read.json"},
        )
        root_t = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
            "file",
        )
        cur_root_sig: tuple[int, int] | None = None
        if root_t is not None:
            _, st = root_t
            cur_root_sig = (
                int(st.st_size),
                int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
            )
            cur_sigs["root/transcript.jsonl"] = cur_root_sig

        if self._last_descendant_scan <= 0.0 or (now_wall - self._last_descendant_scan) >= 5.0:
            self._descendants = discover_descendant_conversations(
                self.app_data_dir,
                self.session_id,
                max_descendants=_MAX_TRACKED_DESCENDANTS,
            )
            self._last_descendant_scan = now_wall
        for cid in self._descendants:
            c_t = _resolve_managed_path(
                self.app_data_dir,
                ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if c_t is not None:
                _, st = c_t
                cur_sigs[f"child/{cid}/transcript.jsonl"] = _stat_sig(st)
            c_db = _resolve_managed_path(
                self.app_data_dir,
                ("conversations", f"{cid}.db"),
                "file",
            )
            if c_db is not None:
                _, st = c_db
                cur_sigs[f"child/{cid}/db"] = _stat_sig(st)
            c_wal = _resolve_managed_path(
                self.app_data_dir,
                ("conversations", f"{cid}.db-wal"),
                "file",
            )
            if c_wal is not None:
                _, st = c_wal
                cur_sigs[f"child/{cid}/db-wal"] = _stat_sig(st)
            self._collect_dir_sigs(("brain", cid, ".system_generated", "tasks"), ".log", cur_sigs)
            self._collect_dir_sigs(
                ("brain", cid, ".system_generated", "messages"),
                ".json",
                cur_sigs,
                exclude_names={"read.json"},
            )
            self._collect_dir_sigs(("brain", cid, ".system_generated", "subagents"), ".json", cur_sigs)

        if self._baseline_ready:
            msg_prefix = f"brain/{self.session_id}/.system_generated/messages/"
            parsed_msgs: list[tuple[float, int, str, dict[str, Any]]] = []
            for key, sig in cur_sigs.items():
                if not key.startswith(msg_prefix) or sig == self._file_sigs.get(key):
                    continue
                msg_name = key[len(msg_prefix) :]
                mf = _resolve_managed_path(
                    self.app_data_dir,
                    ("brain", self.session_id, ".system_generated", "messages", msg_name),
                    "file",
                )
                if mf is None or mf[1].st_size > _MAX_STEP_BYTES:
                    continue
                try:
                    msg_obj = json.loads(mf[0].read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg_obj, dict):
                    continue
                msg_ts = _parse_iso_epoch(msg_obj.get("timestamp") or msg_obj.get("created_at")) or now_wall
                parsed_msgs.append((msg_ts, sig[1], msg_name, msg_obj))
            # Replay newly arrived inbox messages chronologically so older heartbeats cannot override newer completions.
            parsed_msgs.sort(key=lambda item: (item[0], item[1], item[2]))
            for msg_ts, _, _, msg_obj in parsed_msgs:
                sender = msg_obj.get("sender")
                msg_content = str(msg_obj.get("content") or msg_obj.get("message") or "")
                msg_priority = str(msg_obj.get("priority") or "").strip()
                self._process_inbox_message(
                    sender if isinstance(sender, str) else None,
                    msg_content,
                    is_high_priority=(msg_priority == _HIGH_PRIORITY_MESSAGE),
                    msg_ts=msg_ts,
                )
                if (
                    isinstance(sender, str)
                    and sender != self.session_id
                    and sender != "system"
                    and _NATIVE_ID_RE.fullmatch(sender)
                ):
                    self._reported_subagents.add(sender)
                    self._turn_reported_subagents.add(sender)
                    self._awakened_subagents.discard(sender)
                for idle_cid in _extract_idle_without_report_subagents(msg_content, self.session_id):
                    self._reported_subagents.add(idle_cid)
                    self._turn_reported_subagents.add(idle_cid)
                    self._awakened_subagents.discard(idle_cid)

        progressed = self._baseline_ready and cur_sigs != self._file_sigs
        root_transcript_progressed = self._baseline_ready and cur_root_sig != self._last_root_transcript_sig
        self._file_sigs = cur_sigs
        self._last_root_transcript_sig = cur_root_sig
        self._baseline_ready = True

        wait_rem: float | None = None
        wait_dur: float | None = None
        has_cmd_tasks = False
        for info in self._tasks.values():
            if info.get("kind") == "timer":
                rem = float(info["deadline_wall"]) - now_wall
                if wait_rem is None or rem > wait_rem:
                    wait_rem = rem
                dur = info.get("duration")
                if isinstance(dur, (int, float)) and (wait_dur is None or float(dur) > wait_dur):
                    wait_dur = float(dur)
            else:
                has_cmd_tasks = True

        return DiskActivitySnapshot(
            progressed=progressed,
            has_running_tasks=bool(self._tasks),
            wait_remaining_seconds=wait_rem,
            running_task_count=len(self._tasks),
            wait_duration_seconds=wait_dur,
            terminal_reply_observed=self._terminal_reply_observed,
            root_transcript_progressed=root_transcript_progressed,
            timer_clear_seq=self._timer_clear_seq,
            reported_subagents=frozenset(self._reported_subagents),
            killed_subagents=frozenset(self._killed_subagents),
            subagent_stop_step=self._subagent_stop_step,
            awakened_subagents=frozenset(self._awakened_subagents),
            turn_reported_subagents=frozenset(self._turn_reported_subagents),
            has_running_command_tasks=has_cmd_tasks,
        )

