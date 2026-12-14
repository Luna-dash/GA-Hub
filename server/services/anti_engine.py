"""Project-scoped Antigravity (agy) session & run engine over unified ACP."""
from __future__ import annotations

import asyncio
from bisect import bisect_right
import inspect
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .. import _paths
from ..event_topics import ANTI_RUNTIME
from ..instance_lock import admin_data_lock_held_by_other
from . import agy_models, agy_pricing, agy_profile, agy_protocol, agy_runtime, child_job, thought_translate
from .agy_profile import AgyProfileError as AntiError
from .agy_protocol import PERMISSION_MODES, default_permission_mode, should_skip_permissions
from .agy_runtime import AgyRuntimeManager, runtime as default_runtime
from .agy_usage import AgyLedger
from .anti_references import ReferenceError, prepare_inputs
from .event_bus import bus

log = logging.getLogger(__name__)

ACTIVE = frozenset({"submitting", "queued", "running", "unknown"})
TERMINAL = frozenset({"success", "rejected", "timeout", "rate_limited", "cli_error", "cancelled"})
DEFAULT_MODEL = "gemini-4-hydrogen-high"
DEFAULT_EFFORT = "high"
EFFORT_VARIANTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Empirically measured across 62 local Agy CHECKPOINT -> next PLANNER_RESPONSE steps
# (median base system+tools prompt overhead ~12.5k, median compact summary output ~5.5k).
_POST_COMPACT_BASE_OVERHEAD_TOKENS = 12_500
_POST_COMPACT_FALLBACK_SUMMARY_TOKENS = 5_500
_UNSET = object()


