"""Project-scoped Antigravity (agy) session & run engine over unified ACP.

Sub-modules:
- `agy_engine_events`: `_RunEventBus`, `_RunThoughtTranslator`, and shared pure helpers
- `agy_engine_run`: background turn execution, auto-compact, and worker callbacks
- `agy_engine_recovery`: ledger recording, orphan run recovery, and SSE event streaming
- `agy_engine_queue`: prompt queueing, live steering, and cancellation
"""
from __future__ import annotations

import inspect
import json
import logging
import os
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
from .agy_engine_events import (  # noqa: F401
    ACTIVE,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    EFFORT_VARIANTS,
    TERMINAL,
    _EVENT_BUS,
    _PERF_COUNTER,
    _POST_COMPACT_BASE_OVERHEAD_TOKENS,
    _POST_COMPACT_FALLBACK_SUMMARY_TOKENS,
    _RunEventBus,
    _RunThoughtTranslator,
    _UNSET,
    _now,
    _outcome_for_status,
    _prompt_title,
    _resolve_post_compact_context,
)
from .agy_engine_queue import _AgyEngineQueueAndCancelMixin
from .agy_engine_recovery import _AgyEngineRecoveryMixin
from .agy_engine_run import _AgyEngineRunMixin
from .agy_profile import AgyProfileError as AntiError
from .agy_protocol import PERMISSION_MODES, default_permission_mode, should_skip_permissions
from .agy_runtime import AgyRuntimeManager, runtime as default_runtime
from .agy_state import (
    AgyRunRegistry,
    AgySessionCache,
    DEFAULT_ARTIFACT_CACHE_MAX,
    DEFAULT_ARTIFACT_CACHE_TTL,
    DEFAULT_SESSION_CACHE_MAX,
    TerminalStatesDescriptor,
)
from .agy_usage import AgyLedger
from .anti_references import ReferenceError, prepare_inputs
from .event_bus import bus

log = logging.getLogger(__name__)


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



class _DualMethod:
    """Descriptor passing the instance when called on `self`, or the class when called on `cls`."""

    def __init__(self, fn):
        self._fn = fn

    def __get__(self, instance: Any, owner: type | None = None):
        target = owner if instance is None else instance
        return lambda *args, **kwargs: self._fn(target, *args, **kwargs)


