"""Prompt queueing, live steering, and cancellation mixin for `AntiSessions`."""
from __future__ import annotations

import importlib
import json
import logging
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import agy_profile, agy_protocol
from .agy_engine_events import ACTIVE, DEFAULT_MODEL, TERMINAL, _EVENT_BUS, _now, _outcome_for_status
from .agy_profile import AgyProfileError as AntiError
from .agy_protocol import default_permission_mode
from .anti_references import ReferenceError, prepare_inputs

log = logging.getLogger("server.services.anti_engine")


def _engine():
    mod = sys.modules.get("server.services.anti_engine")
    if mod is None:
        mod = importlib.import_module("server.services.anti_engine")
    return mod


class _AgyEngineQueueAndCancelMixin:
    """Workers view, steering, cancellation, and prompt queue management mixed into `AntiSessions`."""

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
        _, artifacts = _engine().project(session["project"])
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
        ev_answer: str | None = None
        ev_progress_json: str | None = None
        with self.connect() as db:
            row = db.execute(
                "SELECT session_id, model, effective_model, profile_id, usage_json, recovery_cursor_json "
                "FROM runs WHERE id=?",
                (rid,),
            ).fetchone()
            if row is not None:
                ev_answer, ev_progress_json = self._extract_output_from_run_events(db, rid)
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
                f"answer=COALESCE(answer, ?), progress_messages_json=COALESCE(progress_messages_json, ?), "
                f"artifacts_json=COALESCE(?, artifacts_json), "
                f"effective_model=COALESCE(?, effective_model), finished_at=? WHERE id=? "
                f"AND status IN ({placeholders})",
                (
                    "cancelled",
                    reason,
                    usage_json,
                    ev_answer,
                    ev_progress_json,
                    artifacts_json,
                    eff_model,
                    finished_at,
                    rid,
                    *tuple(ACTIVE),
                ),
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
        clock = _engine().time
        deadline = clock.monotonic() + (5.0 if force else 3.0)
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
            remaining = deadline - clock.monotonic()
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
            raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                    raise AntiError(404, "Anti session not found", code=agy_profile.AGY_ERR_SESSION_NOT_FOUND)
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
                    raise AntiError(409, "当前仍有正在运行的任务，请等待本轮结束或直接插话", code=agy_profile.AGY_ERR_RUN_ACTIVE)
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