class _RunThoughtTranslator:
    """Non-blocking per-run background worker translating sealed thought paragraphs and completed thought blocks."""

    def __init__(self, translator: thought_translate.ThoughtTranslator, emit_fn: Any) -> None:
        self._translator = translator
        self._emit_fn = emit_fn
        self._state_lock = threading.Lock()
        self._steps: dict[int, dict[str, Any]] = {}
        self._queue: queue.Queue[tuple[str, int, int, str] | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _ensure_worker_locked(self) -> None:
        if self._thread is None:
            t = threading.Thread(target=self._run_worker, name="anti-thought-translate", daemon=True)
            self._thread = t
            t.start()

    def feed(self, step: dict[str, Any]) -> None:
        if self._stop_event.is_set():
            return
        idx = step.get("index")
        if not isinstance(idx, int):
            return
        text_delta = step.get("text_delta")
        raw_desc = step.get("description")
        step_state = step.get("state")
        is_closed = isinstance(step_state, str) and step_state in ("DONE", "FAILED", "ERROR", "CANCELLED")
        with self._state_lock:
            entry = self._steps.setdefault(
                idx,
                {
                    "raw": "",
                    "enqueued_paras": 0,
                    "ticker_results": {},
                    "summary_queued": False,
                    "closed": False,
                },
            )
            if isinstance(text_delta, str) and text_delta:
                entry["raw"] += text_delta
            elif isinstance(raw_desc, str) and raw_desc and not entry["raw"]:
                entry["raw"] = raw_desc
            if is_closed:
                entry["closed"] = True

            normalized = entry["raw"].replace("\r\n", "\n").replace("\r", "\n")
            blocks = thought_translate._PARAGRAPH_SPLIT_RE.split(normalized)
            sealed = blocks if entry["closed"] else blocks[:-1]
            while entry["enqueued_paras"] < len(sealed):
                p_idx = entry["enqueued_paras"]
                entry["enqueued_paras"] = p_idx + 1
                block_text = sealed[p_idx].strip()
                if block_text and thought_translate.needs_translation(block_text):
                    self._ensure_worker_locked()
                    self._queue.put(("ticker", idx, p_idx, block_text))

            if entry["closed"] and not entry["summary_queued"]:
                entry["summary_queued"] = True
                full_text = normalized.strip()
                if full_text and thought_translate.needs_translation(full_text):
                    self._ensure_worker_locked()
                    self._queue.put(("summary", idx, 0, full_text))

    def _run_worker(self) -> None:
        async def _drain() -> None:
            while not self._stop_event.is_set():
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    try:
                        item = await asyncio.to_thread(self._queue.get, True, 0.2)
                    except queue.Empty:
                        continue
                if item is None:
                    break
                mode, step_idx, para_idx, text = item
                if self._stop_event.is_set():
                    break
                try:
                    translated, _cached = await self._translator.translate_text(text, mode)  # type: ignore[arg-type]
                except Exception:
                    log.debug("Background thought translation failed (%s step %s)", mode, step_idx, exc_info=True)
                    continue
                if not translated or self._stop_event.is_set():
                    continue
                if mode == "ticker":
                    with self._state_lock:
                        entry = self._steps.get(step_idx)
                        if entry is None:
                            continue
                        entry["ticker_results"][para_idx] = translated
                        ticker_list = [
                            entry["ticker_results"][k]
                            for k in sorted(entry["ticker_results"])
                            if entry["ticker_results"][k]
                        ]
                    if ticker_list:
                        self._emit_fn({
                            "index": step_idx,
                            "kind": "thought",
                            "thought_ticker": ticker_list,
                        })
                else:
                    self._emit_fn({
                        "index": step_idx,
                        "kind": "thought",
                        "thought_summary": translated,
                    })

        try:
            asyncio.run(_drain())
        except Exception:
            log.debug("Thought translation background loop stopped", exc_info=True)

    def finish(self, *, wait_seconds: float = 0.15) -> None:
        with self._state_lock:
            thread = self._thread
        if thread is None:
            self._stop_event.set()
            return
        self._queue.put(None)
        if wait_seconds > 0:
            thread.join(timeout=wait_seconds)
        self._stop_event.set()


def _resolve_post_compact_context(
    *,
    prev_used: int,
    prev_size: int,
    latest_context: tuple[int, int] | None,
    fallback_context: tuple[int, int] | None,
    usage: dict[str, Any],
    answer: str | None,
) -> tuple[int, int]:
    """Return shrunk `(context_used, context_size)` after a successful `/compact` run."""
    baseline_before = prev_used if prev_used > 0 else int(usage.get("input_tokens") or 0)
    if latest_context is not None and (
        baseline_before <= 0 or latest_context[0] < max(1, int(baseline_before * 0.6))
    ):
        return latest_context

    summary_tokens = int(usage.get("output_tokens") or 0)
    if summary_tokens <= 0 and isinstance(answer, str) and answer.strip():
        summary_tokens = max(1_000, len(answer.strip()) // 3)
    if summary_tokens <= 0:
        summary_tokens = _POST_COMPACT_FALLBACK_SUMMARY_TOKENS
    est_used = summary_tokens + _POST_COMPACT_BASE_OVERHEAD_TOKENS
    if prev_used > 0 and est_used >= prev_used:
        est_used = max(1_000, min(prev_used - 1, summary_tokens)) if prev_used > 1_000 else prev_used
    est_size = (
        (latest_context[1] if latest_context and latest_context[1] > 0 else 0)
        or prev_size
        or (fallback_context[1] if fallback_context and fallback_context[1] > 0 else 0)
        or 1_000_000
    )
    return (est_used, est_size)


def project(name: str) -> tuple[Path, Path]:
    from frontends.gahub.bridge import workspace

    if not name or Path(name).name != name or name in {".", ".."} or not _paths.GA_ROOT:
        raise AntiError(404, "Registered project not found")
    item = workspace.get_workspace(name)
    if not item or not item.get("path"):
        raise AntiError(404, "Registered project not found")
    root = Path(item["path"]).resolve()
    if not root.is_dir():
        raise AntiError(409, "Project directory is unavailable")
    base = _paths.ga_layout_path("temp") / "project_artifacts"
    dest = base / name / "anti"
    if base.resolve() != base or dest.resolve() != dest:
        raise AntiError(409, "Project artifact directory must not redirect")
    return root, dest


def _prompt_title(prompt: str) -> str:
    text = " ".join(prompt.split())
    return text if len(text) <= 40 else text[:39].rstrip() + "…"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _outcome_for_status(status: str) -> Literal["completed", "cancelled", "failed"]:
    if status == "success":
        return "completed"
    if status == "cancelled":
        return "cancelled"
    return "failed"


class _RunEventBus:
    """In-memory condition bus for low-latency SSE streaming of active runs."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._ephemeral: dict[tuple[Path, str], list[tuple[int, dict[str, Any]]]] = {}
        self._next_seq: dict[tuple[Path, str], int] = {}
        self._versions: dict[tuple[Path, str], int] = {}
        self._finished_keys: set[tuple[Path, str]] = set()
        self._async_waiters: dict[
            tuple[Path, str],
            set[tuple[asyncio.AbstractEventLoop, asyncio.Event]],
        ] = {}

    def _has_update_locked(
        self,
        key: tuple[Path, str],
        *,
        after_eph_seq: int | None = None,
        after_version: int | None = None,
    ) -> bool:
        entries = self._ephemeral.get(key)
        has_unseen_eph = (
            bool(entries)
            if after_eph_seq is None
            else bool(entries and entries[-1][0] > after_eph_seq)
        )
        version_advanced = after_version is not None and self._versions.get(key, 0) > after_version
        return has_unseen_eph or version_advanced

    def notify(self, key: tuple[Path, str], *, finished: bool = False, ephemeral: dict[str, Any] | None = None) -> None:
        waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        with self._cond:
            self._versions[key] = self._versions.get(key, 0) + 1
            if ephemeral is not None:
                seq = self._next_seq.get(key, 0) + 1
                self._next_seq[key] = seq
                self._ephemeral.setdefault(key, []).append((seq, ephemeral))
            if finished:
                self._ephemeral.pop(key, None)
                self._next_seq.pop(key, None)
                self._finished_keys.add(key)
                # Evict only finished, inactive keys so active waiters never lose monotonic versions.
                if len(self._versions) > 1024:
                    for candidate in list(self._versions.keys()):
                        if len(self._versions) <= 512:
                            break
                        if (
                            candidate != key
                            and candidate in self._finished_keys
                            and candidate not in self._async_waiters
                            and candidate not in self._ephemeral
                        ):
                            self._versions.pop(candidate, None)
                            self._finished_keys.discard(candidate)
            else:
                self._finished_keys.discard(key)
            registered = self._async_waiters.pop(key, None)
            if registered:
                waiters = list(registered)
            self._cond.notify_all()
        for loop, ev in waiters:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass

    def version(self, key: tuple[Path, str]) -> int:
        with self._cond:
            return self._versions.get(key, 0)

    def ephemeral_after(self, key: tuple[Path, str], after_seq: int = 0) -> tuple[int, list[dict[str, Any]]]:
        with self._cond:
            entries = self._ephemeral.get(key, [])
            unseen = [payload for seq, payload in entries if seq > after_seq]
            latest = entries[-1][0] if entries else after_seq
            return max(after_seq, latest), unseen

    def has_ephemeral_after(self, key: tuple[Path, str], after_seq: int = 0) -> bool:
        with self._cond:
            entries = self._ephemeral.get(key, [])
            return bool(entries and entries[-1][0] > after_seq)

    def wait(
        self,
        key: tuple[Path, str],
        timeout: float = 0.8,
        *,
        after_eph_seq: int | None = None,
        after_version: int | None = None,
    ) -> None:
        with self._cond:
            if not self._has_update_locked(key, after_eph_seq=after_eph_seq, after_version=after_version):
                # SQLite holds the terminal state. The timeout covers missed notifications.
                self._cond.wait(timeout)

    async def wait_async(
        self,
        key: tuple[Path, str],
        timeout: float = 0.8,
        *,
        after_eph_seq: int | None = None,
        after_version: int | None = None,
    ) -> bool:
        """Async wait without occupying an executor thread during idle SSE streaming."""
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        waiter = (loop, ev)
        with self._cond:
            if self._has_update_locked(key, after_eph_seq=after_eph_seq, after_version=after_version):
                return True
            self._async_waiters.setdefault(key, set()).add(waiter)
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            with self._cond:
                bucket = self._async_waiters.get(key)
                if bucket is not None:
                    bucket.discard(waiter)
                    if not bucket:
                        self._async_waiters.pop(key, None)


_EVENT_BUS = _RunEventBus()
_PERF_COUNTER = time.perf_counter


class AntiSessions:
    _local_runs: set[tuple[Path, str]] = set()
    _live_run_sids: dict[tuple[Path, str], str] = {}
    _cancel_requested: set[tuple[Path, str]] = set()
    _live_events: dict[tuple[Path, str], list[dict[str, Any]]] = {}
    _live_event_seqs: dict[tuple[Path, str], list[int]] = {}
    _live_events_evicted_before: dict[tuple[Path, str], int] = {}
    _LIVE_EVENTS_TAIL_LIMIT = 512
    _extra_staging_dirs: dict[tuple[Path, str], list[Path]] = {}
    _steering_queued_ids: set[tuple[Path, str]] = set()
    _terminal_states: dict[tuple[Path, str], dict[str, Any]] = {}
    _session_checklists: dict[tuple[Path, str], tuple[list[dict[str, str]], str | None]] = {}
    _session_contexts: dict[tuple[Path, str], tuple[int, int]] = {}
    _active_run_artifacts_ctx: dict[tuple[Path, str], tuple[str | None, dict[str, list[int]] | None, set[str]]] = {}
    _local_lock = threading.RLock()
    _schema_lock = threading.Lock()
    _initialized_dbs: dict[Path, int] = {}
    _artifact_cache_lock = threading.Lock()
    _artifact_list_cache: OrderedDict[str, tuple[float, int, list[dict[str, Any]]]] = OrderedDict()
    _ARTIFACT_CACHE_TTL = 5.0
    _ARTIFACT_CACHE_MAX = 512
    _SESSION_CACHE_MAX = 256
    _EVENT_FLUSH_INTERVAL = 0.10
    _EVENT_FLUSH_BATCH_SIZE = 64

    def _is_cancel_requested(self, key: tuple[Path, str]) -> bool:
        with self._local_lock:
            return key in self._cancel_requested

    def __init__(
        self,
        db: Path | None = None,
        runtime: AgyRuntimeManager | None = None,
        thought_translator: Any = _UNSET,
    ):
        self.db = db or (_paths.ADMIN_DATA / "anti_sessions.sqlite3")
        self.runtime = runtime or default_runtime
        if thought_translator is not _UNSET:
            self._thought_translator = thought_translator
        elif db is None and runtime is None:
            self._thought_translator = thought_translate.get_thought_translator()
        else:
            self._thought_translator = None
        self._db_key = self.db.resolve()
        self.ledger = AgyLedger(self.db)
        set_wakeup = getattr(self.runtime, "set_async_wakeup_handler", None)
        if callable(set_wakeup):
            set_wakeup(
                str(self._db_key),
                self._handle_worker_async_wakeup,
                on_disconnect=self._handle_worker_async_disconnect,
            )
        set_approval = getattr(self.runtime, "set_approval_changed_handler", None)
        if callable(set_approval):
            set_approval(str(self._db_key), self._handle_worker_approval_changed)
        set_watch_state = getattr(self.runtime, "set_watch_state_handler", None)
        if callable(set_watch_state):
            set_watch_state(str(self._db_key), self._handle_worker_watch_state_changed)
        set_session_title = getattr(self.runtime, "set_session_title_handler", None)
        if callable(set_session_title):
            set_session_title(str(self._db_key), self._handle_worker_session_title)
        set_session_mode = getattr(self.runtime, "set_session_mode_handler", None)
        if callable(set_session_mode):
            set_session_mode(str(self._db_key), self._handle_worker_session_mode)
        set_session_context = getattr(self.runtime, "set_session_context_handler", None)
        if callable(set_session_context):
            set_session_context(str(self._db_key), self._handle_worker_session_context)

    def _initialize_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, workspace TEXT NOT NULL,
                title TEXT NOT NULL, conversation TEXT, updated_at TEXT, profile_id TEXT,
                queue_pause_reason TEXT, model TEXT, effort TEXT, mode TEXT, permission_mode TEXT,
                task_steps_json TEXT, task_focus TEXT, context_used INTEGER, context_size INTEGER,
                title_manual INTEGER NOT NULL DEFAULT 0,
                title_source TEXT NOT NULL DEFAULT 'empty'
            );
            CREATE TABLE IF NOT EXISTS profile_conversations (
                session_id TEXT NOT NULL, profile_id TEXT NOT NULL, conversation TEXT NOT NULL,
                PRIMARY KEY(session_id, profile_id)
            );
            CREATE TABLE IF NOT EXISTS queued_prompts (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                model TEXT,
                effort TEXT,
                references_json TEXT,
                attachments_json TEXT,
                mode TEXT,
                permission_mode TEXT,
                orchestrator_planner TEXT,
                orchestrator_executor TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_queued_prompts_session_pos
                ON queued_prompts(session_id, position);
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, operation TEXT NOT NULL,
                prompt TEXT NOT NULL, status TEXT NOT NULL, answer TEXT,
                artifact TEXT, sha256 TEXT, error TEXT, model TEXT, effort TEXT,
                references_json TEXT, error_detail TEXT, profile_id TEXT,
                attachments_json TEXT, mode TEXT, permission_mode TEXT, usage_json TEXT,
                started_at TEXT, finished_at TEXT, progress_messages_json TEXT,
                effective_model TEXT, fallback_notice TEXT, recovery_cursor_json TEXT,
                artifacts_json TEXT,
                UNIQUE(session_id, operation)
            );
            CREATE TABLE IF NOT EXISTS run_events (
                run_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(run_id, seq)
            );
            CREATE INDEX IF NOT EXISTS idx_runs_session_status ON runs(session_id, status);
            CREATE INDEX IF NOT EXISTS idx_queued_prompts_session ON queued_prompts(session_id);
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        run_columns = (
            "model", "effort", "references_json", "error_detail",
            "profile_id", "attachments_json", "mode", "permission_mode", "usage_json",
            "started_at", "finished_at", "progress_messages_json",
            "effective_model", "fallback_notice", "recovery_cursor_json", "artifacts_json",
        )
        if not set(run_columns).issubset(columns):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
                for column in run_columns:
                    if column not in columns:
                        conn.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
        session_columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        expected_session_cols = (
            "conversation",
            "updated_at",
            "profile_id",
            "queue_pause_reason",
            "model",
            "effort",
            "mode",
            "permission_mode",
            "task_steps_json",
            "task_focus",
            "context_used",
            "context_size",
            "title_manual",
            "title_source",
        )
        added_pref_cols = False
        if not set(expected_session_cols).issubset(session_columns):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                session_columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
                if "conversation" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN conversation TEXT")
                if "profile_id" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN profile_id TEXT")
                if "queue_pause_reason" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN queue_pause_reason TEXT")
                if "task_steps_json" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN task_steps_json TEXT")
                if "task_focus" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN task_focus TEXT")
                if "context_used" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN context_used INTEGER")
                if "context_size" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN context_size INTEGER")
                if "title_manual" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN title_manual INTEGER NOT NULL DEFAULT 0")
                for pref_col in ("model", "effort", "mode", "permission_mode"):
                    if pref_col not in session_columns:
                        conn.execute(f"ALTER TABLE sessions ADD COLUMN {pref_col} TEXT")
                        added_pref_cols = True
                if "updated_at" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN updated_at TEXT")
                    for sid, first_prompt in conn.execute("""
                        SELECT s.id, (SELECT r.prompt FROM runs r WHERE r.session_id=s.id ORDER BY r.rowid LIMIT 1)
                        FROM sessions s WHERE s.title='Anti'
                    """).fetchall():
                        conn.execute("UPDATE sessions SET title=? WHERE id=?", (_prompt_title(first_prompt or ""), sid))
                if "title_source" not in session_columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN title_source TEXT NOT NULL DEFAULT 'empty'")
                    # Lock every pre-existing titled session so semantic auto-title never overwrites
                    # sessions that were already named prior to one-shot title_source tracking.
                    conn.execute(
                        "UPDATE sessions SET title_manual=1, title_source='manual' "
                        "WHERE TRIM(COALESCE(title, '')) != ''"
                    )
        if added_pref_cols or conn.execute(
            "SELECT 1 FROM sessions WHERE model IS NULL AND effort IS NULL AND mode IS NULL AND permission_mode IS NULL LIMIT 1"
        ).fetchone():
            # Backfill legacy sessions once from their last recorded run so prior choices survive upgrade.
            legacy_rows = conn.execute(
                "SELECT id FROM sessions WHERE model IS NULL AND effort IS NULL AND mode IS NULL AND permission_mode IS NULL"
            ).fetchall()
            if legacy_rows:
                with conn:
                    for row in legacy_rows:
                        s_id = row[0]
                        last_run = conn.execute(
                            "SELECT model, effort, mode, permission_mode FROM runs WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
                            (s_id,),
                        ).fetchone()
                        if last_run is not None:
                            r_model, r_effort, r_mode, r_perm = last_run[0], last_run[1], last_run[2], last_run[3]
                            eff_mode = r_mode if r_mode in ("plan", "accept-edits") else "accept-edits"
                            eff_perm = default_permission_mode(eff_mode, r_perm)
                            conn.execute(
                                "UPDATE sessions SET model=?, effort=?, mode=?, permission_mode=? WHERE id=?",
                                (r_model, r_effort, eff_mode, eff_perm, s_id),
                            )
        self.ledger.ensure_schema(conn)
        # Clean up legacy impure `auto` permission_mode rows in place.
        has_legacy_auto = (
            conn.execute("SELECT 1 FROM sessions WHERE permission_mode='auto' LIMIT 1").fetchone()
            or conn.execute("SELECT 1 FROM runs WHERE permission_mode='auto' LIMIT 1").fetchone()
            or conn.execute("SELECT 1 FROM queued_prompts WHERE permission_mode='auto' LIMIT 1").fetchone()
        )
        if has_legacy_auto:
            with conn:
                conn.execute(
                    "UPDATE sessions SET permission_mode=CASE WHEN mode='plan' THEN 'approval-required' ELSE 'auto-accept-edits' END "
                    "WHERE permission_mode='auto'"
                )
                conn.execute(
                    "UPDATE runs SET permission_mode=CASE WHEN mode='plan' THEN 'approval-required' ELSE 'auto-accept-edits' END "
                    "WHERE permission_mode='auto'"
                )
                conn.execute(
                    "UPDATE queued_prompts SET permission_mode=CASE WHEN mode='plan' THEN 'approval-required' ELSE 'auto-accept-edits' END "
                    "WHERE permission_mode='auto'"
                )
        missing_convs = conn.execute(
            "SELECT id, profile_id FROM sessions "
            "WHERE (conversation IS NULL OR conversation='') "
            "AND EXISTS(SELECT 1 FROM profile_conversations pc WHERE pc.session_id=sessions.id)"
        ).fetchall()
        if missing_convs:
            with conn:
                for row in missing_convs:
                    s_id, s_pid = row[0], row[1]
                    conv_val = None
                    if isinstance(s_pid, str) and s_pid.strip():
                        found = conn.execute(
                            "SELECT conversation FROM profile_conversations WHERE session_id=? AND profile_id=?",
                            (s_id, s_pid.strip()),
                        ).fetchone()
                        if found and found[0]:
                            conv_val = found[0]
                    if not conv_val:
                        found = conn.execute(
                            "SELECT pc.conversation FROM runs ru "
                            "JOIN profile_conversations pc ON pc.session_id=ru.session_id AND pc.profile_id=ru.profile_id "
                            "WHERE ru.session_id=? ORDER BY ru.rowid DESC LIMIT 1",
                            (s_id,),
                        ).fetchone()
                        if found and found[0]:
                            conv_val = found[0]
                    if not conv_val:
                        found = conn.execute(
                            "SELECT conversation FROM profile_conversations WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
                            (s_id,),
                        ).fetchone()
                        if found and found[0]:
                            conv_val = found[0]
                    if conv_val:
                        conn.execute("UPDATE sessions SET conversation=? WHERE id=?", (conv_val, s_id))

    def connect(self):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        existed = self.db.exists()
        ctime = self.db.stat().st_ctime_ns if existed else None
        conn = sqlite3.connect(self.db, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-4000")
        if not existed or self._initialized_dbs.get(self._db_key) != ctime:
            with self._schema_lock:
                self._initialize_schema(conn)
                try:
                    new_ctime = self.db.stat().st_ctime_ns
                    self._initialized_dbs[self._db_key] = new_ctime
                    AgyLedger._initialized_dbs[self._db_key] = new_ctime
                except OSError:
                    pass
        else:
            conn.execute("PRAGMA synchronous=NORMAL")
        return closing(conn)

    @staticmethod
    def _validate_optional_profile(profile_id: str | None) -> str | None:
        if profile_id is None:
            return None
        cleaned = profile_id.strip()
        if not cleaned:
            return None
        _, profiles = agy_profile.snapshot()
        if not any(p.id == cleaned for p in profiles):
            raise AntiError(404, "找不到指定的 Agy 账号")
        return cleaned

    def models(self, allow_fallback: bool = True, profile_id: str | None = None, *, force_refresh: bool = False) -> dict:  # noqa: ARG002
        pid = self._validate_optional_profile(profile_id)
        info_fn = getattr(self.runtime, "models_catalog_info", None)
        if callable(info_fn):
            return info_fn(profile_id=pid, force_refresh=force_refresh)
        if pid is not None:
            try:
                return {"items": self.runtime.models(profile_id=pid)}
            except TypeError:
                pass
        return {"items": self.runtime.models()}

    def sync_models(self, profile_id: str | None = None) -> dict:
        pid = self._validate_optional_profile(profile_id)
        sync_fn = getattr(self.runtime, "sync_models", None)
        if callable(sync_fn):
            return sync_fn(profile_id=pid)
        return self.models(profile_id=pid, force_refresh=True)

    def commands(self, profile_id: str | None = None) -> dict:
        pid = self._validate_optional_profile(profile_id)
        fn = getattr(self.runtime, "commands", None)
        if not callable(fn):
            return {"items": []}
        if pid is not None:
            try:
                return {"items": fn(profile_id=pid)}
            except TypeError:
                pass
        return {"items": fn()}

    @staticmethod
    def _publish_anti_runtime(payload: dict[str, Any]) -> None:
        try:
            bus.publish(ANTI_RUNTIME, payload)
        except Exception:
            log.debug("Failed to publish anti runtime event", exc_info=True)

    def _enrich_session(self, item: dict) -> dict:
        fn = getattr(self.runtime, "session_connected", None)
        connected = bool(fn(str(self._db_key), item["id"])) if callable(fn) else False
        item["acp_connected"] = connected
        item["profile_id"] = None
        grants_fn = getattr(self.runtime, "session_grants", None)
        item["grants"] = list(grants_fn(str(self._db_key), item["id"])) if callable(grants_fn) else []
        sub_fn = getattr(self.runtime, "session_subagent_summary", None)
        if connected and callable(sub_fn):
            sub_info = sub_fn(str(self._db_key), item["id"]) or {}
            item["subagent_state"] = sub_info.get("subagent_state", "none")
            item["subagent_count"] = int(sub_info.get("subagent_count", 0) or 0)
            item["active_subagents"] = list(sub_info.get("active_subagents") or [])
            item["background_watching"] = bool(sub_info.get("background_watching", False))
        else:
            item["subagent_state"] = "none"
            item["subagent_count"] = 0
            item["active_subagents"] = []
            item["background_watching"] = False
        pending_fn = getattr(self.runtime, "session_pending_approvals", None)
        item["pending_approvals"] = (
            list(pending_fn(str(self._db_key), item["id"])) if callable(pending_fn) else []
        )
        with self._local_lock:
            live_checklist = self._session_checklists.get((self._db_key, item["id"]))
            live_context = self._session_contexts.get((self._db_key, item["id"]))
        if live_checklist is not None:
            item["task_steps"] = [dict(s) for s in live_checklist[0]]
            item["task_focus"] = live_checklist[1]
        if live_context is not None:
            item["context_used"], item["context_size"] = live_context
        conv_id = item.pop("_conversation", None)
        item["artifacts"] = self._list_artifacts_for_conversation(conv_id) if isinstance(conv_id, str) and conv_id else []
        if item.get("permission_mode") not in (None, *PERMISSION_MODES):
            item["permission_mode"] = default_permission_mode(str(item.get("mode") or "accept-edits"), item.get("permission_mode"))
        db_completed_run_id = item.pop("_db_completed_run_id", None)
        db_completed_status = item.pop("_db_completed_status", None)
        db_completed_error = item.pop("_db_completed_error", None)
        if item.get("active_run_id"):
            item["completed_run_id"] = None
            item["last_outcome"] = None
            item["last_error"] = None
        else:
            with self._local_lock:
                terminal = dict(self._terminal_states.get((self._db_key, item["id"])) or {})
            if terminal.get("completed_run_id"):
                item["completed_run_id"] = terminal.get("completed_run_id")
                item["last_outcome"] = terminal.get("outcome")
                item["last_error"] = terminal.get("error")
            elif db_completed_run_id:
                outcome = (
                    "completed"
                    if db_completed_status == "success"
                    else ("cancelled" if db_completed_status == "cancelled" else "failed")
                )
                item["completed_run_id"] = db_completed_run_id
                item["last_outcome"] = outcome
                item["last_error"] = db_completed_error if outcome == "failed" else None
            else:
                item["completed_run_id"] = None
                item["last_outcome"] = None
                item["last_error"] = None
        return item

    def list(self) -> list[dict]:
        with self.connect() as db:
            return [self._enrich_session(item) for item in self._public_sessions(db)]

    @staticmethod
    def _public_sessions(db: sqlite3.Connection, sid: str | None = None) -> list[dict]:
        statuses = tuple(sorted(ACTIVE))
        placeholders = ",".join("?" for _ in statuses)
        where = "WHERE s.id=?" if sid is not None else ""
        params = (*statuses, sid) if sid is not None else statuses
        rows = db.execute(f"""
            SELECT s.id, s.project, s.title, s.workspace, s.updated_at, NULL AS profile_id,
                s.model, s.effort, s.mode, s.permission_mode,
                s.task_steps_json, s.task_focus, s.context_used, s.context_size,
                s.conversation AS _conversation,
                (s.conversation IS NOT NULL AND s.conversation != '') AS has_conversation,
                (SELECT r.id FROM runs r WHERE r.session_id=s.id
                 AND r.status IN ({placeholders}) ORDER BY r.rowid DESC LIMIT 1) AS active_run_id,
                (SELECT COUNT(*) FROM queued_prompts q WHERE q.session_id=s.id) AS queued_count
            FROM sessions s {where} ORDER BY s.rowid DESC
        """, params).fetchall()
        sid_filter = "AND session_id=?" if sid is not None else ""
        term_params = (*statuses, sid) if sid is not None else statuses
        try:
            terminal_rows = db.execute(f"""
                SELECT session_id, id, status, error
                FROM runs
                WHERE rowid IN (
                    SELECT MAX(rowid) FROM runs
                    WHERE status NOT IN ({placeholders}) {sid_filter}
                    GROUP BY session_id
                )
            """, term_params).fetchall()
        except sqlite3.OperationalError:
            terminal_rows = db.execute(f"""
                SELECT session_id, id, status, NULL AS error
                FROM runs
                WHERE rowid IN (
                    SELECT MAX(rowid) FROM runs
                    WHERE status NOT IN ({placeholders}) {sid_filter}
                    GROUP BY session_id
                )
            """, term_params).fetchall()
        terminal_by_sid = {r["session_id"]: r for r in terminal_rows}
        out = []
        for row in rows:
            item = dict(row) | {"engine": "anti"}
            term_row = terminal_by_sid.get(item["id"])
            item["_db_completed_run_id"] = term_row["id"] if term_row else None
            item["_db_completed_status"] = term_row["status"] if term_row else None
            item["_db_completed_error"] = term_row["error"] if term_row else None
            raw_steps = item.pop("task_steps_json", None)
            decoded_steps: list[dict[str, str]] = []
            if isinstance(raw_steps, str) and raw_steps.strip():
                try:
                    parsed = json.loads(raw_steps)
                    decoded_steps = agy_protocol.normalize_task_steps(parsed)
                except ValueError:
                    decoded_steps = []
            item["task_steps"] = decoded_steps
            raw_focus = item.get("task_focus")
            item["task_focus"] = str(raw_focus).strip() if isinstance(raw_focus, str) and raw_focus.strip() else None
            raw_used = item.get("context_used")
            raw_size = item.get("context_size")
            if isinstance(raw_used, int) and isinstance(raw_size, int) and raw_used >= 0 and raw_size > 0:
                item["context_used"] = raw_used
                item["context_size"] = raw_size
            else:
                item["context_used"] = None
                item["context_size"] = None
            item["has_conversation"] = bool(item.get("has_conversation"))
            item["queued_count"] = int(item.get("queued_count") or 0)
            out.append(item)
        return out

    @classmethod
    def _invalidate_artifact_cache(cls, conversation_id: str | None) -> None:
        if not conversation_id:
            return
        try:
            cache_key = str(agy_profile.workspace_app_data_dir() / "brain" / conversation_id)
        except Exception:
            return
        with cls._artifact_cache_lock:
            cls._artifact_list_cache.pop(cache_key, None)

    @classmethod
    def _list_artifacts_for_conversation(cls, conversation_id: str) -> list[dict[str, Any]]:
        if not agy_protocol._NATIVE_ID_RE.fullmatch(conversation_id):
            return []
        try:
            brain_dir = agy_profile.workspace_app_data_dir() / "brain" / conversation_id
            dir_st = os.lstat(brain_dir)
            if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
                return []
            dir_mtime_ns = int(getattr(dir_st, "st_mtime_ns", int(dir_st.st_mtime * 1_000_000_000)))
            cache_key = str(brain_dir)
            now = time.monotonic()
            with cls._artifact_cache_lock:
                cached = cls._artifact_list_cache.get(cache_key)
                if cached is not None and cached[1] == dir_mtime_ns and (now - cached[0]) < cls._ARTIFACT_CACHE_TTL:
                    cls._artifact_list_cache.move_to_end(cache_key)
                    return [dict(row) for row in cached[2]]
            resolved_dir = brain_dir.resolve()
            items: list[tuple[float, dict[str, Any]]] = []
            for entry in brain_dir.iterdir():
                if not entry.name.lower().endswith(".md") or entry.name.startswith("."):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    rp = entry.resolve()
                    if rp.parent != resolved_dir:
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                items.append((
                    st.st_mtime,
                    {
                        "name": entry.name,
                        "path": str(rp),
                        "size": int(st.st_size),
                        "updated_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
                    },
                ))
            items.sort(key=lambda pair: pair[0], reverse=True)
            result = [row for _, row in items[:20]]
            with cls._artifact_cache_lock:
                if cache_key in cls._artifact_list_cache:
                    cls._artifact_list_cache.move_to_end(cache_key)
                elif len(cls._artifact_list_cache) >= cls._ARTIFACT_CACHE_MAX:
                    cls._artifact_list_cache.popitem(last=False)
                cls._artifact_list_cache[cache_key] = (time.monotonic(), dir_mtime_ns, result)
            return [dict(row) for row in result]
        except OSError:
            return []

    @staticmethod
    def _snapshot_conversation_artifacts(conversation_id: str | None) -> dict[str, list[int]]:
        if not conversation_id or not agy_protocol._NATIVE_ID_RE.fullmatch(conversation_id):
            return {}
        try:
            brain_dir = agy_profile.workspace_app_data_dir() / "brain" / conversation_id
            if not brain_dir.is_dir() or brain_dir.is_symlink():
                return {}
            resolved_dir = brain_dir.resolve()
            snap: dict[str, list[int]] = {}
            for entry in brain_dir.iterdir():
                if not entry.name.lower().endswith(".md") or entry.name.startswith("."):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    rp = entry.resolve()
                    if rp.parent != resolved_dir:
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                snap[entry.name] = [mtime_ns, int(st.st_size)]
            return snap
        except OSError:
            return {}

    @classmethod
    def _diff_run_artifacts(
        cls,
        conversation_id: str | None,
        pre_snapshot: dict[str, Any] | None,
        *,
        touched_names: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not conversation_id or pre_snapshot is None or not agy_protocol._NATIVE_ID_RE.fullmatch(conversation_id):
            return []
        try:
            brain_dir = agy_profile.workspace_app_data_dir() / "brain" / conversation_id
            if not brain_dir.is_dir() or brain_dir.is_symlink():
                return []
            resolved_dir = brain_dir.resolve()
            items: list[tuple[float, dict[str, Any]]] = []
            for entry in brain_dir.iterdir():
                if not entry.name.lower().endswith(".md") or entry.name.startswith("."):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    rp = entry.resolve()
                    if rp.parent != resolved_dir:
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                sig = [mtime_ns, int(st.st_size)]
                prev_sig = pre_snapshot.get(entry.name)
                was_modified = prev_sig is None or (
                    not isinstance(prev_sig, (list, tuple))
                    or len(prev_sig) != 2
                    or [int(prev_sig[0]), int(prev_sig[1])] != sig
                )
                was_touched = bool(touched_names and entry.name in touched_names)
                if not (was_modified or was_touched):
                    continue
                items.append((
                    st.st_mtime,
                    {
                        "name": entry.name,
                        "path": str(rp),
                        "size": int(st.st_size),
                        "updated_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
                    },
                ))
            items.sort(key=lambda pair: pair[0], reverse=True)
            cls._invalidate_artifact_cache(conversation_id)
            return [row for _, row in items[:20]]
        except OSError:
            return []

    @staticmethod
    def _extract_brain_md_name(conversation_id: str | None, raw_path: Any) -> str | None:
        if not conversation_id or not isinstance(raw_path, str):
            return None
        cleaned = raw_path.strip()
        if not cleaned or not cleaned.lower().endswith(".md") or not agy_protocol._NATIVE_ID_RE.fullmatch(conversation_id):
            return None
        try:
            brain_dir = (agy_profile.workspace_app_data_dir() / "brain" / conversation_id).resolve()
            candidate = Path(cleaned).resolve()
            if candidate.parent == brain_dir and not candidate.name.startswith("."):
                return candidate.name
        except OSError:
            return None
        return None

    def read_artifact(self, sid: str, filename: str) -> dict[str, Any]:
        session = self.session(sid)
        conv_id = str(session.get("conversation") or "").strip()
        if not conv_id or not agy_protocol._NATIVE_ID_RE.fullmatch(conv_id):
            raise AntiError(404, "当前会话尚无产物文件")
        clean = str(filename or "").strip()
        if (
            not clean
            or not clean.lower().endswith(".md")
            or clean.startswith(".")
            or Path(clean).name != clean
            or "/" in clean
            or "\\" in clean
        ):
            raise AntiError(400, "无效的产物文件名")
        brain_dir = agy_profile.workspace_app_data_dir() / "brain" / conv_id
        if not brain_dir.is_dir():
            agy_profile.rescue_conversation_files(conv_id)
        target = brain_dir / clean
        if not brain_dir.is_dir() or brain_dir.is_symlink() or target.is_symlink() or not target.is_file():
            raise AntiError(404, "产物文件不存在")
        resolved_dir = brain_dir.resolve()
        resolved_target = target.resolve()
        if resolved_target.parent != resolved_dir:
            raise AntiError(403, "禁止访问越界路径")
        max_bytes = 256 * 1024
        try:
            st = resolved_target.stat()
            with resolved_target.open("rb") as handle:
                raw = handle.read(max_bytes + 1)
        except OSError as exc:
            raise AntiError(404, f"无法读取产物文件: {exc}") from exc
        truncated = len(raw) > max_bytes
        text = raw[:max_bytes].decode("utf-8", errors="replace")
        return {
            "name": clean,
            "path": str(resolved_target),
            "content": text,
            "truncated": truncated,
            "updated_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    def create(
        self,
        name: str,
        title: str | None = None,
        *,
        model: str | None = None,
        effort: str | None = None,
        mode: str = "accept-edits",
        permission_mode: str | None = None,
    ) -> dict:
        if mode not in {"plan", "accept-edits"}:
            raise AntiError(422, "不支持的 Anti 运行模式")
        if effort is not None and effort not in EFFORT_VARIANTS:
            raise AntiError(422, "不支持的思考档位")
        def_model, def_effort = agy_models.default_model_and_effort()
        resolved_model = (model or "").strip() or def_model
        resolved_effort = effort or def_effort
        resolved_permission = default_permission_mode(mode, permission_mode)
        if resolved_permission not in PERMISSION_MODES:
            raise AntiError(422, "不支持的权限策略")
        root, _ = project(name)
        sid = uuid4().hex
        initial_title = (title or "").strip()
        title_manual = 1 if initial_title else 0
        title_source = "manual" if initial_title else "empty"
        with self._local_lock:
            with self.connect() as db, db:
                db.execute(
                    "INSERT INTO sessions (id,project,workspace,title,updated_at,model,effort,mode,permission_mode,title_manual,title_source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        sid,
                        name,
                        str(root),
                        initial_title,
                        _now(),
                        resolved_model,
                        resolved_effort,
                        mode,
                        resolved_permission,
                        title_manual,
                        title_source,
                    ),
                )
                created_row = self._public_sessions(db, sid)[0]
        # Enrich outside _local_lock so lock ordering stays strictly runtime._lock -> _local_lock.
        return self._enrich_session(created_row)

    def rename(self, sid: str, title: str) -> dict:
        cleaned = (title or "").strip()
        with self.connect() as db, db:
            if not db.execute(
                "UPDATE sessions SET title=?, title_manual=1, title_source='manual' WHERE id=?",
                (cleaned, sid),
            ).rowcount:
                raise AntiError(404, "Anti session not found")
            return self._enrich_session(self._public_sessions(db, sid)[0])

    def update_preferences(
        self,
        sid: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        permission_mode: str | None = None,
    ) -> dict:
        if mode is not None and mode not in {"plan", "accept-edits"}:
            raise AntiError(422, "不支持的 Anti 运行模式")
        if effort is not None and effort not in EFFORT_VARIANTS:
            raise AntiError(422, "不支持的思考档位")
        if permission_mode is not None and permission_mode not in PERMISSION_MODES:
            raise AntiError(422, "不支持的权限策略")
        with self.connect() as db, db:
            row = db.execute("SELECT mode, permission_mode FROM sessions WHERE id=?", (sid,)).fetchone()
            if row is None:
                raise AntiError(404, "Anti session not found")
            updates: list[str] = []
            params: list[Any] = []
            if model is not None:
                cleaned_model = model.strip()
                if not cleaned_model:
                    raise AntiError(422, "模型标识不能为空")
                updates.append("model=?")
                params.append(cleaned_model)
            if effort is not None:
                updates.append("effort=?")
                params.append(effort)
            if mode is not None:
                updates.append("mode=?")
                params.append(mode)
            if permission_mode is not None:
                updates.append("permission_mode=?")
                params.append(permission_mode)
            elif mode == "accept-edits" and row[1] not in PERMISSION_MODES:
                updates.append("permission_mode=?")
                params.append(default_permission_mode("accept-edits", None))
            if updates:
                params.append(sid)
                db.execute(f"UPDATE sessions SET {', '.join(updates)} WHERE id=?", tuple(params))
            public_row = self._public_sessions(db, sid)[0]
        if mode is not None or permission_mode is not None:
            sync_fn = getattr(self.runtime, "update_session_policy", None)
            if callable(sync_fn):
                eff_mode = str(public_row.get("mode") or "accept-edits")
                eff_perm = default_permission_mode(eff_mode, public_row.get("permission_mode"))
                sync_fn(
                    str(self._db_key),
                    sid,
                    mode=eff_mode,
                    permission_mode=eff_perm,
                )
        return self._enrich_session(public_row)

    def delete(self, sid: str) -> None:
        # Phase 1: validate existence & active SQLite runs, then close worker BEFORE deleting DB rows
        # so protected workers (background subagents / pending approvals) fail cleanly with 409 without
        # stranding live ACP child processes.
        with self.connect() as db:
            if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                raise AntiError(409, "请先结束这条 Anti 会话中尚未完成的运行，再删除会话。")
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is None:
                raise AntiError(404, "Anti session not found")
        self.runtime.close_session(str(self._db_key), sid)

        conv_ids: set[str] = set()
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                raise AntiError(409, "请先结束这条 Anti 会话中尚未完成的运行，再删除会话。")
            sess_row = db.execute("SELECT conversation FROM sessions WHERE id=?", (sid,)).fetchone()
            if sess_row is None:
                raise AntiError(404, "Anti session not found")
            if sess_row[0]:
                conv_ids.add(str(sess_row[0]).strip())
            for row in db.execute("SELECT conversation FROM profile_conversations WHERE session_id=?", (sid,)):
                if row[0]:
                    conv_ids.add(str(row[0]).strip())
            db.execute("DELETE FROM sessions WHERE id=?", (sid,))
            db.execute("DELETE FROM run_events WHERE run_id IN (SELECT id FROM runs WHERE session_id=?)", (sid,))
            db.execute("DELETE FROM profile_conversations WHERE session_id=?", (sid,))
            db.execute("DELETE FROM queued_prompts WHERE session_id=?", (sid,))
            db.execute("DELETE FROM runs WHERE session_id=?", (sid,))
        with self._local_lock:
            self._session_checklists.pop((self._db_key, sid), None)
            self._session_contexts.pop((self._db_key, sid), None)
            self._terminal_states.pop((self._db_key, sid), None)
        forget_fn = getattr(self.runtime, "forget_session_grants", None)
        if callable(forget_fn):
            forget_fn(str(self._db_key), sid)
        if conv_ids and self._db_key.parent == _paths.ADMIN_DATA.resolve():
            try:
                from . import agy_storage_gc

                agy_storage_gc.cleanup_deleted_conversations(
                    conv_ids,
                    db_path=self.db,
                    runtime=self.runtime,
                )
            except Exception:
                log.debug("Deferred Agy native archive cleanup for deleted session %s", sid, exc_info=True)

    def _close_session_runtime(self, sid: str, *, force: bool = False) -> None:
        if force:
            try:
                self.runtime.close_session(str(self._db_key), sid, force=True)
            except TypeError:
                self.runtime.close_session(str(self._db_key), sid)
        else:
            self.runtime.close_session(str(self._db_key), sid)

    def reset_runtime(self, sid: str, *, force: bool = False) -> dict:
        """Close the live ACP child process for this session while keeping conversation resume ID."""
        self.session(sid)
        placeholders = ",".join("?" * len(ACTIVE))
        with self.connect() as db:
            active_ids = [
                row[0]
                for row in db.execute(
                    f"SELECT id FROM runs WHERE session_id=? AND status IN ({placeholders})",
                    (sid, *ACTIVE),
                )
            ]
        if active_ids:
            if not force:
                raise AntiError(409, "当前有正在运行的任务，请先停止后再重连会话。")
            for rid in active_ids:
                self.cancel(sid, rid, force=True)
        self._close_session_runtime(sid, force=force)
        with self._local_lock:
            self._session_contexts.pop((self._db_key, sid), None)
        self._publish_anti_runtime({
            "session_id": sid,
            "event_kind": "transition",
            "status": "idle",
            "run_id": None,
            "updated_at": _now(),
            "acp_connected": False,
            "background_watching": False,
            "subagent_state": "none",
            "subagent_count": 0,
            "active_subagents": [],
            "pending_approval_count": 0,
            "pending_approvals": [],
            "context_used": None,
            "context_size": None,
        })
        with self.connect() as db:
            return self._enrich_session(self._public_sessions(db, sid)[0])

    def delete_profile_conversations(self, profile_id: str) -> None:
        with self.connect() as db, db:
            db.execute("DELETE FROM profile_conversations WHERE profile_id=?", (profile_id,))
            db.execute("UPDATE sessions SET profile_id=NULL WHERE profile_id=?", (profile_id,))

    def resolve_session_profile(self, sid: str, explicit_profile_id: str | None = None) -> str:  # noqa: ARG002
        self.session(sid)
        return agy_profile.snapshot()[0]

    def clear_session_grants(self, sid: str, kind: str | None = None) -> dict:
        self.session(sid)
        clear_fn = getattr(self.runtime, "clear_session_grants", None)
        if callable(clear_fn):
            clear_fn(str(self._db_key), sid, kind)
        with self.connect() as db:
            return self._enrich_session(self._public_sessions(db, sid)[0])

    @staticmethod
    def _resolve_session_run_defaults(
        session: dict[str, Any],
        model: str | None,
        effort: str | None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
    ) -> tuple[str, str, str | None, str | None]:
        def_model, def_effort = agy_models.default_model_and_effort()
        resolved_effort = effort or session.get("effort") or def_effort
        eff_planner = orchestrator_planner
        eff_executor = orchestrator_executor
        if model:
            return model, str(resolved_effort), eff_planner, eff_executor
        sess_model = str(session.get("model") or "").strip()
        if sess_model.startswith("orch-preset:"):
            preset_id = sess_model.split(":", 1)[1]
            presets = agy_models.load_models_config().get("orchestrator_presets") or []
            matched = next(
                (p for p in presets if isinstance(p, dict) and p.get("id") == preset_id),
                presets[0] if presets else None,
            )
            planner = matched.get("planner") if isinstance(matched, dict) else None
            executor = matched.get("executor") if isinstance(matched, dict) else None
            if eff_planner is None and isinstance(planner, str) and planner.strip():
                eff_planner = planner.strip()
            if eff_executor is None and isinstance(executor, str) and executor.strip():
                eff_executor = executor.strip()
            planner_low = (eff_planner or "").lower()
            orch_model = (
                "gemini-pro-orchestrator"
                if "carbon" in planner_low
                else "gemini-pro-orchestrator-argon"
                if "argon" in planner_low
                else "gemini-pro-orchestrator-neon"
            )
            return orch_model, str(resolved_effort), eff_planner, eff_executor
        return (sess_model or def_model), str(resolved_effort), eff_planner, eff_executor

    @classmethod
    def _resolve_session_submission_params(
        cls,
        session: dict[str, Any],
        *,
        model: str | None,
        effort: str | None,
        mode: str | None,
        permission_mode: str | None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
    ) -> tuple[str, str, str, str, str | None, str | None]:
        sess_mode = session.get("mode") if session.get("mode") in {"plan", "accept-edits"} else "accept-edits"
        eff_mode = sess_mode if mode is None else mode
        if eff_mode not in {"plan", "accept-edits"}:
            raise AntiError(422, "不支持的 Anti 运行模式")
        resolved_model, resolved_effort, eff_planner, eff_executor = cls._resolve_session_run_defaults(
            session,
            model,
            effort,
            orchestrator_planner,
            orchestrator_executor,
        )
        eff_perm_input = permission_mode if permission_mode is not None else (
            session.get("permission_mode") if eff_mode == session.get("mode") else None
        )
        resolved_permission = default_permission_mode(eff_mode, eff_perm_input)
        if resolved_permission not in PERMISSION_MODES:
            raise AntiError(422, "不支持的权限策略")
        return resolved_model, resolved_effort, eff_mode, resolved_permission, eff_planner, eff_executor

    def compact(
        self,
        sid: str,
        *,
        profile_id: str = "default",
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        permission_mode: str | None = None,
    ) -> dict:
        session = self.session(sid)
        eff_mode = mode if mode in {"plan", "accept-edits"} else (session.get("mode") if session.get("mode") in {"plan", "accept-edits"} else "accept-edits")
        eff_perm = permission_mode or session.get("permission_mode")
        resolved_model, resolved_effort, eff_planner, eff_executor = self._resolve_session_run_defaults(
            session, model, effort,
        )
        with self.connect() as db:
            row = self._public_sessions(db, sid)[0]
        if not row.get("has_conversation"):
            raise AntiError(409, "当前会话尚无多轮上下文，无需压缩。")
        has_cached_fn = getattr(self.runtime, "has_cached_commands", None)
        if callable(has_cached_fn) and has_cached_fn(profile_id):
            cmds = {str(c.get("name") or "") for c in self.commands(profile_id=profile_id).get("items", [])}
            if "compact" not in cmds:
                raise AntiError(409, "当前 Agy 会话未宣告支持 /compact 上下文压缩命令。")
        return self.submit(
            sid,
            f"compact_{uuid4().hex[:12]}",
            "/compact",
            resolved_model,
            resolved_effort,
            [],
            profile_id,
            [],
            eff_mode,
            eff_perm,
            orchestrator_planner=eff_planner,
            orchestrator_executor=eff_executor,
        )

    def session(self, sid: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            raise AntiError(404, "Anti session not found")
        return dict(row)

    @staticmethod
    def _parse_references_json(raw_refs: Any) -> list[dict[str, Any]]:
        decoded_refs: list[dict[str, Any]] = []
        if raw_refs:
            try:
                parsed_refs = json.loads(raw_refs)
                if isinstance(parsed_refs, list):
                    for entry in parsed_refs:
                        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                            try:
                                decoded_refs.append({"id": int(entry[0]), "path": str(entry[1])})
                            except (TypeError, ValueError):
                                continue
                        elif isinstance(entry, dict) and "id" in entry and "path" in entry:
                            try:
                                decoded_refs.append({"id": int(entry["id"]), "path": str(entry["path"])})
                            except (TypeError, ValueError):
                                continue
            except ValueError:
                pass
        return decoded_refs

    @classmethod
    def _decode_run(cls, row: sqlite3.Row) -> dict:
        item = dict(row)
        raw_cursor = item.pop("recovery_cursor_json", None)
        raw_artifacts = item.pop("artifacts_json", None)
        raw_references = item.pop("references_json", None)
        item["references"] = cls._parse_references_json(raw_references)
        raw_attachments = item.pop("attachments_json", None)
        if raw_attachments:
            try:
                parsed = json.loads(raw_attachments)
                item["attachments"] = parsed if isinstance(parsed, list) else []
            except ValueError:
                item["attachments"] = []
        else:
            item["attachments"] = []
        raw_usage = item.pop("usage_json", None)
        if raw_usage:
            try:
                parsed_usage = json.loads(raw_usage)
                if isinstance(parsed_usage, dict):
                    raw_in = max(0, int(parsed_usage.get("input_tokens") or 0))
                    cr = max(0, int(parsed_usage.get("cache_read_tokens") or 0))
                    cw = max(0, int(parsed_usage.get("cache_write_tokens") or 0))
                    if (cr + cw) > raw_in:
                        parsed_usage["input_tokens"] = raw_in + cr + cw
                    if parsed_usage.get("tokens_per_sec") is None:
                        tps = cls._compute_tokens_per_sec(parsed_usage)
                        if tps is not None:
                            parsed_usage["tokens_per_sec"] = tps
                    item["usage"] = parsed_usage
                else:
                    item["usage"] = None
            except ValueError:
                item["usage"] = None
        raw_progress = item.pop("progress_messages_json", None)
        if raw_progress:
            try:
                parsed_progress = json.loads(raw_progress)
                item["progress_messages"] = (
                    [str(entry) for entry in parsed_progress if isinstance(entry, str) and entry.strip()]
                    if isinstance(parsed_progress, list)
                    else []
                )
            except ValueError:
                item["progress_messages"] = []
        else:
            item["progress_messages"] = []
        if raw_artifacts:
            try:
                parsed_artifacts = json.loads(raw_artifacts)
                item["artifacts"] = (
                    [entry for entry in parsed_artifacts if isinstance(entry, dict) and entry.get("name")]
                    if isinstance(parsed_artifacts, list)
                    else []
                )
            except ValueError:
                item["artifacts"] = []
        else:
            item["artifacts"] = []
        if raw_cursor and item.get("status") in ACTIVE:
            item["_recovery_cursor_raw"] = raw_cursor
        if not item.get("mode"):
            item["mode"] = "accept-edits"
        if item.get("permission_mode") not in PERMISSION_MODES:
            item["permission_mode"] = default_permission_mode(item["mode"], item.get("permission_mode"))
        return item

    def _overlay_active_run_artifacts(self, run: dict[str, Any]) -> None:
        raw_cursor = run.pop("_recovery_cursor_raw", None)
        if run.get("status") not in ACTIVE or run.get("artifacts"):
            return
        art_conv: str | None = None
        pre_snap: dict[str, Any] | None = None
        touched: set[str] | None = None
        with self._local_lock:
            ctx = self._active_run_artifacts_ctx.get((self._db_key, str(run.get("id") or "")))
        if ctx is not None:
            art_conv, pre_snap, ctx_touched = ctx
            touched = set(ctx_touched)
        elif isinstance(raw_cursor, str) and raw_cursor.strip():
            try:
                parsed = json.loads(raw_cursor)
                if isinstance(parsed, dict):
                    raw_cid = str(parsed.get("conversation_id") or "").strip()
                    art_conv = raw_cid or None
                    raw_pre = parsed.get("pre_artifacts")
                    if isinstance(raw_pre, dict):
                        pre_snap = raw_pre
            except ValueError:
                pass
        if art_conv and pre_snap is not None:
            live_arts = self._diff_run_artifacts(art_conv, pre_snap, touched_names=touched)
            if live_arts:
                run["artifacts"] = live_arts

    def _finalize_run_rows(self, runs: list[dict]) -> list[dict]:
        for run in runs:
            self._overlay_active_run_artifacts(run)
            if run["status"] in ACTIVE:
                approval = self.runtime.active_turn_approval(self._db_key, run["id"])
                if approval:
                    run["approval"] = approval
        return runs

    def history(self, sid: str) -> list[dict]:
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                raise AntiError(404, "Anti session not found")
            runs = [self._decode_run(row) for row in db.execute("SELECT * FROM runs WHERE session_id=? ORDER BY rowid", (sid,))]
        return self._finalize_run_rows(runs)

    def history_window(
        self,
        sid: str,
        *,
        before_index: int | None = None,
        start_index: int | None = None,
        limit: int = 80,
        include_outline: bool = True,
    ) -> dict[str, Any]:
        """Return a windowed slice of runs plus an optional full lightweight outline."""
        safe_limit = max(1, min(int(limit), 500))
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                raise AntiError(404, "Anti session not found")
            outline: list[dict[str, Any]] | None = None
            if include_outline:
                outline_rows = db.execute(
                    "SELECT id, substr(prompt, 1, 240) AS prompt_head, status, started_at "
                    "FROM runs WHERE session_id=? ORDER BY rowid",
                    (sid,),
                ).fetchall()
                total = len(outline_rows)
                outline = [
                    {
                        "index": idx,
                        "id": row["id"],
                        "prompt_snippet": " ".join((row["prompt_head"] or "").split())[:120],
                        "status": row["status"],
                        "started_at": row["started_at"],
                    }
                    for idx, row in enumerate(outline_rows)
                ]
            else:
                total = int(
                    db.execute("SELECT COUNT(*) FROM runs WHERE session_id=?", (sid,)).fetchone()[0]
                )

            if start_index is not None:
                start = max(0, min(int(start_index), total))
                end = min(total, start + safe_limit)
            else:
                end = total if before_index is None else max(0, min(int(before_index), total))
                start = max(0, end - safe_limit)

            runs = [
                self._decode_run(row)
                for row in db.execute(
                    "SELECT * FROM runs WHERE session_id=? ORDER BY rowid LIMIT ? OFFSET ?",
                    (sid, max(0, end - start), start),
                )
            ]
        return {
            "total": total,
            "start": start,
            "end": end,
            "has_more_before": start > 0,
            "has_more_after": end < total,
            "runs": self._finalize_run_rows(runs),
            "outline": outline,
        }

    @staticmethod
    def _build_cli_prompt(prompt: str, attachments: list[dict], staged: list[Path], workspace: Path) -> str:
        sections: list[str] = []
        if attachments:
            att_lines: list[str] = []
            for item in attachments:
                path = item.get("path", "")
                name = item.get("name") or Path(path).name
                if path:
                    att_lines.append(f"- {name}: `{Path(path).as_posix()}`")
            if att_lines:
                sections.append("用户附加了以下文件，请先查看：\n" + "\n".join(att_lines))
        if staged:
            ref_lines = [f"- `{p.as_posix()}`" for p in staged]
            sections.append("用户引用了以下文件：\n" + "\n".join(ref_lines))
        if prompt:
            sections.append(prompt)
        return "\n\n".join(sections)

    @staticmethod
    def _build_handoff_summary(
        db: sqlite3.Connection,
        sid: str,
        *,
        max_turns: int = 6,
        max_chars: int = 4000,
    ) -> str | None:
        rows = db.execute(
            "SELECT prompt, answer FROM runs WHERE session_id=? AND status='success' ORDER BY rowid DESC LIMIT ?",
            (sid, max_turns),
        ).fetchall()
        if not rows:
            return None
        ordered = list(reversed(rows))
        lines = [
            "[前文对话交接摘要]",
            "（以下为本会话先前已完成轮次的摘要，供你无缝续接上下文）",
        ]
        used = sum(len(x) + 1 for x in lines)
        for idx, row in enumerate(ordered, 1):
            p_raw = " ".join(str(row[0] or "").split())
            a_raw = " ".join(str(row[1] or "").split())
            if len(p_raw) > 240:
                p_raw = p_raw[:237] + "..."
            if len(a_raw) > 420:
                a_raw = a_raw[:417] + "..."
            block = f"{idx}. 用户: {p_raw or '（附件/指令）'}\n   助手: {a_raw or '（无文本回复）'}"
            if used + len(block) + 1 > max_chars and idx > 1:
                break
            lines.append(block)
            used += len(block) + 1
        return "\n".join(lines) if len(lines) > 2 else None

    def _run_background(
        self,
        *,
        sid: str,
        rid: str,
        workspace: Path,
        profile_id: str,
        conversation: str | None,
        prompt_text: str,
        model: str,
        effort: str,
        mode: str,
        permission_mode: str,
        staged: list[Path],
        staging_dirs: list[Path],
        attachments: list[dict],
        fallback_handoff_context: str | None = None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
        continuation_worker: Any = None,
        continuation_cursor: dict[str, Any] | None = None,
    ) -> None:
        key = (self._db_key, rid)
        add_dirs = tuple(str(d) for d in staging_dirs)
        # Never expose the shared admin_uploads_dir() across sessions: all external
        # and managed_upload inputs are already copied into per-run staging_dirs.
        allowed_roots = [workspace, *staging_dirs]

        # submit() has initialized the schema; reuse one connection for the turn.
        # ACP callbacks can arrive on either the reader or the turn thread.
        event_lock = threading.Lock()
        events_db: sqlite3.Connection | None = None
        events_closed = False
        write_failure_logged = False
        pending_rows: list[tuple[str, int, str]] = []
        last_flush_at = _PERF_COUNTER()
        with self._local_lock:
            self._live_events[key] = []
            self._live_event_seqs[key] = []
            self._live_events_evicted_before[key] = 0
            self._live_run_sids[key] = sid

        def _flush_pending_locked() -> None:
            nonlocal events_db, write_failure_logged, last_flush_at
            if not pending_rows:
                return
            try:
                if events_db is None:
                    events_db = sqlite3.connect(self.db, timeout=15.0, check_same_thread=False)
                    events_db.execute("PRAGMA synchronous=NORMAL")
                    events_db.execute("PRAGMA busy_timeout=15000")
                with events_db:
                    events_db.executemany(
                        "INSERT OR REPLACE INTO run_events (run_id, seq, payload_json) VALUES (?,?,?)",
                        pending_rows,
                    )
                pending_rows.clear()
                last_flush_at = _PERF_COUNTER()
                # Bound live in-memory tail once persisted to SQLite; late readers with older cursors fall back to SQLite.
                with self._local_lock:
                    live_buf = self._live_events.get(key)
                    live_seqs = self._live_event_seqs.get(key)
                    if live_buf is not None and live_seqs is not None and len(live_buf) > self._LIVE_EVENTS_TAIL_LIMIT:
                        drop = len(live_buf) - self._LIVE_EVENTS_TAIL_LIMIT
                        del live_buf[:drop]
                        del live_seqs[:drop]
                        if live_seqs:
                            self._live_events_evicted_before[key] = live_seqs[0]
            except (OSError, sqlite3.Error):
                # Keep pending rows for the next flush retry so transient SQLite lock errors do not
                # silently drop stream events; bound growth only as an OOM safeguard.
                if len(pending_rows) > 1024:
                    del pending_rows[:-512]
                if not write_failure_logged:
                    log.warning("Could not persist an Agy stream event batch for run %s", rid, exc_info=True)
                    write_failure_logged = True

        latest_checklist: tuple[list[dict[str, str]], str | None] | None = None
        latest_context: tuple[int, int] | None = None
        max_assigned_seq = 0
        touched_artifact_details: set[str] = set()
        initial_conv_id = str(conversation or "").strip() or None
        pre_artifact_conv: str | None = initial_conv_id
        pre_artifacts_snap: dict[str, list[int]] | None = (
            self._snapshot_conversation_artifacts(initial_conv_id) if initial_conv_id else None
        )
        with self._local_lock:
            self._active_run_artifacts_ctx[key] = (pre_artifact_conv, pre_artifacts_snap, set())

        def _emit_translated_step(step_patch: dict[str, Any]) -> None:
            nonlocal max_assigned_seq
            with event_lock:
                if events_closed:
                    return
                max_assigned_seq += 1
                syn_evt = {
                    "seq": max_assigned_seq,
                    "type": "step.update",
                    "step": step_patch,
                }
                with self._local_lock:
                    live_buf = self._live_events.get(key)
                    live_seqs = self._live_event_seqs.get(key)
                    if live_buf is not None and live_seqs is not None:
                        live_buf.append(syn_evt)
                        live_seqs.append(max_assigned_seq)
                pending_rows.append((rid, max_assigned_seq, json.dumps(syn_evt, ensure_ascii=False)))
                _flush_pending_locked()
                _EVENT_BUS.notify(key)

        thought_helper = (
            _RunThoughtTranslator(self._thought_translator, _emit_translated_step)
            if self._thought_translator is not None
            else None
        )

        def on_event(evt: dict[str, Any]) -> None:
            nonlocal latest_checklist, latest_context, max_assigned_seq
            thought_step_to_feed: dict[str, Any] | None = None
            with event_lock:
                if events_closed:
                    return
                etype = evt.get("type")
                if etype in ("message.delta", "step.update", "steps.update", "context.update") and isinstance(evt.get("seq"), int) and evt["seq"] > 0:
                    raw_seq = int(evt["seq"])
                    if raw_seq <= max_assigned_seq:
                        evt = {**evt, "seq": max_assigned_seq + 1}
                    max_assigned_seq = int(evt["seq"])
                    if etype == "step.update":
                        step_obj = evt.get("step")
                        if isinstance(step_obj, dict) and step_obj.get("kind") == "thought" and thought_helper is not None:
                            thought_step_to_feed = dict(step_obj)
                        raw_detail = step_obj.get("detail") if isinstance(step_obj, dict) else None
                        if isinstance(raw_detail, str) and raw_detail.strip().lower().endswith(".md"):
                            touched_artifact_details.add(raw_detail.strip())
                            with snapshot_lock:
                                cur_art_conv = pre_artifact_conv
                            matched_name = self._extract_brain_md_name(cur_art_conv, raw_detail)
                            if matched_name:
                                with self._local_lock:
                                    ctx = self._active_run_artifacts_ctx.get(key)
                                    if ctx is not None:
                                        ctx[2].add(matched_name)
                    with self._local_lock:
                        live_buf = self._live_events.get(key)
                        live_seqs = self._live_event_seqs.get(key)
                        if live_buf is not None and live_seqs is not None:
                            live_buf.append(evt)
                            live_seqs.append(int(evt["seq"]))
                    if etype == "steps.update":
                        steps_list = agy_protocol.normalize_task_steps(evt.get("steps"))
                        focus_val = evt.get("focus")
                        focus_str = str(focus_val).strip() if isinstance(focus_val, str) and focus_val.strip() else None
                        latest_checklist = (steps_list, focus_str)
                        with self._local_lock:
                            self._session_checklists[(self._db_key, sid)] = latest_checklist
                    elif etype == "context.update":
                        used_v = evt.get("used")
                        size_v = evt.get("size")
                        if isinstance(used_v, int) and isinstance(size_v, int) and used_v >= 0 and size_v > 0:
                            latest_context = (used_v, size_v)
                            with self._local_lock:
                                self._session_contexts[(self._db_key, sid)] = latest_context
                    pending_rows.append((rid, evt["seq"], json.dumps(evt, ensure_ascii=False)))
                    if (
                        len(pending_rows) >= self._EVENT_FLUSH_BATCH_SIZE
                        or (_PERF_COUNTER() - last_flush_at) >= self._EVENT_FLUSH_INTERVAL
                        or etype in ("steps.update", "context.update")
                    ):
                        _flush_pending_locked()
                elif etype in ("approval.requested", "approval.queue_updated"):
                    _flush_pending_locked()
                _EVENT_BUS.notify(
                    key,
                    ephemeral=evt if etype in ("approval.requested", "approval.queue_updated") else None,
                )
                if etype == "steps.update" and latest_checklist is not None:
                    self._publish_anti_runtime({
                        "session_id": sid,
                        "event_kind": "patch",
                        "status": "running",
                        "run_id": rid,
                        "task_steps": [dict(s) for s in latest_checklist[0]],
                        "task_focus": latest_checklist[1],
                    })
                elif etype == "context.update" and latest_context is not None:
                    self._publish_anti_runtime({
                        "session_id": sid,
                        "event_kind": "patch",
                        "status": "running",
                        "run_id": rid,
                        "context_used": latest_context[0],
                        "context_size": latest_context[1],
                    })
                elif etype == "session.title":
                    raw_t = evt.get("title")
                    if isinstance(raw_t, str) and raw_t.strip():
                        self._apply_auto_title(sid, raw_t, status="running", run_id=rid)
                elif etype == "session.mode":
                    raw_m = evt.get("mode")
                    if isinstance(raw_m, str) and raw_m in ("plan", "accept-edits"):
                        w_perm = getattr(worker, "_policy_permission_mode", None) if worker is not None else None
                        self._apply_upstream_mode(sid, raw_m, permission_mode=w_perm, status="running", run_id=rid)
                elif etype == "approval.requested":
                    approval_obj = evt.get("approval") if isinstance(evt.get("approval"), dict) else {}
                    prompt_type = (
                        "question"
                        if (approval_obj.get("prompt_type") == "question" or approval_obj.get("question"))
                        else "approval"
                    )
                    self._publish_anti_runtime({
                        "session_id": sid,
                        "event_kind": "transition",
                        "status": "waiting_input",
                        "run_id": rid,
                        "prompt_type": prompt_type,
                    })
            if thought_step_to_feed is not None and thought_helper is not None:
                thought_helper.feed(thought_step_to_feed)

        result: dict[str, Any] = {}
        worker: Any | None = None
        registered = False
        eff_planner = orchestrator_planner
        eff_executor = orchestrator_executor
        snapshot_lock = threading.Lock()
        prepared_effective_model: str = model
        prepared_planner: str | None = eff_planner
        prepared_executor: str | None = eff_executor
        prepared_cursor_json: str | None = None
        last_snapshot_usage: dict[str, Any] | None = None
        try:
            if self._is_cancel_requested(key):
                if continuation_worker is not None:
                    continuation_worker.abort_watch_waking()
                result = {
                    "status": "cancelled",
                    "conversation_id": conversation,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": model,
                    "fallback_notice": None,
                    "usage": {},
                }
            else:
                if continuation_worker is None and agy_models.is_orchestrator_model(model) and (
                    orchestrator_planner is not None or orchestrator_executor is not None
                ):
                    if hasattr(self.runtime, "ensure_orchestrator_roles"):
                        self.runtime.ensure_orchestrator_roles(
                            str(self._db_key),
                            profile_id,
                            sid,
                            planner=orchestrator_planner,
                            executor=orchestrator_executor,
                        )
                if self._is_cancel_requested(key):
                    if continuation_worker is not None:
                        continuation_worker.abort_watch_waking()
                    result = {
                        "status": "cancelled",
                        "conversation_id": conversation,
                        "answer": None,
                        "progress_messages": [],
                        "effective_model": model,
                        "fallback_notice": None,
                        "usage": {},
                    }
                else:
                    if continuation_worker is not None:
                        worker = continuation_worker
                    else:
                        want_skip = should_skip_permissions(mode, permission_mode)
                        try:
                            worker = self.runtime.get_worker(
                                str(self._db_key),
                                profile_id,
                                sid,
                                workspace,
                                skip_permissions=want_skip,
                            )
                        except TypeError:
                            worker = self.runtime.get_worker(str(self._db_key), profile_id, sid, workspace)
                    if self._is_cancel_requested(key):
                        if continuation_worker is not None:
                            continuation_worker.abort_watch_waking()
                        result = {
                            "status": "cancelled",
                            "conversation_id": conversation,
                            "answer": None,
                            "progress_messages": [],
                            "effective_model": model,
                            "fallback_notice": None,
                            "usage": {},
                        }
                    else:
                        self.runtime.register_turn(self._db_key, rid, worker)
                        registered = True
                        if self._is_cancel_requested(key):
                            if continuation_worker is not None:
                                continuation_worker.abort_watch_waking()
                            result = {
                                "status": "cancelled",
                                "conversation_id": conversation,
                                "answer": None,
                                "progress_messages": [],
                                "effective_model": model,
                                "fallback_notice": None,
                                "usage": {},
                            }
                        else:
                            turn_kwargs: dict[str, Any] = {
                                "run_id": rid,
                                "prompt_text": prompt_text,
                                "model": model,
                                "effort": effort,
                                "mode": mode,
                                "permission_mode": permission_mode,
                                "resume_conversation": conversation,
                                "add_dirs": add_dirs,
                                "staged_paths": staged,
                                "attachments": attachments,
                                "allowed_roots": allowed_roots,
                                "on_event": on_event,
                            }
                            if agy_models.is_orchestrator_model(model) and eff_planner is None and eff_executor is None:
                                try:
                                    orch_cfg = agy_profile.get_orchestrator_settings(profile_id)
                                    eff_planner = orch_cfg.get("planner")
                                    eff_executor = orch_cfg.get("executor")
                                except Exception:
                                    pass
                            def _on_turn_prepared(cursor: dict[str, Any]) -> None:
                                nonlocal prepared_effective_model, prepared_planner, prepared_executor, prepared_cursor_json
                                nonlocal pre_artifact_conv, pre_artifacts_snap
                                cursor_payload = dict(cursor)
                                prepared_conv = str(cursor_payload.get("conversation_id") or "").strip()
                                prepared_model = str(cursor_payload.get("effective_model") or "").strip() or None
                                with snapshot_lock:
                                    target_art_conv = prepared_conv or pre_artifact_conv
                                    if target_art_conv and (pre_artifacts_snap is None or target_art_conv != pre_artifact_conv):
                                        pre_artifact_conv = target_art_conv
                                        pre_artifacts_snap = self._snapshot_conversation_artifacts(target_art_conv)
                                    cur_pre_snap = pre_artifacts_snap
                                    if cur_pre_snap is not None:
                                        cursor_payload["pre_artifacts"] = cur_pre_snap
                                    cursor_payload["owner_pid"] = os.getpid()
                                    cursor_json = json.dumps(cursor_payload, ensure_ascii=False)
                                    prepared_cursor_json = cursor_json
                                    if prepared_model:
                                        prepared_effective_model = prepared_model
                                    raw_pl = cursor_payload.get("orchestrator_planner")
                                    if isinstance(raw_pl, str) and raw_pl.strip():
                                        prepared_planner = raw_pl.strip()
                                    raw_ex = cursor_payload.get("orchestrator_executor")
                                    if isinstance(raw_ex, str) and raw_ex.strip():
                                        prepared_executor = raw_ex.strip()
                                if target_art_conv and cur_pre_snap is not None:
                                    live_touched: set[str] = set()
                                    for raw_det in touched_artifact_details:
                                        m_name = self._extract_brain_md_name(target_art_conv, raw_det)
                                        if m_name:
                                            live_touched.add(m_name)
                                    with self._local_lock:
                                        self._active_run_artifacts_ctx[key] = (target_art_conv, cur_pre_snap, live_touched)
                                with self.connect() as db, db:
                                    cur = db.execute(
                                        "UPDATE runs SET recovery_cursor_json=?, effective_model=COALESCE(?, effective_model) "
                                        "WHERE id=? AND status IN ('submitting','queued','running','unknown')",
                                        (cursor_json, prepared_model, rid),
                                    )
                                    if cur.rowcount > 0 and prepared_conv:
                                        db.execute("UPDATE sessions SET conversation=? WHERE id=?", (prepared_conv, sid))
                                        db.execute(
                                            "INSERT INTO profile_conversations (session_id,profile_id,conversation) VALUES (?,?,?) "
                                            "ON CONFLICT(session_id,profile_id) DO UPDATE SET conversation=excluded.conversation",
                                            (sid, profile_id, prepared_conv),
                                        )

                            def _on_usage_snapshot(raw_usage: dict[str, Any]) -> None:
                                nonlocal last_snapshot_usage
                                if not isinstance(raw_usage, dict) or not self._has_recorded_usage_metrics(raw_usage):
                                    return
                                with snapshot_lock:
                                    cur_model = prepared_effective_model
                                    cur_planner = prepared_planner
                                    cur_executor = prepared_executor
                                usage_copy = dict(raw_usage)
                                if "estimated_cost_usd" not in usage_copy or "model_breakdown" not in usage_copy:
                                    cost_info = agy_pricing.calculate_run_cost(
                                        model=cur_model,
                                        usage=usage_copy,
                                        orchestrator_planner=cur_planner,
                                        orchestrator_executor=cur_executor,
                                        requested_effort=effort,
                                        include_slices=True,
                                    )
                                    usage_copy["estimated_cost_usd"] = cost_info["estimated_cost_usd"]
                                    usage_copy["model_breakdown"] = cost_info["model_breakdown"]
                                    if cost_info.get("actual_model"):
                                        usage_copy["actual_model"] = cost_info["actual_model"]
                                    if cost_info.get("actual_model_enum"):
                                        usage_copy["actual_model_enum"] = cost_info["actual_model_enum"]
                                    if cost_info.get("actual_models"):
                                        usage_copy["actual_models"] = cost_info["actual_models"]
                                    if cost_info.get("model_slices"):
                                        usage_copy["_usage_slices"] = cost_info["model_slices"]
                                public_usage, snap_slices = self._strip_internal_usage_fields(usage_copy)
                                if not self._has_recorded_usage_metrics(public_usage):
                                    return
                                with snapshot_lock:
                                    if self._usage_rank(public_usage) <= self._usage_rank(last_snapshot_usage):
                                        return
                                snap_json = json.dumps(public_usage, ensure_ascii=False)
                                placeholders = ",".join("?" * len(ACTIVE))
                                wrote_snapshot = False
                                with self.connect() as db, db:
                                    cur = db.execute(
                                        f"UPDATE runs SET usage_json=? WHERE id=? AND status IN ({placeholders})",
                                        (snap_json, rid, *tuple(ACTIVE)),
                                    )
                                    wrote_snapshot = cur.rowcount > 0
                                    if wrote_snapshot:
                                        self._record_ledger_run(
                                            rid,
                                            effective_model=cur_model,
                                            status="running",
                                            profile_id=profile_id,
                                            usage=public_usage,
                                            model_slices=snap_slices,
                                            eff_planner=cur_planner,
                                            eff_executor=cur_executor,
                                            conn=db,
                                        )
                                if wrote_snapshot:
                                    with snapshot_lock:
                                        if self._usage_rank(usage_copy) > self._usage_rank(last_snapshot_usage):
                                            last_snapshot_usage = dict(usage_copy)

                            if continuation_worker is not None:
                                cont_kwargs: dict[str, Any] = {
                                    "run_id": rid,
                                    "model": model,
                                    "effort": effort,
                                    "mode": mode,
                                    "permission_mode": permission_mode,
                                    "allowed_roots": allowed_roots,
                                    "on_event": on_event,
                                    "handoff_cursor": continuation_cursor,
                                    "orchestrator_planner": eff_planner,
                                    "orchestrator_executor": eff_executor,
                                    "on_turn_prepared": _on_turn_prepared,
                                    "on_usage_snapshot": _on_usage_snapshot,
                                }
                                try:
                                    c_params = inspect.signature(worker.run_continuation_turn).parameters
                                    if "defer_watch_arm" in c_params:
                                        cont_kwargs["defer_watch_arm"] = True
                                except (ValueError, TypeError):
                                    pass
                                result = worker.run_continuation_turn(**cont_kwargs)
                            else:
                                try:
                                    params = inspect.signature(worker.run_turn).parameters
                                    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                                    if fallback_handoff_context is not None and ("fallback_handoff_context" in params or accepts_var_kw):
                                        turn_kwargs["fallback_handoff_context"] = fallback_handoff_context
                                    if eff_planner is not None and ("orchestrator_planner" in params or accepts_var_kw):
                                        turn_kwargs["orchestrator_planner"] = eff_planner
                                    if eff_executor is not None and ("orchestrator_executor" in params or accepts_var_kw):
                                        turn_kwargs["orchestrator_executor"] = eff_executor
                                    if "on_turn_prepared" in params:
                                        turn_kwargs["on_turn_prepared"] = _on_turn_prepared
                                    if "on_usage_snapshot" in params:
                                        turn_kwargs["on_usage_snapshot"] = _on_usage_snapshot
                                    if "defer_watch_arm" in params:
                                        turn_kwargs["defer_watch_arm"] = True
                                except (ValueError, TypeError):
                                    pass
                                result = worker.run_turn(**turn_kwargs)
        except AntiError as exc:
            result = {"status": "cli_error", "error": str(exc), "usage": {}}
        except Exception as exc:
            log.exception("Unexpected Agy ACP run failure")
            result = {"status": "cli_error", "error": f"Agy 运行异常: {exc}", "usage": {}}
        finally:
            if thought_helper is not None:
                thought_helper.finish(wait_seconds=0.15)
            with event_lock:
                _flush_pending_locked()
                events_closed = True
                if events_db is not None:
                    try:
                        events_db.close()
                    except sqlite3.Error:
                        log.warning("Could not close the Agy event writer for run %s", rid, exc_info=True)
            if registered:
                self.runtime.unregister_turn(self._db_key, rid)
            for directory in staging_dirs:
                shutil.rmtree(directory, ignore_errors=True)

        status = result.get("status", "cli_error")
        answer = result.get("answer")
        error = result.get("error")
        conv_id = result.get("conversation_id")
        thread_broken = bool(result.get("thread_broken"))
        reset_seconds = result.get("reset_seconds")
        with snapshot_lock:
            snap_fallback = dict(last_snapshot_usage) if isinstance(last_snapshot_usage, dict) else None
            snap_cursor_json = prepared_cursor_json
            snap_model = prepared_effective_model
            snap_planner = prepared_planner
            snap_executor = prepared_executor
            final_art_conv = (str(conv_id).strip() if isinstance(conv_id, str) and str(conv_id).strip() else None) or pre_artifact_conv
            final_art_pre = (
                {}
                if final_art_conv and pre_artifacts_snap is None and initial_conv_id is None
                else pre_artifacts_snap
            )
        final_touched_names: set[str] = set()
        for raw_det in touched_artifact_details:
            m_name = self._extract_brain_md_name(final_art_conv, raw_det)
            if m_name:
                final_touched_names.add(m_name)
        run_artifacts = (
            self._diff_run_artifacts(final_art_conv, final_art_pre, touched_names=final_touched_names)
            if final_art_conv
            else []
        )
        artifacts_json = json.dumps(run_artifacts, ensure_ascii=False) if run_artifacts else None
        effective_model = result.get("effective_model") or snap_model or model
        if result.get("effective_model") is None:
            if snap_planner is not None:
                eff_planner = snap_planner
            if snap_executor is not None:
                eff_executor = snap_executor

        raw_result_usage = dict(result.get("usage") or {})
        if not self._has_recorded_usage_metrics(raw_result_usage) and snap_cursor_json:
            rec_usage, rec_model, rec_planner, rec_executor = self._recover_orphan_run_usage(
                raw_cursor=snap_cursor_json,
                fallback_model=effective_model,
            )
            if rec_usage:
                raw_result_usage = rec_usage
                if not result.get("effective_model") and rec_model:
                    effective_model = rec_model
                if rec_planner:
                    eff_planner = rec_planner
                if rec_executor:
                    eff_executor = rec_executor

        merged_usage = self._select_higher_usage(raw_result_usage, snap_fallback)
        usage, final_slices = self._strip_internal_usage_fields(merged_usage)
        if self._has_recorded_usage_metrics(usage) and (
            "estimated_cost_usd" not in usage or "model_breakdown" not in usage
        ):
            cost_info = agy_pricing.calculate_run_cost(
                model=effective_model,
                usage=usage,
                orchestrator_planner=eff_planner,
                orchestrator_executor=eff_executor,
                requested_effort=effort,
                include_slices=True,
            )
            usage["estimated_cost_usd"] = cost_info["estimated_cost_usd"]
            usage["model_breakdown"] = cost_info["model_breakdown"]
            if cost_info.get("actual_model") and not usage.get("actual_model"):
                usage["actual_model"] = cost_info["actual_model"]
            if cost_info.get("actual_model_enum") and not usage.get("actual_model_enum"):
                usage["actual_model_enum"] = cost_info["actual_model_enum"]
            if cost_info.get("actual_models") and not usage.get("actual_models"):
                usage["actual_models"] = cost_info["actual_models"]
            if final_slices is None and cost_info.get("model_slices"):
                final_slices = cost_info["model_slices"]
        usage_json = json.dumps(usage, ensure_ascii=False) if usage else None
        progress_messages = [
            str(m).strip()
            for m in (result.get("progress_messages") or [])
            if isinstance(m, str) and m.strip()
        ]
        progress_messages_json = json.dumps(progress_messages, ensure_ascii=False) if progress_messages else None
        fallback_notice = result.get("fallback_notice")
        error_detail = None
        if not result.get("auth_transient") and isinstance(error, str) and agy_protocol.is_auth_error_text(error):
            error_detail = "请先在顶部账号管理完成官方 Agy 登录后再试。"

        finished_at = _now()
        updated = False
        had_queued_at_finish = False
        session_title = ""
        outcome = _outcome_for_status(status)
        terminal_error = error if outcome == "failed" else None
        final_ledger_status = status
        handoff_to_background = bool(result.get("handoff_to_background"))
        live_checklist_to_persist = latest_checklist
        live_context_to_persist = latest_context
        if live_checklist_to_persist is None or live_context_to_persist is None:
            with self._local_lock:
                if live_checklist_to_persist is None:
                    live_checklist_to_persist = self._session_checklists.get((self._db_key, sid))
                if live_context_to_persist is None:
                    live_context_to_persist = self._session_contexts.get((self._db_key, sid))
        try:
            with self.connect() as db, db:
                cur = db.execute(
                    "UPDATE runs SET status=?, answer=?, error=?, error_detail=?, usage_json=COALESCE(?, usage_json), finished_at=?, progress_messages_json=?, effective_model=?, fallback_notice=?, artifacts_json=COALESCE(?, artifacts_json) WHERE id=? "
                    "AND status IN ('submitting','queued','running','unknown')",
                    (
                        status, answer, error, error_detail, usage_json, finished_at,
                        progress_messages_json, effective_model, fallback_notice, artifacts_json, rid,
                    ),
                )
                updated = cur.rowcount > 0
                if updated:
                    if thread_broken:
                        db.execute("UPDATE sessions SET conversation=NULL WHERE id=?", (sid,))
                        db.execute("DELETE FROM profile_conversations WHERE session_id=?", (sid,))
                    elif isinstance(conv_id, str) and conv_id:
                        db.execute("UPDATE sessions SET conversation=? WHERE id=?", (conv_id, sid))
                        db.execute(
                            "INSERT INTO profile_conversations (session_id,profile_id,conversation) VALUES (?,?,?) "
                            "ON CONFLICT(session_id,profile_id) DO UPDATE SET conversation=excluded.conversation",
                            (sid, profile_id, conv_id),
                        )
                if not updated:
                    existing_row = db.execute(
                        "SELECT status, usage_json FROM runs WHERE id=?",
                        (rid,),
                    ).fetchone()
                    if existing_row is not None and str(existing_row["status"] or "") in TERMINAL:
                        final_ledger_status = str(existing_row["status"])
                    existing_usage = self._parse_usage_json(existing_row["usage_json"] if existing_row else None)
                    higher_usage = self._select_higher_usage(usage, existing_usage)
                    if self._usage_rank(higher_usage) > self._usage_rank(usage):
                        usage, extra_slices = self._strip_internal_usage_fields(higher_usage)
                        if extra_slices is not None:
                            final_slices = extra_slices
                        usage_json = json.dumps(usage, ensure_ascii=False) if usage else None
                    if usage_json or answer or progress_messages_json or effective_model or fallback_notice or artifacts_json:
                        db.execute(
                            "UPDATE runs SET "
                            "usage_json = COALESCE(?, usage_json), "
                            "answer = COALESCE(answer, ?), "
                            "progress_messages_json = COALESCE(progress_messages_json, ?), "
                            "effective_model = COALESCE(effective_model, ?), "
                            "fallback_notice = COALESCE(fallback_notice, ?), "
                            "artifacts_json = COALESCE(?, artifacts_json) "
                            "WHERE id=? AND status='cancelled'",
                            (usage_json, answer, progress_messages_json, effective_model, fallback_notice, artifacts_json, rid),
                        )
                # Always persist live checklist & context metadata (even if force-cancelled before
                # _run_background returned) so restarts never revert progress.
                finished_operation = ""
                finished_prompt = ""
                finished_model: str | None = None
                finished_effort: str | None = None
                finished_mode: str | None = None
                finished_permission_mode: str | None = None
                is_auto_compact_run = False
                if updated:
                    op_row = db.execute(
                        "SELECT operation, prompt, model, effort, mode, permission_mode FROM runs WHERE id=?",
                        (rid,),
                    ).fetchone()
                    if op_row is not None:
                        finished_operation = str(op_row["operation"] or "")
                        finished_prompt = str(op_row["prompt"] or "")
                        finished_model = op_row["model"]
                        finished_effort = op_row["effort"]
                        finished_mode = op_row["mode"]
                        finished_permission_mode = op_row["permission_mode"]
                    is_auto_compact_run = finished_operation.startswith("auto_compact_")
                    is_compact_run = (
                        status == "success"
                        and (
                            finished_operation.startswith(("compact_", "auto_compact_"))
                            or finished_prompt.strip().lower().startswith("/compact")
                        )
                    )
                    if is_compact_run:
                        sess_ctx_row = db.execute(
                            "SELECT context_used, context_size FROM sessions WHERE id=?",
                            (sid,),
                        ).fetchone()
                        prev_used = (
                            int(sess_ctx_row["context_used"] or 0)
                            if sess_ctx_row is not None and sess_ctx_row["context_used"] is not None
                            else 0
                        )
                        prev_size = (
                            int(sess_ctx_row["context_size"] or 0)
                            if sess_ctx_row is not None and sess_ctx_row["context_size"] is not None
                            else 0
                        )
                        live_context_to_persist = _resolve_post_compact_context(
                            prev_used=prev_used,
                            prev_size=prev_size,
                            latest_context=latest_context,
                            fallback_context=live_context_to_persist,
                            usage=usage,
                            answer=answer,
                        )
                        before_tokens = (
                            prev_used
                            if prev_used > 0
                            else (
                                latest_context[0]
                                if latest_context and latest_context[0] > 0
                                else int(usage.get("input_tokens") or 0)
                            )
                        )
                        after_tokens = int(live_context_to_persist[0])
                        if before_tokens > 0 and after_tokens > 0:
                            usage = dict(usage)
                            usage["context_before_tokens"] = before_tokens
                            usage["context_after_tokens"] = after_tokens
                            usage_json = json.dumps(usage, ensure_ascii=False)
                            db.execute(
                                "UPDATE runs SET usage_json=? WHERE id=?",
                                (usage_json, rid),
                            )
                        with self._local_lock:
                            self._session_contexts[(self._db_key, sid)] = live_context_to_persist
                should_persist_live_meta = updated
                if not should_persist_live_meta:
                    has_newer_run = db.execute(
                        "SELECT 1 FROM runs r2 WHERE r2.session_id=? AND r2.id!=? "
                        "AND (r2.status IN ('submitting','queued','running','unknown') "
                        "     OR r2.rowid > COALESCE((SELECT rowid FROM runs WHERE id=?), 0)) "
                        "LIMIT 1",
                        (sid, rid, rid),
                    ).fetchone() is not None
                    should_persist_live_meta = not has_newer_run
                if should_persist_live_meta:
                    self._persist_session_live_meta(
                        db,
                        sid,
                        checklist=live_checklist_to_persist,
                        context=live_context_to_persist,
                    )
                if updated:
                    had_queued_at_finish = db.execute(
                        "SELECT 1 FROM queued_prompts WHERE session_id=? LIMIT 1",
                        (sid,),
                    ).fetchone() is not None
                    atomic_pause_reason: str | None = None
                    if had_queued_at_finish:
                        if handoff_to_background and status == "success":
                            atomic_pause_reason = "正在等待后台子代理汇总结果，已暂缓自动发送排队消息"
                        elif status != "success":
                            if is_auto_compact_run and status != "cancelled":
                                # Auto pre-compact failure falls back immediately to the queued user prompt.
                                atomic_pause_reason = None
                            elif is_auto_compact_run and status == "cancelled":
                                atomic_pause_reason = "已中止自动压缩，可点击队列立即发送原消息"
                            elif status == "cancelled":
                                atomic_pause_reason = "上一轮任务已中止，已暂停自动发送排队消息"
                            elif status == "rate_limited":
                                atomic_pause_reason = "当前账号触发限流保护，已暂停自动发送排队消息"
                            elif status == "timeout":
                                atomic_pause_reason = "上一轮任务超时，已暂停自动发送排队消息"
                            else:
                                atomic_pause_reason = "上一轮任务未成功，已暂停自动发送排队消息"
                    if atomic_pause_reason is not None:
                        db.execute(
                            "UPDATE sessions SET updated_at=?, queue_pause_reason=? WHERE id=?",
                            (finished_at, atomic_pause_reason, sid),
                        )
                    else:
                        db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (finished_at, sid))
                    title_row = db.execute("SELECT title FROM sessions WHERE id=?", (sid,)).fetchone()
                    session_title = str(title_row[0] or "") if title_row else ""
            if updated:
                with self._local_lock:
                    self._terminal_states[(self._db_key, sid)] = {
                        "completed_run_id": rid,
                        "outcome": outcome,
                        "error": terminal_error,
                    }
        finally:
            with self._local_lock:
                self._local_runs.discard(key)
                self._live_run_sids.pop(key, None)
                self._cancel_requested.discard(key)
                self._live_events.pop(key, None)
                self._live_event_seqs.pop(key, None)
                self._live_events_evicted_before.pop(key, None)
                self._active_run_artifacts_ctx.pop(key, None)
                extra_dirs = self._extra_staging_dirs.pop(key, [])
            for directory in extra_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            _EVENT_BUS.notify(key, finished=True)

        # Phase-2 two-phase handoff: cancel watch immediately when not handing off, but publish
        # the R1 idle transition BEFORE arming async wakeup so an immediate R2 wakeup cannot race ahead.
        should_arm_watch = False
        if worker is not None:
            if updated and handoff_to_background and status == "success":
                should_arm_watch = callable(getattr(worker, "arm_watch_wakeup", None))
                if not should_arm_watch:
                    handoff_to_background = False
            else:
                cancel_watch = getattr(worker, "cancel_watch_mode", None)
                if callable(cancel_watch):
                    cancel_watch()
                handoff_to_background = False

        sub_summary_fn = getattr(self.runtime, "session_subagent_summary", None)
        if callable(sub_summary_fn):
            sub_info = sub_summary_fn(str(self._db_key), sid) or {}
            final_subagent_state = sub_info.get("subagent_state") or (
                result.get("subagent_state") if handoff_to_background else "none"
            ) or ("working" if handoff_to_background else "none")
            final_subagent_count = int(sub_info.get("subagent_count") or 0)
            final_active_subagents = list(sub_info.get("active_subagents") or [])
        else:
            final_subagent_state = (result.get("subagent_state") or "working") if handoff_to_background else "none"
            final_subagent_count = 0
            final_active_subagents = []
        pending_approvals_fn = getattr(self.runtime, "session_pending_approvals", None)
        final_pending_approvals = (
            list(pending_approvals_fn(str(self._db_key), sid) or [])
            if callable(pending_approvals_fn)
            else []
        )
        final_artifacts = (
            self._list_artifacts_for_conversation(conv_id)
            if isinstance(conv_id, str) and conv_id
            else []
        )
        if updated:
            answer_preview = ""
            if outcome == "completed" and isinstance(answer, str) and answer.strip():
                answer_preview = " ".join(answer.strip().splitlines()[:4]).strip()[:200]
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "transition",
                "title": session_title,
                "status": "idle",
                "run_id": None,
                "completed_run_id": rid,
                "outcome": outcome,
                "error": terminal_error,
                **({"answer_preview": answer_preview} if answer_preview else {}),
                "updated_at": finished_at,
                "background_watching": handoff_to_background,
                "subagent_state": final_subagent_state,
                "subagent_count": final_subagent_count,
                "active_subagents": final_active_subagents,
                "pending_approval_count": len(final_pending_approvals),
                "pending_approvals": final_pending_approvals,
                "artifacts": final_artifacts,
                **(
                    {
                        "context_used": live_context_to_persist[0],
                        "context_size": live_context_to_persist[1],
                    }
                    if live_context_to_persist is not None
                    else {}
                ),
            })
        if should_arm_watch and worker is not None:
            arm_fn = getattr(worker, "arm_watch_wakeup", None)
            armed = bool(arm_fn()) if callable(arm_fn) else False
            if not armed:
                handoff_to_background = False
                if updated:
                    self._publish_anti_runtime({
                        "session_id": sid,
                        "event_kind": "watch_state",
                        "title": session_title,
                        "status": "idle",
                        "run_id": None,
                        "updated_at": _now(),
                        "background_watching": False,
                        "subagent_state": "none",
                        "subagent_count": 0,
                        "active_subagents": [],
                    })

        if status == "rate_limited" and isinstance(reset_seconds, (int, float)) and reset_seconds > 0:
            cooldown = max(60, min(int(reset_seconds), 3600))
        else:
            cooldown = 60 if status == "rate_limited" else 0
        self._record_ledger_run(
            rid,
            effective_model=effective_model,
            status=final_ledger_status,
            profile_id=profile_id,
            usage=usage,
            model_slices=final_slices,
            eff_planner=eff_planner,
            eff_executor=eff_executor,
            cooldown_seconds=cooldown,
        )
        if updated and had_queued_at_finish:
            self._handle_queue_after_run(
                sid,
                status=status,
                error=error,
                fallback_profile_id=profile_id,
                handoff_to_background=handoff_to_background,
                is_auto_compact=is_auto_compact_run,
            )
        elif (
            updated
            and not had_queued_at_finish
            and status == "success"
            and bool(isinstance(answer, str) and answer.strip())
            and not thread_broken
            and not handoff_to_background
            and not final_pending_approvals
            and not is_auto_compact_run
            and not finished_operation.startswith(("compact_", "auto_compact_"))
            and not finished_prompt.strip().lower().startswith("/compact")
        ):
            self._maybe_post_turn_auto_compact(
                sid,
                source_run_id=rid,
                model=finished_model,
                effort=finished_effort,
                mode=finished_mode,
                permission_mode=finished_permission_mode,
                orchestrator_planner=eff_planner,
                orchestrator_executor=eff_executor,
                fallback_profile_id=profile_id,
            )

    def _maybe_post_turn_auto_compact(
        self,
        sid: str,
        *,
        source_run_id: str,
        model: str | None,
        effort: str | None,
        mode: str | None,
        permission_mode: str | None,
        orchestrator_planner: str | None,
        orchestrator_executor: str | None,
        fallback_profile_id: str,
    ) -> None:
        """Immediately compact using the warm prompt cache right after a turn crosses 95% of threshold."""
        threshold_trigger = agy_profile.resolve_auto_compact_trigger_tokens()
        if threshold_trigger is None:
            return
        submission_fn = getattr(self.runtime, "submission", None)
        submission_ctx = submission_fn if callable(submission_fn) else (lambda: nullcontext(fallback_profile_id))
        try:
            with submission_ctx() as active_profile_id:
                eff_profile_id = str(active_profile_id or fallback_profile_id)
                with self._local_lock:
                    with self.connect() as db:
                        session_row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                        if session_row is None:
                            return
                        context_used = int(session_row["context_used"] or 0)
                        if context_used < threshold_trigger:
                            return
                        has_conv = bool(session_row["conversation"])
                        conv_for_disk = str(session_row["conversation"] or "").strip()
                        if not has_conv:
                            pc_row = db.execute(
                                "SELECT conversation FROM profile_conversations WHERE session_id=? LIMIT 1",
                                (sid,),
                            ).fetchone()
                            has_conv = pc_row is not None
                            if pc_row is not None and not conv_for_disk:
                                conv_for_disk = str(pc_row[0] or "").strip()
                        if not has_conv:
                            return
                        if conv_for_disk:
                            try:
                                if agy_protocol.has_pending_reply_on_disk(
                                    agy_profile.workspace_app_data_dir(),
                                    conv_for_disk,
                                ):
                                    log.debug(
                                        "Skipped post-turn auto-compact for session %s: unread pending reply on disk",
                                        sid,
                                    )
                                    return
                            except Exception:
                                pass
                        if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                            return
                        pending_fn = getattr(self.runtime, "session_pending_approvals", None)
                        if callable(pending_fn):
                            try:
                                if pending_fn(str(self._db_key), sid):
                                    return
                            except Exception:
                                pass
                        workers_fn = getattr(self.runtime, "list_workers", None) or getattr(self.runtime, "workers", None)
                        if callable(workers_fn):
                            try:
                                try:
                                    worker_list = workers_fn(str(self._db_key)) or []
                                except TypeError:
                                    worker_list = workers_fn() or []
                                for w in worker_list:
                                    if str(w.get("session_id") or "") == sid and (
                                        w.get("background_watching")
                                        or w.get("subagent_state") in ("working", "blocked")
                                    ):
                                        return
                            except Exception:
                                pass
                        has_cached_fn = getattr(self.runtime, "has_cached_commands", None)
                        if callable(has_cached_fn) and has_cached_fn(eff_profile_id):
                            cmds = {str(c.get("name") or "") for c in self.commands(profile_id=eff_profile_id).get("items", [])}
                            if "compact" not in cmds:
                                return
                        compact_model = str(model or session_row["model"] or DEFAULT_MODEL).strip()
                        compact_effort = str(effort or session_row["effort"] or DEFAULT_EFFORT).strip() or DEFAULT_EFFORT
                        eff_mode = mode if mode in {"plan", "accept-edits"} else session_row["mode"]
                        eff_perm = permission_mode or session_row["permission_mode"]
                        allowed, _ = self.ledger.check_run_allowed(compact_model, profile_id=eff_profile_id, conn=db)
                        if not allowed:
                            return
                    log.info(
                        "Auto post-turn compact triggered for session %s after run %s (used=%d >= trigger=%d, model=%s)",
                        sid,
                        source_run_id,
                        context_used,
                        threshold_trigger,
                        compact_model,
                    )
                    self.submit(
                        sid,
                        f"auto_compact_post_{source_run_id[-12:]}",
                        "/compact",
                        compact_model,
                        compact_effort,
                        [],
                        eff_profile_id,
                        [],
                        eff_mode,
                        eff_perm,
                        orchestrator_planner=orchestrator_planner,
                        orchestrator_executor=orchestrator_executor,
                    )
        except AntiError as exc:
            log.debug("Skipped post-turn auto-compact for session %s: %s", sid, exc)
        except Exception:
            log.warning("Failed to trigger post-turn auto-compact for session %s", sid, exc_info=True)

    def _handle_worker_async_wakeup(self, worker: Any, ctx: dict[str, Any]) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid:
            worker.abort_watch_waking()
            return
        with self._local_lock:
            try:
                with self.connect() as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    srow = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                    if srow is None:
                        worker.abort_watch_waking()
                        return
                    if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                        worker.abort_watch_waking()
                        return
                    rid = f"run_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_{uuid4().hex}"
                    operation = f"subagent_wakeup:{uuid4().hex[:12]}"
                    model = str(ctx.get("model") or srow["model"] or DEFAULT_MODEL)
                    effort = str(ctx.get("effort") or srow["effort"] or DEFAULT_EFFORT)
                    mode = str(ctx.get("mode") or srow["mode"] or "accept-edits")
                    permission_mode = str(
                        ctx.get("permission_mode")
                        or srow["permission_mode"]
                        or default_permission_mode(mode, None)
                    )
                    profile_id = str(ctx.get("profile_id") or getattr(worker, "profile_id", None) or "default")
                    conversation = str(ctx.get("acp_session_id") or srow["conversation"] or "") or None
                    workspace_dir = Path(str(srow["workspace"]))
                    session_title = str(srow["title"] or "")
                    now = _now()
                    owner_cursor_json = json.dumps({"owner_pid": os.getpid()}, ensure_ascii=False)
                    db.execute(
                        """
                        INSERT INTO runs
                        (id,session_id,operation,prompt,status,model,effort,references_json,profile_id,attachments_json,mode,permission_mode,started_at,recovery_cursor_json)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (rid, sid, operation, "", "running", model, effort, "[]", profile_id, "[]", mode, permission_mode, now, owner_cursor_json),
                    )
                    db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, sid))
            except Exception:
                log.exception("Failed opening async continuation run for Anti session %s", sid)
                worker.abort_watch_waking()
                return

            self._local_runs.add((self._db_key, rid))
            self._live_run_sids[(self._db_key, rid)] = sid
            self._terminal_states.pop((self._db_key, sid), None)
            threading.Thread(
                target=self._run_background,
                kwargs={
                    "sid": sid,
                    "rid": rid,
                    "workspace": workspace_dir,
                    "profile_id": profile_id,
                    "conversation": conversation,
                    "prompt_text": "",
                    "model": model,
                    "effort": effort,
                    "mode": mode,
                    "permission_mode": permission_mode,
                    "staged": [],
                    "staging_dirs": [],
                    "attachments": [],
                    "orchestrator_planner": ctx.get("orchestrator_planner"),
                    "orchestrator_executor": ctx.get("orchestrator_executor"),
                    "continuation_worker": worker,
                    "continuation_cursor": ctx.get("handoff_cursor"),
                },
                name=f"anti-cont-{rid[:12]}",
                daemon=True,
            ).start()
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "transition",
                "title": session_title,
                "status": "running",
                "run_id": rid,
                "completed_run_id": None,
                "outcome": None,
                "error": None,
                "updated_at": now,
                "background_watching": False,
            })

    @staticmethod
    def _persist_session_live_meta(
        db: sqlite3.Connection,
        sid: str,
        *,
        checklist: tuple[list[dict[str, str]], str | None] | None = None,
        context: tuple[int, int] | None = None,
    ) -> None:
        if checklist is not None:
            steps_json = json.dumps(checklist[0], ensure_ascii=False)
            db.execute(
                "UPDATE sessions SET task_steps_json=?, task_focus=? WHERE id=?",
                (steps_json, checklist[1], sid),
            )
        if context is not None:
            db.execute(
                "UPDATE sessions SET context_used=?, context_size=? WHERE id=?",
                (context[0], context[1], sid),
            )

    def _apply_auto_title(
        self,
        sid: str,
        raw_title: str,
        *,
        status: str,
        run_id: str | None,
    ) -> bool:
        cleaned = " ".join(str(raw_title or "").split()).strip()
        if not cleaned:
            return False
        bounded = cleaned[:120]
        changed = False
        try:
            with self.connect() as db, db:
                row = db.execute(
                    "SELECT title, COALESCE(title_manual, 0) AS title_manual, "
                    "COALESCE(title_source, 'empty') AS title_source, "
                    "(SELECT COUNT(*) FROM runs r WHERE r.session_id=sessions.id "
                    " AND COALESCE(r.operation, '') NOT LIKE 'subagent_wakeup:%') AS user_run_count "
                    "FROM sessions WHERE id=?",
                    (sid,),
                ).fetchone()
                if row is None:
                    return False
                if int(row["title_manual"] or 0) != 0:
                    return False
                source = str(row["title_source"] or "empty")
                current_title = str(row["title"] or "").strip()
                # Only auto-title an unnamed session (empty or first-turn prompt placeholder)
                # on its initial user turn, then lock title_source='auto' so subsequent turns,
                # reconnect/session-load replays, or topic shifts never overwrite the title.
                if source == "empty":
                    if current_title:
                        return False
                elif source != "prompt":
                    return False
                if int(row["user_run_count"] or 0) > 1:
                    return False
                cur = db.execute(
                    "UPDATE sessions SET title=?, title_source='auto' "
                    "WHERE id=? AND COALESCE(title_manual, 0)=0 "
                    "AND COALESCE(title_source, 'empty') IN ('empty', 'prompt')",
                    (bounded, sid),
                )
                changed = cur.rowcount > 0 and bounded != current_title
        except sqlite3.Error:
            log.debug("Failed updating auto session title for %s", sid, exc_info=True)
            return False
        if changed:
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "patch",
                "title": bounded,
                "status": status,
                "run_id": run_id,
            })
        return changed

    def _handle_worker_session_title(self, worker: Any, title: str) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid or not title:
            return
        active_turn = getattr(worker, "active_turn", None)
        status = "running" if active_turn is not None else "idle"
        run_id = getattr(active_turn, "run_id", None) if active_turn is not None else None
        self._apply_auto_title(sid, title, status=status, run_id=run_id)

    def _apply_upstream_mode(
        self,
        sid: str,
        mode: str,
        *,
        permission_mode: str | None = None,  # noqa: ARG002
        status: str,
        run_id: str | None,
    ) -> bool:
        if mode not in ("plan", "accept-edits"):
            return False
        # Preserve the user's persisted `permission_mode` in SQLite (runtime enforces
        # `default_permission_mode("plan", perm) == "approval-required"` automatically while in
        # plan mode, and restores the user's original permission_mode when returning to accept-edits).
        try:
            with self.connect() as db, db:
                cur = db.execute(
                    "UPDATE sessions SET mode=? WHERE id=? AND COALESCE(mode, 'accept-edits') != ?",
                    (mode, sid, mode),
                )
                updated = cur.rowcount > 0
        except sqlite3.Error:
            log.debug("Failed updating upstream session mode for %s", sid, exc_info=True)
            return False
        if updated:
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "patch",
                "mode": mode,
                "status": status,
                "run_id": run_id,
            })
        return updated

    def _handle_worker_session_mode(self, worker: Any, mode: str) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid or mode not in ("plan", "accept-edits"):
            return
        active_turn = getattr(worker, "active_turn", None)
        status = "running" if active_turn is not None else "idle"
        run_id = getattr(active_turn, "run_id", None) if active_turn is not None else None
        w_perm = getattr(worker, "_policy_permission_mode", None)
        self._apply_upstream_mode(sid, mode, permission_mode=w_perm, status=status, run_id=run_id)

    def _handle_worker_session_context(self, worker: Any, used: int, size: int) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid or used < 0 or size <= 0:
            return
        resumed_fallback = bool(getattr(worker, "resumed_fallback", False))
        updated = False
        eff_used = used
        eff_size = size
        try:
            with self.connect() as db, db:
                row = db.execute(
                    "SELECT context_used, context_size FROM sessions WHERE id=?",
                    (sid,),
                ).fetchone()
                if row is None:
                    return
                existing_used = row["context_used"]
                existing_size = row["context_size"]
                # Avoid clobbering an existing non-zero session context with an initial
                # `used=0` frame unless the worker explicitly fell back to a fresh session.
                if (
                    used == 0
                    and isinstance(existing_used, int)
                    and existing_used > 0
                    and not resumed_fallback
                ):
                    eff_used = existing_used
                if existing_used == eff_used and existing_size == eff_size:
                    return
                db.execute(
                    "UPDATE sessions SET context_used=?, context_size=? WHERE id=?",
                    (eff_used, eff_size, sid),
                )
                updated = True
        except sqlite3.Error:
            log.debug("Failed updating idle session context for %s", sid, exc_info=True)
            return
        if updated:
            with self._local_lock:
                self._session_contexts[(self._db_key, sid)] = (eff_used, eff_size)
            active_turn = getattr(worker, "active_turn", None)
            status = "running" if active_turn is not None else "idle"
            run_id = getattr(active_turn, "run_id", None) if active_turn is not None else None
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "patch",
                "status": status,
                "run_id": run_id,
                "context_used": eff_used,
                "context_size": eff_size,
            })

    def _handle_worker_approval_changed(self, worker: Any) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid:
            return
        approvals = getattr(worker, "approvals", None)
        pending = approvals.list_views() if approvals is not None else []
        is_watching = bool(getattr(worker, "is_background_watching", lambda: False)())
        active_turn = getattr(worker, "active_turn", None)
        worker_closed = bool(getattr(worker, "_closed", False))
        abort_ev = getattr(worker, "_abort_event", None)
        worker_aborted = bool(abort_ev is not None and abort_ev.is_set())
        turn_alive = (
            active_turn is not None
            and not getattr(active_turn, "cancelled", False)
            and not worker_closed
            and not worker_aborted
        )
        if turn_alive:
            rid = getattr(active_turn, "run_id", None)
            if rid:
                with self._local_lock:
                    if (self._db_key, rid) not in self._local_runs:
                        turn_alive = False
        if turn_alive:
            eff_status = "waiting_input" if pending else "running"
            eff_rid = getattr(active_turn, "run_id", None)
        else:
            eff_status = "waiting_input" if pending else "idle"
            eff_rid = None
        self._publish_anti_runtime({
            "session_id": sid,
            "event_kind": "patch",
            "status": eff_status,
            "run_id": eff_rid,
            "updated_at": _now(),
            "background_watching": is_watching,
            "pending_approval_count": len(pending),
            "pending_approvals": pending,
        })

    def _handle_worker_watch_state_changed(self, worker: Any, info: dict[str, Any]) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid:
            return
        if getattr(worker, "active_turn", None) is not None:
            return
        try:
            with self.connect() as db:
                has_active_run = db.execute(
                    "SELECT 1 FROM runs WHERE session_id=? AND status IN ('submitting','queued','running','unknown') LIMIT 1",
                    (sid,),
                ).fetchone() is not None
            if has_active_run:
                return
        except Exception:
            pass
        watching = bool(info.get("background_watching"))
        orphan_exited = bool(info.get("orphan_exited"))
        active_subs = list(info.get("active_subagents") or [])
        sub_count = int(info.get("subagent_count") if info.get("subagent_count") is not None else len(active_subs))
        self._publish_anti_runtime({
            "session_id": sid,
            "event_kind": "transition" if (orphan_exited and not watching) else "patch",
            "status": "idle",
            "run_id": None,
            "updated_at": _now(),
            "background_watching": watching,
            "subagent_state": info.get("subagent_state") or "none",
            "subagent_count": sub_count,
            "active_subagents": active_subs,
        })
        if orphan_exited and not watching:
            self._handle_queue_after_run(
                sid,
                status="success",
                error=None,
                fallback_profile_id=str(getattr(worker, "profile_id", None) or "default"),
                handoff_to_background=False,
            )

    def _handle_worker_async_disconnect(self, worker: Any, _ctx: dict[str, Any]) -> None:
        sid = str(getattr(worker, "session_id", "") or "")
        if not sid:
            return
        try:
            with self.connect() as db, db:
                has_q = db.execute("SELECT 1 FROM queued_prompts WHERE session_id=? LIMIT 1", (sid,)).fetchone() is not None
                if has_q:
                    db.execute(
                        "UPDATE sessions SET queue_pause_reason=? WHERE id=?",
                        ("Agy 后台进程在等待子代理期间已断开连接，已暂停自动发送排队消息", sid),
                    )
                else:
                    db.execute("UPDATE sessions SET queue_pause_reason=NULL WHERE id=?", (sid,))
        except sqlite3.Error:
            log.debug("Failed updating queue_pause_reason on async disconnect for %s", sid, exc_info=True)
        self._publish_anti_runtime({
            "session_id": sid,
            "event_kind": "transition",
            "status": "idle",
            "run_id": None,
            "completed_run_id": None,
            "outcome": None,
            "error": "Agy 后台进程在等待子代理期间已断开连接",
            "updated_at": _now(),
            "background_watching": False,
            "subagent_state": "none",
            "subagent_count": 0,
            "active_subagents": [],
            "pending_approval_count": 0,
            "pending_approvals": [],
        })

    @staticmethod
    def _parse_iso_utc(raw: Any) -> datetime | None:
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
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _strip_effort_suffix(model_id: str) -> str:
        return re.sub(r"-(low|medium|high|xhigh|max)$", "", (model_id or "").strip(), flags=re.IGNORECASE)

    def _resolve_legal_compact_model(self, raw_model: str, *, profile_id: str) -> tuple[str, str] | None:
        """Resolve a configured idle-compact model family/ID against the profile's legal catalog."""
        target = (raw_model or "").strip()
        if not target:
            return None
        target_family = self._strip_effort_suffix(target).lower()
        items: list[dict[str, Any]] = []
        models_fn = getattr(self.runtime, "models", None)
        if callable(models_fn):
            try:
                raw_items = models_fn(profile_id=profile_id)
            except TypeError:
                try:
                    raw_items = models_fn()
                except Exception:
                    raw_items = []
            except Exception:
                raw_items = []
            if isinstance(raw_items, list):
                items = [it for it in raw_items if isinstance(it, dict) and isinstance(it.get("id"), str)]

        if not items:
            # No live catalog cached yet (e.g. cold boot / unit tests): accept concrete non-orchestrator ID.
            if "orchestrator" in target.lower():
                return None
            return target, "medium"

        matches: list[dict[str, Any]] = []
        for item in items:
            item_id = str(item.get("id") or "").strip()
            if not item_id or item.get("is_orchestrator") or "orchestrator" in item_id.lower():
                continue
            item_family = self._strip_effort_suffix(item_id).lower()
            if item_id.lower() == target.lower() or item_family == target_family:
                matches.append(item)
        if not matches:
            return None

        by_effort: dict[str, str] = {}
        plain_item: dict[str, Any] | None = None
        for item in matches:
            item_id = str(item["id"]).strip()
            m = re.search(r"-(low|medium|high|xhigh|max)$", item_id, flags=re.IGNORECASE)
            if m:
                by_effort[m.group(1).lower()] = item_id
            else:
                plain_item = item

        for pref in ("medium", "low", "high"):
            if pref in by_effort:
                return by_effort[pref], pref
        if plain_item is not None:
            efforts = [str(e).lower() for e in (plain_item.get("efforts") or []) if isinstance(e, str)]
            chosen_eff = next(
                (e for e in ("medium", "low", str(plain_item.get("default_effort") or "").lower(), DEFAULT_EFFORT) if e and (not efforts or e in efforts)),
                DEFAULT_EFFORT,
            )
            return str(plain_item["id"]).strip(), chosen_eff
        first_id = str(matches[0]["id"]).strip()
        m_first = re.search(r"-(low|medium|high|xhigh|max)$", first_id, flags=re.IGNORECASE)
        return first_id, (m_first.group(1).lower() if m_first else DEFAULT_EFFORT)

    def _resolve_auto_pre_compact(
        self,
        db: sqlite3.Connection,
        session: dict[str, Any],
        *,
        sid: str,
        operation: str,
        prompt: str,
        model: str,
        effort: str = "high",
        orchestrator_planner: str | None,
        orchestrator_executor: str | None,
        profile_id: str,
        consume_queued_id: str | None,
    ) -> tuple[str, str, str, str | None, str | None] | None:
        """Return `(trigger_kind, compact_model, compact_effort, planner, executor)` when pre-turn compaction should run first.

        Triggers in two cases:
        1. Threshold guard (`trigger_kind='threshold'`): configured `auto_compact_override` is set and
           `context_used >= 95%` of that threshold (needed because `agy acp` does not read
           `AGY_CLI_AUTO_COMPACT_OVERRIDE`). Keeps the session's current model while prompt cache is warm;
           uses the configured cheaper idle model only if cache has expired.
        2. Cold-session pre-compaction (`trigger_kind='cold'`): `compact_idle_auto` is enabled,
           `context_used >= compact_idle_min_tokens`, and the session has been idle for at least
           `compact_cold_minutes`.
        """
        if consume_queued_id is not None and consume_queued_id.startswith("q_ac_"):
            return None
        if operation.startswith(("compact_", "auto_compact_")):
            return None
        stripped = (prompt or "").strip()
        if not stripped or stripped.startswith("/"):
            return None

        context_used = int(session.get("context_used") or 0)
        threshold_trigger = agy_profile.resolve_auto_compact_trigger_tokens()
        threshold_hit = threshold_trigger is not None and context_used >= threshold_trigger

        policy = agy_profile.get_compact_idle_policy()
        min_tokens = int(policy.get("min_tokens") or 256_000)
        idle_minutes = int(policy.get("idle_minutes") or agy_profile.DEFAULT_COMPACT_IDLE_MINUTES)
        cold_minutes = int(policy.get("cold_minutes") or agy_profile.DEFAULT_COMPACT_COLD_MINUTES)
        cold_eligible = (
            consume_queued_id is None
            and bool(policy.get("auto"))
            and context_used >= min_tokens
        )
        if not threshold_hit and not cold_eligible:
            return None

        has_conv = bool(session.get("conversation"))
        if not has_conv:
            has_conv = db.execute(
                "SELECT 1 FROM profile_conversations WHERE session_id=? LIMIT 1",
                (sid,),
            ).fetchone() is not None
        if not has_conv:
            return None

        if consume_queued_id is None and (
            db.execute("SELECT 1 FROM queued_prompts WHERE session_id=? LIMIT 1", (sid,)).fetchone() is not None
        ):
            return None

        last_run = db.execute(
            "SELECT prompt, operation, finished_at, started_at FROM runs WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
            (sid,),
        ).fetchone()
        if last_run is not None:
            last_prompt = str(last_run["prompt"] or "").strip().lower()
            last_op = str(last_run["operation"] or "")
            if last_prompt.startswith("/compact") or last_op.startswith(("compact_", "auto_compact_")):
                return None
            last_ts = self._parse_iso_utc(last_run["finished_at"]) or self._parse_iso_utc(last_run["started_at"])
        else:
            last_ts = None
        if last_ts is None:
            last_ts = self._parse_iso_utc(session.get("updated_at"))

        idle_seconds = (datetime.now(timezone.utc) - last_ts).total_seconds() if last_ts is not None else 0.0
        cold_hit = cold_eligible and last_ts is not None and idle_seconds >= cold_minutes * 60
        if not threshold_hit and not cold_hit:
            return None

        # Never interrupt active subagent background watch or pending approvals.
        pending_fn = getattr(self.runtime, "session_pending_approvals", None)
        if callable(pending_fn):
            try:
                if pending_fn(str(self._db_key), sid):
                    return None
            except Exception:
                pass
        workers_fn = getattr(self.runtime, "list_workers", None) or getattr(self.runtime, "workers", None)
        if callable(workers_fn):
            try:
                try:
                    worker_list = workers_fn(str(self._db_key)) or []
                except TypeError:
                    worker_list = workers_fn() or []
                for w in worker_list:
                    if str(w.get("session_id") or "") == sid and (
                        w.get("background_watching")
                        or w.get("subagent_state") in ("working", "blocked")
                    ):
                        return None
            except Exception:
                pass

        has_cached_fn = getattr(self.runtime, "has_cached_commands", None)
        if callable(has_cached_fn) and has_cached_fn(profile_id):
            cmds = {str(c.get("name") or "") for c in self.commands(profile_id=profile_id).get("items", [])}
            if "compact" not in cmds:
                return None

        def _try_cheaper_idle_model() -> tuple[str, str, str | None, str | None] | None:
            configured_model = policy.get("model")
            if not configured_model:
                return None
            resolved = self._resolve_legal_compact_model(str(configured_model), profile_id=profile_id)
            if resolved is None:
                return None
            cand_model, cand_effort = resolved
            # Monotonic cheaper check: only switch when compact_model input rate < main model input rate.
            main_pricing_id = (orchestrator_planner or model or DEFAULT_MODEL).strip()
            try:
                compact_rate = agy_pricing.resolve_model_rates(cand_model).tier_for_context(context_used).input
                main_rate = agy_pricing.resolve_model_rates(main_pricing_id).tier_for_context(context_used).input
                if compact_rate >= main_rate:
                    return None
            except Exception:
                log.debug("Auto compact rate comparison skipped", exc_info=True)
            allowed, _ = self.ledger.check_run_allowed(cand_model, profile_id=profile_id, conn=db)
            if not allowed:
                return None
            return cand_model, cand_effort, None, None

        if threshold_hit:
            cache_expired = last_ts is not None and idle_seconds >= idle_minutes * 60
            if cache_expired:
                cheaper = _try_cheaper_idle_model()
                if cheaper is not None:
                    log.info(
                        "Auto threshold pre-compact triggered for session %s (used=%d >= trigger=%d, cache expired -> %s)",
                        sid,
                        context_used,
                        threshold_trigger,
                        cheaper[0],
                    )
                    return ("threshold", *cheaper)
            keep_model = (model or DEFAULT_MODEL).strip()
            keep_effort = (effort or "high").strip() or "high"
            allowed, _ = self.ledger.check_run_allowed(keep_model, profile_id=profile_id, conn=db)
            if not allowed:
                return None
            log.info(
                "Auto threshold pre-compact triggered for session %s (used=%d >= trigger=%d, keeping model=%s)",
                sid,
                context_used,
                threshold_trigger,
                keep_model,
            )
            return ("threshold", keep_model, keep_effort, orchestrator_planner, orchestrator_executor)

        # Cold-session auto pre-compaction path.
        if policy.get("model"):
            cheaper = _try_cheaper_idle_model()
            return ("cold", *cheaper) if cheaper is not None else None
        keep_model = (model or DEFAULT_MODEL).strip()
        keep_effort = (effort or "high").strip() or "high"
        allowed, _ = self.ledger.check_run_allowed(keep_model, profile_id=profile_id, conn=db)
        if not allowed:
            return None
        return ("cold", keep_model, keep_effort, orchestrator_planner, orchestrator_executor)

    def submit(
        self,
        sid: str,
        operation: str,
        prompt: str,
        model: str | None = None,
        effort: str | None = None,
        references: list[tuple[int, str]] | None = None,
        profile_id: str = "default",
        attachments: list[dict] | None = None,
        mode: str | None = None,
        permission_mode: str | None = None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
        *,
        consume_queued_id: str | None = None,
    ) -> dict:
        session = self.session(sid)
        model, effort, mode, resolved_permission, orchestrator_planner, orchestrator_executor = (
            self._resolve_session_submission_params(
                session,
                model=model,
                effort=effort,
                mode=mode,
                permission_mode=permission_mode,
                orchestrator_planner=orchestrator_planner,
                orchestrator_executor=orchestrator_executor,
            )
        )
        references = references or []
        attachments = attachments or []
        normalized_refs = [[file_id, path] for file_id, path in references]
        refs_json = json.dumps(normalized_refs, ensure_ascii=False)
        attachments_json = json.dumps(attachments, ensure_ascii=False)
        workspace_dir = Path(session["workspace"])
        if not workspace_dir.is_dir():
            raise AntiError(409, "Project directory is unavailable")
        _, artifacts = project(session["project"])
        staged: list[Path] = []
        staging_dirs: list[Path] = []
        staged_attachments: list[dict] = []

        with self._local_lock:
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                auto_compact_cold_op = f"auto_compact_{operation}"
                auto_compact_threshold_op = f"auto_compact_threshold_{operation}"
                existing = db.execute(
                    "SELECT * FROM runs WHERE session_id=? AND operation IN (?, ?, ?)",
                    (sid, operation, auto_compact_cold_op, auto_compact_threshold_op),
                ).fetchone()
                if existing is not None:
                    decoded = self._decode_run(existing)
                    if existing["operation"] in (auto_compact_cold_op, auto_compact_threshold_op):
                        return decoded
                    if (
                        decoded["prompt"] != prompt
                        or (decoded["model"] or DEFAULT_MODEL) != model
                        or (decoded["effort"] or DEFAULT_EFFORT) != effort
                        or (existing["references_json"] or "[]") != refs_json
                        or (existing["attachments_json"] or "[]") != attachments_json
                        or (decoded.get("mode") or "accept-edits") != mode
                        or (decoded.get("permission_mode") or default_permission_mode(mode, None)) != resolved_permission
                    ):
                        raise AntiError(409, "Operation already exists with different parameters")
                    return decoded
                if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                    raise AntiError(409, "Another Anti run is already active for this session")
                if consume_queued_id is not None:
                    cur = db.execute(
                        "DELETE FROM queued_prompts WHERE session_id=? AND id=?",
                        (sid, consume_queued_id),
                    )
                    if cur.rowcount == 0:
                        raise AntiError(409, "该排队消息已取消或已开始发送")
                allowed, blocked_reason = self.ledger.check_run_allowed(model, profile_id=profile_id, conn=db)
                if not allowed:
                    raise AntiError(429, blocked_reason or "当前账号处于风控冷却中，请稍后重试。")

                auto_compact = self._resolve_auto_pre_compact(
                    db,
                    session,
                    sid=sid,
                    operation=operation,
                    prompt=prompt,
                    model=model,
                    effort=effort,
                    orchestrator_planner=orchestrator_planner,
                    orchestrator_executor=orchestrator_executor,
                    profile_id=profile_id,
                    consume_queued_id=consume_queued_id,
                )
                if auto_compact is not None:
                    trigger_kind, compact_model, compact_effort, compact_planner, compact_executor = auto_compact
                    queued_id = f"q_ac_{uuid4().hex[:12]}"
                    created_at = _now()
                    min_pos_row = db.execute(
                        "SELECT MIN(position) FROM queued_prompts WHERE session_id=?",
                        (sid,),
                    ).fetchone()
                    head_pos = (int(min_pos_row[0]) - 1) if (min_pos_row and min_pos_row[0] is not None) else 0
                    db.execute(
                        """
                        INSERT INTO queued_prompts (
                            id, session_id, position, prompt, model, effort,
                            references_json, attachments_json, mode, permission_mode,
                            orchestrator_planner, orchestrator_executor, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            queued_id, sid, head_pos, prompt, model, effort,
                            refs_json, attachments_json, mode, resolved_permission,
                            orchestrator_planner, orchestrator_executor, created_at,
                        ),
                    )
                    operation = auto_compact_threshold_op if trigger_kind == "threshold" else auto_compact_cold_op
                    prompt = "/compact"
                    model = compact_model
                    effort = compact_effort
                    references = []
                    attachments = []
                    refs_json = "[]"
                    attachments_json = "[]"
                    orchestrator_planner = compact_planner
                    orchestrator_executor = compact_executor

                rid = f"run_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_{uuid4().hex}"
                staging = artifacts / "references" / rid
                try:
                    staged, staging_dirs, staged_attachments = prepare_inputs(references, attachments, workspace_dir, staging)
                except ReferenceError as exc:
                    raise AntiError(422, str(exc)) from exc

                cli_prompt = self._build_cli_prompt(prompt, staged_attachments, staged, workspace_dir)
                conversation = session.get("conversation")
                if not conversation:
                    conv_row = db.execute(
                        "SELECT conversation FROM profile_conversations WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
                        (sid,),
                    ).fetchone()
                    conversation = conv_row[0] if conv_row else None
                handoff_summary = self._build_handoff_summary(db, sid)

                now = _now()
                run = {
                    "id": rid,
                    "session_id": sid,
                    "operation": operation,
                    "prompt": prompt,
                    "status": "running",
                    "answer": None,
                    "artifact": None,
                    "sha256": None,
                    "error": None,
                    "model": model,
                    "effort": effort,
                    "references_json": refs_json,
                    "error_detail": None,
                    "profile_id": profile_id,
                    "attachments_json": attachments_json,
                    "mode": mode,
                    "permission_mode": resolved_permission,
                    "started_at": now,
                    "finished_at": None,
                }
                owner_cursor_json = json.dumps({"owner_pid": os.getpid()}, ensure_ascii=False)
                db.execute(
                    """
                    INSERT INTO runs
                    (id,session_id,operation,prompt,status,model,effort,references_json,profile_id,attachments_json,mode,permission_mode,started_at,recovery_cursor_json)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (rid, sid, operation, prompt, "running", model, effort, refs_json, profile_id, attachments_json, mode, resolved_permission, now, owner_cursor_json),
                )
                cached_cl = self._session_checklists.get((self._db_key, sid))
                if cached_cl is not None:
                    existing_steps = cached_cl[0]
                else:
                    raw_steps_json = session.get("task_steps_json")
                    try:
                        existing_steps = agy_protocol.normalize_task_steps(
                            json.loads(raw_steps_json) if isinstance(raw_steps_json, str) and raw_steps_json.strip() else []
                        )
                    except ValueError:
                        existing_steps = []
                clear_finished_checklist = bool(
                    existing_steps and all(s.get("status") in ("done", "skipped") for s in existing_steps)
                )
                if not session["title"]:
                    title_source = (
                        prompt
                        or (attachments[0].get("name") if attachments else "")
                        or (Path(references[0][1]).name if references else "")
                        or "附件消息"
                    )
                    effective_title = _prompt_title(title_source)
                    if clear_finished_checklist:
                        db.execute(
                            "UPDATE sessions SET title=?, title_source='prompt', updated_at=?, queue_pause_reason=NULL, task_steps_json=NULL, task_focus=NULL WHERE id=?",
                            (effective_title, now, sid),
                        )
                    else:
                        db.execute(
                            "UPDATE sessions SET title=?, title_source='prompt', updated_at=?, queue_pause_reason=NULL WHERE id=?",
                            (effective_title, now, sid),
                        )
                else:
                    effective_title = str(session["title"])
                    if clear_finished_checklist:
                        db.execute(
                            "UPDATE sessions SET updated_at=?, queue_pause_reason=NULL, task_steps_json=NULL, task_focus=NULL WHERE id=?",
                            (now, sid),
                        )
                    else:
                        db.execute(
                            "UPDATE sessions SET updated_at=?, queue_pause_reason=NULL WHERE id=?",
                            (now, sid),
                        )
                if clear_finished_checklist:
                    self._session_checklists.pop((self._db_key, sid), None)
                queued_count_after_submit = int(
                    db.execute("SELECT COUNT(*) FROM queued_prompts WHERE session_id=?", (sid,)).fetchone()[0]
                )

            self._local_runs.add((self._db_key, rid))
            self._live_run_sids[(self._db_key, rid)] = sid
            self._terminal_states.pop((self._db_key, sid), None)

        if isinstance(conversation, str) and conversation:
            try:
                agy_profile.rescue_conversation_files(conversation)
            except Exception:
                log.debug("Could not rescue conversation files for %s", conversation, exc_info=True)
        threading.Thread(
            target=self._run_background,
            kwargs={
                "sid": sid,
                "rid": rid,
                "workspace": workspace_dir,
                "profile_id": profile_id,
                "conversation": conversation,
                "prompt_text": cli_prompt,
                "model": model,
                "effort": effort,
                "mode": mode,
                "permission_mode": resolved_permission,
                "staged": staged,
                "staging_dirs": staging_dirs,
                "attachments": staged_attachments,
                "fallback_handoff_context": handoff_summary,
                "orchestrator_planner": orchestrator_planner,
                "orchestrator_executor": orchestrator_executor,
            },
            daemon=True,
        ).start()
        start_payload: dict[str, Any] = {
            "session_id": sid,
            "event_kind": "transition",
            "title": effective_title,
            "status": "running",
            "run_id": rid,
            "completed_run_id": None,
            "outcome": None,
            "error": None,
            "updated_at": now,
            "queued_count": queued_count_after_submit,
        }
        if clear_finished_checklist:
            start_payload["task_steps"] = []
            start_payload["task_focus"] = None
        self._publish_anti_runtime(start_payload)
        return self._decode_run(self._raw_run(sid, rid))

    def _raw_run(self, sid: str, rid: str) -> sqlite3.Row:
        self.session(sid)
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE session_id=? AND id=?", (sid, rid)).fetchone()
        if not row:
            raise AntiError(404, "Anti run not found")
        return row

    def run(self, sid: str, rid: str) -> dict:
        item = self._decode_run(self._raw_run(sid, rid))
        self._overlay_active_run_artifacts(item)
        return item

    def edit_count(self) -> int:
        with self._local_lock:
            return len(self._local_runs)

    def pending_approvals(self, sid: str) -> list[dict]:
        self.session(sid)
        fn = getattr(self.runtime, "session_pending_approvals", None)
        return list(fn(str(self._db_key), sid)) if callable(fn) else []

    def approve_session(
        self,
        sid: str,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> list[dict]:
        self.session(sid)
        fn = getattr(self.runtime, "approve_session", None)
        if not callable(fn) or not fn(
            str(self._db_key),
            sid,
            approval_id,
            decision,
            option_id=option_id,
            persist=persist,
        ):
            raise AntiError(409, "该审批请求已过期或已完成")
        return self.pending_approvals(sid)

    def approve(
        self,
        sid: str,
        rid: str,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> dict:
        run = self.run(sid, rid)
        if run["status"] not in ACTIVE:
            raise AntiError(409, "当前运行已经结束，无法再提交审批")
        try:
            ok = self.runtime.approve_turn(
                self._db_key,
                rid,
                approval_id,
                decision,
                option_id=option_id,
                persist=persist,
            )
        except TypeError:
            ok = self.runtime.approve_turn(self._db_key, rid, approval_id, decision, option_id=option_id)
        if not ok:
            raise AntiError(409, "该审批请求已过期或已完成")
        return self.refresh(sid, rid)

    def refresh(self, sid: str, rid: str) -> dict:
        run = self.run(sid, rid)
        if run["status"] not in ACTIVE:
            return run
        approval = self.runtime.active_turn_approval(self._db_key, rid)
        if approval is not None:
            run["approval"] = approval
            return run
        with self._local_lock:
            alive = (self._db_key, rid) in self._local_runs
        if alive:
            return run
        if admin_data_lock_held_by_other(self._db_key.parent) is not None:
            return run
        with self.connect() as db:
            cursor_row = db.execute(
                "SELECT recovery_cursor_json FROM runs WHERE id=? AND session_id=?",
                (rid, sid),
            ).fetchone()
        if cursor_row is not None and self._is_run_owned_by_other_live_process(cursor_row["recovery_cursor_json"]):
            return run
        self._finalize_orphaned_run(sid, rid)
        return self.run(sid, rid)

    def _record_ledger_run(
        self,
        rid: str,
        *,
        effective_model: str,
        status: str,
        profile_id: str,
        usage: dict[str, Any],
        model_slices: list[dict[str, Any]] | None = None,
        eff_planner: str | None = None,
        eff_executor: str | None = None,
        cooldown_seconds: int = 0,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        slices = model_slices
        if slices is None and isinstance(usage.get("_usage_slices"), list):
            slices = list(usage.get("_usage_slices") or [])
        self.ledger.record_run(
            rid,
            effective_model,
            status,
            profile_id=profile_id,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
            cache_write_tokens=int(usage.get("cache_write_tokens") or 0),
            thinking_tokens=int(usage.get("thinking_tokens") or 0),
            model_calls=int(usage.get("model_calls") or 0),
            generation_ms=int(usage.get("generation_ms") or 0),
            cooldown_seconds=cooldown_seconds,
            estimated_cost_usd=usage.get("estimated_cost_usd"),
            model_breakdown=usage.get("model_breakdown"),
            model_slices=slices,
            orchestrator_planner=eff_planner,
            orchestrator_executor=eff_executor,
            conn=conn,
        )

    @staticmethod
    def _has_recorded_usage_metrics(usage: dict[str, Any]) -> bool:
        return any(
            int(usage.get(k) or 0) > 0
            for k in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "thinking_tokens",
                "model_calls",
            )
        )

    @staticmethod
    def _usage_rank(usage: dict[str, Any] | None) -> tuple[int, int, float]:
        if not isinstance(usage, dict) or not usage:
            return (0, 0, 0.0)
        total_in, _, _, _ = agy_pricing.split_inclusive_input(
            int(usage.get("input_tokens") or 0),
            int(usage.get("cache_read_tokens") or 0),
            int(usage.get("cache_write_tokens") or 0),
        )
        out_tok = max(int(usage.get("output_tokens") or 0), int(usage.get("thinking_tokens") or 0))
        calls = max(0, int(usage.get("model_calls") or 0))
        cost = round(max(0.0, float(usage.get("estimated_cost_usd") or 0.0)), 6)
        return (total_in + out_tok, calls, cost)

    @staticmethod
    def _compute_tokens_per_sec(usage: dict[str, Any]) -> float | None:
        gen_ms = max(0, int(usage.get("generation_ms") or 0))
        out_tok = max(0, int(usage.get("output_tokens") or 0))
        think_tok = max(0, int(usage.get("thinking_tokens") or 0))
        eff_out = max(out_tok, think_tok)
        if gen_ms < 150 or eff_out <= 0:
            return None
        return round(eff_out / (gen_ms / 1000.0), 1)

    @classmethod
    def _strip_internal_usage_fields(cls, usage: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
        cleaned = dict(usage)
        raw_slices = cleaned.pop("_usage_slices", None)
        slices = list(raw_slices) if isinstance(raw_slices, list) and raw_slices else None
        if cleaned.get("tokens_per_sec") is None:
            tps = cls._compute_tokens_per_sec(cleaned)
            if tps is not None:
                cleaned["tokens_per_sec"] = tps
        return cleaned, slices

    @classmethod
    def _select_higher_usage(
        cls,
        primary: dict[str, Any] | None,
        fallback: dict[str, Any] | None,
    ) -> dict[str, Any]:
        p = dict(primary) if isinstance(primary, dict) else {}
        f = dict(fallback) if isinstance(fallback, dict) else {}
        p_has = cls._has_recorded_usage_metrics(p)
        f_has = cls._has_recorded_usage_metrics(f)
        if not p_has:
            return f if f_has else p
        if not f_has:
            return p
        winner, other = (f, p) if cls._usage_rank(f) > cls._usage_rank(p) else (p, f)
        for key in ("actual_model", "actual_model_enum", "actual_models"):
            if not winner.get(key) and other.get(key):
                winner[key] = other[key]
        return winner

    @staticmethod
    def _parse_usage_json(raw: str | None) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _recover_orphan_run_usage(
        self,
        *,
        raw_cursor: str | None,
        fallback_model: str,
    ) -> tuple[dict[str, Any] | None, str, str | None, str | None]:
        if not raw_cursor:
            return None, fallback_model, None, None
        try:
            cursor = json.loads(raw_cursor)
        except ValueError:
            return None, fallback_model, None, None
        if not isinstance(cursor, dict):
            return None, fallback_model, None, None
        watcher = agy_protocol.PromptOutcomeWatcher.from_cursor(
            agy_profile.workspace_app_data_dir(),
            cursor,
        )
        raw_model = cursor.get("effective_model")
        eff_model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else fallback_model
        raw_planner = cursor.get("orchestrator_planner")
        eff_planner = str(raw_planner).strip() if isinstance(raw_planner, str) and raw_planner.strip() else None
        raw_executor = cursor.get("orchestrator_executor")
        eff_executor = str(raw_executor).strip() if isinstance(raw_executor, str) and raw_executor.strip() else None
        raw_effort = cursor.get("effort")
        eff_effort = str(raw_effort).strip().lower() if isinstance(raw_effort, str) and raw_effort.strip() else None
        if watcher is None:
            return None, eff_model, eff_planner, eff_executor
        try:
            usage = agy_runtime.collect_usage_from_watcher(
                watcher,
                effective_model=eff_model,
                requested_effort=eff_effort,
                has_prompt_result_usage=False,
                orchestrator_planner=eff_planner,
                orchestrator_executor=eff_executor,
            )
        except Exception:
            log.debug("Failed recovering orphan Agy usage from cursor", exc_info=True)
            return None, eff_model, eff_planner, eff_executor
        if not self._has_recorded_usage_metrics(usage):
            return None, eff_model, eff_planner, eff_executor
        return usage, eff_model, eff_planner, eff_executor

    @classmethod
    def _recover_run_artifacts_from_cursor(cls, raw_cursor: str | None) -> str | None:
        if not isinstance(raw_cursor, str) or not raw_cursor.strip():
            return None
        try:
            parsed = json.loads(raw_cursor)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        conv_id = str(parsed.get("conversation_id") or "").strip()
        pre_snap = parsed.get("pre_artifacts")
        if not conv_id or not isinstance(pre_snap, dict):
            return None
        artifacts = cls._diff_run_artifacts(conv_id, pre_snap)
        return json.dumps(artifacts, ensure_ascii=False) if artifacts else None

    def _finalize_orphaned_run(self, sid: str, rid: str) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT id, session_id, status, model, effective_model, profile_id, usage_json, recovery_cursor_json "
                "FROM runs WHERE id=? AND session_id=?",
                (rid, sid),
            ).fetchone()
        if row is None or row["status"] not in ACTIVE:
            return False

        fallback_model = str(row["effective_model"] or row["model"] or DEFAULT_MODEL)
        profile_id = str(row["profile_id"] or agy_profile.DEFAULT)
        existing_usage = self._parse_usage_json(row["usage_json"])
        recovered_usage, eff_model, eff_planner, eff_executor = self._recover_orphan_run_usage(
            raw_cursor=row["recovery_cursor_json"],
            fallback_model=fallback_model,
        )
        artifacts_json = self._recover_run_artifacts_from_cursor(row["recovery_cursor_json"])
        merged_usage = self._select_higher_usage(recovered_usage, existing_usage)
        public_usage, final_slices = self._strip_internal_usage_fields(merged_usage)
        has_usage = self._has_recorded_usage_metrics(public_usage)
        usage_json = json.dumps(public_usage, ensure_ascii=False) if has_usage else None
        finished_at = _now()
        dead_error = "原 Agy 会话已断开，可继续发送消息自动恢复上下文"
        updated = False
        session_title = ""
        placeholders = ",".join("?" * len(ACTIVE))
        with self.connect() as db, db:
            cur = db.execute(
                f"UPDATE runs SET status=?, error=?, usage_json=COALESCE(?, usage_json), "
                f"artifacts_json=COALESCE(?, artifacts_json), "
                f"effective_model=COALESCE(?, effective_model), finished_at=? "
                f"WHERE id=? AND status IN ({placeholders})",
                ("cli_error", dead_error, usage_json, artifacts_json, eff_model, finished_at, rid, *tuple(ACTIVE)),
            )
            updated = cur.rowcount > 0
            if updated:
                db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (finished_at, sid))
                title_row = db.execute("SELECT title FROM sessions WHERE id=?", (sid,)).fetchone()
                session_title = str(title_row[0] or "") if title_row else ""
                if has_usage:
                    self._record_ledger_run(
                        rid,
                        effective_model=eff_model,
                        status="cli_error",
                        profile_id=profile_id,
                        usage=public_usage,
                        model_slices=final_slices,
                        eff_planner=eff_planner,
                        eff_executor=eff_executor,
                        conn=db,
                    )
                else:
                    self.ledger.update_run_status(rid, "cli_error", conn=db)
        if updated:
            self._set_queue_pause_reason_if_nonempty(sid, "原 Agy 会话已断开，已暂停自动发送排队消息")
            with self._local_lock:
                self._terminal_states[(self._db_key, sid)] = {
                    "completed_run_id": rid,
                    "outcome": "failed",
                    "error": dead_error,
                }
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "transition",
                "title": session_title,
                "status": "idle",
                "run_id": None,
                "completed_run_id": rid,
                "outcome": "failed",
                "error": dead_error,
                "updated_at": finished_at,
                "background_watching": False,
                "subagent_state": "none",
                "subagent_count": 0,
                "active_subagents": [],
                "pending_approval_count": 0,
                "pending_approvals": [],
            })
        return updated

    @staticmethod
    def _extract_cursor_owner_pid(raw_cursor: str | None) -> int | None:
        if not isinstance(raw_cursor, str) or not raw_cursor.strip():
            return None
        try:
            parsed = json.loads(raw_cursor)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        raw_pid = parsed.get("owner_pid")
        if isinstance(raw_pid, bool):
            return None
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            return None
        return pid if pid > 0 else None

    @classmethod
    def _is_run_owned_by_other_live_process(cls, raw_cursor: str | None) -> bool:
        owner_pid = cls._extract_cursor_owner_pid(raw_cursor)
        if owner_pid is None or owner_pid == os.getpid():
            return False
        try:
            return bool(child_job.pid_alive(owner_pid))
        except Exception:
            return False

    def recover_orphaned_runs(self) -> int:
        """Finalize active runs orphaned by an earlier process exit and backfill their ledger usage."""
        holder_pid = admin_data_lock_held_by_other(self._db_key.parent)
        if holder_pid is not None:
            log.warning(
                "Skipping Agy orphan run recovery for %s: data directory lock is held by live process %s",
                self._db_key,
                holder_pid if holder_pid > 0 else "unknown",
            )
            return 0
        placeholders = ",".join("?" * len(ACTIVE))
        with self.connect() as db:
            rows = db.execute(
                f"SELECT session_id, id, recovery_cursor_json FROM runs WHERE status IN ({placeholders}) ORDER BY rowid",
                tuple(ACTIVE),
            ).fetchall()
        recovered = 0
        for row in rows:
            sid, rid = str(row["session_id"]), str(row["id"])
            with self._local_lock:
                alive = (self._db_key, rid) in self._local_runs
            if alive or self.runtime.active_turn_approval(self._db_key, rid) is not None:
                continue
            if self._is_run_owned_by_other_live_process(row["recovery_cursor_json"]):
                log.debug(
                    "Skipping orphan recovery for run %s: owning process is still alive",
                    rid,
                )
                continue
            if self._finalize_orphaned_run(sid, rid):
                recovered += 1
        return recovered

    def _hydrate_thought_summaries(self, events: list[dict], *, terminal: bool = False) -> list[dict]:
        """Attach persistently cached `thought_summary` onto closed thought steps lacking one."""
        translator = self._thought_translator
        if translator is None or not events or not hasattr(translator, "get_cached_map"):
            return events

        tracker: dict[int, dict[str, Any]] = {}
        for pos, evt in enumerate(events):
            if evt.get("type") != "step.update":
                continue
            step = evt.get("step")
            if not isinstance(step, dict) or step.get("kind") != "thought":
                continue
            idx = step.get("index")
            if not isinstance(idx, int):
                continue
            info = tracker.setdefault(
                idx,
                {"chunks": [], "closed": False, "has_summary": False, "target_pos": pos},
            )
            info["target_pos"] = pos
            delta = step.get("text_delta")
            if isinstance(delta, str) and delta:
                info["chunks"].append(delta)
            else:
                desc = step.get("description")
                if isinstance(desc, str) and desc and not info["chunks"]:
                    info["chunks"].append(desc)
            if isinstance(step.get("thought_summary"), str) and step["thought_summary"].strip():
                info["has_summary"] = True
            if step.get("state") in ("DONE", "FAILED", "ERROR", "CANCELLED"):
                info["closed"] = True

        candidates: list[tuple[int, str]] = []
        for info in tracker.values():
            if info["has_summary"] or not (info["closed"] or terminal):
                continue
            full_text = "".join(info["chunks"]).strip()
            if full_text and thought_translate.needs_translation(full_text):
                candidates.append((int(info["target_pos"]), full_text))

        if not candidates:
            return events

        cached_map = translator.get_cached_map("summary", [text for _, text in candidates])
        if not cached_map:
            return events

        patched: list[dict] | None = None
        for pos, full_text in candidates:
            translated = cached_map.get(full_text)
            if not isinstance(translated, str) or not translated.strip():
                continue
            if patched is None:
                patched = list(events)
            orig_evt = patched[pos]
            orig_step = orig_evt.get("step")
            if isinstance(orig_step, dict):
                patched[pos] = {
                    **orig_evt,
                    "step": {**orig_step, "thought_summary": translated.strip()},
                }
        return patched if patched is not None else events

    def events(self, sid: str, rid: str, after: int = 0) -> list[dict]:
        key = (self._db_key, rid)
        with self._local_lock:
            live_buf = self._live_events.get(key)
            live_seqs = self._live_event_seqs.get(key)
            evicted_before = self._live_events_evicted_before.get(key, 0)
            owner_sid = self._live_run_sids.get(key)
            if live_buf is not None:
                if owner_sid is not None and owner_sid != sid:
                    raise AntiError(404, "Anti run not found")
                if owner_sid == sid and (evicted_before <= 1 or after >= evicted_before - 1):
                    if live_seqs is not None and len(live_seqs) == len(live_buf):
                        idx = bisect_right(live_seqs, after)
                        return self._hydrate_thought_summaries(list(live_buf[idx:]))
                    return self._hydrate_thought_summaries(
                        [evt for evt in live_buf if int(evt.get("seq", 0)) > after]
                    )
        run_row = self.run(sid, rid)
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload_json FROM run_events WHERE run_id=? AND seq>? ORDER BY seq",
                (rid, after),
            ).fetchall()
        out: list[dict] = []
        for row in rows:
            try:
                parsed = json.loads(row[0])
                if isinstance(parsed, dict):
                    out.append(parsed)
            except ValueError:
                continue
        is_terminal = str(run_row.get("status") or "") in TERMINAL
        return self._hydrate_thought_summaries(out, terminal=is_terminal)

    def try_poll_stream_step_fast(
        self, sid: str, rid: str, cursor: int = 0, eph_cursor: int = 0,
    ) -> tuple[int, int, list[str], bool] | None:
        """Fast O(log N + K) in-memory SSE step for active local runs without touching SQLite or threadpools."""
        key = (self._db_key, rid)
        with self._local_lock:
            if key not in self._local_runs:
                return None
            live_buf = self._live_events.get(key)
            live_seqs = self._live_event_seqs.get(key)
            evicted_before = self._live_events_evicted_before.get(key, 0)
            owner_sid = self._live_run_sids.get(key)
            if live_buf is None or owner_sid != sid:
                return None
            if evicted_before > 1 and cursor < evicted_before - 1:
                return None
            if live_seqs is not None and len(live_seqs) == len(live_buf):
                idx = bisect_right(live_seqs, cursor)
                batch = list(live_buf[idx:])
            else:
                batch = [evt for evt in live_buf if int(evt.get("seq", 0)) > cursor]
        chunks: list[str] = []
        for evt in batch:
            cursor = max(cursor, int(evt["seq"]))
            chunks.append(self._sse(evt))
        eph_cursor, ephemerals = _EVENT_BUS.ephemeral_after(key, eph_cursor)
        for eph in ephemerals:
            chunks.append(self._sse(eph))
        return cursor, eph_cursor, chunks, False

    @staticmethod
    def _sse(event: dict) -> str:
        return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"

    def poll_stream_step(
        self,
        sid: str,
        rid: str,
        cursor: int = 0,
        eph_cursor: int = 0,
        *,
        skip_initial_ephemeral: bool = False,
    ) -> tuple[int, int, list[str], bool]:
        key = (self._db_key, rid)
        batch = self.events(sid, rid, after=cursor)
        chunks: list[str] = []
        for evt in batch:
            cursor = max(cursor, int(evt["seq"]))
            chunks.append(self._sse(evt))
        eph_cursor, ephemerals = _EVENT_BUS.ephemeral_after(key, eph_cursor)
        if not skip_initial_ephemeral:
            for eph in ephemerals:
                chunks.append(self._sse(eph))
        with self._local_lock:
            is_local_running = key in self._local_runs
        if is_local_running:
            return cursor, eph_cursor, chunks, False
        current = self.refresh(sid, rid)
        done = current["status"] in TERMINAL
        if done:
            tail = self.events(sid, rid, after=cursor)
            for evt in tail:
                cursor = max(cursor, int(evt["seq"]))
                chunks.append(self._sse(evt))
        return cursor, eph_cursor, chunks, done

    def stream_events(self, sid: str, rid: str):
        key = (self._db_key, rid)
        ver = _EVENT_BUS.version(key)
        cursor, eph_cursor, chunks, done = self.poll_stream_step(sid, rid, 0, 0)
        for chunk in chunks:
            yield chunk
        if done:
            return
        while True:
            _EVENT_BUS.wait(key, timeout=0.6, after_eph_seq=eph_cursor, after_version=ver)
            ver = _EVENT_BUS.version(key)
            cursor, eph_cursor, chunks, done = self.poll_stream_step(sid, rid, cursor, eph_cursor)
            for chunk in chunks:
                yield chunk
            if done:
                return

    def workers(self) -> list[dict[str, Any]]:
        list_fn = getattr(self.runtime, "list_workers", None)
        raw = list_fn(str(self._db_key)) if callable(list_fn) else []
        if not raw:
            return []
        _, profiles = agy_profile.snapshot()
        profile_names = {p.id: p.name for p in profiles}
        sids = {str(item["session_id"]) for item in raw if item.get("session_id")}
        sessions_meta: dict[str, tuple[str, str]] = {}
        if sids:
            placeholders = ",".join("?" * len(sids))
            with self.connect() as db:
                for row in db.execute(
                    f"SELECT id, project, title FROM sessions WHERE id IN ({placeholders})",
                    tuple(sids),
                ):
                    sessions_meta[row["id"]] = (row["project"], row["title"])
        enriched: list[dict[str, Any]] = []
        for item in raw:
            sid = str(item.get("session_id") or "")
            pid = str(item.get("profile_id") or "default")
            proj, title = sessions_meta.get(sid, ("", ""))
            enriched.append({
                **item,
                "project": proj,
                "session_title": title,
                "profile_name": profile_names.get(pid, pid),
            })
        return enriched

    def steer(
        self,
        sid: str,
        rid: str,
        prompt: str,
        references: list[tuple[int, str]] | None = None,
        attachments: list[dict] | None = None,
    ) -> dict:
        session = self.session(sid)
        run = self.run(sid, rid)
        if run["status"] not in ACTIVE:
            raise AntiError(409, "当前任务已结束，请直接发送新消息。")
        workspace_dir = Path(session["workspace"])
        if not workspace_dir.is_dir():
            raise AntiError(409, "Project directory is unavailable")
        _, artifacts = project(session["project"])
        references = references or []
        attachments = attachments or []
        staging = artifacts / "references" / f"{rid}_steer_{uuid4().hex[:8]}"
        try:
            staged, staging_dirs, staged_attachments = prepare_inputs(references, attachments, workspace_dir, staging)
        except ReferenceError as exc:
            raise AntiError(422, str(exc)) from exc
        cli_prompt = self._build_cli_prompt(prompt, staged_attachments, staged, workspace_dir)
        steer_fn = getattr(self.runtime, "steer_turn", None)
        if not callable(steer_fn):
            for directory in staging_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            raise AntiError(409, "当前运行时不支持运行中插话纠偏。")
        try:
            steer_fn(
                self._db_key,
                rid,
                prompt_text=cli_prompt,
                staged_paths=staged,
                attachments=staged_attachments,
                allowed_roots=[workspace_dir, *staging_dirs],
            )
        except Exception:
            for directory in staging_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            raise
        if staging_dirs:
            key = (self._db_key, rid)
            orphan_dirs: list[Path] = []
            with self._local_lock:
                if key in self._local_runs:
                    self._extra_staging_dirs.setdefault(key, []).extend(staging_dirs)
                else:
                    orphan_dirs = list(staging_dirs)
            for directory in orphan_dirs:
                shutil.rmtree(directory, ignore_errors=True)
        return self.refresh(sid, rid)

    def _force_finalize_cancelled(self, rid: str, reason: str = "已强制终止任务") -> None:
        key = (self._db_key, rid)
        finished_at = _now()
        sid: str | None = None
        session_title = ""
        updated = False
        with self.connect() as db:
            row = db.execute(
                "SELECT session_id, model, effective_model, profile_id, usage_json, recovery_cursor_json "
                "FROM runs WHERE id=?",
                (rid,),
            ).fetchone()
        rec_usage: dict[str, Any] | None = None
        rec_model: str | None = None
        rec_planner: str | None = None
        rec_executor: str | None = None
        existing_usage: dict[str, Any] | None = None
        artifacts_json: str | None = None
        profile_id = agy_profile.DEFAULT
        fallback_model = DEFAULT_MODEL
        if row is not None:
            sid = row["session_id"]
            profile_id = str(row["profile_id"] or agy_profile.DEFAULT)
            fallback_model = str(row["effective_model"] or row["model"] or DEFAULT_MODEL)
            existing_usage = self._parse_usage_json(row["usage_json"])
            rec_usage, rec_model, rec_planner, rec_executor = self._recover_orphan_run_usage(
                raw_cursor=row["recovery_cursor_json"],
                fallback_model=fallback_model,
            )
            artifacts_json = self._recover_run_artifacts_from_cursor(row["recovery_cursor_json"])
        merged_usage = self._select_higher_usage(rec_usage, existing_usage)
        public_usage, final_slices = self._strip_internal_usage_fields(merged_usage)
        eff_model = rec_model or fallback_model
        has_usage = self._has_recorded_usage_metrics(public_usage)
        usage_json = json.dumps(public_usage, ensure_ascii=False) if has_usage else None
        cancel_checklist: tuple[list[dict[str, str]], str | None] | None = None
        cancel_context: tuple[int, int] | None = None
        if sid:
            with self._local_lock:
                cancel_checklist = self._session_checklists.get((self._db_key, sid))
                cancel_context = self._session_contexts.get((self._db_key, sid))
        placeholders = ",".join("?" * len(ACTIVE))
        with self.connect() as db, db:
            cur = db.execute(
                f"UPDATE runs SET status=?, error=?, usage_json=COALESCE(?, usage_json), "
                f"artifacts_json=COALESCE(?, artifacts_json), "
                f"effective_model=COALESCE(?, effective_model), finished_at=? WHERE id=? "
                f"AND status IN ({placeholders})",
                ("cancelled", reason, usage_json, artifacts_json, eff_model, finished_at, rid, *tuple(ACTIVE)),
            )
            updated = cur.rowcount > 0
            if updated:
                if has_usage:
                    self._record_ledger_run(
                        rid,
                        effective_model=eff_model,
                        status="cancelled",
                        profile_id=profile_id,
                        usage=public_usage,
                        model_slices=final_slices,
                        eff_planner=rec_planner,
                        eff_executor=rec_executor,
                        conn=db,
                    )
                else:
                    self.ledger.update_run_status(rid, "cancelled", conn=db)
                if sid:
                    db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (finished_at, sid))
                    self._persist_session_live_meta(
                        db,
                        sid,
                        checklist=cancel_checklist,
                        context=cancel_context,
                    )
                    title_row = db.execute("SELECT title FROM sessions WHERE id=?", (sid,)).fetchone()
                    session_title = str(title_row[0] or "") if title_row else ""
        with self._local_lock:
            self._local_runs.discard(key)
            self._live_run_sids.pop(key, None)
            self._cancel_requested.discard(key)
            if updated and sid:
                self._terminal_states[(self._db_key, sid)] = {
                    "completed_run_id": rid,
                    "outcome": "cancelled",
                    "error": None,
                }
        _EVENT_BUS.notify(key, finished=True)
        if updated and sid:
            self._set_queue_pause_reason_if_nonempty(sid, "上一轮任务已强制终止，已暂停自动发送排队消息")
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "transition",
                "title": session_title,
                "status": "idle",
                "run_id": None,
                "completed_run_id": rid,
                "outcome": "cancelled",
                "error": None,
                "updated_at": finished_at,
                "background_watching": False,
                "subagent_state": "none",
                "subagent_count": 0,
                "active_subagents": [],
                "pending_approval_count": 0,
                "pending_approvals": [],
            })

    def force_cancel_all_active(self) -> int:
        placeholders = ",".join("?" * len(ACTIVE))
        with self.connect() as db:
            rows = db.execute(
                f"SELECT session_id, id FROM runs WHERE status IN ({placeholders})",
                tuple(ACTIVE),
            ).fetchall()
        count = 0
        for sid, rid in rows:
            self.cancel(sid, rid, force=True)
            count += 1
        return count

    def cancel(self, sid: str, rid: str, *, force: bool = False) -> dict:
        run = self.run(sid, rid)
        if run["status"] in TERMINAL:
            return run
        key = (self._db_key, rid)
        with self._local_lock:
            self._cancel_requested.add(key)
        deadline = time.monotonic() + (5.0 if force else 3.0)
        sent = False
        while True:
            ver = _EVENT_BUS.version(key)
            with self._local_lock:
                still_local = key in self._local_runs
            if not still_local or not sent:
                current = self.run(sid, rid)
                if current["status"] in TERMINAL:
                    with self._local_lock:
                        self._cancel_requested.discard(key)
                    return current
            if not sent:
                if force:
                    try:
                        sent = self.runtime.cancel_turn(self._db_key, rid, force=True)
                    except TypeError:
                        sent = self.runtime.cancel_turn(self._db_key, rid)
                        self._close_session_runtime(sid, force=True)
                    if not sent:
                        with self._local_lock:
                            alive = key in self._local_runs
                        if not alive:
                            self._close_session_runtime(sid, force=True)
                            self._force_finalize_cancelled(rid)
                            return self.run(sid, rid)
                else:
                    sent = self.runtime.cancel_turn(self._db_key, rid)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if force:
                    self._close_session_runtime(sid, force=True)
                    self._force_finalize_cancelled(rid)
                    return self.run(sid, rid)
                # A live worker still owns the turn until it commits the result.
                return self.refresh(sid, rid)
            _EVENT_BUS.wait(key, timeout=min(0.25, remaining), after_version=ver)

    @classmethod
    def _decode_queued_prompt(cls, row: sqlite3.Row) -> dict:
        item = dict(row)
        item["references"] = cls._parse_references_json(item.get("references_json"))

        raw_atts = item.get("attachments_json")
        decoded_atts: list[dict[str, Any]] = []
        if raw_atts:
            try:
                parsed_atts = json.loads(raw_atts)
                if isinstance(parsed_atts, list):
                    decoded_atts = [entry for entry in parsed_atts if isinstance(entry, dict)]
            except ValueError:
                pass
        item["attachments"] = decoded_atts
        mode = item.get("mode") if item.get("mode") in {"plan", "accept-edits"} else "accept-edits"
        item["mode"] = mode
        item["permission_mode"] = default_permission_mode(mode, item.get("permission_mode"))
        return item

    def _session_queue_state_locked(
        self,
        db: sqlite3.Connection,
        sid: str,
        *,
        session_row: sqlite3.Row | dict | None = None,
    ) -> dict:
        if session_row is None:
            session_row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not session_row:
            raise AntiError(404, "Anti session not found")
        rows = db.execute(
            "SELECT * FROM queued_prompts WHERE session_id=? ORDER BY position ASC, rowid ASC",
            (sid,),
        ).fetchall()
        items = [self._decode_queued_prompt(row) for row in rows]
        has_active = any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,)))
        stored_reason = session_row["queue_pause_reason"] if "queue_pause_reason" in session_row.keys() else None
        paused = bool(items) and not has_active
        pause_reason = (str(stored_reason) if stored_reason else "当前无运行中任务，请确认后继续发送") if paused else None
        return {
            "items": items,
            "paused": paused,
            "pause_reason": pause_reason,
        }

    def queue_state(self, sid: str) -> dict:
        self.session(sid)
        with self.connect() as db:
            return self._session_queue_state_locked(db, sid)

    @staticmethod
    def _queue_runtime_payload_locked(db: sqlite3.Connection, sid: str, queued_count: int) -> dict[str, Any]:
        placeholders = ",".join("?" for _ in ACTIVE)
        active_row = db.execute(
            f"SELECT id FROM runs WHERE session_id=? AND status IN ({placeholders}) ORDER BY rowid DESC LIMIT 1",
            (sid, *ACTIVE),
        ).fetchone()
        return {
            "session_id": sid,
            "event_kind": "patch",
            "status": "running" if active_row else "idle",
            "run_id": str(active_row[0]) if active_row else None,
            "queued_count": max(0, int(queued_count)),
            "updated_at": _now(),
        }

    def enqueue(
        self,
        sid: str,
        prompt: str = "",
        model: str | None = None,
        effort: str | None = None,
        references: list[tuple[int, str]] | None = None,
        attachments: list[dict] | None = None,
        mode: str | None = None,
        permission_mode: str | None = None,
        orchestrator_planner: str | None = None,
        orchestrator_executor: str | None = None,
    ) -> dict:
        session = self.session(sid)
        model, effort, mode, resolved_permission, orchestrator_planner, orchestrator_executor = (
            self._resolve_session_submission_params(
                session,
                model=model,
                effort=effort,
                mode=mode,
                permission_mode=permission_mode,
                orchestrator_planner=orchestrator_planner,
                orchestrator_executor=orchestrator_executor,
            )
        )
        references = references or []
        attachments = attachments or []
        if not (prompt.strip() or references or attachments):
            raise AntiError(422, "请输入内容或添加附件")
        normalized_refs = [[file_id, path] for file_id, path in references]
        refs_json = json.dumps(normalized_refs, ensure_ascii=False)
        attachments_json = json.dumps(attachments, ensure_ascii=False)
        workspace_dir = Path(session["workspace"])
        if not workspace_dir.is_dir():
            raise AntiError(409, "Project directory is unavailable")
        qid = f"q_{uuid4().hex[:16]}"
        created_at = _now()

        with self._local_lock:
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                session_row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                if not session_row:
                    raise AntiError(404, "Anti session not found")
                count = int(db.execute("SELECT COUNT(*) FROM queued_prompts WHERE session_id=?", (sid,)).fetchone()[0])
                if count >= 50:
                    raise AntiError(409, "当前会话待发队列已满（最多 50 条）")
                next_pos = int(
                    db.execute(
                        "SELECT COALESCE(MAX(position), 0) + 1 FROM queued_prompts WHERE session_id=?",
                        (sid,),
                    ).fetchone()[0]
                )
                db.execute(
                    """
                    INSERT INTO queued_prompts (
                        id, session_id, position, prompt, model, effort,
                        references_json, attachments_json, mode, permission_mode,
                        orchestrator_planner, orchestrator_executor, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        qid, sid, next_pos, prompt, model, effort,
                        refs_json, attachments_json, mode, resolved_permission,
                        orchestrator_planner, orchestrator_executor, created_at,
                    ),
                )
                queue_state = self._session_queue_state_locked(db, sid, session_row=session_row)
                runtime_payload = self._queue_runtime_payload_locked(db, sid, len(queue_state["items"]))
        self._publish_anti_runtime(runtime_payload)
        return queue_state

    def remove_queued(self, sid: str, qid: str) -> dict:
        self.session(sid)
        with self._local_lock:
            if (self._db_key, qid) in self._steering_queued_ids:
                raise AntiError(409, "该排队消息正在发送插话，请稍候")
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute("DELETE FROM queued_prompts WHERE session_id=? AND id=?", (sid, qid))
                if cur.rowcount == 0:
                    raise AntiError(404, "排队消息不存在或已发出")
                remaining = int(db.execute("SELECT COUNT(*) FROM queued_prompts WHERE session_id=?", (sid,)).fetchone()[0])
                if remaining == 0:
                    db.execute("UPDATE sessions SET queue_pause_reason=NULL WHERE id=?", (sid,))
                queue_state = self._session_queue_state_locked(db, sid)
                runtime_payload = self._queue_runtime_payload_locked(db, sid, remaining)
        self._publish_anti_runtime(runtime_payload)
        return queue_state

    def clear_queue(self, sid: str) -> dict:
        self.session(sid)
        with self._local_lock:
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                protected = [qid for db_key, qid in self._steering_queued_ids if db_key == self._db_key]
                if protected:
                    placeholders = ",".join("?" for _ in protected)
                    db.execute(
                        f"DELETE FROM queued_prompts WHERE session_id=? AND id NOT IN ({placeholders})",
                        (sid, *protected),
                    )
                else:
                    db.execute("DELETE FROM queued_prompts WHERE session_id=?", (sid,))
                remaining = int(db.execute("SELECT COUNT(*) FROM queued_prompts WHERE session_id=?", (sid,)).fetchone()[0])
                if remaining == 0:
                    db.execute("UPDATE sessions SET queue_pause_reason=NULL WHERE id=?", (sid,))
                queue_state = self._session_queue_state_locked(db, sid)
                runtime_payload = self._queue_runtime_payload_locked(db, sid, remaining)
        self._publish_anti_runtime(runtime_payload)
        return queue_state

    def move_queued(self, sid: str, qid: str, direction: str) -> dict:
        if direction not in {"up", "down", "top"}:
            raise AntiError(422, "不支持的排队排序操作")
        self.session(sid)
        with self._local_lock:
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                ordered = [
                    str(row[0])
                    for row in db.execute(
                        "SELECT id FROM queued_prompts WHERE session_id=? ORDER BY position ASC, rowid ASC",
                        (sid,),
                    )
                ]
                if qid not in ordered:
                    raise AntiError(404, "排队消息不存在或已发出")
                idx = ordered.index(qid)
                if direction == "up" and idx > 0:
                    ordered[idx - 1], ordered[idx] = ordered[idx], ordered[idx - 1]
                elif direction == "down" and idx < len(ordered) - 1:
                    ordered[idx + 1], ordered[idx] = ordered[idx], ordered[idx + 1]
                elif direction == "top" and idx > 0:
                    ordered.insert(0, ordered.pop(idx))
                for pos, item_id in enumerate(ordered, 1):
                    db.execute(
                        "UPDATE queued_prompts SET position=? WHERE session_id=? AND id=?",
                        (pos, sid, item_id),
                    )
                return self._session_queue_state_locked(db, sid)

    def steer_queued(self, sid: str, qid: str) -> dict:
        placeholders = ",".join("?" for _ in ACTIVE)
        with self._local_lock:
            self.session(sid)
            if (self._db_key, qid) in self._steering_queued_ids:
                raise AntiError(409, "该排队消息正在发送插话，请稍候")
            with self.connect() as db:
                row = db.execute("SELECT * FROM queued_prompts WHERE session_id=? AND id=?", (sid, qid)).fetchone()
                if not row:
                    raise AntiError(404, "排队消息不存在或已发出")
                active_row = db.execute(
                    f"SELECT id FROM runs WHERE session_id=? AND status IN ({placeholders}) ORDER BY rowid DESC LIMIT 1",
                    (sid, *ACTIVE),
                ).fetchone()
                if not active_row:
                    raise AntiError(409, "当前任务已结束，请直接点击「立即发送」")
                item = self._decode_queued_prompt(row)
                rid = str(active_row[0])
            self._steering_queued_ids.add((self._db_key, qid))
        try:
            refs = [(int(ref["id"]), str(ref["path"])) for ref in item["references"]]
            run = self.steer(
                sid,
                rid,
                prompt=item["prompt"],
                references=refs,
                attachments=item["attachments"],
            )
            with self._local_lock:
                with self.connect() as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DELETE FROM queued_prompts WHERE session_id=? AND id=?", (sid, qid))
                    remaining = int(db.execute("SELECT COUNT(*) FROM queued_prompts WHERE session_id=?", (sid,)).fetchone()[0])
                    if remaining == 0:
                        db.execute("UPDATE sessions SET queue_pause_reason=NULL WHERE id=?", (sid,))
                    queue_state = self._session_queue_state_locked(db, sid)
                    runtime_payload = self._queue_runtime_payload_locked(db, sid, remaining)
            self._publish_anti_runtime(runtime_payload)
            return {"run": run, "queue": queue_state}
        finally:
            with self._local_lock:
                self._steering_queued_ids.discard((self._db_key, qid))

    def dispatch_queued(self, sid: str, qid: str | None = None, *, profile_id: str = "default") -> dict:
        with self._local_lock:
            self.session(sid)
            with self.connect() as db:
                if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                    raise AntiError(409, "当前仍有正在运行的任务，请等待本轮结束或直接插话")
                if qid:
                    row = db.execute("SELECT * FROM queued_prompts WHERE session_id=? AND id=?", (sid, qid)).fetchone()
                    if not row:
                        raise AntiError(404, "排队消息不存在或已发出")
                else:
                    row = db.execute(
                        "SELECT * FROM queued_prompts WHERE session_id=? ORDER BY position ASC, rowid ASC LIMIT 1",
                        (sid,),
                    ).fetchone()
                    if not row:
                        raise AntiError(404, "当前没有待发送的排队消息")
                item = self._decode_queued_prompt(row)
            if (self._db_key, item["id"]) in self._steering_queued_ids:
                raise AntiError(409, "该排队消息正在发送插话，请稍候")
            refs = [(int(ref["id"]), str(ref["path"])) for ref in item["references"]]
            try:
                run = self.submit(
                    sid,
                    f"q_{item['id']}_{uuid4().hex[:8]}",
                    item["prompt"],
                    item["model"],
                    item["effort"],
                    refs,
                    profile_id,
                    item["attachments"],
                    item["mode"],
                    item["permission_mode"],
                    item.get("orchestrator_planner"),
                    item.get("orchestrator_executor"),
                    consume_queued_id=item["id"],
                )
            except AntiError as exc:
                self._set_queue_pause_reason_if_nonempty(sid, str(exc))
                raise
            return {"run": run, "queue": self.queue_state(sid)}

    def _set_queue_pause_reason_if_nonempty(self, sid: str, reason: str) -> None:
        with self._local_lock:
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                has_queued = db.execute(
                    "SELECT 1 FROM queued_prompts WHERE session_id=? LIMIT 1",
                    (sid,),
                ).fetchone() is not None
                if has_queued:
                    db.execute("UPDATE sessions SET queue_pause_reason=? WHERE id=?", (reason, sid))

    def _handle_queue_after_run(
        self,
        sid: str,
        *,
        status: str,
        error: str | None,  # noqa: ARG002
        fallback_profile_id: str,
        handoff_to_background: bool = False,
        is_auto_compact: bool = False,
    ) -> None:
        with self.connect() as db:
            has_queued = db.execute(
                "SELECT 1 FROM queued_prompts WHERE session_id=? LIMIT 1",
                (sid,),
            ).fetchone() is not None
        if not has_queued:
            return
        if handoff_to_background and status == "success":
            self._set_queue_pause_reason_if_nonempty(sid, "正在等待后台子代理汇总结果，已暂缓自动发送排队消息")
            return
        auto_compact_fallback = is_auto_compact and status != "success" and status != "cancelled"
        if status != "success" and not auto_compact_fallback:
            if is_auto_compact and status == "cancelled":
                reason = "已中止自动压缩，可点击队列立即发送原消息"
            elif status == "cancelled":
                reason = "上一轮任务已中止，已暂停自动发送排队消息"
            elif status == "rate_limited":
                reason = "当前账号触发限流保护，已暂停自动发送排队消息"
            elif status == "timeout":
                reason = "上一轮任务超时，已暂停自动发送排队消息"
            else:
                reason = "上一轮任务未成功，已暂停自动发送排队消息"
            self._set_queue_pause_reason_if_nonempty(sid, reason)
            return

        submission_fn = getattr(self.runtime, "submission", None)
        submission_ctx = submission_fn if callable(submission_fn) else (lambda: nullcontext(fallback_profile_id))
        try:
            with submission_ctx() as active_profile_id:
                with self._local_lock:
                    with self.connect() as db:
                        if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                            return
                        rows = db.execute(
                            "SELECT * FROM queued_prompts WHERE session_id=? ORDER BY position ASC, rowid ASC",
                            (sid,),
                        ).fetchall()
                    candidate = next(
                        (row for row in rows if (self._db_key, str(row["id"])) not in self._steering_queued_ids),
                        None,
                    )
                    if candidate is None:
                        return
                    if auto_compact_fallback and not str(candidate["id"]).startswith("q_ac_"):
                        self._set_queue_pause_reason_if_nonempty(sid, "自动压缩未成功，已暂停自动发送排队消息")
                        return
                    if auto_compact_fallback:
                        log.info(
                            "Auto pre-compact ended with status=%s for session %s; falling back to queued prompt %s",
                            status,
                            sid,
                            candidate["id"],
                        )
                    item = self._decode_queued_prompt(candidate)
                    refs = [(int(ref["id"]), str(ref["path"])) for ref in item["references"]]
                    self.submit(
                        sid,
                        f"q_{item['id']}_{uuid4().hex[:8]}",
                        item["prompt"],
                        item["model"],
                        item["effort"],
                        refs,
                        str(active_profile_id or fallback_profile_id),
                        item["attachments"],
                        item["mode"],
                        item["permission_mode"],
                        item.get("orchestrator_planner"),
                        item.get("orchestrator_executor"),
                        consume_queued_id=item["id"],
                    )
        except AntiError as exc:
            self._set_queue_pause_reason_if_nonempty(sid, str(exc))
        except Exception as exc:
            log.warning("Failed to auto-dispatch queued prompt for session %s", sid, exc_info=True)
            self._set_queue_pause_reason_if_nonempty(sid, f"自动发送排队消息失败：{exc}")
