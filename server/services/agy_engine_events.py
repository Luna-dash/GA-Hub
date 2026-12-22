"""Run event bus, background thought translator, and shared pure helpers for the Agy session engine."""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Literal

from . import agy_models, thought_translate

log = logging.getLogger("server.services.anti_engine")

ACTIVE = frozenset({"submitting", "queued", "running", "unknown"})
TERMINAL = frozenset({"success", "rejected", "timeout", "rate_limited", "cli_error", "cancelled"})
DEFAULT_MODEL = agy_models.DEFAULT_MODEL_ID
DEFAULT_EFFORT = agy_models.DEFAULT_EFFORT_LEVEL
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


