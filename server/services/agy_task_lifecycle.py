"""Structured Agy background-task envelope decoders and monotonic task lifecycle state machine.

This module is the single source of truth shared by both the ACP wire side
(`SessionUpdateNormalizer`) and the disk side (`DiskTaskActivityTracker`).

Design invariants:
1. Untrusted free-text tool payloads (`run_command` stdout, `read_file`, `search_web`,
   `read_board`, embedded `Log output:` / `Command output:` tails, subagent reports)
   NEVER mutate background-task state.
2. Every runtime envelope parser strips leading `Created At:` / `Completed At:` lines
   and anchors strictly to the start of the tool output body (header lines only).
3. Task lifecycle state is strictly monotonic per `task-<step_index>`:
      UNKNOWN -> RUNNING (command | timer) -> FINISHED (absorbing)
      UNKNOWN | RUNNING -> DAEMON (absorbing, excluded from turn holds)
   Once a task reaches FINISHED from an authoritative signal, no stale heartbeat,
   delayed `manage_task(status)`, or out-of-order wire event can resurrect it.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

from .agy_acp_tools import (
    _BG_TASK_ID_ONLY_RE,
    _BG_TASK_STILL_RUNNING_PREFIX_RE,
    _DEFAULT_CRON_WAIT_WINDOW_SECONDS,
    _MAX_SCHEDULE_WAIT_WINDOW_SECONDS,
    _NATIVE_ID_RE,
    _SCHEDULE_WAIT_GRACE_SECONDS,
    _parse_positive_float,
)

# ---------------------------------------------------------------------------
# Envelope grammar (all anchored to the stripped tool-output body)
# ---------------------------------------------------------------------------

_GENERIC_TIMESTAMP_PREFIX_RE = re.compile(
    r"^(?:[ \t]*(?:Created At|Completed At)\s*:[^\r\n]*(?:\r?\n|$))+"
)
_UNTRUSTED_BODY_PREFIX_RE = re.compile(
    r"^(?:"
    r"Command exited with code\s+-?\d+\b"
    r"|Command output\s*:"
    r"|Showing lines\s+\d+-\d+\s+of\s+\d+\b"
    r"|Showing binary file\b"
    r")",
    re.IGNORECASE,
)
_ENVELOPE_LOG_TAIL_RE = re.compile(
    r"(?:^|\r?\n)[ \t]*(?:Log output|Command output)\s*:",
    re.IGNORECASE,
)

_ANCHORED_BG_TASK_START_RE = re.compile(
    r"^Tool is running as a background task with task id:\s*([\w-]+)/(task-\d+)\b",
    re.IGNORECASE,
)
_HEADER_TASK_DESC_RE = re.compile(
    r"^[ \t]*Task Description\s*:\s*(.+)$",
    re.MULTILINE | re.IGNORECASE,
)
_TIMER_DESC_VALUE_RE = re.compile(
    r"^\s*Timer\s*:\s*([0-9]+(?:\.[0-9]+)?\s*[hms](?:\s+[0-9]+(?:\.[0-9]+)?\s*[hms])*)\b",
    re.IGNORECASE,
)
_DURATION_TOKEN_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([hms])", re.IGNORECASE)

_ANCHORED_STATUS_TASK_RE = re.compile(r"^Task\s*:\s*([\w-]+)/(task-\d+)\b", re.IGNORECASE)
_HEADER_STATUS_LINE_RE = re.compile(
    r"^[ \t]*Status\s*:\s*([A-Za-z_]+)\b",
    re.MULTILINE | re.IGNORECASE,
)
_TERMINAL_STATUS_VALUES = frozenset({
    "DONE",
    "COMPLETED",
    "FINISHED",
    "EXITED",
    "FAILED",
    "CANCELED",
    "CANCELLED",
    "KILLED",
    "STOPPED",
    "ERROR",
})

_ANCHORED_LIST_EMPTY_RE = re.compile(
    r"^(?:No background tasks are currently running|No running background tasks)\.?\s*$",
    re.IGNORECASE,
)
_ANCHORED_LIST_NONEMPTY_RE = re.compile(
    r"^You have\s+(\d+)\s+background task\(s\)\s+currently running\s*:\s*(?:\r?\n)+(.*)$",
    re.IGNORECASE | re.DOTALL,
)

_ANCHORED_TASK_TERMINAL_RE = re.compile(
    r"^(?:"
    r'Task(?:\s+id|:|\s+")\s*"?([\w-]+)/(task-\d+)"?\s+(?:was\s+)?'
    r"(?:completed|canceled|cancelled|finished|failed|killed|terminated|stopped|exited)\b"
    r"|(?:Successfully\s+)?(?:Killed|Canceled|Cancelled|Terminated|Stopped)\s+(?:background\s+)?task(?:\s+id)?\s*:?\s*"
    r'"?([\w-]+)/(task-\d+)"?\b'
    r"|(?:Encountered error in step execution\s*:\s*)?"
    r'cannot kill task\s+"?([\w-]+)/(task-\d+)"?\s*:\s*task is not running\b'
    r"|Wait cance(?:l|ll)ed\s*\(\s*task\s+([\w-]+)/(task-\d+)\s+has already finished\s*\)"
    r"|(?:Encountered error in step execution\s*:\s*|Error\s*:\s*)?"
    r'Task(?:\s+id)?\s+"?([\w-]+)/(task-\d+)"?\s+(?:not found|does not exist)\b'
    r")",
    re.IGNORECASE,
)
_ANCHORED_TASK_NOT_FOUND_GENERIC_RE = re.compile(
    r"^(?:Encountered error in step execution\s*:\s*|Error\s*:\s*)?"
    r"(?:Task\b[^\r\n]*not found|No such task\b)",
    re.IGNORECASE,
)

# SQLite `conversations/<sid>.db` `steps.status` terminal enum values for background tasks
# (1=PENDING, 2=RUNNING, 3=DONE, 5=CLEARED, 6=CANCELED, 7=ERROR, 8=INVALID).
TERMINAL_DB_TASK_STEP_STATUSES = frozenset({3, 5, 6, 7, 8})
_TASK_STEP_IDX_RE = re.compile(r"^task-(\d+)$")


# ---------------------------------------------------------------------------
# Typed signals decoded from wire/disk envelopes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskStartEnvelope:
    session_id: str
    task_id: str
    header_text: str
    description: str
    timer_duration_seconds: float | None = None


@dataclass(frozen=True)
class TaskStatusSignal:
    state: Literal["running", "finished"]
    session_id: str
    task_id: str


@dataclass(frozen=True)
class TaskListSnapshotSignal:
    running_task_ids: frozenset[str]
    session_id: str = ""
    authoritative: bool = True


@dataclass(frozen=True)
class TaskTerminalSignal:
    session_id: str
    task_id: str


@dataclass(frozen=True)
class InboxTaskSignal:
    kind: Literal["still_running", "finished"]
    session_id: str
    task_id: str


# ---------------------------------------------------------------------------
# Layer 1: Pure envelope decoders (shared by wire + disk)
# ---------------------------------------------------------------------------


def strip_generic_step_headers(text: str) -> str:
    """Remove leading `Created At:` / `Completed At:` metadata lines from a tool output."""
    if not text:
        return ""
    stripped = _GENERIC_TIMESTAMP_PREFIX_RE.sub("", text)
    return stripped.lstrip(" \t\r\n")


def split_envelope_header(body: str) -> str:
    """Return the structured header section before any embedded `Log output:` / `Command output:`."""
    if not body:
        return ""
    m = _ENVELOPE_LOG_TAIL_RE.search(body)
    return body[: m.start()] if m else body


def is_untrusted_generic_payload(obj: dict[str, Any] | None, body: str) -> bool:
    """Return True when a transcript `GENERIC` step holds arbitrary user/command/file text."""
    if isinstance(obj, dict) and obj.get("exit_code") is not None:
        return True
    return bool(body and _UNTRUSTED_BODY_PREFIX_RE.match(body))


def parse_timer_duration_seconds(text: str) -> float | None:
    """Parse `Timer: 300s`, `Timer: 10m`, `Timer: 12m 30s`, or `Timer: 1h 5m` from a description."""
    if not text:
        return None
    m = _TIMER_DESC_VALUE_RE.match(text)
    if not m:
        return None
    total = 0.0
    unit_scale = {"h": 3600.0, "m": 60.0, "s": 1.0}
    matched_any = False
    for num_str, unit in _DURATION_TOKEN_RE.findall(m.group(1)):
        val = _parse_positive_float(num_str)
        if val is None:
            return None
        total += val * unit_scale[unit.lower()]
        matched_any = True
    return total if matched_any and total > 0.0 else None


def parse_task_ref(raw_ref: str) -> tuple[str, str]:
    """Extract `(session_id, task_id)` from `<sid>/task-N` or `task-N`."""
    cleaned = str(raw_ref or "").strip()
    if not cleaned:
        return "", ""
    if "/" in cleaned:
        cand_sid, _, tail = cleaned.rpartition("/")
        sid = cand_sid if _NATIVE_ID_RE.fullmatch(cand_sid) else ""
        m = _BG_TASK_ID_ONLY_RE.search(tail)
        return sid, (m.group(1) if m else "")
    m = _BG_TASK_ID_ONLY_RE.search(cleaned)
    return "", (m.group(1) if m else "")


def parse_task_step_index(task_id: str) -> int | None:
    """Extract numeric step index `N` from `task-N`."""
    m = _TASK_STEP_IDX_RE.fullmatch(str(task_id or "").strip())
    return int(m.group(1)) if m else None


def is_still_running_heartbeat_content(text: str) -> bool:
    """Return True when an inbox/system message body is a non-terminal 'still running' heartbeat."""
    return bool(text and _BG_TASK_STILL_RUNNING_PREFIX_RE.search(text))


def parse_background_start_envelope(text: str) -> TaskStartEnvelope | None:
    """Parse an anchored `Tool is running as a background task with task id:` envelope."""
    body = strip_generic_step_headers(text)
    if not body or _UNTRUSTED_BODY_PREFIX_RE.match(body):
        return None
    header = split_envelope_header(body)
    m = _ANCHORED_BG_TASK_START_RE.match(header)
    if not m:
        return None
    sid, tid = m.group(1), m.group(2)
    desc_m = _HEADER_TASK_DESC_RE.search(header)
    desc = desc_m.group(1).strip() if desc_m else ""
    timer_dur = parse_timer_duration_seconds(desc) if desc else None
    return TaskStartEnvelope(
        session_id=sid,
        task_id=tid,
        header_text=header,
        description=desc,
        timer_duration_seconds=timer_dur,
    )


def parse_manage_task_status_envelope(
    text: str,
    *,
    fallback_task_ref: str = "",
) -> TaskStatusSignal | None:
    """Parse an anchored `manage_task(Action="status")` header without scanning `Log output:`."""
    body = strip_generic_step_headers(text)
    if not body or _UNTRUSTED_BODY_PREFIX_RE.match(body):
        return None
    header = split_envelope_header(body)
    # Inspect only the metadata lines before `Log:` / `Log output:` so log snippets cannot spoof Status.
    header_lines: list[str] = []
    for raw_line in header.splitlines():
        low = raw_line.strip().lower()
        if low.startswith("log:") or low.startswith("log output:"):
            break
        header_lines.append(raw_line)
        if len(header_lines) >= 8:
            break
    meta_block = "\n".join(header_lines)
    fb_sid, fb_tid = parse_task_ref(fallback_task_ref)

    hdr_match = _ANCHORED_STATUS_TASK_RE.match(meta_block)
    if hdr_match:
        sid, tid = hdr_match.group(1), hdr_match.group(2)
        st_match = _HEADER_STATUS_LINE_RE.search(meta_block)
        if st_match:
            st_val = st_match.group(1).strip().upper()
            if st_val == "RUNNING":
                return TaskStatusSignal(state="running", session_id=sid, task_id=tid)
            if st_val in _TERMINAL_STATUS_VALUES:
                return TaskStatusSignal(state="finished", session_id=sid, task_id=tid)
        return None

    # Fallback for `manage_task(status)` error responses (`Task ... not found` / `No such task`)
    # or wire outputs that omit the `Task:` line but provide `fallback_task_ref`.
    term = parse_task_terminal_envelope(body)
    if term is not None:
        return TaskStatusSignal(state="finished", session_id=term.session_id, task_id=term.task_id)
    if fb_tid:
        if _ANCHORED_TASK_NOT_FOUND_GENERIC_RE.match(meta_block):
            return TaskStatusSignal(state="finished", session_id=fb_sid, task_id=fb_tid)
        st_match = _HEADER_STATUS_LINE_RE.search(meta_block)
        if st_match:
            st_val = st_match.group(1).strip().upper()
            if st_val == "RUNNING":
                return TaskStatusSignal(state="running", session_id=fb_sid, task_id=fb_tid)
            if st_val in _TERMINAL_STATUS_VALUES:
                return TaskStatusSignal(state="finished", session_id=fb_sid, task_id=fb_tid)
    return None


def parse_manage_task_list_envelope(
    text: str,
    *,
    session_id: str | None = None,
    truncated: bool = False,
) -> TaskListSnapshotSignal | None:
    """Parse an anchored `manage_task(Action="list")` empty or JSON task list output."""
    body = strip_generic_step_headers(text)
    if not body or _UNTRUSTED_BODY_PREFIX_RE.match(body):
        return None
    if _ANCHORED_LIST_EMPTY_RE.match(body.strip()):
        return TaskListSnapshotSignal(running_task_ids=frozenset(), authoritative=not truncated)
    m = _ANCHORED_LIST_NONEMPTY_RE.match(body)
    if not m:
        return None
    if truncated:
        return TaskListSnapshotSignal(running_task_ids=frozenset(), authoritative=False)
    declared_count = int(m.group(1))
    json_tail = m.group(2).strip()
    try:
        parsed = json.loads(json_tail)
    except ValueError:
        return TaskListSnapshotSignal(running_task_ids=frozenset(), authoritative=False)
    if not isinstance(parsed, list):
        return TaskListSnapshotSignal(running_task_ids=frozenset(), authoritative=False)
    running_ids: set[str] = set()
    observed_sids: set[str] = set()
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        sid, tid = parse_task_ref(str(entry.get("taskId") or ""))
        if not tid:
            continue
        if session_id and sid and sid != session_id:
            continue
        if sid:
            observed_sids.add(sid)
        running_ids.add(tid)
    # Only treat as authoritative snapshot when the parsed array wasn't partially clipped.
    authoritative = len(parsed) == declared_count
    resolved_sid = session_id or (next(iter(observed_sids)) if len(observed_sids) == 1 else "")
    return TaskListSnapshotSignal(
        running_task_ids=frozenset(running_ids),
        session_id=resolved_sid,
        authoritative=authoritative,
    )


def parse_task_terminal_envelope(text: str) -> TaskTerminalSignal | None:
    """Parse an anchored terminal acknowledgement (kill / cancel / finish / not-found / wait-cancelled)."""
    body = strip_generic_step_headers(text)
    if not body or _UNTRUSTED_BODY_PREFIX_RE.match(body):
        return None
    first_line = body.splitlines()[0].strip() if body else ""
    if not first_line:
        return None
    m = _ANCHORED_TASK_TERMINAL_RE.match(first_line)
    if not m:
        return None
    groups = m.groups()
    for idx in range(0, len(groups), 2):
        if groups[idx] and groups[idx + 1]:
            return TaskTerminalSignal(session_id=groups[idx], task_id=groups[idx + 1])
    return None


def parse_generic_done_signal(
    obj: dict[str, Any],
    *,
    session_id: str,
) -> TaskStatusSignal | TaskListSnapshotSignal | TaskTerminalSignal | None:
    """Decode a transcript `GENERIC` `DONE`/`ERROR`/`INVALID` step into a typed task signal.

    Untrusted payloads (e.g. `run_command` stdout, `read_file` excerpts, `read_board`,
    `search_web`) return `None` unconditionally.
    """
    content = str(obj.get("content") or "")
    body = strip_generic_step_headers(content)
    if not body or is_untrusted_generic_payload(obj, body):
        return None
    status = str(obj.get("status") or "").upper()
    raw_trunc = obj.get("truncated_fields")
    is_truncated = isinstance(raw_trunc, list) and "content" in raw_trunc

    # 1. `manage_task(Action="status")` header (Task: <sid>/<tid> + Status: ...)
    status_sig = parse_manage_task_status_envelope(body)
    if status_sig is not None:
        if status_sig.session_id and status_sig.session_id != session_id:
            return None
        return status_sig

    # 2. `manage_task(Action="list")` empty or JSON snapshot (only on DONE)
    if status == "DONE":
        list_sig = parse_manage_task_list_envelope(body, session_id=session_id, truncated=is_truncated)
        if list_sig is not None:
            return list_sig

    # 3. Direct terminal acknowledgement (`Task "..." cancelled.`, `cannot kill ... not running`, `Wait cancelled (...)`)
    term_sig = parse_task_terminal_envelope(body)
    if term_sig is not None:
        if term_sig.session_id and term_sig.session_id != session_id:
            return None
        return term_sig

    return None


def parse_inbox_task_signal(
    sender: str | None,
    content: str,
    *,
    session_id: str,
) -> InboxTaskSignal | None:
    """Decode a single inbox JSON or `SYSTEM_MESSAGE` entry into a task lifecycle signal.

    Only inspects `sender == <session_id>/task-N` or an anchored first-line task
    completion header when `sender` is absent or `"system"`; never scans into command
    stdout or subagent message bodies.
    """
    is_still_running = is_still_running_heartbeat_content(content)
    if isinstance(sender, str) and "/" in sender:
        s_sid, _, s_tid = sender.partition("/")
        if s_sid == session_id and _BG_TASK_ID_ONLY_RE.fullmatch(s_tid):
            return InboxTaskSignal(
                kind="still_running" if is_still_running else "finished",
                session_id=s_sid,
                task_id=s_tid,
            )
        # Sender belongs to a different session or subagent task; do not scrape its body.
        return None

    # Subagent reports (UUID sender != session_id and != "system") must never mutate root tasks.
    if isinstance(sender, str) and sender and sender not in ("system", session_id):
        return None

    if not is_still_running and content:
        term = parse_task_terminal_envelope(content)
        if term is not None and term.session_id == session_id:
            return InboxTaskSignal(kind="finished", session_id=term.session_id, task_id=term.task_id)
    return None


# ---------------------------------------------------------------------------
# Layer 2: Monotonic Task Lifecycle Store
# ---------------------------------------------------------------------------


class TaskLifecycleStore:
    """Strictly monotonic state machine for one conversation's background tasks & timers."""

    def __init__(self, session_id: str, *, wall_clock: Any = None) -> None:
        self.session_id = session_id
        self._wall_clock = wall_clock or time.time
        self.tasks: dict[str, dict[str, Any]] = {}
        self.daemon_task_ids: set[str] = set()
        self.finished_task_ids: set[str] = set()
        self.task_terminal_ts: dict[str, float] = {}
        self.pending_daemon_commands: list[tuple[str, str]] = []
        self.pending_schedules: list[dict[str, Any]] = []
        self.wire_timer_hints: dict[str, dict[str, Any]] = {}
        self.timer_clear_seq: int = 0
        self.prompt_settled: bool = False

    def _now(self) -> float:
        return float(self._wall_clock())

    def reset(self) -> None:
        self.tasks.clear()
        self.daemon_task_ids.clear()
        self.finished_task_ids.clear()
        self.task_terminal_ts.clear()
        self.pending_daemon_commands.clear()
        self.pending_schedules.clear()
        self.wire_timer_hints.clear()
        self.timer_clear_seq = 0
        self.prompt_settled = False

    def note_pending_daemon(self, kind_hint: Literal["command", "schedule"], pattern: str) -> None:
        self.pending_daemon_commands.append((kind_hint, pattern))
        if len(self.pending_daemon_commands) > 16:
            self.pending_daemon_commands = self.pending_daemon_commands[-16:]

    def note_pending_schedule(
        self,
        *,
        duration: float,
        cron: str,
        prompt: str,
        timer_condition: str,
        had_concurrent_cmd: bool,
    ) -> None:
        self.pending_schedules.append({
            "duration": float(duration),
            "cron": cron,
            "prompt": prompt,
            "timer_condition": timer_condition,
            "cancel_on_wake": bool(timer_condition and timer_condition != "never"),
            "had_concurrent_cmd": bool(had_concurrent_cmd),
        })
        if len(self.pending_schedules) > 16:
            self.pending_schedules = self.pending_schedules[-16:]

    def mark_daemon(self, task_id: str) -> bool:
        if not task_id:
            return False
        self.daemon_task_ids.add(task_id)
        self.wire_timer_hints.pop(task_id, None)
        return self.tasks.pop(task_id, None) is not None

    def mark_finished(self, task_id: str, *, terminal_ts: float | None = None) -> bool:
        """Transition `task_id` into the absorbing FINISHED state."""
        if not task_id:
            return False
        info = self.tasks.pop(task_id, None)
        self.wire_timer_hints.pop(task_id, None)
        self.finished_task_ids.add(task_id)
        ts = self._now() if terminal_ts is None else float(terminal_ts)
        prev = self.task_terminal_ts.get(task_id)
        if prev is None or ts > prev:
            self.task_terminal_ts[task_id] = ts
        if info is not None and info.get("kind") == "timer":
            self.timer_clear_seq += 1
        return info is not None

    def ensure_command_running(self, task_id: str, event_ts: float) -> bool:
        """Track an active background command (e.g. from a prior turn) without ever resurrecting finished tasks."""
        if not task_id or task_id in self.daemon_task_ids or task_id in self.finished_task_ids:
            return False
        if task_id not in self.tasks:
            self.tasks[task_id] = {"kind": "command", "created_ts": float(event_ts)}
            return True
        return False

    def _match_pending_schedule(self, header_text: str, description: str) -> dict[str, Any] | None:
        if not self.pending_schedules:
            return None
        if description:
            desc_low = description.lower()
            for idx, entry in enumerate(self.pending_schedules):
                cron = str(entry.get("cron") or "")
                prompt = str(entry.get("prompt") or "")
                if (
                    desc_low.startswith(("timer:", "cron:", "schedule:"))
                    or "timer" in desc_low
                    or "cron" in desc_low
                    or (cron and cron in description)
                    or (prompt and prompt[:40] in description)
                ):
                    return self.pending_schedules.pop(idx)
            return None
        # Concise schedule background ack with no Task Description: claim only when unambiguous.
        for idx, entry in enumerate(self.pending_schedules):
            if not entry.get("had_concurrent_cmd", False):
                return self.pending_schedules.pop(idx)
        return None

    def _match_pending_daemon(self, header_text: str, description: str, *, is_timer: bool) -> bool:
        if not self.pending_daemon_commands:
            return False
        target = header_text or description
        target_low = target.lower()
        for idx, (kind_hint, pattern) in enumerate(self.pending_daemon_commands):
            if kind_hint == "schedule":
                if is_timer:
                    continue
                if not pattern or pattern in target or "cron" in target_low or "daemon" in target_low:
                    self.pending_daemon_commands.pop(idx)
                    return True
            else:
                if not pattern or pattern in target:
                    self.pending_daemon_commands.pop(idx)
                    return True
        return False

    def register_start(self, env: TaskStartEnvelope, *, created_ts: float) -> bool:
        """Register a newly started background task from an anchored `GENERIC RUNNING` envelope."""
        if env.session_id != self.session_id:
            return False
        task_id = env.task_id
        if task_id in self.daemon_task_ids or task_id in self.finished_task_ids:
            return False
        is_timer_desc = env.timer_duration_seconds is not None
        if self._match_pending_daemon(env.header_text, env.description, is_timer=is_timer_desc):
            self.daemon_task_ids.add(task_id)
            return False
        wire_hint = self.wire_timer_hints.pop(task_id, None)
        if wire_hint is not None:
            window = float(wire_hint["duration"])
            self.tasks[task_id] = {
                "kind": "timer",
                "created_ts": created_ts,
                "deadline_wall": created_ts + window,
                "duration": window,
                "cancel_on_wake": bool(wire_hint.get("cancel_on_wake", False)),
                "timer_condition": str(wire_hint.get("timer_condition") or ""),
                "armed_in_prompt": bool(wire_hint.get("armed_in_prompt", not self.prompt_settled)),
            }
            return True
        if env.timer_duration_seconds is not None:
            sched_hint = self._match_pending_schedule(env.header_text, env.description)
            window = min(env.timer_duration_seconds, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
            self.tasks[task_id] = {
                "kind": "timer",
                "created_ts": created_ts,
                "deadline_wall": created_ts + window,
                "duration": window,
                "cancel_on_wake": bool(sched_hint.get("cancel_on_wake", False)) if sched_hint else False,
                "timer_condition": str(sched_hint.get("timer_condition") or "") if sched_hint else "",
                "armed_in_prompt": not self.prompt_settled,
            }
            return True
        sched_hint = self._match_pending_schedule(env.header_text, env.description)
        if sched_hint is not None:
            window = float(sched_hint["duration"])
            self.tasks[task_id] = {
                "kind": "timer",
                "created_ts": created_ts,
                "deadline_wall": created_ts + window,
                "duration": window,
                "cancel_on_wake": bool(sched_hint.get("cancel_on_wake", False)),
                "timer_condition": str(sched_hint.get("timer_condition") or ""),
                "armed_in_prompt": not self.prompt_settled,
            }
            return True
        self.tasks[task_id] = {"kind": "command", "created_ts": created_ts}
        return True

    def clear_all_tasks(
        self,
        *,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
        terminal_ts: float | None = None,
    ) -> bool:
        cleared_any = False
        cleared_timer = False
        ts = self._now() if terminal_ts is None else float(terminal_ts)
        for tid, info in list(self.tasks.items()):
            if tid in exclude_ids:
                continue
            self.tasks.pop(tid, None)
            self.wire_timer_hints.pop(tid, None)
            self.finished_task_ids.add(tid)
            prev = self.task_terminal_ts.get(tid)
            if prev is None or ts > prev:
                self.task_terminal_ts[tid] = ts
            cleared_any = True
            if info.get("kind") == "timer":
                cleared_timer = True
        for tid in list(self.wire_timer_hints):
            if tid not in exclude_ids:
                self.wire_timer_hints.pop(tid, None)
                self.finished_task_ids.add(tid)
                prev = self.task_terminal_ts.get(tid)
                if prev is None or ts > prev:
                    self.task_terminal_ts[tid] = ts
        if cleared_timer:
            self.timer_clear_seq += 1
        return cleared_any

    def clear_on_server_restart(self, *, terminal_ts: float) -> None:
        for tid in list(self.tasks):
            self.finished_task_ids.add(tid)
            self.task_terminal_ts[tid] = float(terminal_ts)
        self.tasks.clear()
        self.wire_timer_hints.clear()
        self.timer_clear_seq += 1

    def reconcile_list_snapshot(
        self,
        snapshot: TaskListSnapshotSignal,
        *,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
        event_ts: float,
    ) -> bool:
        """Apply an authoritative `manage_task(Action="list")` snapshot (empty or non-empty).

        Prunes any tracked task absent from the authoritative list while preserving tasks
        started later in the same batch (`exclude_ids`). Intentionally does NOT adopt
        unknown prior-turn tasks from `list`, because Agy's list JSON omits `IsDaemon`
        and could otherwise pull prior-turn daemon servers/crons into post-settle hold.
        """
        if not snapshot.authoritative:
            return False
        keep = set(snapshot.running_task_ids) | set(exclude_ids)
        return self.clear_all_tasks(exclude_ids=keep, terminal_ts=event_ts)

    def clear_all_timers(self, *, exclude_ids: set[str] | frozenset[str] = frozenset()) -> bool:
        cleared = False
        for tid, info in list(self.tasks.items()):
            if info.get("kind") == "timer" and tid not in exclude_ids:
                self.tasks.pop(tid, None)
                self.finished_task_ids.add(tid)
                cleared = True
        for tid in list(self.wire_timer_hints):
            if tid not in exclude_ids:
                self.wire_timer_hints.pop(tid, None)
                self.finished_task_ids.add(tid)
        if cleared:
            self.timer_clear_seq += 1
        return cleared

    def clear_timers_for_sender(self, sender: str, msg_ts: float, *, is_high_priority: bool = False) -> bool:
        sender_low = sender.strip().lower()
        cleared = False
        for tid, info in list(self.tasks.items()):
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
                self.tasks.pop(tid, None)
                self.finished_task_ids.add(tid)
                cleared = True
        if cleared:
            self.timer_clear_seq += 1
        return cleared

    def clear_timers_before(self, msg_ts: float) -> bool:
        cleared = False
        for tid, info in list(self.tasks.items()):
            if info.get("kind") == "timer" and float(info.get("created_ts", 0.0)) <= msg_ts:
                self.tasks.pop(tid, None)
                self.finished_task_ids.add(tid)
                self.task_terminal_ts[tid] = msg_ts
                cleared = True
        if cleared:
            self.timer_clear_seq += 1
        return cleared

    def clear_timers_after_prompt_wake(self, *, only_cancel_on_wake: bool = True) -> bool:
        cleared = False
        for tid, info in list(self.tasks.items()):
            if info.get("kind") != "timer":
                continue
            if not info.get("armed_in_prompt", True):
                continue
            if only_cancel_on_wake and not info.get("cancel_on_wake", False):
                continue
            self.tasks.pop(tid, None)
            self.finished_task_ids.add(tid)
            cleared = True
        if cleared:
            self.timer_clear_seq += 1
        return cleared

    def prune_expired_timers(self, now_wall: float, *, grace_seconds: float = _SCHEDULE_WAIT_GRACE_SECONDS) -> bool:
        expired = False
        for tid, info in list(self.tasks.items()):
            if info.get("kind") == "timer" and now_wall > float(info["deadline_wall"]) + float(grace_seconds):
                self.tasks.pop(tid, None)
                self.finished_task_ids.add(tid)
                expired = True
        if expired:
            self.timer_clear_seq += 1
        return expired

    def apply_generic_done_signal(
        self,
        signal: TaskStatusSignal | TaskListSnapshotSignal | TaskTerminalSignal | None,
        *,
        created_ts: float,
    ) -> bool:
        if signal is None:
            return False
        if isinstance(signal, TaskStatusSignal):
            if signal.state == "running":
                return self.ensure_command_running(signal.task_id, created_ts)
            return self.mark_finished(signal.task_id, terminal_ts=created_ts)
        if isinstance(signal, TaskListSnapshotSignal):
            return self.reconcile_list_snapshot(signal, event_ts=created_ts)
        if isinstance(signal, TaskTerminalSignal):
            return self.mark_finished(signal.task_id, terminal_ts=created_ts)
        return False

    def reconcile_wire_events(
        self,
        events: list[tuple[int, str, dict[str, Any]]],
        *,
        now_wall: float,
    ) -> bool:
        """Apply authoritative wire-side task lifecycle events into the monotonic task store."""
        if not events:
            return False
        changed = False
        for idx, (seq, kind, payload) in enumerate(events):
            ev_sid = payload.get("session_id")
            if isinstance(ev_sid, str) and ev_sid and ev_sid != self.session_id:
                continue
            if kind == "daemon":
                task_id = str(payload.get("task_id") or "")
                if self.mark_daemon(task_id):
                    changed = True
            elif kind == "timer":
                task_id = str(payload.get("task_id") or "")
                if not task_id or task_id in self.daemon_task_ids or task_id in self.finished_task_ids:
                    continue
                dur = float(payload.get("duration") or _DEFAULT_CRON_WAIT_WINDOW_SECONDS)
                window = min(max(0.0, dur), _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                cancel_on_wake = bool(payload.get("cancel_on_wake", False))
                timer_cond = str(payload.get("timer_condition") or "").strip().lower()
                armed_in_prompt = bool(payload.get("armed_in_prompt", not self.prompt_settled))
                existing = self.tasks.get(task_id)
                if existing is not None:
                    created_ts = float(existing.get("created_ts", now_wall))
                    self.tasks[task_id] = {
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
                    self.wire_timer_hints[task_id] = {
                        "duration": window,
                        "cancel_on_wake": cancel_on_wake,
                        "timer_condition": timer_cond,
                        "armed_in_prompt": armed_in_prompt,
                    }
            elif kind == "running":
                task_id = str(payload.get("task_id") or "")
                if self.ensure_command_running(task_id, now_wall):
                    changed = True
            elif kind == "finish":
                task_id = str(payload.get("task_id") or "")
                if task_id:
                    had = task_id in self.tasks
                    self.mark_finished(task_id, terminal_ts=now_wall)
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
                if self.clear_all_timers(exclude_ids=protected_timers):
                    changed = True
            elif kind == "clear_all":
                protected = self._collect_later_started_ids(events[idx + 1 :], after_seq=seq)
                if self.clear_all_tasks(exclude_ids=protected, terminal_ts=now_wall):
                    changed = True
                self._mark_seen_ids_finished(payload.get("seen_task_ids"), exclude_ids=protected, ts=now_wall)
            elif kind == "list_snapshot":
                protected = self._collect_later_started_ids(events[idx + 1 :], after_seq=seq)
                raw_running = payload.get("running_task_ids")
                snap = TaskListSnapshotSignal(
                    running_task_ids=frozenset(str(x) for x in raw_running) if isinstance(raw_running, (set, frozenset, list, tuple)) else frozenset(),
                    session_id=str(payload.get("session_id") or ""),
                    authoritative=bool(payload.get("authoritative", True)),
                )
                if self.reconcile_list_snapshot(snap, exclude_ids=protected, event_ts=now_wall):
                    changed = True
                if snap.authoritative:
                    keep_ids = set(snap.running_task_ids) | protected
                    self._mark_seen_ids_finished(payload.get("seen_task_ids"), exclude_ids=keep_ids, ts=now_wall)
        return changed

    def _collect_later_started_ids(
        self,
        later_events: list[tuple[int, str, dict[str, Any]]],
        *,
        after_seq: int,
    ) -> set[str]:
        protected: set[str] = set()
        for later_seq, later_kind, later_payload in later_events:
            if later_seq > after_seq and later_kind in ("start", "timer", "running"):
                l_sid = later_payload.get("session_id")
                if isinstance(l_sid, str) and l_sid and l_sid != self.session_id:
                    continue
                l_tid = str(later_payload.get("task_id") or "")
                if l_tid:
                    protected.add(l_tid)
        return protected

    def _mark_seen_ids_finished(
        self,
        seen: Any,
        *,
        exclude_ids: set[str] | frozenset[str],
        ts: float,
    ) -> None:
        if not isinstance(seen, (set, frozenset)):
            return
        for seen_tid in seen:
            if isinstance(seen_tid, str) and seen_tid and seen_tid not in exclude_ids:
                self.finished_task_ids.add(seen_tid)
                prev = self.task_terminal_ts.get(seen_tid)
                if prev is None or ts > prev:
                    self.task_terminal_ts[seen_tid] = ts

    def summarize(self, now_wall: float) -> tuple[bool, int, bool, float | None, float | None, tuple[str, ...]]:
        """Return `(has_running_tasks, count, has_cmd_tasks, wait_rem, wait_dur, sorted_task_ids)`."""
        wait_rem: float | None = None
        wait_dur: float | None = None
        has_cmd_tasks = False
        for info in self.tasks.values():
            if info.get("kind") == "timer":
                rem = float(info["deadline_wall"]) - now_wall
                if wait_rem is None or rem > wait_rem:
                    wait_rem = rem
                dur = info.get("duration")
                if isinstance(dur, (int, float)) and (wait_dur is None or float(dur) > wait_dur):
                    wait_dur = float(dur)
            else:
                has_cmd_tasks = True
        return (
            bool(self.tasks),
            len(self.tasks),
            has_cmd_tasks,
            wait_rem,
            wait_dur,
            tuple(sorted(self.tasks)),
        )
