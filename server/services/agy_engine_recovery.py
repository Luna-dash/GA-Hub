"""Usage ledger recording, orphan run recovery, and SSE event streaming mixin for `AntiSessions`."""
from __future__ import annotations

import asyncio
from bisect import bisect_right
import json
import logging
import os
import queue
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from ..instance_lock import admin_data_lock_held_by_other
from . import agy_pricing, agy_profile, agy_protocol, agy_runtime, child_job, thought_translate
from .agy_engine_events import ACTIVE, DEFAULT_MODEL, TERMINAL, _EVENT_BUS, _now, _outcome_for_status
from .agy_profile import AgyProfileError as AntiError

log = logging.getLogger("server.services.anti_engine")


class _AgyEngineRecoveryMixin:
    """Ledger usage tracking, crash recovery, and event/SSE polling mixed into `AntiSessions`."""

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

    @staticmethod
    def _extract_output_from_run_events(db: sqlite3.Connection, rid: str) -> tuple[str | None, str | None]:
        """Reconstruct `(partial_answer, progress_messages_json)` from persisted `run_events`.

        Matches `webui/src/utils/agyTaskProgressModel.ts` so force-cancelled or orphaned runs
        preserve the process outputs already streamed to `run_events`.
        """
        try:
            rows = db.execute(
                "SELECT payload_json FROM run_events WHERE run_id=? ORDER BY seq",
                (rid,),
            ).fetchall()
        except sqlite3.Error:
            return None, None
        if not rows:
            return None, None

        segments: list[dict[str, Any]] = []
        by_index: dict[int, dict[str, Any]] = {}
        fallback_index = 1 << 62
        for row in rows:
            raw = row[0]
            if not isinstance(raw, str) or not raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            step = event.get("step") if isinstance(event.get("step"), dict) else None
            if etype == "message.delta":
                raw_idx = step.get("index") if step is not None else None
                seg_idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else fallback_index
                seg = by_index.get(seg_idx)
                if seg is None:
                    for prev in segments:
                        if not prev["followed"] and prev["index"] < seg_idx:
                            prev["followed"] = True
                    seg = {"index": seg_idx, "chunks": [], "followed": False}
                    by_index[seg_idx] = seg
                    segments.append(seg)
                text = event.get("text")
                if isinstance(text, str) and text:
                    seg["chunks"].append(text)
            if step is None:
                continue
            raw_step_idx = step.get("index")
            if not isinstance(raw_step_idx, int) or isinstance(raw_step_idx, bool):
                continue
            kind = step.get("kind")
            tool = step.get("tool")
            if (
                kind == "thought"
                or (kind == "tool_call" and tool not in ("agy_wait", "compact_phase"))
                or kind == "user_steer"
            ):
                for prev in segments:
                    if not prev["followed"] and prev["index"] < raw_step_idx:
                        prev["followed"] = True

        progress_messages: list[str] = []
        partial_parts: list[str] = []
        for seg in segments:
            text = "".join(seg["chunks"])
            if seg["followed"]:
                trimmed = text.strip()
                if trimmed:
                    progress_messages.append(trimmed)
            else:
                partial_parts.append(text)
        partial = "".join(partial_parts)
        answer = partial if partial.strip() else None
        progress_json = json.dumps(progress_messages, ensure_ascii=False) if progress_messages else None
        return answer, progress_json

    def _finalize_orphaned_run(self, sid: str, rid: str) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT id, session_id, status, model, effective_model, profile_id, usage_json, recovery_cursor_json "
                "FROM runs WHERE id=? AND session_id=?",
                (rid, sid),
            ).fetchone()
            if row is None or row["status"] not in ACTIVE:
                return False
            ev_answer, ev_progress_json = self._extract_output_from_run_events(db, rid)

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
                f"answer=COALESCE(answer, ?), progress_messages_json=COALESCE(progress_messages_json, ?), "
                f"artifacts_json=COALESCE(?, artifacts_json), "
                f"effective_model=COALESCE(?, effective_model), finished_at=? "
                f"WHERE id=? AND status IN ({placeholders})",
                (
                    "cli_error",
                    dead_error,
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

