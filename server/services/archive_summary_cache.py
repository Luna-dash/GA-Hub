"""Disk-backed cache for GA archive indexes and summary-first group projections.

Stores two lightweight tables under ``ADMIN_DATA / archive_summary_cache.sqlite3``:
1. ``archive_indexes``: keyed by normalized path + stat signature; avoids re-scanning
   multi-megabyte archives across backend restarts.
2. ``group_summaries``: content-addressed by BLAKE2b-128 of raw group bytes + tool_tail;
   immutable across tail appends and immune to rewind/truncation staleness.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import zlib

from .. import _paths

log = logging.getLogger(__name__)

# Version index semantics independently so old counts are rebuilt without evicting summaries.
_INDEX_SCHEMA_VERSION = 4
_GROUP_SUMMARY_SCHEMA_VERSION = 3
_MAX_INDEX_ROWS = 256
_MAX_GROUP_ROWS = 20_000
_PRUNE_INTERVAL = 200

_DB_LOCK = threading.Lock()
_INDEX_WRITE_COUNT = 0
_GROUP_WRITE_COUNT = 0


def _db_path() -> Path:
    return _paths.ADMIN_DATA / "archive_summary_cache.sqlite3"


def _connect() -> sqlite3.Connection | None:
    db_file = _db_path()
    try:
        db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_file), timeout=1.5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS archive_indexes (
                path_key TEXT PRIMARY KEY,
                sig_key TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                schema_version INTEGER NOT NULL,
                payload BLOB NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS group_summaries (
                content_hash TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                payload BLOB NOT NULL,
                last_used_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_group_summaries_last_used
                ON group_summaries(last_used_at DESC);
            CREATE INDEX IF NOT EXISTS idx_archive_indexes_updated
                ON archive_indexes(updated_at DESC);
            """
        )
        return conn
    except (OSError, sqlite3.Error) as exc:
        log.debug("archive_summary_cache unavailable: %s", exc)
        return None


def _pack(obj: Any) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=1)


def _unpack(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def _sig_key(sig: tuple[int, int, int, int, int]) -> str:
    return f"{sig[0]}:{sig[1]}:{sig[2]}:{sig[3]}:{sig[4]}"


def load_cached_index(
    path_key: str,
    sig: tuple[int, int, int, int, int],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(exact_match, previous_for_incremental)`` from SQLite cache."""
    expected_sig = _sig_key(sig)
    size = sig[4]
    with _DB_LOCK:
        conn = _connect()
        if conn is None:
            return None, None
        try:
            row = conn.execute(
                "SELECT sig_key, file_size, schema_version, payload "
                "FROM archive_indexes WHERE path_key=?",
                (path_key,),
            ).fetchone()
            if row is None or int(row[2]) != _INDEX_SCHEMA_VERSION:
                return None, None
            payload = _unpack(row[3])
            if str(row[0]) == expected_sig:
                return payload, None
            if int(row[1]) <= size:
                return None, payload
            return None, None
        except (sqlite3.Error, ValueError, TypeError, zlib.error):
            return None, None
        finally:
            conn.close()


def save_cached_index(
    path_key: str,
    sig: tuple[int, int, int, int, int],
    payload: dict[str, Any],
) -> None:
    global _INDEX_WRITE_COUNT
    sig_str = _sig_key(sig)
    size = int(sig[4])
    blob = _pack(payload)
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        if conn is None:
            return
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO archive_indexes
                    (path_key, sig_key, file_size, schema_version, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path_key) DO UPDATE SET
                        sig_key=excluded.sig_key,
                        file_size=excluded.file_size,
                        schema_version=excluded.schema_version,
                        payload=excluded.payload,
                        updated_at=excluded.updated_at
                    """,
                    (path_key, sig_str, size, _INDEX_SCHEMA_VERSION, blob, now),
                )
                _INDEX_WRITE_COUNT += 1
                if _INDEX_WRITE_COUNT >= _PRUNE_INTERVAL:
                    _INDEX_WRITE_COUNT = 0
                    conn.execute(
                        "DELETE FROM archive_indexes WHERE rowid IN "
                        "(SELECT rowid FROM archive_indexes ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                        (_MAX_INDEX_ROWS,),
                    )
        except sqlite3.Error as exc:
            log.debug("failed persisting archive index cache: %s", exc)
        finally:
            conn.close()


def load_cached_group_summaries(hashes: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Batch-fetch content-addressed summary groups from SQLite and refresh LRU timestamp."""
    if not hashes:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    hit_keys: list[str] = []
    with _DB_LOCK:
        conn = _connect()
        if conn is None:
            return out
        try:
            for idx in range(0, len(hashes), 400):
                batch = hashes[idx : idx + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT content_hash, payload FROM group_summaries "
                    f"WHERE schema_version=? AND content_hash IN ({placeholders})",
                    (_GROUP_SUMMARY_SCHEMA_VERSION, *batch),
                ).fetchall()
                for key, blob in rows:
                    try:
                        decoded = _unpack(blob)
                        if isinstance(decoded, list):
                            skey = str(key)
                            out[skey] = decoded
                            hit_keys.append(skey)
                    except (ValueError, TypeError, zlib.error):
                        continue
            if hit_keys:
                now = time.time()
                with conn:
                    for idx in range(0, len(hit_keys), 400):
                        batch = hit_keys[idx : idx + 400]
                        placeholders = ",".join("?" for _ in batch)
                        conn.execute(
                            f"UPDATE group_summaries SET last_used_at=? WHERE content_hash IN ({placeholders})",
                            (now, *batch),
                        )
            return out
        except sqlite3.Error:
            return out
        finally:
            conn.close()


def save_cached_group_summaries(entries: list[tuple[str, list[dict[str, Any]]]]) -> None:
    """Batch-persist newly projected summary groups."""
    global _GROUP_WRITE_COUNT
    if not entries:
        return
    now = time.time()
    packed = [
        (key, _GROUP_SUMMARY_SCHEMA_VERSION, _pack(items), now)
        for key, items in entries
    ]
    with _DB_LOCK:
        conn = _connect()
        if conn is None:
            return
        try:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO group_summaries (content_hash, schema_version, payload, last_used_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(content_hash) DO UPDATE SET
                        schema_version=excluded.schema_version,
                        payload=excluded.payload,
                        last_used_at=excluded.last_used_at
                    """,
                    packed,
                )
                _GROUP_WRITE_COUNT += len(packed)
                if _GROUP_WRITE_COUNT >= _PRUNE_INTERVAL:
                    _GROUP_WRITE_COUNT = 0
                    conn.execute(
                        "DELETE FROM group_summaries WHERE rowid IN "
                        "(SELECT rowid FROM group_summaries ORDER BY last_used_at DESC LIMIT -1 OFFSET ?)",
                        (_MAX_GROUP_ROWS,),
                    )
        except sqlite3.Error as exc:
            log.debug("failed persisting archive group summaries: %s", exc)
        finally:
            conn.close()


def normalize_cache_path(path_text: str) -> str:
    return os.path.normcase(os.path.abspath(path_text))
