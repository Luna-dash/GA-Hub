"""Generic scheduled task runner backed by APScheduler."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .. import _paths
from ..event_topics import (
    TASK_DELETE,
    TASK_DONE,
    TASK_ERROR,
    TASK_FIRED,
    TASK_UPSERT,
)
from .core_contract import CoreRuntimeUnavailable
from .event_bus import bus
from .file_tail import read_jsonl_matching_tail, read_jsonl_tail
from .session_coordinator import AgentBusyError
from .system_channels import SystemChannel
from .task_actions import ActionRegistry, execute
from .transcript_protocol import scan_transcript
from .watcher_registry import WatcherRegistry

log = logging.getLogger(__name__)

# Desktop machines sleep/boot late: without an explicit grace window a missed
# cron tick is silently discarded (APScheduler default misfire_grace_time=1s).
# 6h mirrors the GenericAgent scheduler's max_delay_hours default so a late
# boot still fires the same day, and coalesce collapses any backlog to one run.
MISFIRE_GRACE_SECONDS = 6 * 3600


def _local_tz():
    """Resolve the local timezone in a way APScheduler accepts."""
    try:
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).astimezone().tzinfo
    except Exception:
        return None


@dataclass
class TaskSchedule:
    id: str
    type: str = "cron"              # cron | interval
    enabled: bool = True
    prompt: str = ""
    cron: str = "0 8 * * *"
    interval_minutes: int = 60
    last_fired_at: int = 0
    fire_count: int = 0
    name: str = ""
    execution: dict = field(default_factory=lambda: {"kind": "agent"})

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TaskRun:
    id: str
    task_id: str
    task_name: str
    fired_at: int
    stream_id: str = ""
    finished_at: int = 0
    status: str = "running"         # running | done | error | timeout | cancelled | skipped
    prompt_preview: str = ""
    result_preview: str = ""
    note: str = ""
    has_result: bool = False
    result_text: str = ""
    execution_kind: str = "agent"
    llm_key: str | None = None
    exit_code: int | None = None

    def to_dict(self) -> dict:
        return {key: value for key, value in vars(self).items() if key != "result_text"}


class TaskScheduler:
    _instance: "TaskScheduler | None" = None
    _instance_creation_lock = threading.Lock()
    source = "scheduled_task"

    # The scheduled-task system channel: admission goes through the same
    # SessionCoordinator gate as web sessions (merge of the two chat chains);
    # ``channel`` duck-types the AgentService submit surface.
    def __init__(
        self,
        channel: SystemChannel,
        *,
        scheduler_runtime: Any | None = None,
    ):
        self.channel = channel
        self.schedules: dict[str, TaskSchedule] = {}
        self._tz = _local_tz()
        self._owns_sched = scheduler_runtime is None
        self._sched = (
            scheduler_runtime
            if scheduler_runtime is not None
            else (BackgroundScheduler(timezone=self._tz) if self._tz else BackgroundScheduler())
        )
        self._stop_event = threading.Event()
        self._watchers = WatcherRegistry(self._stop_event)
        self._admission_lock = threading.Lock()
        self._lock = threading.Lock()
        self._run_write_lock = threading.Lock()
        self.actions = ActionRegistry(Path(self._sched_file()).with_name("task_actions.json"))
        self._active: dict[str, TaskRun] = {}
        self._action_stops: dict[str, threading.Event] = {}
        self._load()

    @classmethod
    def peek_instance(cls) -> "TaskScheduler | None":
        """Return the active singleton without constructing one."""
        return cls._instance

    @classmethod
    def instance(
        cls,
        channel: SystemChannel | None = None,
        *,
        scheduler_runtime: Any | None = None,
    ) -> "TaskScheduler":
        if cls._instance is not None and cls._instance._stop_event.is_set():
            if not cls._instance.shutdown(timeout=0):
                raise RuntimeError("previous task scheduler is still shutting down")
        if cls._instance is None:
            with cls._instance_creation_lock:
                if cls._instance is None:
                    assert channel is not None
                    cls._instance = cls(channel, scheduler_runtime=scheduler_runtime)
        return cls._instance

    # ── persistence ──────────────────────────────────────────────
    def _sched_file(self) -> str:
        return str(_paths.tasks_schedules_file())

    def _runs_file(self) -> str:
        return str(_paths.tasks_runs_file())

    def _result_file(self, run_id: str) -> Path:
        return Path(self._runs_file()).with_suffix("") / f"{run_id}.txt"

    def _load(self) -> None:
        path = self._sched_file()
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.loads(fh.read())
            allowed = {f.name for f in TaskSchedule.__dataclass_fields__.values()}
            for raw in data.get("schedules", []):
                # tolerate unknown keys from older builds (e.g. removed SMTP fields)
                clean = {k: v for k, v in raw.items() if k in allowed}
                sch = TaskSchedule(**clean)
                self.schedules[sch.id] = sch
        except Exception as e:
            log.exception("failed to load schedules: %s", e)

    def _persist(self) -> None:
        path = self._sched_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {"schedules": [s.to_dict() for s in self.schedules.values()]},
                f,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(tmp, path)

    def _record_run(self, run: TaskRun) -> None:
        if run.result_text:
            result_path = self._result_file(run.id)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = result_path.with_suffix(".tmp")
            tmp.write_text(run.result_text, encoding="utf-8", newline="")
            os.replace(tmp, result_path)
        runs_path = self._runs_file()
        with self._run_write_lock:
            os.makedirs(os.path.dirname(runs_path), exist_ok=True)
            with open(runs_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(run.to_dict(), ensure_ascii=False) + "\n")

    def get_run_result(self, run_id: str) -> str | None:
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            return None
        try:
            return self._result_file(run_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    # ── lifecycle ────────────────────────────────────────────────
    def panel_status(self) -> dict[str, int | bool]:
        """Return read-only scheduler state without touching APScheduler jobs."""
        with self._lock:
            return {
                "running": self._sched.running and not self._stop_event.is_set(),
                "total": len(self.schedules),
                "enabled": sum(1 for item in self.schedules.values() if item.enabled),
            }

    def start(self) -> None:
        if self._watchers.stopping:
            self._watchers.reset()
        if not self._sched.running:
            self._sched.start()
        for s in self.schedules.values():
            self._install_job(s)

    def shutdown(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        admission_stopped = True
        admission_lock = getattr(self, "_admission_lock", None)
        if admission_lock is not None:
            admission_stopped = admission_lock.acquire(
                timeout=max(0.0, deadline - time.monotonic())
            )
            if admission_stopped:
                admission_lock.release()
        watchers = getattr(self, "_watchers", None)
        if watchers is not None and admission_stopped:
            watchers.request_stop()
        if getattr(self, "_owns_sched", True):
            try:
                scheduler = getattr(self, "_sched", None)
                if scheduler is not None:
                    scheduler.shutdown(wait=False)
            except Exception:
                pass
        if watchers is None:
            watchers_stopped = True
        elif admission_stopped:
            watchers_stopped = watchers.shutdown(
                timeout=max(0.0, deadline - time.monotonic())
            )
        else:
            # An in-flight fire still owns admission and must be allowed to
            # register its watcher after this timed-out shutdown returns.
            # stop_event already asks that watcher to exit promptly.
            watchers_stopped = False
        stopped = admission_stopped and watchers_stopped
        if stopped and type(self)._instance is self:
            type(self)._instance = None
        return stopped

    # ── job management ───────────────────────────────────────────
    def _job_id(self, sch_id: str) -> str:
        return f"task_{sch_id}"

    def _install_job(self, s: TaskSchedule) -> None:
        jid = self._job_id(s.id)
        try:
            self._sched.remove_job(jid)
        except Exception:
            pass
        if not s.enabled:
            return
        if s.type == "cron":
            try:
                trig = (
                    CronTrigger.from_crontab(s.cron, timezone=self._tz)
                    if self._tz
                    else CronTrigger.from_crontab(s.cron)
                )
            except Exception as e:
                log.warning("bad cron %r: %s", s.cron, e)
                return
            self._sched.add_job(
                self._fire_scheduled,
                trig,
                id=jid,
                args=[s.id],
                replace_existing=True,
                misfire_grace_time=MISFIRE_GRACE_SECONDS,
                coalesce=True,
            )
        elif s.type == "interval":
            self._sched.add_job(
                self._fire_scheduled,
                IntervalTrigger(minutes=max(1, int(s.interval_minutes))),
                id=jid,
                args=[s.id],
                replace_existing=True,
                misfire_grace_time=MISFIRE_GRACE_SECONDS,
                coalesce=True,
            )

    # ── triggers ─────────────────────────────────────────────────
    def _fire_scheduled(self, schedule_id: str) -> dict:
        return self._fire(schedule_id, automatic=True)

    def trigger_now(self, schedule_id: str) -> dict:
        if schedule_id not in self.schedules:
            raise KeyError(schedule_id)
        return self._fire(schedule_id)

    def _fire(self, schedule_id: str, *, automatic: bool = False) -> dict:
        with self._admission_lock:
            with self._lock:
                if self._stop_event.is_set():
                    return {"error": "shutting_down"}
                schedule = self.schedules.get(schedule_id)
                if schedule is None:
                    return {"error": "not_found"}
                if automatic and not schedule.enabled:
                    return {"error": "disabled"}
                now = int(time.time())
                if schedule_id in self._active:
                    return self._skip_or_reject(schedule, now, "already_running", automatic)
                spec = schedule.execution
                kind = spec.get("kind", "agent")
                if kind == "agent":
                    try:
                        model = spec.get("llm_key")
                        options = {"llm_key": model} if model else {}
                        handle = self.channel.submit(schedule.prompt, source=self.source, **options)
                    except AgentBusyError as exc:
                        return self._skip_or_reject(schedule, now, exc.reason, automatic)
                    except CoreRuntimeUnavailable:
                        return self._record_rejection(schedule, now, "core_unavailable")
                    except ValueError as exc:
                        return self._record_rejection(schedule, now, str(exc))
                    run = TaskRun(
                        id=uuid.uuid4().hex,
                        task_id=schedule.id,
                        task_name=schedule.name,
                        fired_at=now,
                        stream_id=handle.stream_id,
                        prompt_preview=schedule.prompt[:160],
                        llm_key=model or getattr(handle, "task_llm_key", None),
                    )
                    event = {
                        "task_id": schedule.id,
                        "task_name": schedule.name,
                        "run_id": run.id,
                        "stream_id": handle.stream_id,
                        "fired_at": now,
                    }
                elif kind == "action":
                    try:
                        entry, command = self.actions.resolve(spec["action_id"], spec.get("args", {}))
                    except (KeyError, ValueError) as exc:
                        return self._record_rejection(schedule, now, str(exc))
                    run = TaskRun(
                        uuid.uuid4().hex,
                        schedule.id,
                        schedule.name,
                        now,
                        execution_kind="action",
                    )
                    event = dict(
                        task_id=schedule.id,
                        task_name=schedule.name,
                        run_id=run.id,
                        fired_at=now,
                        execution_kind="action",
                    )
                else:
                    return self._record_rejection(schedule, now, "unknown_execution_kind")
                schedule.last_fired_at = now
                schedule.fire_count += 1
                self._persist()
                self._active[schedule_id] = run
                action_stop = threading.Event() if kind == "action" else None
                if action_stop is not None:
                    self._action_stops[run.id] = action_stop

            def watch(stop: threading.Event) -> None:
                try:
                    if action_stop is not None:
                        self._run_action(run, entry, command, action_stop, stop)
                    else:
                        while not self._run_finished(handle):
                            if stop.wait(2):
                                return
                            if time.time() > (run.fired_at + 60 * 60):
                                run.status = "timeout"
                                run.note = "watch_timeout"
                                break
                        if not stop.is_set():
                            self._finalize_run(run, handle)
                except Exception as exc:
                    log.exception("task watch failed for %s", run.id)
                    if kind == "action":
                        run.status, run.note = "error", "action execution failed; see server log"
                        self._finish_action(run)
                    else:
                        self._on_watch_crash(run, stop, exc)
                finally:
                    self._release_run(schedule_id, run.id)

            bus.publish(TASK_FIRED, event)
            try:
                started = self._watchers.start(watch, name=f"task-watch-{run.id[:8]}")
            except Exception:
                self._release_run(schedule_id, run.id)
                raise
            if not started:
                self._release_run(schedule_id, run.id)
                return {"error": "shutting_down"}
            return {"run_id": run.id, "stream_id": run.stream_id or None}

    def _release_run(self, schedule_id: str, run_id: str) -> None:
        with self._lock:
            self._active.pop(schedule_id, None)
            self._action_stops.pop(run_id, None)

    def cancel_action(self, run_id: str) -> bool:
        with self._lock:
            stop = self._action_stops.get(run_id)
            if stop is None:
                return False
            stop.set()
            return True

    def _skip_or_reject(self, schedule: TaskSchedule, now: int, reason: str, automatic: bool) -> dict:
        if automatic:
            return self._record_rejection(schedule, now, reason, status="skipped")
        return {"error": reason}

    def _record_rejection(self, schedule: TaskSchedule, now: int, reason: str, *, status: str = "error") -> dict:
        # APScheduler discards callback return values; retain durable diagnostics.
        run = TaskRun(
            uuid.uuid4().hex,
            schedule.id,
            schedule.name,
            now,
            finished_at=int(time.time()),
            status=status,
            note=reason,
            execution_kind=schedule.execution.get("kind", "agent"),
            llm_key=schedule.execution.get("llm_key"),
        )
        self._record_run(run)
        bus.publish(TASK_DONE if status == "skipped" else TASK_ERROR, run.to_dict())
        return {"error": reason}

    def _run_action(self, run: TaskRun, entry: Any, command: list[str], stop: threading.Event, shutdown: threading.Event) -> None:
        if stop.is_set() or shutdown.is_set():
            run.status = "cancelled"
        else:
            run.status, run.exit_code, run.result_text = execute(entry, command, stop, shutdown=shutdown)
        self._finish_action(run)

    def _finish_action(self, run: TaskRun) -> None:
        run.finished_at = int(time.time())
        run.has_result = bool(run.result_text)
        run.result_preview = run.result_text[:500]
        self._record_run(run)
        bus.publish(TASK_ERROR if run.status == "error" else TASK_DONE, run.to_dict())

    @staticmethod
    def _run_finished(handle: Any) -> bool:
        return bool(getattr(handle, "run_finished", handle.finished))

    def _finalize_run(self, run: TaskRun, handle: Any) -> None:
        run.finished_at = int(time.time())
        if self._run_finished(handle):
            outcome = getattr(handle, "run_outcome", "completed")
            run.status = {"completed": "done", "cancelled": "cancelled"}.get(outcome, "error")
            if run.status == "done":
                # An empty final retry is meaningful: never fall back to an earlier attempt.
                raw = getattr(handle, "run_final_text", getattr(handle, "final_text", ""))
                run.result_text = extract_task_result(raw)
                run.has_result = bool(run.result_text)
                run.result_preview = run.result_text[:500]

        def commit_done() -> None:
            self._record_run(run)
            bus.publish(TASK_ERROR if run.status == "error" else TASK_DONE, run.to_dict())

        self._watchers.run_if_active(commit_done)

    def _on_watch_crash(self, run: TaskRun, stop_event: threading.Event, exc: Exception) -> None:
        if stop_event.is_set():
            return
        run.status = "error"
        run.finished_at = int(time.time())
        run.note = str(exc)[:400]

        def commit_error() -> None:
            self._record_run(run)
            bus.publish(TASK_ERROR, run.to_dict())

        self._watchers.run_if_active(commit_error)

    # ── CRUD ─────────────────────────────────────────────────────
    def list(self) -> list[dict]:
        # Concurrent upsert/delete mutate self.schedules under _lock; an
        # unlocked sorted(values()) can hit "dictionary changed size".
        with self._lock:
            return [s.to_dict() for s in sorted(self.schedules.values(), key=lambda s: s.id)]

    def upsert(self, payload: dict) -> TaskSchedule:
        sid = payload.get("id") or f"task_{uuid.uuid4().hex[:8]}"
        with self._lock:
            existing = self.schedules.get(sid)
            base = existing.to_dict() if existing else {}
            base.update({k: v for k, v in payload.items() if v is not None})
            base["id"] = sid
            spec = base.get("execution") or {"kind": "agent"}
            if spec.get("kind") == "action":
                self.actions.resolve(spec["action_id"], spec.get("args", {}))
            elif not (base.get("prompt") or "").strip():
                raise ValueError("agent task requires a nonempty prompt")
            if base.get("type") == "interval" and base.get("interval_minutes", 60) < 1:
                raise ValueError("interval_minutes must be at least 1")
            base["execution"] = spec
            if not base.get("cron"):
                base["cron"] = "0 8 * * *"
            allowed = {f.name for f in TaskSchedule.__dataclass_fields__.values()}
            clean = {k: v for k, v in base.items() if k in allowed}
            sch = TaskSchedule(**clean)
            if sch.enabled and sch.type == "cron":
                # Validate BEFORE persisting: a silently uninstalled cron job
                # used to answer 200 and then never fire.
                try:
                    (
                        CronTrigger.from_crontab(sch.cron, timezone=self._tz)
                        if self._tz
                        else CronTrigger.from_crontab(sch.cron)
                    )
                except Exception as exc:
                    raise ValueError(f"invalid cron expression {sch.cron!r}: {exc}") from exc
            self.schedules[sid] = sch
            self._persist()
            self._install_job(sch)
        bus.publish(TASK_UPSERT, sch.to_dict())
        return sch

    def delete(self, sid: str) -> bool:
        with self._lock:
            if sid not in self.schedules:
                return False
            try:
                self._sched.remove_job(self._job_id(sid))
            except Exception:
                pass
            del self.schedules[sid]
            self._persist()
        bus.publish(TASK_DELETE, {"id": sid})
        return True

    def list_runs(self, limit: int = 100, task_id: str | None = None) -> list[dict]:
        with self._lock:
            active = [
                run.to_dict()
                for run in self._active.values()
                if run.status == "running" and (task_id is None or run.task_id == task_id)
            ]
        runs_path = self._runs_file()
        if not os.path.isfile(runs_path):
            rows: list[dict] = []
        elif task_id is None:
            try:
                rows = read_jsonl_tail(runs_path, limit)
            except Exception as exc:
                log.warning("failed to read runs: %s", exc)
                rows = []
        else:
            try:
                rows = read_jsonl_matching_tail(runs_path, limit, lambda row: row.get("task_id") == task_id)
            except OSError as exc:
                log.warning("failed to read task runs: %s", exc)
                rows = []
        recorded = {row["id"] for row in rows}
        return sorted(
            rows + [row for row in active if row["id"] not in recorded],
            key=lambda row: row["fired_at"],
            reverse=True,
        )[:limit]


_FINAL_MARKER_RE = re.compile(
    r"^[ \t]*(?:(?P<fence>`{3,5})[ \t]*\r?\n)?"
    r"\[Info\][ \t]*Final response to user\.[ \t]*"
    r"(?(fence)\r?\n[ \t]*(?P=fence)[ \t]*)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_SHORT_TURN_RE = re.compile(
    r"^[ \t]*(?:\*\*)?Turn \d+ \.\.\.(?:\*\*)?[ \t]*(?:\r?\n|$)",
    re.IGNORECASE | re.MULTILINE,
)
_STATUS_LINE_RE = re.compile(
    r"^[ \t]*\[(?:Info|Warn|Error|Status|Stdout|Stderr|系统)\][^\r\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
_INLINE_BACKTICK_FENCE_RE = re.compile(r"^[ \t]*`{3,}[^`\r\n]*`[^\r\n]*(?:\r?\n|$)")


def _scan_task_nodes(source: str) -> list[dict[str, Any]]:
    """Run ``scan_transcript``, correcting CommonMark inline-code lines misread as fences."""
    out: list[dict[str, Any]] = []
    for node in scan_transcript(source):
        if node["kind"] == "code" and (m := _INLINE_BACKTICK_FENCE_RE.match(node["raw"])):
            out.append({"kind": "text", "raw": node["raw"][: m.end()]})
            rest = node["raw"][m.end() :]
            if rest:
                out.extend(_scan_task_nodes(rest))
            continue
        out.append(node)
    return out


def extract_task_result(raw: str) -> str:
    """Identify final answer prose, not earlier turns, tool output or progress summaries."""
    text = (raw or "").strip()
    if not text:
        return ""
    # Truncate at the first top-level legacy final-response marker (bare fence or
    # standalone line), preserving identical text inside user fenced code blocks.
    turn_nodes: list[dict[str, Any]] = []
    for node in _scan_task_nodes(text):
        kind = node["kind"]
        chunk = node["raw"]
        if kind == "code":
            if _FINAL_MARKER_RE.fullmatch(chunk.strip()):
                break
            turn_nodes.append(node)
        elif kind == "turn":
            turn_nodes.clear()
        elif kind == "text":
            if m_final := _FINAL_MARKER_RE.search(chunk):
                chunk = chunk[: m_final.start()]
                if chunk:
                    matches = list(_SHORT_TURN_RE.finditer(chunk))
                    if matches:
                        turn_nodes.clear()
                        chunk = chunk[matches[-1].end() :]
                    if chunk:
                        turn_nodes.append({"kind": "text", "raw": chunk})
                break
            matches = list(_SHORT_TURN_RE.finditer(chunk))
            if matches:
                turn_nodes.clear()
                chunk = chunk[matches[-1].end() :]
            if chunk:
                turn_nodes.append({"kind": "text", "raw": chunk})
        else:
            turn_nodes.append(node)

    # Keep only prose/code emitted after the last tool call in the final turn.
    last_tool = -1
    for idx, node in enumerate(turn_nodes):
        if node["kind"] == "tool":
            last_tool = idx
    tail = turn_nodes[last_tool + 1 :]
    parts = [
        _STATUS_LINE_RE.sub("", node["raw"]) if node["kind"] == "text" else node["raw"]
        for node in tail
        if node["kind"] in ("text", "code")
    ]
    return "".join(parts).strip()