class AntiSessions(_AgyEngineRunMixin, _AgyEngineRecoveryMixin, _AgyEngineQueueAndCancelMixin):
    _LIVE_EVENTS_TAIL_LIMIT = 512
    _schema_lock = threading.Lock()
    _initialized_dbs: dict[Path, int] = {}
    _ARTIFACT_CACHE_TTL = DEFAULT_ARTIFACT_CACHE_TTL
    _ARTIFACT_CACHE_MAX = DEFAULT_ARTIFACT_CACHE_MAX
    _SESSION_CACHE_MAX = DEFAULT_SESSION_CACHE_MAX
    _EVENT_FLUSH_INTERVAL = 0.10
    _EVENT_FLUSH_BATCH_SIZE = 64
    _CLASS_FALLBACK_SESSION_CACHE = AgySessionCache()
    _terminal_states = TerminalStatesDescriptor()

    def _is_cancel_requested(self, key: tuple[Path, str]) -> bool:
        with self._local_lock:
            return key in self._cancel_requested

    def __init__(
        self,
        db: Path | None = None,
        runtime: AgyRuntimeManager | None = None,
        thought_translator: Any = _UNSET,
        *,
        run_registry: AgyRunRegistry | None = None,
        session_cache: AgySessionCache | None = None,
    ):
        self._explicit_db = db is not None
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
        self.run_registry = run_registry if run_registry is not None else AgyRunRegistry()
        self.session_cache = (
            session_cache
            if session_cache is not None
            else AgySessionCache(
                lock=self.run_registry.lock,
                run_registry=self.run_registry,
                max_sessions_getter=lambda: self._SESSION_CACHE_MAX,
                max_artifacts_getter=lambda: self._ARTIFACT_CACHE_MAX,
                artifact_ttl_getter=lambda: self._ARTIFACT_CACHE_TTL,
            )
        )
        self._local_lock = self.run_registry.lock
        self._local_runs = self.run_registry.local_runs
        self._live_run_sids = self.run_registry.live_run_sids
        self._cancel_requested = self.run_registry.cancel_requested
        self._live_events = self.run_registry.live_events
        self._live_event_seqs = self.run_registry.live_event_seqs
        self._live_events_evicted_before = self.run_registry.live_events_evicted_before
        self._extra_staging_dirs = self.run_registry.extra_staging_dirs
        self._steering_queued_ids = self.run_registry.steering_queued_ids
        self._active_run_artifacts_ctx = self.run_registry.active_run_artifacts_ctx
        self._session_checklists = self.session_cache.session_checklists
        self._session_contexts = self.session_cache.session_contexts
        self._artifact_cache_lock = self.session_cache.artifact_cache_lock
        self._artifact_list_cache = self.session_cache.artifact_list_cache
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
            raise AntiError(404, "找不到指定的 Agy 账号", code=agy_profile.AGY_ERR_PROFILE_UNAVAILABLE)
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

    @staticmethod
    def _artifact_session_cache_of(owner_or_self: Any) -> AgySessionCache:
        if isinstance(owner_or_self, AntiSessions):
            return owner_or_self.session_cache
        return AntiSessions._CLASS_FALLBACK_SESSION_CACHE

    @_DualMethod
    def _invalidate_artifact_cache(owner_or_self: Any, conversation_id: str | None) -> None:
        if not conversation_id:
            return
        try:
            cache_key = str(agy_profile.workspace_app_data_dir() / "brain" / conversation_id)
        except Exception:
            return
        AntiSessions._artifact_session_cache_of(owner_or_self).invalidate_artifact(cache_key)

    @_DualMethod
    def _list_artifacts_for_conversation(owner_or_self: Any, conversation_id: str) -> list[dict[str, Any]]:
        if not agy_protocol._NATIVE_ID_RE.fullmatch(conversation_id):
            return []
        cache = AntiSessions._artifact_session_cache_of(owner_or_self)
        try:
            brain_dir = agy_profile.workspace_app_data_dir() / "brain" / conversation_id
            dir_st = os.lstat(brain_dir)
            if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
                return []
            dir_mtime_ns = int(getattr(dir_st, "st_mtime_ns", int(dir_st.st_mtime * 1_000_000_000)))
            cache_key = str(brain_dir)
            cached = cache.get_cached_artifacts(cache_key, dir_mtime_ns=dir_mtime_ns)
            if cached is not None:
                return cached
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
            cache.put_cached_artifacts(cache_key, dir_mtime_ns=dir_mtime_ns, items=result)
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
                raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                raise AntiError(409, "请先结束这条 Anti 会话中尚未完成的运行，再删除会话。", code=agy_profile.AGY_ERR_RUN_ACTIVE)
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is None:
                raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
        self.runtime.close_session(str(self._db_key), sid)

        conv_ids: set[str] = set()
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if any(row[0] in ACTIVE for row in db.execute("SELECT status FROM runs WHERE session_id=?", (sid,))):
                raise AntiError(409, "请先结束这条 Anti 会话中尚未完成的运行，再删除会话。", code=agy_profile.AGY_ERR_RUN_ACTIVE)
            sess_row = db.execute("SELECT conversation FROM sessions WHERE id=?", (sid,)).fetchone()
            if sess_row is None:
                raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                raise AntiError(409, "当前有正在运行的任务，请先停止后再重连会话。", code=agy_profile.AGY_ERR_RUN_ACTIVE)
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
            raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                    raise AntiError(
                        409,
                        "Another Anti run is already active for this session",
                        code=agy_profile.AGY_ERR_RUN_ACTIVE,
                    )
                if consume_queued_id is not None:
                    cur = db.execute(
                        "DELETE FROM queued_prompts WHERE session_id=? AND id=?",
                        (sid, consume_queued_id),
                    )
                    if cur.rowcount == 0:
                        raise AntiError(409, "该排队消息已取消或已开始发送")
                allowed, blocked_reason, err_code, retry_after = self.ledger.check_run_allowed_detail(
                    model,
                    profile_id=profile_id,
                    conn=db,
                )
                if not allowed:
                    raise AntiError(
                        429,
                        blocked_reason or "当前账号处于风控冷却中，请稍后重试。",
                        code=err_code or agy_profile.AGY_ERR_RATE_LIMITED,
                        retryable=True,
                        retry_after=retry_after,
                    )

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

