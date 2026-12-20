"""Background turn execution, post-turn auto-compact, and worker callback mixin for `AntiSessions`."""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import agy_models, agy_pricing, agy_profile, agy_protocol, agy_runtime, thought_translate
from .agy_engine_events import (
    ACTIVE,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    EFFORT_VARIANTS,
    TERMINAL,
    _EVENT_BUS,
    _PERF_COUNTER,
    _RunThoughtTranslator,
    _now,
    _outcome_for_status,
    _resolve_post_compact_context,
)
from .agy_profile import AgyProfileError as AntiError
from .agy_protocol import default_permission_mode, should_skip_permissions
from .anti_references import ReferenceError, prepare_inputs

log = logging.getLogger("server.services.anti_engine")


class _AgyEngineRunMixin:
    """Turn execution, auto-compact heuristics, and worker event callbacks mixed into `AntiSessions`."""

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
                                    _EVENT_BUS.notify(
                                        (self._db_key, rid),
                                        ephemeral={"seq": 0, "type": "usage.update", "usage": public_usage},
                                    )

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
        backfilled_cancelled = False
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
                        "SELECT status, usage_json, answer, progress_messages_json, "
                        "effective_model, fallback_notice, artifacts_json FROM runs WHERE id=?",
                        (rid,),
                    ).fetchone()
                    existing_status = str(existing_row["status"] or "") if existing_row is not None else ""
                    if existing_status in TERMINAL:
                        final_ledger_status = existing_status
                    existing_usage = self._parse_usage_json(existing_row["usage_json"] if existing_row else None)
                    higher_usage = self._select_higher_usage(usage, existing_usage)
                    if self._usage_rank(higher_usage) > self._usage_rank(usage):
                        usage, extra_slices = self._strip_internal_usage_fields(higher_usage)
                        if extra_slices is not None:
                            final_slices = extra_slices
                        usage_json = json.dumps(usage, ensure_ascii=False) if usage else None
                    if existing_row is not None and existing_status == "cancelled":
                        existing_progress_raw = existing_row["progress_messages_json"]
                        existing_progress: list[str] = []
                        if existing_progress_raw:
                            try:
                                parsed_prog = json.loads(existing_progress_raw)
                                if isinstance(parsed_prog, list):
                                    existing_progress = [
                                        str(entry).strip()
                                        for entry in parsed_prog
                                        if isinstance(entry, str) and entry.strip()
                                    ]
                            except ValueError:
                                existing_progress = []
                        progress_upgraded = bool(progress_messages) and (
                            len(progress_messages) > len(existing_progress)
                            or (
                                len(progress_messages) == len(existing_progress)
                                and sum(len(m) for m in progress_messages) > sum(len(m) for m in existing_progress)
                            )
                        )
                        next_progress_json = progress_messages_json if progress_upgraded else existing_progress_raw
                        existing_answer = existing_row["answer"]
                        existing_answer_s = existing_answer.strip() if isinstance(existing_answer, str) else ""
                        new_answer_s = answer.strip() if isinstance(answer, str) else ""
                        if new_answer_s and (
                            not existing_answer_s
                            or (len(new_answer_s) > len(existing_answer_s) and new_answer_s.startswith(existing_answer_s))
                        ):
                            next_answer = answer
                        elif progress_upgraded and not new_answer_s and existing_answer_s and existing_answer_s in progress_messages:
                            next_answer = None
                        else:
                            next_answer = existing_answer
                        next_usage_json = (
                            usage_json
                            if usage_json is not None and self._usage_rank(usage) > self._usage_rank(existing_usage)
                            else existing_row["usage_json"]
                        )
                        next_effective_model = existing_row["effective_model"] if existing_row["effective_model"] is not None else effective_model
                        next_fallback_notice = existing_row["fallback_notice"] if existing_row["fallback_notice"] is not None else fallback_notice
                        next_artifacts_json = existing_row["artifacts_json"] if existing_row["artifacts_json"] is not None else artifacts_json
                        row_changed = (
                            next_usage_json != existing_row["usage_json"]
                            or next_answer != existing_answer
                            or next_progress_json != existing_progress_raw
                            or next_effective_model != existing_row["effective_model"]
                            or next_fallback_notice != existing_row["fallback_notice"]
                            or next_artifacts_json != existing_row["artifacts_json"]
                        )
                        if row_changed:
                            bf_cur = db.execute(
                                "UPDATE runs SET "
                                "usage_json = ?, "
                                "answer = ?, "
                                "progress_messages_json = ?, "
                                "effective_model = ?, "
                                "fallback_notice = ?, "
                                "artifacts_json = ? "
                                "WHERE id=? AND status='cancelled'",
                                (
                                    next_usage_json,
                                    next_answer,
                                    next_progress_json,
                                    next_effective_model,
                                    next_fallback_notice,
                                    next_artifacts_json,
                                    rid,
                                ),
                            )
                            backfilled_cancelled = bf_cur.rowcount > 0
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
        elif backfilled_cancelled and sid:
            self._publish_anti_runtime({
                "session_id": sid,
                "event_kind": "run_updated",
                "status": "idle",
                "run_id": None,
                "updated_at": _now(),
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

