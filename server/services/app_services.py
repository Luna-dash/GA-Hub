"""Explicit ownership snapshot for process-lifetime GA-Hub services.

The domain services keep their compatibility singleton accessors for route
code, while FastAPI lifespan records the exact instances it actually created.
Status and shutdown paths can therefore observe/close existing owners without
using a getter that might construct fresh work during partial startup/teardown.
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import sys
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .agy_slow_lane import AgySlowTaskLane
    from .scheduler_host import SchedulerHost

log = logging.getLogger(__name__)


@dataclass(slots=True)
class AppServices:
    scheduler_host: SchedulerHost | None = None
    mykey_sync: Any | None = None
    agy_runtime: Any | None = None
    agy_slow_lane: AgySlowTaskLane | None = None
    agy_sessions: Any | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def get_or_create_agy_sessions(self, factory: Callable[[], Any]) -> Any:
        """Return the app-owned `AntiSessions` instance, creating it atomically once."""
        inst = self.agy_sessions
        if inst is not None:
            return inst
        with self._lock:
            inst = self.agy_sessions
            if inst is None:
                inst = factory()
                self.agy_sessions = inst
            return inst

    def clear(self) -> None:
        """Forget every owner before a new lifespan or after teardown."""
        with self._lock:
            self.scheduler_host = None
            self.mykey_sync = None
            self.agy_runtime = None
            self.agy_slow_lane = None
            self.agy_sessions = None

    def status_snapshot(self) -> dict[str, Any]:
        """Merge per-service status reports; failures degrade, never raise."""
        out: dict[str, Any] = {}
        if self.scheduler_host is not None:
            scheduler_status = self.scheduler_host.status()
            out["schedulers"] = scheduler_status
            count = scheduler_status.get("tasks", {}).get("schedule_count")
            if count is not None:
                out["tasks"] = {"schedule_count": count}
        if self.agy_slow_lane is not None:
            out["agy_slow_lane"] = self.agy_slow_lane.status_snapshot()
        return out

    def shutdown_all(self) -> None:
        """Close owned services in dependency order (producers first)."""
        host = self.scheduler_host
        if host is not None:
            try:
                if host.shutdown_all() is False:
                    log.warning("scheduler host shutdown exceeded its graceful deadline")
            except Exception:
                log.exception("scheduler host shutdown failed")
        if self.agy_slow_lane is not None:
            try:
                self.agy_slow_lane.shutdown()
            except Exception:
                log.exception("agy slow lane shutdown failed")
        if "server.services.agent_service" in sys.modules:
            try:
                peek = sys.modules["server.services.agent_service"].AgentService.peek_instance()
                if peek is not None and peek.shutdown() is False:
                    log.warning("lazy agent shutdown missed its graceful deadline")
            except Exception:
                log.exception("lazy agent shutdown failed")
        if self.agy_runtime is not None:
            try:
                self.agy_runtime.shutdown()
            except Exception:
                log.exception("agy runtime shutdown failed")
        elif "server.services.agy_runtime" in sys.modules:
            try:
                sys.modules["server.services.agy_runtime"].runtime.shutdown()
            except Exception:
                log.exception("agy runtime shutdown failed")
        if "server.services.ga_external_worker" in sys.modules:
            try:
                sys.modules["server.services.ga_external_worker"].shutdown_all()
            except Exception:
                log.exception("external GA worker shutdown failed")
        # Last: no service owns these children any more. Each service above
        # already stops the one it started; this is the catch-all for any
        # remaining managed children, and it is the graceful half of the
        # guarantee whose crash half is the kill-on-close job in child_job.
        try:
            from . import child_job

            child_job.reap_all()
        except Exception:
            log.exception("child process reap failed")
