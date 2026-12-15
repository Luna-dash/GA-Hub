"""Optional APScheduler triggers for theme-task sessions.

Theme tasks keep their own durable conversation history and live in
``SessionMetadataStore``. When a theme task enables ``theme_task.schedule``,
this lightweight domain registers a matching job on the shared ``SchedulerHost``
runtime and submits the default instruction straight into that session via
``SessionCoordinator``.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .core_contract import CoreRuntimeUnavailable
from .session_coordinator import AgentBusyError, SessionControlBusyError
from .session_metadata import SessionNotFoundError
from .task_scheduler import MISFIRE_GRACE_SECONDS

if TYPE_CHECKING:  # pragma: no cover
    from .session_lifecycle import SessionLifecycle

log = logging.getLogger(__name__)


def _local_tz():
    try:
        return datetime.now(timezone.utc).astimezone().tzinfo
    except Exception:
        return None


def validate_theme_schedule(schedule: dict[str, Any] | None) -> None:
    """Validate an optional theme-task schedule before persisting."""
    if not schedule or not schedule.get("enabled"):
        return
    kind = schedule.get("type") or "cron"
    if kind == "cron":
        expr = str(schedule.get("cron") or "").strip()
        if not expr:
            raise ValueError("cron expression must not be empty")
        tz = _local_tz()
        try:
            CronTrigger.from_crontab(expr, timezone=tz) if tz else CronTrigger.from_crontab(expr)
        except Exception as exc:
            raise ValueError(f"invalid cron expression {expr!r}: {exc}") from exc
    elif kind == "interval":
        mins = schedule.get("interval_minutes", 60)
        if not isinstance(mins, int) or isinstance(mins, bool) or mins < 1:
            raise ValueError("interval_minutes must be an integer >= 1")
    else:
        raise ValueError(f"unsupported schedule type: {kind!r}")


class ThemeScheduleService:
    """Reconciles theme-task optional schedules onto the shared APScheduler runtime."""

    def __init__(self, lifecycle: "SessionLifecycle", *, scheduler_runtime: Any) -> None:
        self._lifecycle = lifecycle
        self._sched = scheduler_runtime
        self._tz = _local_tz()
        self._lock = threading.RLock()
        self._stopped = True
        self._job_ids: set[str] = set()

    @staticmethod
    def _job_id(session_id: str) -> str:
        return f"theme_{session_id}"

    def start(self) -> None:
        with self._lock:
            self._stopped = False
            for row in self._lifecycle.store.list():
                if row.get("theme_task"):
                    self._sync_locked(row["id"], row)

    def sync_session(self, session_id: str, row: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._stopped:
                return
            if row is None:
                try:
                    row = self._lifecycle.store.get(session_id)
                except SessionNotFoundError:
                    self._remove_locked(session_id)
                    return
            self._sync_locked(session_id, row)

    def remove_session(self, session_id: str) -> None:
        with self._lock:
            self._remove_locked(session_id)

    def _remove_locked(self, session_id: str) -> None:
        jid = self._job_id(session_id)
        self._job_ids.discard(jid)
        try:
            self._sched.remove_job(jid)
        except Exception:
            pass

    def _sync_locked(self, session_id: str, row: dict[str, Any]) -> None:
        self._remove_locked(session_id)
        theme = row.get("theme_task")
        if not isinstance(theme, dict):
            return
        schedule = theme.get("schedule")
        if not isinstance(schedule, dict) or not schedule.get("enabled"):
            return
        jid = self._job_id(session_id)
        kind = schedule.get("type") or "cron"
        if kind == "cron":
            expr = str(schedule.get("cron") or "").strip()
            try:
                trigger = (
                    CronTrigger.from_crontab(expr, timezone=self._tz)
                    if self._tz
                    else CronTrigger.from_crontab(expr)
                )
            except Exception as exc:
                log.warning("bad theme cron %r for %s: %s", expr, session_id, exc)
                return
        elif kind == "interval":
            trigger = IntervalTrigger(minutes=max(1, int(schedule.get("interval_minutes") or 60)))
        else:
            return
        self._sched.add_job(
            self._fire,
            trigger,
            id=jid,
            args=[session_id],
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
            coalesce=True,
        )
        self._job_ids.add(jid)

    def _fire(self, session_id: str) -> bool:
        with self._lock:
            if self._stopped:
                return False
        try:
            row = self._lifecycle.store.get(session_id)
        except SessionNotFoundError:
            self.remove_session(session_id)
            return False
        theme = row.get("theme_task")
        if not isinstance(theme, dict):
            self.remove_session(session_id)
            return False
        schedule = theme.get("schedule")
        if not isinstance(schedule, dict) or not schedule.get("enabled"):
            self.remove_session(session_id)
            return False
        instruction = str(theme.get("instruction") or "").strip()
        llm_key = str(row.get("llm_key") or "").strip()
        if not instruction or not llm_key:
            log.warning("skipping scheduled theme task %s: missing instruction or llm_key", session_id)
            return False
        try:
            self._lifecycle.coordinator().submit(
                instruction,
                session_id=session_id,
                source="theme_schedule",
                llm_key=llm_key,
            )
            self._lifecycle.store.touch(session_id)
            return True
        except (AgentBusyError, SessionControlBusyError) as exc:
            log.info("scheduled theme task %s skipped (%s)", session_id, getattr(exc, "reason", type(exc).__name__))
            return False
        except CoreRuntimeUnavailable:
            log.warning("scheduled theme task %s skipped: core unavailable", session_id)
            return False
        except Exception:
            log.exception("scheduled theme task %s failed to submit", session_id)
            return False

    def shutdown(self, timeout: float = 5.0) -> bool:
        del timeout
        with self._lock:
            self._stopped = True
            for jid in list(self._job_ids):
                try:
                    self._sched.remove_job(jid)
                except Exception:
                    pass
            self._job_ids.clear()
        return True
