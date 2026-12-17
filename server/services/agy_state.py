"""Instance-scoped runtime state and bounded LRU session cache for Agy (`AntiSessions`).

Wave 6.2 separates `AntiSessions`'s mutable in-memory state into two explicit owners:
1. `AgyRunRegistry`: active run lifecycles (`local_runs`, `live_run_sids`, `cancel_requested`,
   `live_events`, `live_event_seqs`, `live_events_evicted_before`, `extra_staging_dirs`,
   `steering_queued_ids`, `active_run_artifacts_ctx`). Entries are released ONLY when a run
   deterministically finishes or is cancelled — NEVER evicted by capacity pressure.
2. `AgySessionCache`: recoverable/completed session state (`session_checklists`,
   `session_contexts`, `terminal_states`, `artifact_list_cache`) backed by `OrderedDict` LRU
   containers (`max_sessions=256`, `max_artifacts=512`), skipping eviction for any session
   currently holding an active run in `AgyRunRegistry`.

Layering contract: zero `fastapi` or `pydantic` imports (`tests/test_import_direction.py`).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
import threading
import time
from typing import Any, Generic, TypeVar
import weakref

K = TypeVar("K")
V = TypeVar("V")

DEFAULT_SESSION_CACHE_MAX = 256
DEFAULT_ARTIFACT_CACHE_MAX = 512
DEFAULT_ARTIFACT_CACHE_TTL = 5.0


class _BoundedSessionLRU(OrderedDict, Generic[K, V]):
    """Thread-safe `OrderedDict` LRU that protects currently-active sessions from eviction."""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        max_entries_getter: Callable[[], int],
        is_protected: Callable[[K], bool] | None = None,
    ) -> None:
        super().__init__()
        self._lock = lock
        self._max_entries_getter = max_entries_getter
        self._is_protected = is_protected

    def __getitem__(self, key: K) -> V:
        with self._lock:
            val = super().__getitem__(key)
            self.move_to_end(key)
            return val

    def get(self, key: K, default: Any = None) -> Any:  # type: ignore[override]
        with self._lock:
            if super().__contains__(key):
                val = super().__getitem__(key)
                self.move_to_end(key)
                return val
            return default

    def __setitem__(self, key: K, value: V) -> None:
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            self._evict_if_needed_locked(exclude_key=key)

    def pop(self, key: K, *args: Any) -> Any:  # type: ignore[override]
        with self._lock:
            return super().pop(key, *args)

    def clear(self) -> None:
        with self._lock:
            super().clear()

    def _evict_if_needed_locked(self, *, exclude_key: K) -> None:
        cap = max(1, int(self._max_entries_getter()))
        if len(self) <= cap:
            return
        protected = self._is_protected
        to_evict: list[K] = []
        excess = len(self) - cap
        for candidate in self.keys():
            if len(to_evict) >= excess:
                break
            if candidate == exclude_key:
                continue
            if protected is not None and protected(candidate):
                continue
            to_evict.append(candidate)
        for victim in to_evict:
            super().pop(victim, None)


class AgyRunRegistry:
    """Deterministic active-run state owner; never capacity-evicted."""

    def __init__(self, *, lock: threading.RLock | None = None) -> None:
        self.lock = lock or threading.RLock()
        self.local_runs: set[tuple[Path, str]] = set()
        self.live_run_sids: dict[tuple[Path, str], str] = {}
        self.cancel_requested: set[tuple[Path, str]] = set()
        self.live_events: dict[tuple[Path, str], list[dict[str, Any]]] = {}
        self.live_event_seqs: dict[tuple[Path, str], list[int]] = {}
        self.live_events_evicted_before: dict[tuple[Path, str], int] = {}
        self.extra_staging_dirs: dict[tuple[Path, str], list[Path]] = {}
        self.steering_queued_ids: set[tuple[Path, str]] = set()
        self.active_run_artifacts_ctx: dict[
            tuple[Path, str],
            tuple[str | None, dict[str, list[int]] | None, set[str]],
        ] = {}

    def is_session_active(self, session_key: tuple[Path, str]) -> bool:
        """Return True if `session_key == (db_key, sid)` currently owns an active local run."""
        db_key, sid = session_key
        with self.lock:
            for (run_db_key, run_id), run_sid in self.live_run_sids.items():
                if run_db_key == db_key and run_sid == sid and (run_db_key, run_id) in self.local_runs:
                    return True
            return False


_LIVE_SESSION_CACHES: weakref.WeakSet[AgySessionCache] = weakref.WeakSet()


class AgySessionCache:
    """Bounded `OrderedDict` LRU cache for recoverable Agy session & artifact metadata."""

    def __init__(
        self,
        *,
        lock: threading.RLock | None = None,
        run_registry: AgyRunRegistry | None = None,
        max_sessions_getter: Callable[[], int] | None = None,
        max_artifacts_getter: Callable[[], int] | None = None,
        artifact_ttl_getter: Callable[[], float] | None = None,
    ) -> None:
        self.lock = lock or (run_registry.lock if run_registry is not None else threading.RLock())
        self._max_sessions_getter = max_sessions_getter or (lambda: DEFAULT_SESSION_CACHE_MAX)
        self._max_artifacts_getter = max_artifacts_getter or (lambda: DEFAULT_ARTIFACT_CACHE_MAX)
        self._artifact_ttl_getter = artifact_ttl_getter or (lambda: DEFAULT_ARTIFACT_CACHE_TTL)
        is_protected = run_registry.is_session_active if run_registry is not None else None

        self.terminal_states: _BoundedSessionLRU[tuple[Path, str], dict[str, Any]] = _BoundedSessionLRU(
            lock=self.lock,
            max_entries_getter=self._max_sessions_getter,
            is_protected=is_protected,
        )
        self.session_checklists: _BoundedSessionLRU[
            tuple[Path, str], tuple[list[dict[str, str]], str | None]
        ] = _BoundedSessionLRU(
            lock=self.lock,
            max_entries_getter=self._max_sessions_getter,
            is_protected=is_protected,
        )
        self.session_contexts: _BoundedSessionLRU[tuple[Path, str], tuple[int, int]] = _BoundedSessionLRU(
            lock=self.lock,
            max_entries_getter=self._max_sessions_getter,
            is_protected=is_protected,
        )
        self.artifact_cache_lock = threading.Lock()
        self.artifact_list_cache: OrderedDict[str, tuple[float, int, list[dict[str, Any]]]] = OrderedDict()
        _LIVE_SESSION_CACHES.add(self)

    def invalidate_artifact(self, cache_key: str) -> None:
        with self.artifact_cache_lock:
            self.artifact_list_cache.pop(cache_key, None)

    def get_cached_artifacts(
        self,
        cache_key: str,
        *,
        dir_mtime_ns: int,
        now: float | None = None,
    ) -> list[dict[str, Any]] | None:
        ts = time.monotonic() if now is None else now
        ttl = max(0.0, float(self._artifact_ttl_getter()))
        with self.artifact_cache_lock:
            cached = self.artifact_list_cache.get(cache_key)
            if cached is not None and cached[1] == dir_mtime_ns and (ts - cached[0]) < ttl:
                self.artifact_list_cache.move_to_end(cache_key)
                return [dict(row) for row in cached[2]]
        return None

    def put_cached_artifacts(
        self,
        cache_key: str,
        *,
        dir_mtime_ns: int,
        items: list[dict[str, Any]],
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        cap = max(1, int(self._max_artifacts_getter()))
        stored = [dict(row) for row in items]
        with self.artifact_cache_lock:
            if cache_key in self.artifact_list_cache:
                self.artifact_list_cache.move_to_end(cache_key)
            else:
                while len(self.artifact_list_cache) >= cap:
                    self.artifact_list_cache.popitem(last=False)
            self.artifact_list_cache[cache_key] = (ts, dir_mtime_ns, stored)


class _ClassTerminalStatesView:
    """Backwards-compatible class-level inspection/cleanup view across live `AgySessionCache`s."""

    def pop(self, key: tuple[Path, str], default: Any = None) -> Any:
        found = default
        for cache in list(_LIVE_SESSION_CACHES):
            val = cache.terminal_states.pop(key, None)
            if val is not None:
                found = val
        return found

    def __contains__(self, key: object) -> bool:
        return any(key in cache.terminal_states for cache in list(_LIVE_SESSION_CACHES))

    def clear(self) -> None:
        for cache in list(_LIVE_SESSION_CACHES):
            cache.terminal_states.clear()


_CLASS_TERMINAL_STATES_VIEW = _ClassTerminalStatesView()


class TerminalStatesDescriptor:
    """Returns instance `session_cache.terminal_states` on instances, or aggregate view on class."""

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return _CLASS_TERMINAL_STATES_VIEW
        return instance.session_cache.terminal_states
