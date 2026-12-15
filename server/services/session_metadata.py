"""Lightweight GA-Hub session sidecar metadata.

This store must never contain conversation messages.  Live GeneraticAgent
instances and GA's raw archives remain the conversation truth sources.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import _paths
from .session_runtime_status import STATUS_IDLE


class SessionNotFoundError(KeyError):
    """Raised when a metadata record does not exist."""


ARCHIVE_ROW_ID_PREFIX = "archive-"


def stable_archive_id(archive_path: str | Path) -> str:
    """Deterministic pseudo-session id for archive-only metadata rows."""
    resolved = str(Path(archive_path).resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()
    return f"{ARCHIVE_ROW_ID_PREFIX}{digest}"


def is_archive_metadata_id(session_id: str | None) -> bool:
    """True for title-only rows, which are metadata rather than conversations.

    ``set_title_for_archive`` mints one per titled archive: it carries the
    title and never owns a runtime. Callers asking "does this archive belong
    to a session?" must exclude it, or renaming an unbound archive reads as a
    binding — the row then offers "open that session" and refuses its import.
    """
    return bool(session_id) and str(session_id).startswith(ARCHIVE_ROW_ID_PREFIX)


_store_locks_guard = threading.Lock()
_store_locks: dict[str, threading.RLock] = {}


def _shared_store_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _store_locks_guard:
        return _store_locks.setdefault(key, threading.RLock())


# Per-path parsed-document cache shared by every store instance on the same
# file: sessions.json is read on every submit/list/touch, and a full
# json.loads per call is the last uncached hot read in the hub. Keyed on
# (mtime_ns, size); single-process writes keep it coherent (all writers go
# through _write under the shared lock, which refreshes the cache in place).
_store_cache_guard = threading.Lock()
_store_caches: dict[str, dict[str, Any]] = {}


def _cache_slot(path: Path) -> dict[str, Any]:
    key = os.path.normcase(str(path.resolve()))
    with _store_cache_guard:
        return _store_caches.setdefault(key, {"sig": None, "data": None, "archive_index": None})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SessionMetadataStore:
    """Small, atomic JSON sidecar for session labels and preferences."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or (_paths.ADMIN_DATA / "session_metadata")
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.base_dir / "sessions.json"
        self._lock = _shared_store_lock(self.path)

    def _signature(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _read(self) -> dict[str, Any]:
        cache = _cache_slot(self.path)
        sig = self._signature()
        if sig is not None and cache["sig"] == sig and cache["data"] is not None:
            return cache["data"]
        if not self.path.exists():
            cache["sig"] = None
            cache["data"] = None
            cache["archive_index"] = None
            return {"schema_version": 1, "sessions": []}
        data = json.loads(self.path.read_text("utf-8"))
        if data.get("schema_version") not in {1, 2} or not isinstance(data.get("sessions"), list):
            raise ValueError("unsupported session metadata format")
        cache["sig"] = sig
        cache["data"] = data
        cache["archive_index"] = None
        return data

    def _write(self, data: dict[str, Any]) -> None:
        data["schema_version"] = 2
        tmp = self.path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
            # Refresh the shared cache with what we just wrote so the next
            # read (this store or a sibling instance) skips the re-parse.
            cache = _cache_slot(self.path)
            cache["sig"] = self._signature()
            cache["data"] = data
            cache["archive_index"] = None
        except BaseException:
            # _read hands out the cached dict and callers mutate it in place
            # before writing — a failed write must not leave the mutated
            # document serving as truth.
            cache = _cache_slot(self.path)
            cache["sig"] = None
            cache["data"] = None
            cache["archive_index"] = None
            raise
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._read()["sessions"]
            return [dict(row) for row in sorted(rows, key=lambda row: row["updated_at"], reverse=True)]

    def get(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            for row in self._read()["sessions"]:
                if row["id"] == session_id:
                    return dict(row)
        raise SessionNotFoundError(session_id)

    def create(
        self,
        *,
        title: str = "",
        llm_key: str | None = None,
        llm_index: int | None = None,
        kind: str = "user",
        session_id: str | None = None,
        theme_task: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            timestamp = _now()
            row = {
                # ``kind`` separates hub-owned system channels (
                # autonomous / scheduled tasks, created with explicit stable
                # ids) from user-created sessions. Rows written before the
                # field existed simply have none and always read as user.
                "id": session_id or uuid4().hex,
                "kind": kind,
                "title": title.strip(),
                "llm_key": llm_key,
                "llm_index": llm_index,
                "status": STATUS_IDLE,
                "archive_path": None,
                "project_name": None,
                "project_path": None,
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            if theme_task is not None:
                row["theme_task"] = theme_task
            data["sessions"].append(row)
            self._write(data)
            return dict(row)

    def ensure(
        self,
        session_id: str,
        *,
        title: str = "",
        kind: str = "user",
    ) -> tuple[dict[str, Any], bool]:
        """Return ``(row, created)`` for a stable-id session, creating it once.

        System channels use this to materialize their session row on first
        touch; the id is the channel key so the row is idempotent across
        restarts.
        """
        with self._lock:
            try:
                return self.get(session_id), False
            except SessionNotFoundError:
                return self.create(
                    session_id=session_id, title=title, kind=kind
                ), True

    def update(self, session_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            for row in data["sessions"]:
                if row["id"] == session_id:
                    if "title" in changes:
                        row["title"] = changes["title"].strip()
                    if "llm_key" in changes:
                        value = changes["llm_key"]
                        row["llm_key"] = value.strip() if isinstance(value, str) and value.strip() else None
                    if "llm_index" in changes:
                        row["llm_index"] = changes["llm_index"]
                    if "theme_task" in changes:
                        config = changes["theme_task"]
                        if config is None:
                            if (active := row.get("theme_task")) is not None:
                                row["previous_theme_task"] = active
                        else:
                            row.pop("previous_theme_task", None)
                        row["theme_task"] = config
                    if "project_name" in changes:
                        value = changes["project_name"]
                        row["project_name"] = value.strip() if isinstance(value, str) and value.strip() else None
                    if "project_path" in changes:
                        value = changes["project_path"]
                        row["project_path"] = value.strip() if isinstance(value, str) and value.strip() else None
                    self._write(data)
                    return dict(row)
        raise SessionNotFoundError(session_id)

    def touch(self, session_id: str) -> None:
        """Bump updated_at to mark real message activity (submit/btw/rewind)."""
        with self._lock:
            data = self._read()
            for row in data["sessions"]:
                if row["id"] == session_id:
                    row["updated_at"] = _now()
                    self._write(data)
                    return
        raise SessionNotFoundError(session_id)

    def bind_archive(self, session_id: str, archive_path: str | Path) -> dict[str, Any]:
        """Bind metadata to one GA-native archive without copying its messages."""
        path = str(Path(archive_path).resolve())
        with self._lock:
            data = self._read()
            for row in data["sessions"]:
                if row["id"] == session_id:
                    current = row.get("archive_path")
                    if current and str(Path(current).resolve()) != path:
                        raise ValueError(f"session {session_id!r} is already bound to another archive")
                    row["archive_path"] = path
                    row["updated_at"] = _now()
                    self._write(data)
                    return dict(row)
        raise SessionNotFoundError(session_id)

    def find_by_archive(self, archive_path: str | Path) -> dict[str, Any] | None:
        key = os.path.normcase(str(Path(archive_path).resolve()))
        with self._lock:
            data = self._read()
            cache = _cache_slot(self.path)
            index = cache.get("archive_index")
            if index is None:
                index = {}
                for row in data["sessions"]:
                    current = row.get("archive_path")
                    if current:
                        index.setdefault(os.path.normcase(str(Path(current).resolve())), row)
                cache["archive_index"] = index
            found = index.get(key)
            return dict(found) if found is not None else None

    def rotate_archive(self, session_id: str, archive_path: str | Path) -> dict[str, Any]:
        """Rebind a session to a replacement native archive (L2 recovery).

        Unlike ``bind_archive`` this intentionally overwrites an existing
        binding: it exists solely for the restore-recovery path, where the
        previously bound file proved unreadable and has already been backed
        up by the caller. The caller owns the old file's fate; this only
        swaps the pointer atomically under the store lock.
        """
        path = str(Path(archive_path).resolve())
        with self._lock:
            data = self._read()
            for row in data["sessions"]:
                if row["id"] == session_id:
                    row["archive_path"] = path
                    row["updated_at"] = _now()
                    self._write(data)
                    return dict(row)
        raise SessionNotFoundError(session_id)

    def upsert_archive(
        self,
        stable_id: str,
        archive_path: str | Path,
        *,
        title: str,
    ) -> dict[str, Any]:
        """Atomically create/update metadata identified by its resolved archive path."""
        path = str(Path(archive_path).resolve())
        with self._lock:
            data = self._read()
            timestamp = _now()
            for row in data["sessions"]:
                current = row.get("archive_path")
                if current and str(Path(current).resolve()) == path:
                    row["title"] = title.strip()
                    self._write(data)
                    return dict(row)
            for row in data["sessions"]:
                if row["id"] == stable_id:
                    current = row.get("archive_path")
                    if current and str(Path(current).resolve()) != path:
                        raise ValueError(
                            f"session {stable_id!r} is already bound to another archive"
                        )
                    row["archive_path"] = path
                    row["title"] = title.strip()
                    self._write(data)
                    return dict(row)
            row = {
                "id": stable_id,
                "title": title.strip(),
                "llm_key": None,
                "llm_index": None,
                "status": STATUS_IDLE,
                "archive_path": path,
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            data["sessions"].append(row)
            self._write(data)
            return dict(row)

    def delete_by_archive(self, archive_path: str | Path) -> bool:
        path = str(Path(archive_path).resolve())
        with self._lock:
            data = self._read()
            kept = []
            for row in data["sessions"]:
                current = row.get("archive_path")
                if not current or str(Path(current).resolve()) != path:
                    kept.append(row)
            if len(kept) == len(data["sessions"]):
                return False
            data["sessions"] = kept
            self._write(data)
            return True

    def delete(self, session_id: str) -> None:
        with self._lock:
            data = self._read()
            kept = [row for row in data["sessions"] if row["id"] != session_id]
            if len(kept) == len(data["sessions"]):
                raise SessionNotFoundError(session_id)
            data["sessions"] = kept
            self._write(data)

    def title_for_archive(self, archive_path: str | Path) -> str:
        """Display title of the archive-bound row, or '' when unbound."""
        row = self.find_by_archive(archive_path)
        return str(row["title"]) if row else ""

    def set_title_for_archive(self, archive_path: str | Path, title: str) -> dict[str, Any]:
        """Create/update the archive-bound row's title (user-assigned)."""
        return self.upsert_archive(
            stable_archive_id(archive_path), archive_path, title=title
        )
