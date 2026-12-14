"""AgentService — one GA runtime and its streaming adapter.

SessionRuntimeFactory creates isolated instances for web and system sessions.
The legacy singleton remains for model configuration and compatibility routes.
Each instance bridges blocking ``put_task → display_queue.get()`` to async
consumers via asyncio.to_thread polling.

Uses the GA runtime/session bridges from ``_paths.GA_ROOT``. This module fails
fast if GA_ROOT is not configured — the backend should run in setup mode
in that case (see server.main).
"""
from __future__ import annotations

import asyncio
import logging
import queue as _q
import threading
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from .. import _paths

if _paths.GA_ROOT is not None:
    from frontends.gahub.bridge.runtime import (  # noqa: E402
        create_main_agent,
        register_turn_end_hook,
        unregister_turn_end_hook,
    )
    from frontends.gahub.bridge.session import (  # noqa: E402
        release_current,
        reset_conversation,
    )
else:
    def _ga_unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("AgentService requires GA_ROOT to be configured")

    create_main_agent = _ga_unavailable
    register_turn_end_hook = _ga_unavailable
    unregister_turn_end_hook = _ga_unavailable
    release_current = _ga_unavailable
    reset_conversation = _ga_unavailable

from .chat_retry import SCHEDULED_RETRY_SOURCES, ChatRetryConfig, classify_recoverable_error, compute_backoff_delay, load_chat_retry_config  # noqa: E402
from .chat_stream_projection import ChatSnapshot, ChatStreamProjection  # noqa: E402
from .event_bus import bus  # noqa: E402
from .ga_abort_patch import (  # noqa: E402
    close_inflight_socket,
    install_abort_transport_patch,
    register_thread,
    unregister_thread,
)
from .native_turn_projection import NativeTurnProjection  # noqa: E402
from .llm_preference_store import LlmPreferenceStore  # noqa: E402
from .llm_registry import LlmRegistry, LlmUnavailableError  # noqa: E402
from .rewind_adapter import RewindAdapter  # noqa: E402

log = logging.getLogger(__name__)

_AUTO_CONTINUE_MAX = 2

# Unattended-producer source vocabulary — one set serves both auto-resume
# mechanisms (error retry and truncation auto-continue). 2026-09-05 product
# decision: scheduled messages and scheduled tasks get equal treatment; an
# unattended producer's output must be complete, and "the user will come
# back and continue manually" is exactly what a scheduled run exists to
# avoid. Cost is bounded by the auto-continue cap below.
RETRY_ELIGIBLE_SOURCES = frozenset({
    "user", "webui", "chat_error_retry", "auto_continue",
    "scheduled_task", "scheduled", "autonomous", "reflect",
})
AUTO_CONTINUE_SOURCES = RETRY_ELIGIBLE_SOURCES
_STREAM_MIRROR_QUEUE_CAPACITY = 2
_AUTO_CONTINUE_MARKERS = ("[!!! 流异常中断", "[!!! Response truncated: max_tokens")
_CONTINUATION_PROMPT = (
    "[GA_CONTINUE] Continue from the interruption. Do not repeat completed work."
)


def _mask_secret(s: str) -> str:
    """Return a short, non-recoverable preview of a secret.

    Keeps only the first/last few characters so the UI can show that the
    key changed (visual diff after mykey reload) without exposing it.
    """
    if not isinstance(s, str):
        return ""
    s = s.strip()
    n = len(s)
    if n == 0:
        return ""
    if n <= 8:
        return "*" * n
    return f"{s[:4]}…{s[-4:]}"


# ── Suppress GA-spawned subprocess UI side-effects (per-platform) ────────────
# Implementation lives in ``ga_subprocess_patch`` so the IPC plumbing is testable
# in isolation. Re-exported here for backwards-compatible debugging.
from .ga_subprocess_patch import _patch_ga_subprocess  # noqa: E402

# ── External Python worker for GA browser tools ──────────────────────────────
# The worker script and the synchronous ``call`` wrapper live in
# ``ga_external_worker``. ``_patch_ga_web_tools`` stays here because tests
# (``tests/test_paths_python.py``) override ``_ExternalGaWebTools`` via
# ``mock.patch.object(agent_service, "_ExternalGaWebTools", ...)``; that lookup
# only works if the name is bound on this module.
from .ga_external_worker import _ExternalGaWebTools  # noqa: E402,F401
from ..event_topics import (
    AGENT_ABORT,
    AGENT_DONE,
    AGENT_SUBMIT,
    AGENT_TITLE,
    AGENT_TURN,
    CHAT_ABORTED,
    CHAT_DONE,
    CHAT_HEARTBEAT,
    CHAT_NEXT,
    CHAT_RESET,
    CHAT_RETRY,
    CHAT_RETRY_EXHAUSTED,
    CHAT_RETRY_SCHEDULED,
    CHAT_STARTED,
)


def _patch_ga_web_tools() -> None:
    """Run GA's browser tools in the external Python environment.

    ``web_scan`` and ``web_execute_js`` import ``TMWebDriver`` directly in the
    GA module. When GA is imported by packaged Admin, that import otherwise
    happens inside Admin's embedded Python and misses user-installed packages.
    Keeping a small external worker preserves TMWebDriver state while moving
    those imports and calls into the resolved GA/user Python.
    """
    try:
        import ga as _ga  # type: ignore
    except Exception:
        log.exception("could not import ga for web tool patch")
        return

    if getattr(_ga.web_scan, "_admin_external_wrapped", False):
        return

    real_python = _paths.discover_user_python()
    if not real_python:
        log.warning("no external Python found for GA web tools; leaving in-process web_scan")
        return

    worker = _ExternalGaWebTools(real_python, _paths.GA_ROOT)

    def _admin_web_scan(tabs_only=False, switch_tab_id=None, text_only=False, maxlen=35000):
        return worker.call("web_scan", {
            "tabs_only": tabs_only,
            "switch_tab_id": switch_tab_id,
            "text_only": text_only,
            "maxlen": maxlen,
        })

    def _admin_web_execute_js(script, switch_tab_id=None, no_monitor=False):
        return worker.call("web_execute_js", {
            "script": script,
            "switch_tab_id": switch_tab_id,
            "no_monitor": no_monitor,
        })

    _admin_web_scan._admin_external_wrapped = True  # type: ignore[attr-defined]
    _admin_web_execute_js._admin_external_wrapped = True  # type: ignore[attr-defined]
    _ga.web_scan = _admin_web_scan
    _ga.web_execute_js = _admin_web_execute_js
    log.info("patched GA web tools to external Python worker: %s", real_python)


@dataclass
class AgentStatus:
    is_running: bool
    llm_no: int
    llm_name: str
    llm_model: str
    last_reply_time: int
    queued_tasks: int
    history_lines: int
    current_title: str


@dataclass
class StreamHandle:
    """A live agent task stream with one legacy queue consumer.

    WebSocket clients receive the bus/snapshot projection; ``display_queue``
    also supports synchronous consumers such as Goal/Hive.
    """
    stream_id: str
    display_queue: "_q.Queue"
    started_at: float = field(default_factory=time.time)
    finished: bool = False
    last_chunk: str = ""
    final_text: str = ""
    logical_id: str = ""
    auto_continue_count: int = 0
    error_retry_count: int = 0
    error_retry_origin: str = ""
    session_id: str = ""
    run_id: str = ""
    _fanout_done: threading.Event = field(default_factory=threading.Event, repr=False)
    _continuation: "StreamHandle | None" = field(default=None, repr=False)
    outcome: str | None = None

    @property
    def run_final_text(self) -> str:
        """Final logical-run reply, never an earlier recovery attempt.

        Consume after run_finished; an empty final child stays empty.
        """
        current = self
        while current._continuation is not None:
            current = current._continuation
        return current.final_text

    @property
    def run_outcome(self) -> str | None:
        """Terminal result of the final attempt, never of a retrying stream."""
        current = self
        while current._continuation is not None:
            current = current._continuation
        return current.outcome if self.run_finished else None

    @property
    def run_finished(self) -> bool:
        """A run ends only after every physical stream and handoff finishes."""
        current = self
        while current._fanout_done.is_set():
            successor = current._continuation
            if successor is None:
                return True
            current = successor
        return False


# ── chat replay snapshot (lets a reconnecting webui rebuild the running
#    conversation) ───────────────────────────────────────────────────────
def _chat_done_payload(h: StreamHandle, snap: object, content: str) -> dict:
    """chat:done 事件载荷的唯一构造点。

    正常完成、service shutdown 兜底、fanout 崩溃兜底三条路径此前各手抄一份
    字段相同的 dict——多次 debug 中已出现过字段漂移的苗头。新增字段只改这里。
    """
    return {
        "stream_id": h.stream_id,
        "source": snap.source,
        "content": content,
        **({"turn_segs": list(snap.turn_segs)} if getattr(snap, "turn_segs", None) else {}),
        "logical_id": h.logical_id,
        "retry_attempt": snap.retry_attempt,
        "retry_max": snap.retry_max,
        "retry_of": snap.retry_of,
        "retry_reason": snap.retry_reason,
        "session_id": h.session_id,
        "run_id": h.run_id,
    }


def _llm_membership_metadata(backends: list[object | None]) -> list[dict]:
    """Return read-only Mixin membership/runtime metadata for LLM clients."""
    all_mixin_members: set[str] = set()
    rows: list[dict] = []
    for backend in backends:
        is_mixin = type(backend).__name__ == "MixinSession"
        members: list[str] = []
        if is_mixin:
            for session in (getattr(backend, "_sessions", None) or []):
                member_name = str(getattr(session, "name", "") or "")
                if member_name and member_name not in members:
                    members.append(member_name)
                    all_mixin_members.add(member_name)
        rows.append({
            "kind": "mixin" if is_mixin else "single",
            "members": members,
            "active_member": str(getattr(backend, "current_name", "") or "") if is_mixin else "",
            "backend_name": str(getattr(backend, "name", "") or "") if not is_mixin else "",
        })
    for row in rows:
        row["in_mixin"] = bool(row["backend_name"] in all_mixin_members) if row["kind"] == "single" else False
        row.pop("backend_name", None)
    return rows


class _InertAgent:
    """Stand-in for GA's agent inside for_tests(); tests swap in their own."""

    def __init__(self) -> None:
        self.inc_out = False
        self.verbose = False
        self.last_reply_time = int(time.time())
        self._turn_end_hooks: dict = {}
        self.history: list = []
        self.is_running = False


class AgentService:
    _instance: "AgentService | None" = None
    _instance_creation_lock = threading.Lock()
    _SNAPSHOT_CAP = 20  # keep last N submissions for reconnect replay

    def __init__(
        self,
        *,
        agent: object | None = None,
        session_id: str = "",
        manage_global_preference: bool = True,
    ) -> None:
        self._init_fields()
        if agent is None:
            # Host adaptation belongs to runtime construction, after the app's
            # compatibility check, not to importing a route or generating OpenAPI.
            _patch_ga_subprocess()
            _patch_ga_web_tools()
        self.agent = agent if agent is not None else create_main_agent()
        LlmRegistry.mark_agent_current(self.agent)
        self.session_id = session_id
        self._manage_global_preference = manage_global_preference
        # Keep the transport lossless; compact tool hints belong to the UI projection.
        self.agent.inc_out = False
        self.agent.verbose = True

        # last_reply_time may be missing on older agentmain.py — patch defensively.
        if not hasattr(self.agent, "last_reply_time"):
            self.agent.last_reply_time = int(time.time())

        # Wire the frontend turn-end event through GA's stable runtime bridge.
        self._turn_end_hook = self._on_turn_end
        register_turn_end_hook(self.agent, "webui", self._turn_end_hook)

        if self._manage_global_preference:
            self._restore_preferred_llm()

    @classmethod
    def for_tests(cls) -> "AgentService":
        """Fully-initialized service with an inert stub agent — no GA wiring.

        The real __init__ creates the main agent through GA's runtime bridge,
        marks the LLM registry and restores the persisted preference through
        the GA-owned model bridge. Tests that exercise service mechanics use this instead of
        ``object.__new__`` so production code never needs getattr backfills
        for missing fields (same contract as ConductorService.for_tests).
        """
        service = cls.__new__(cls)
        service.agent = _InertAgent()
        service._init_fields()
        return service

    def _init_fields(self) -> None:
        """Every instance field except ``self.agent`` (constructor-injected)."""
        self.session_id = ""
        self._manage_global_preference = False
        self._streams: dict[str, StreamHandle] = {}
        # Error retries that are backing off before resubmit, keyed by the
        # originating stream_id.  The backoff runs on a fanout thread outside
        # the coordinator's admission, so abort() consults this registry.
        self._pending_error_retry: dict[str, ChatSnapshot] = {}
        # Per-stream UI snapshot (LRU-capped) for replay on reconnect
        self._snapshots = ChatStreamProjection(capacity=self._SNAPSHOT_CAP)
        self._lock = threading.Lock()
        self._submit_admission_lock = threading.Lock()
        self._fanout_stop_event = threading.Event()
        self._fanout_threads: set[threading.Thread] = set()
        self._rewind_lock = threading.RLock()
        self._rewind_store = None
        self._rewind_adapter: RewindAdapter | None = None
        self._next_id = 0
        self._run_thread: threading.Thread | None = None
        # ── conversation title ────────────────────────────────────
        self._current_title: str = ""
        # User-preferred LLM. Persisted to admin config so it survives
        # restarts; also used to detect (and log) drift caused by other call
        # sites (autonomous tasks, inline_eval, etc.)
        self._llm_preferences = LlmPreferenceStore()

    # ── lifecycle ────────────────────────────────────────────────
    @classmethod
    def peek_instance(cls) -> "AgentService | None":
        """Return the active AgentService without constructing one."""
        return cls._instance

    @classmethod
    def instance(cls) -> "AgentService":
        if cls._instance is None:
            with cls._instance_creation_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def start_run_thread(self) -> None:
        if self._run_thread and self._run_thread.is_alive():
            return
        install_abort_transport_patch()

        def _run_agent() -> None:
            tid = threading.get_ident()
            register_thread(tid, self._is_run_abort_requested)
            try:
                self.agent.run()
            finally:
                unregister_thread(tid)

        # GA's official cost tracker keys usage by the agent thread name.
        # Use the same stable per-session convention as desktop_bridge.
        self._run_thread = threading.Thread(
            target=_run_agent,
            daemon=True,
            name=f"GA-{self.session_id}",
        )
        self._run_thread.start()
        log.info("agent run thread started for session %s", self.session_id)

    def _is_run_abort_requested(self) -> bool:
        if self._fanout_stop_event.is_set() or bool(getattr(self.agent, "stop_sig", False)):
            return True
        with self._lock:
            for sid, h in self._streams.items():
                if getattr(h, "finished", False):
                    continue
                snap = self._snapshots.get(sid)
                if snap is not None and snap.aborted:
                    return True
        return False

    def _close_run_thread_socket(self) -> None:
        thread = self._run_thread
        if thread is not None and thread.is_alive() and thread.ident is not None:
            close_inflight_socket(thread.ident)

    def shutdown(self, timeout: float = 5.0) -> bool:
        """Stop the GA run loop and fanout workers before releasing singleton."""
        hook = getattr(self, "_turn_end_hook", None)
        if hook is not None:
            try:
                unregister_turn_end_hook(self.agent, "webui", hook)
            except Exception:
                log.debug("turn-end hook release on shutdown failed", exc_info=True)
            self._turn_end_hook = None

        deadline = time.monotonic() + max(0.0, timeout)
        self._fanout_stop_event.set()
        submission_stopped = self._submit_admission_lock.acquire(
            timeout=max(0.0, deadline - time.monotonic())
        )
        if submission_stopped:
            self._submit_admission_lock.release()
        thread = self._run_thread
        if thread is not None and thread.is_alive():
            if getattr(self.agent, "is_running", False):
                self.agent.abort()
            self._close_run_thread_socket()
            self.agent.task_queue.put("__shutdown__")
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

        fanout_threads = self._fanout_threads
        if not fanout_threads:
            fanouts_stopped = True
        else:
            with self._lock:
                current = tuple(fanout_threads)
            current_thread = threading.current_thread()
            for worker in current:
                if worker is not current_thread:
                    worker.join(timeout=max(0.0, deadline - time.monotonic()))
            with self._lock:
                alive = {worker for worker in fanout_threads if worker.is_alive()}
                fanout_threads.intersection_update(alive)
                fanouts_stopped = not fanout_threads

        run_stopped = thread is None or not thread.is_alive()
        stopped = submission_stopped and run_stopped and fanouts_stopped
        # Release the singleton unconditionally: on a failed shutdown the
        # stop event stays set forever, and retaining the instance would
        # poison every later submit with "agent service is shutting down"
        # (same contract as ConductorService.shutdown). Lingering threads
        # are daemons bounded by the GA queue sentinel.
        if type(self)._instance is self:
            type(self)._instance = None
        if stopped:
            self._run_thread = None
            # Release the archive lock only after the run loop truly stopped:
            # GA's lock liveness is heartbeat-based, so an unreleased lock keeps
            # "occupying" its session for 30s after this process exits and the
            # next launch's first restore would be refused.
            try:
                release_current(self.agent)
            except Exception:
                log.debug("archive lock release on shutdown failed", exc_info=True)
        return stopped

    def status(self) -> AgentStatus:
        a = self.agent
        try:
            llm_name = a.get_llm_name()
            llm_model = a.get_llm_name(model=True)
        except Exception:
            llm_name = "unknown"
            llm_model = "unknown"
        return AgentStatus(
            is_running=bool(a.is_running),
            llm_no=int(a.llm_no),
            llm_name=llm_name,
            llm_model=llm_model,
            last_reply_time=int(getattr(a, "last_reply_time", 0)),
            queued_tasks=a.task_queue.qsize() if hasattr(a, "task_queue") else 0,
            history_lines=len(a.history) if hasattr(a, "history") else 0,
            current_title=self._current_title,
        )

    def set_title(self, title: str) -> str:
        """Set the current WebUI conversation title used by archive/history."""
        title = (title or "").strip()
        if len(title) > 120:
            title = title[:120]
        self._current_title = title
        bus.publish(AGENT_TITLE, {"title": title})
        return title

    def list_llms(self) -> list[dict]:
        entries = LlmRegistry.reload_and_snapshot(self.agent)
        keys = {index: key for key, index in entries}
        preferred_key = self._llm_preferences.get_key()
        out = []
        clients = getattr(self.agent, "llmclients", []) or []
        backends = [getattr(client, "backend", None) for client in clients]
        membership = _llm_membership_metadata(backends)
        for i, name, current in self.agent.list_llms():
            client = clients[i] if i < len(clients) else None
            backend = getattr(client, "backend", None)
            meta = membership[i] if i < len(membership) else {
                "kind": "single", "members": [], "active_member": "", "in_mixin": False,
            }
            model = ""
            api_base = ""
            api_key_masked = ""
            try:
                if backend is not None:
                    model = str(getattr(backend, "model", "") or "").lower()
                    # MixinSession proxies attribute access to its current
                    # session via __getattr__; plain BaseSession holds these
                    # directly.
                    api_base = str(getattr(backend, "api_base", "") or "")
                    raw_key = getattr(backend, "api_key", "") or ""
                    if isinstance(raw_key, str) and raw_key:
                        api_key_masked = _mask_secret(raw_key)
            except Exception:
                pass
            out.append({
                "index": int(i),
                "key": keys.get(i, ""),
                "name": name,
                "current": bool(current),
                "preferred": bool(preferred_key and keys.get(i) == preferred_key),
                "kind": meta["kind"],
                "members": meta["members"],
                "active_member": meta["active_member"],
                "in_mixin": meta["in_mixin"],
                "model": model,
                "api_base": api_base,
                "api_key_masked": api_key_masked,
            })
        return out

    def _select_llm_for_key(self, key: str) -> None:
        """Resolve and select one MyKey assignment without persisting preference."""
        LlmRegistry.switch_by_key(self.agent, key)

    def _select_llm_for_task(self, n: int) -> None:
        """Transiently select an LLM for one submission without persisting preference."""
        LlmRegistry.switch_by_index(self.agent, int(n))

    def switch_llm(self, n: int) -> dict:
        if bool(getattr(self.agent, "is_running", False)):
            raise RuntimeError("agent is running; wait for the current reply or stop it before switching LLM")
        selected, key = LlmRegistry.switch_by_index(self.agent, int(n))
        # Mark this as the user's explicit preference (separate from the
        # transient agent.llm_no which any code path can mutate).
        self._llm_preferences.set_selection(key, selected)
        return {"llm_no": selected, "key": key, "name": self.agent.get_llm_name()}

    # ── llm preference persistence ───────────────────────────────
    def _restore_preferred_llm(self) -> None:
        try:
            saved, legacy_index = self._llm_preferences.get_selection()
            if saved is None:
                if legacy_index is None:
                    return
                entries = LlmRegistry.reload_and_snapshot(self.agent)
                saved = {
                    index: assignment for assignment, index in entries
                }.get(int(legacy_index))
                if saved is None:
                    log.warning(
                        "legacy preferred llm index is unavailable: %s",
                        legacy_index,
                    )
                    return
                self._llm_preferences.set_selection(saved, int(legacy_index))
                log.info("migrated preferred_llm_no=%s to key=%s", legacy_index, saved)
            if saved is None:
                return
            n = LlmRegistry.resolve(self.agent, saved)
            if int(getattr(self.agent, "llm_no", -1)) == n:
                return
            LlmRegistry.switch_by_index(self.agent, n)
            log.info("restored preferred_llm_key=%s (%s)", n, self.agent.get_llm_name())
        except LlmUnavailableError as e:
            log.warning("preferred llm is unavailable: %s", e)
        except Exception as e:
            log.warning("failed to restore preferred llm: %s", e)

    def abort(self) -> None:
        # Cancel any error retry still backing off and mark every in-flight
        # stream snapshot aborted so neither retries nor un-annotated exits
        # report completion.  Then emit scoped chat:aborted frames carrying
        # session/run/stream identity so /ws/sessions/{sid} delivers them
        # instead of dropping bare global chat:aborted events.
        cancelled_snaps = self._cancel_pending_error_retry_snapshots()
        active_targets: dict[str, tuple[str, str]] = {}
        with self._lock:
            for sid, h in list(self._streams.items()):
                if getattr(h, "finished", False):
                    continue
                snap = self._snapshots.get(sid)
                if snap is not None:
                    snap.aborted = True
                if sid and h.session_id and h.run_id:
                    active_targets[sid] = (h.session_id, h.run_id)
            for snap in cancelled_snaps:
                if snap.stream_id and snap.session_id and snap.run_id:
                    active_targets.setdefault(snap.stream_id, (snap.session_id, snap.run_id))
        self.agent.abort()
        self._close_run_thread_socket()
        now = time.time()
        bus.publish(AGENT_ABORT, {"ts": now})
        # Immediately publish chat:aborted to unblock the UI.
        # The agent's run loop may still emit a final {'done': ...} if it
        # manages to break out, but when LLM is stuck we can't wait for that.
        if active_targets:
            for sid, (session_id, run_id) in active_targets.items():
                bus.publish(CHAT_ABORTED, {
                    "ts": now,
                    "stream_id": sid,
                    "session_id": session_id,
                    "run_id": run_id,
                })
        else:
            bus.publish(CHAT_ABORTED, {"ts": now})

    def nudge_abort(self) -> None:
        """Silently re-signal GA's runtime and close any new blocked socket."""
        self._cancel_pending_error_retry_snapshots()
        if getattr(self.agent, "is_running", False):
            self.agent.abort()
        self._close_run_thread_socket()

    def _cancel_pending_error_retry_snapshots(self) -> list[ChatSnapshot]:
        with self._lock:
            pending = list(self._pending_error_retry.values())
            self._pending_error_retry.clear()
            for snap in pending:
                snap.aborted = True
        return pending

    def cancel_pending_error_retry(self) -> int:
        """Mark every error retry still backing off as aborted.

        The backoff runs on a fanout thread outside the coordinator's
        admission, so ``abort_if_current`` alone cannot reach it.  Marking
        happens under the lock so it is serialized against the post-submit
        recheck in ``_maybe_retry_recoverable_error``.  Returns the number
        of retries cancelled.
        """
        return len(self._cancel_pending_error_retry_snapshots())

    def _discard_pending_error_retry(self, stream_id: str) -> None:
        with self._lock:
            self._pending_error_retry.pop(stream_id, None)

    # ── tasks ────────────────────────────────────────────────────
    def btw(self, question: str) -> str:
        """Run /btw as an isolated side question and return its text.

        This intentionally bypasses ``put_task``/bus fan-out so the answer stays
        inside the small BTW dialog instead of being appended to the main chat.
        """
        q = (question or "").strip()
        if not q:
            return ""
        if q == "/btw" or q.startswith("/btw ") or q.startswith("/btw\t"):
            raw = q
        else:
            raw = "/btw " + q
        from frontends.btw_cmd import handle_frontend_command  # type: ignore
        return handle_frontend_command(self.agent, raw) or ""

    def submit(self, query: str, **kwargs: Any) -> StreamHandle:
        """Admit one task while shutdown is excluded from the submit path."""
        with self._submit_admission_lock:
            if self._fanout_stop_event.is_set():
                raise RuntimeError("agent service is shutting down")
            return self._submit_impl(query, **kwargs)

    def _submit_impl(
        self,
        query: str,
        *,
        source: str = "user",
        images: list[str] | None = None,
        logical_id: str | None = None,
        auto_continue_count: int = 0,
        error_retry_count: int = 0,
        error_retry_origin: str = "",
        retry_of: str = "",
        retry_reason: str = "",
        retry_max: int = 0,
        llm_index: int | None = None,
        llm_key: str | None = None,
        session_id: str | None = None,
        run_id: str = "",
    ) -> StreamHandle:
        """Enqueue a task; spawn a single fan-out drainer that publishes
        chat:* events to the bus AND keeps the StreamHandle's display_queue
        full for synchronous consumers."""
        # User-initiated submissions use an explicit page-scoped override when
        # provided; otherwise they reassert the persisted/global preference.
        # Other sources (autonomous, reflect) keep whatever llm_no is
        # currently active unless an explicit override is supplied.
        if llm_key is not None:
            self._select_llm_for_key(llm_key)
        elif llm_index is not None:
            self._select_llm_for_task(llm_index)
        elif self._manage_global_preference and source in ("user", "webui"):
            self._restore_preferred_llm()
        effective_session_id = self.session_id if session_id is None else session_id
        with self._lock:
            self._next_id += 1
            sid = f"s{self._next_id:08d}"
        if logical_id is None:
            logical_id = sid
        # The agent's own queue (drained by our fan-out below).
        # Record the archive boundary before GA may append the new prompt.
        if run_id and not retry_of:
            try:
                from .archive_messages import read_archive_total
                from .archive_identity import begin_run
                archive_path = self.agent.log_path
                begin_run(archive_path, session_id=effective_session_id,
                          run_id=run_id, logical_id=logical_id, stream_id=sid,
                          ordinal=read_archive_total(archive_path))
            except Exception:
                log.warning("identity_begin_failed session=%s run=%s", effective_session_id, run_id, exc_info=True)
        from . import theme_task_runs
        try:
            theme_task_runs.model_snapshot(effective_session_id, run_id, self.agent.get_llm_name())
        except Exception:
            log.warning("theme_model_snapshot_failed session=%s", effective_session_id, exc_info=True)
        src_q = self.agent.put_task(query, source=source, images=images or [])
        # The handle queue we hand to callers (kept in sync by the drainer).
        # ``next`` payloads are cumulative, so retaining every intermediate
        # version only duplicates the reply for callers that do not consume
        # this legacy queue (the normal Web UI uses bus events). Keep enough
        # room for the latest progress plus the terminal item instead.
        out_q: "_q.Queue" = _q.Queue(maxsize=_STREAM_MIRROR_QUEUE_CAPACITY)
        h = StreamHandle(
            stream_id=sid,
            display_queue=out_q,
            logical_id=logical_id,
            auto_continue_count=auto_continue_count,
            error_retry_count=error_retry_count,
            error_retry_origin=str(error_retry_origin or ""),
            session_id=effective_session_id,
            run_id=run_id,
        )
        snap = ChatSnapshot(
            stream_id=sid,
            source=source,
            query=query or "",
            started_at=time.time(),
            logical_id=logical_id,
            retry_attempt=auto_continue_count if source == "auto_continue" else error_retry_count,
            retry_max=retry_max,
            retry_of=retry_of,
            retry_reason=retry_reason,
            session_id=effective_session_id,
            run_id=run_id,
        )
        with self._lock:
            self._streams[sid] = h
            self._snapshots.add(snap)
        submit_payload = {
            "stream_id": sid,
            "source": source,
            "query_preview": (query or "")[:120],
            "logical_id": logical_id,
            "session_id": effective_session_id,
            "run_id": run_id,
        }
        if retry_of:
            submit_payload.update({
                "retry_attempt": auto_continue_count if source == "auto_continue" else error_retry_count,
                "retry_max": retry_max,
                "retry_of": retry_of,
                "retry_reason": retry_reason,
            })
        bus.publish(AGENT_SUBMIT, submit_payload)
        started_payload = {
            "stream_id": sid,
            "source": source,
            "query": query or "",
            "ts": snap.started_at,
            "logical_id": logical_id,
            "session_id": effective_session_id,
            "run_id": run_id,
        }
        if retry_of:
            started_payload.update({
                "retry_attempt": auto_continue_count if source == "auto_continue" else error_retry_count,
                "retry_max": retry_max,
                "retry_of": retry_of,
                "retry_reason": retry_reason,
            })
        bus.publish(CHAT_STARTED, started_payload)
        fanout_thread = threading.Thread(
            target=self._fanout, args=(src_q, out_q, h, snap),
            daemon=True, name=f"agent-fanout-{sid}",
        )
        with self._lock:
            self._fanout_threads.add(fanout_thread)
        try:
            fanout_thread.start()
        except BaseException:
            with self._lock:
                self._fanout_threads.discard(fanout_thread)
            raise
        return h

    def _fanout(self, src_q: "_q.Queue", out_q: "_q.Queue", h: StreamHandle, snap: ChatSnapshot) -> None:
        """Drain the agent's display_queue. For each item:
          - mirror to the StreamHandle's queue (for legacy sync consumers).
          - update the snapshot.
          - publish chat:next / chat:done to the bus.
        """
        terminal_committed = False
        heartbeat_deadline = time.monotonic() + 300
        native_turns = NativeTurnProjection()
        try:
            while True:
                try:
                    item = src_q.get(timeout=1)
                except _q.Empty:
                    if self._fanout_stop_event.is_set():
                        content = h.last_chunk or snap.content or ""
                        error_content = (
                            f"{content}\n[stream aborted: service shutdown]"
                            if content else "[stream aborted: service shutdown]"
                        )
                        with self._lock:
                            snap.content = error_content
                            snap.turn_segs = None
                            snap.done = True
                            snap.aborted = True
                            snap.finished_at = time.time()
                        h.finished = True
                        h.outcome = "failed"
                        h.final_text = error_content
                        self._mirror_stream_item(out_q, {"done": error_content, "source": snap.source})
                        terminal_committed = True
                        bus.publish(CHAT_DONE, _chat_done_payload(h, snap, error_content))
                        return
                    if time.monotonic() >= heartbeat_deadline:
                        # Liveness ping so subscribers know we're still here.
                        bus.publish(CHAT_HEARTBEAT, {"stream_id": h.stream_id})
                        heartbeat_deadline = time.monotonic() + 300
                    continue
                if self._fanout_stop_event.is_set() and "done" not in item:
                    continue
                if "next" in item:
                    # Mirror without back-pressuring the sole GA queue drainer.
                    # Slow/absent legacy consumers only need the newest cumulative
                    # progress item.
                    self._mirror_stream_item(out_q, item)
                    content = item["next"]
                    h.last_chunk = content
                    with self._lock:
                        snap.content = content
                        snap.turn_segs = native_turns.update(item, content)
                    bus.publish(CHAT_NEXT, {
                        "stream_id": h.stream_id,
                        "source": snap.source,
                        "content": content,
                        **({"turn_segs": list(snap.turn_segs)} if snap.turn_segs else {}),
                        "logical_id": h.logical_id,
                        "retry_attempt": snap.retry_attempt,
                        "retry_max": snap.retry_max,
                        "retry_of": snap.retry_of,
                        "retry_reason": snap.retry_reason,
                        "session_id": h.session_id,
                        "run_id": h.run_id,
                    }, ephemeral=True)
                if "done" in item:
                    content = item["done"]
                    h.final_text = content
                    # Snapshot writes use AgentService._lock; readers on the
                    # rewind path hold a different lock and are only safe
                    # because rewind is gated to idle sessions (see
                    # RewindAdapter.rewind_session_turns).
                    with self._lock:
                        snap.content = content
                        snap.turn_segs = native_turns.update(item, content, final=True)
                        snap.done = True
                        snap.finished_at = time.time()
                    # Keep the coordinator's session reservation until the
                    # durable worldline checkpoint has observed the completed
                    # native archive. Rewind must not restore a stale tree.
                    self._sync_rewind_store()
                    h.finished = True
                    self.agent.last_reply_time = int(time.time())
                    # Commit exactly one terminal item only after durable
                    # completion work succeeds. If that work raises, the
                    # outer error path emits the sole error terminal instead.
                    self._mirror_stream_item(out_q, {"done": content, "source": snap.source})
                    terminal_committed = True
                    bus.publish(CHAT_DONE, _chat_done_payload(h, snap, content))
                    bus.publish(AGENT_DONE, {"stream_id": h.stream_id, "len": len(content)})
                    tail = (content or "")[-300:]
                    h.outcome = "cancelled" if snap.aborted else (
                        "failed" if classify_recoverable_error(content) is not None
                        or any(marker in tail for marker in _AUTO_CONTINUE_MARKERS)
                        else "completed"
                    )
                    try:
                        handled_recoverable_error = self._maybe_retry_recoverable_error(h, snap, content)
                        if not handled_recoverable_error:
                            self._maybe_auto_continue(h, snap, content)
                    except Exception:
                        # The current turn is already terminal. A retry or
                        # continuation failure must not rewrite that terminal.
                        log.exception("post-terminal continuation failed for %s", h.stream_id)
                    return
        except Exception as e:
            if terminal_committed:
                log.exception("post-terminal fanout failed for %s: %s", h.stream_id, e)
                return
            log.exception("fanout crashed for %s: %s", h.stream_id, e)
            with self._lock:
                error_content = snap.content + f"\n[stream error: {e}]"
                snap.content = error_content
                snap.turn_segs = None
                snap.done = True
                snap.aborted = True
                snap.finished_at = time.time()
            h.finished = True
            h.outcome = "failed"
            h.final_text = error_content
            self._mirror_stream_item(out_q, {"done": error_content, "source": snap.source})
            bus.publish(CHAT_DONE, _chat_done_payload(h, snap, error_content))
        finally:
            with self._lock:
                if self._streams.get(h.stream_id) is h:
                    self._streams.pop(h.stream_id, None)
                self._fanout_threads.discard(threading.current_thread())
            # Publish after the successor link and local cleanup are complete.
            # A fast child may already be done; the parent still gates handoff.
            done_event = getattr(h, "_fanout_done", None)
            if done_event is not None:
                done_event.set()

    @staticmethod
    def _mirror_stream_item(out_q: "_q.Queue", item: dict) -> None:
        """Keep the mirror bounded while ensuring the newest item is visible."""
        while True:
            try:
                out_q.put_nowait(item)
                return
            except _q.Full:
                try:
                    out_q.get_nowait()
                except _q.Empty:
                    # A concurrent consumer freed the slot between operations.
                    continue

    def _maybe_retry_recoverable_error(self, h: StreamHandle, snap: ChatSnapshot, content: str) -> bool:
        if snap.source not in RETRY_ELIGIBLE_SOURCES:
            return False
        match = classify_recoverable_error(content)
        if match is None:
            return False
        cfg = self._load_chat_retry_config()
        # Scheduled/autonomous chats run unattended and get a deeper budget;
        # the original trigger source rides along on the handle so retries
        # (which re-source as "chat_error_retry") keep that identity.
        origin = h.error_retry_origin or snap.source
        is_scheduled = origin in SCHEDULED_RETRY_SOURCES
        eff_max = cfg.scheduled_max_attempts if is_scheduled else cfg.max_attempts
        if match.max_attempts is not None:
            # Unknown untyped errors get one retry, even for unattended runs.
            # Use the existing chain counter so changing error text cannot
            # reset this safety limit or extend an exhausted retry chain.
            eff_max = min(eff_max, match.max_attempts)
        if not cfg.enabled or eff_max <= 0:
            return False
        if h.error_retry_count >= eff_max:
            log.info(
                "recoverable chat error retry exhausted for %s (%s/%s, %s)",
                h.stream_id,
                h.error_retry_count,
                eff_max,
                match.label,
            )
            bus.publish(CHAT_RETRY_EXHAUSTED, {
                "stream_id": h.stream_id,
                "source": snap.source,
                "logical_id": h.logical_id,
                "attempt": h.error_retry_count,
                "max_attempts": eff_max,
                "reason": match.to_dict(),
                "session_id": h.session_id,
                "run_id": h.run_id,
            })
            return True
        next_count = h.error_retry_count + 1
        delay_seconds = compute_backoff_delay(
            h.error_retry_count, cfg, match.delay_scale, jitter=True, scheduled=is_scheduled
        )
        # Register the pending retry so abort can reach it during backoff
        # and submission handoff. The logical run retains admission capacity.
        with self._lock:
            self._pending_error_retry[h.stream_id] = snap
        if delay_seconds > 0:
            # Only the physical stream is terminal. Keep the logical run's
            # session slot while spacing transient failures exponentially.
            bus.publish(CHAT_RETRY_SCHEDULED, {
                "stream_id": h.stream_id,
                "source": snap.source,
                "logical_id": h.logical_id,
                "attempt": next_count,
                "max_attempts": eff_max,
                "delay_seconds": delay_seconds,
                "reason": match.to_dict(),
                "session_id": h.session_id,
                "run_id": h.run_id,
            })
            log.info(
                "backing off %.1fs before recoverable chat error retry for %s (%d/%d, %s)",
                delay_seconds,
                h.stream_id,
                next_count,
                eff_max,
                match.label,
            )
            if not self._wait_for_error_retry_slot(h, snap, delay_seconds):
                self._discard_pending_error_retry(h.stream_id)
                return False
            if snap.aborted:
                self._discard_pending_error_retry(h.stream_id)
                return False
            # Policy may have changed while waiting; honor the freshest one.
            cfg = self._load_chat_retry_config()
            eff_max = cfg.scheduled_max_attempts if is_scheduled else cfg.max_attempts
            if not cfg.enabled or eff_max <= 0:
                self._discard_pending_error_retry(h.stream_id)
                return False
            if h.error_retry_count >= eff_max:
                self._discard_pending_error_retry(h.stream_id)
                return False
            if not self._error_retry_still_alone(h):
                log.info(
                    "skipping recoverable chat error retry for %s: newer stream active",
                    h.stream_id,
                )
                self._discard_pending_error_retry(h.stream_id)
                return False
        log.info(
            "retrying recoverable chat error for %s (%d/%d, %s)",
            h.stream_id,
            next_count,
            eff_max,
            match.label,
        )
        bus.publish(CHAT_RETRY, {
            "stream_id": h.stream_id,
            "source": snap.source,
            "logical_id": h.logical_id,
            "attempt": next_count,
            "max_attempts": eff_max,
            "reason": match.to_dict(),
            "session_id": h.session_id,
            "run_id": h.run_id,
        })
        try:
            h._continuation = self.submit(
                _CONTINUATION_PROMPT,
                source="chat_error_retry",
                logical_id=h.logical_id,
                auto_continue_count=h.auto_continue_count,
                error_retry_count=next_count,
                error_retry_origin=origin,
                retry_of=h.stream_id,
                retry_reason=match.label,
                retry_max=eff_max,
                session_id=h.session_id,
                run_id=h.run_id,
            )
        except Exception:
            self._discard_pending_error_retry(h.stream_id)
            raise
        # An abort may have landed between the last backoff check and this
        # submit; the pending registry keeps that window visible.  Honor it
        # immediately instead of running an unwanted retry.
        with self._lock:
            self._pending_error_retry.pop(h.stream_id, None)
            aborted_after_submit = snap.aborted
        if aborted_after_submit:
            self.agent.abort()
        return True

    def _wait_for_error_retry_slot(self, h: StreamHandle, snap: ChatSnapshot, delay_seconds: float) -> bool:
        """Wait out the error-retry backoff, abortably.

        Returns True once ``delay_seconds`` elapsed; False when the user
        aborted this snapshot or the service fanout is shutting down.
        """
        deadline = time.monotonic() + max(0.0, float(delay_seconds))
        while True:
            if snap.aborted:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            step = min(0.25, remaining)
            if self._fanout_stop_event.wait(step):
                return False

    def _error_retry_still_alone(self, h: StreamHandle) -> bool:
        """True when no newer live stream took over during the backoff wait."""
        with self._lock:
            for other_id, other in list(self._streams.items()):
                if other_id == h.stream_id or other is h:
                    continue
                if getattr(other, "finished", True):
                    continue
                other_session = getattr(other, "session_id", None)
                if other_session in (None, h.session_id):
                    return False
        return True

    def _load_chat_retry_config(self) -> ChatRetryConfig:
        try:
            return load_chat_retry_config()
        except Exception as e:
            log.warning("failed to load chat retry config, using defaults: %s", e)
            return ChatRetryConfig()

    def _maybe_auto_continue(self, h: StreamHandle, snap: ChatSnapshot, content: str) -> None:
        if snap.source not in AUTO_CONTINUE_SOURCES:
            return
        if h.auto_continue_count >= _AUTO_CONTINUE_MAX:
            return
        tail = (content or "")[-300:]
        if not any(marker in tail for marker in _AUTO_CONTINUE_MARKERS):
            return
        next_count = h.auto_continue_count + 1
        log.info("auto-continuing interrupted stream %s (%d/%d)", h.stream_id, next_count, _AUTO_CONTINUE_MAX)
        with self._lock:
            self._pending_error_retry[h.stream_id] = snap
            aborted_before_submit = snap.aborted
        if aborted_before_submit:
            with self._lock:
                self._pending_error_retry.pop(h.stream_id, None)
            return
        try:
            h._continuation = self.submit(
                _CONTINUATION_PROMPT,
                source="auto_continue",
                logical_id=h.logical_id,
                auto_continue_count=next_count,
                error_retry_count=h.error_retry_count,
                error_retry_origin=h.error_retry_origin,
                retry_of=h.stream_id,
                retry_reason="truncated",
                retry_max=_AUTO_CONTINUE_MAX,
                session_id=h.session_id,
                run_id=h.run_id,
            )
        except Exception:
            self._discard_pending_error_retry(h.stream_id)
            raise
        with self._lock:
            self._pending_error_retry.pop(h.stream_id, None)
            aborted_after_submit = snap.aborted
        if aborted_after_submit:
            self.agent.abort()

    # ── replay ──────────────────────────────────────────────────
    def run_message_snapshot(self, *, session_id: str, run_id: str) -> dict | None:
        """Copy retained physical segments of a logical run under the content lock.

        The coordinator's stream_id is the original handle, not necessarily the
        stream currently executing after retry/continuation. Ownership filtering
        prevents foreign runs from leaking into recovery; archive merging keeps
        older segments evicted from the bounded live projection.
        """
        with self._lock:
            snapshots = sorted(
                (s for s in self._snapshots.values()
                 if s.session_id == session_id and s.run_id == run_id),
                key=lambda s: s.started_at,
            )
            streams = [{
                "stream_id": s.stream_id, "source": s.source, "query": s.query,
                "content": s.content, "done": s.done,
                **({"turn_segs": list(s.turn_segs)} if s.turn_segs else {}),
                "started_at": s.started_at, "finished_at": s.finished_at,
                "logical_id": s.logical_id, "session_id": s.session_id,
                "run_id": s.run_id, "retry_of": s.retry_of,
                "retry_attempt": s.retry_attempt, "retry_max": s.retry_max,
                "retry_reason": s.retry_reason, "aborted": s.aborted,
            } for s in snapshots]
        if not streams:
            return None
        latest = streams[-1]
        return {**latest, "ts": latest["started_at"], "streams": streams}

    def active_message_snapshot(
        self, stream_id: str, *, session_id: str, run_id: str
    ) -> dict | None:
        """Copy one stream only when all ownership identities match."""
        with self._lock:
            snap = self._snapshots.get(stream_id)
            if (
                snap is None
                or snap.session_id != session_id
                or snap.run_id != run_id
                or snap.stream_id != stream_id
            ):
                return None
            return {
                "stream_id": snap.stream_id,
                "query": snap.query,
                "ts": snap.started_at,
                "source": snap.source,
                "content": snap.content,
                **({"turn_segs": list(snap.turn_segs)} if snap.turn_segs else {}),
                "done": snap.done,
                "logical_id": snap.logical_id,
                "retry_attempt": snap.retry_attempt,
                "retry_max": snap.retry_max,
                "retry_of": snap.retry_of,
                "retry_reason": snap.retry_reason,
                "session_id": snap.session_id,
                "run_id": snap.run_id,
                "aborted": snap.aborted,
            }

    async def stream(self, h: StreamHandle, *, poll_interval: float = 0.4) -> AsyncIterator[dict]:
        """Async generator that yields {next:...} chunks then a final {done:...}."""
        while True:
            try:
                item = await asyncio.to_thread(h.display_queue.get, True, poll_interval)
            except _q.Empty:
                # heartbeat
                yield {"type": "heartbeat", "stream_id": h.stream_id}
                continue
            if "next" in item:
                h.last_chunk = item["next"]
                yield {"type": "next", "stream_id": h.stream_id, "content": item["next"], "source": item.get("source")}
            if "done" in item:
                h.final_text = item["done"]
                h.finished = True
                self.agent.last_reply_time = int(time.time())
                bus.publish(AGENT_DONE, {"stream_id": h.stream_id, "len": len(item["done"])})
                yield {"type": "done", "stream_id": h.stream_id, "content": item["done"], "source": item.get("source")}
                return

    # ── conversation control ────────────────────────────────────
    def reset_live_snapshots(self, reason: str) -> None:
        """Wipe per-stream UI snapshots and tell clients to reset bubbles.

        Single home for the "history changed under the clients" broadcast —
        the restore endpoints and new_conversation must stay in lockstep.
        """
        with self._lock:
            self._snapshots.clear()
        bus.publish(CHAT_RESET, {"reason": reason})

    def new_conversation(self) -> str:
        # Automatic archive-to-chat_history.json on /new is disabled: GA-Hub
        # reads GA's raw session archives (temp/model_responses/*.txt)
        # directly for the "对话管理" view, so a per-conversation snapshot on
        # every reset is redundant — and writing GA's file would violate the
        # "don't mutate GA" boundary.
        # Wipe per-stream UI snapshots so a reconnecting WS doesn't replay
        # stale bubbles from the previous conversation.
        self.reset_live_snapshots("new_conversation")
        self.set_title("")
        return reset_conversation(self.agent)

    def get_history(self) -> list[str]:
        return list(getattr(self.agent, "history", []))

    def _rewind(self) -> RewindAdapter:
        adapter = self._rewind_adapter
        if adapter is None:
            adapter = RewindAdapter(
                agent=self.agent,
                session_id=str(self.session_id or ""),
                snapshots=self._snapshots,
                lock=self._lock,
                checkpoint_lock=self._rewind_lock,
                event_bus=bus,
            )
            adapter.store = self._rewind_store
            self._rewind_adapter = adapter
        else:
            adapter.session_id = str(self.session_id or "")
            if adapter.store is None:
                adapter.store = self._rewind_store
        return adapter

    def bind_rewind_store(self):
        """Bind a session runtime to GA's durable archive worldline."""
        adapter = self._rewind()
        store = adapter.bind_store()
        self._rewind_store = adapter.store
        return store

    def _sync_rewind_store(self, *, strict: bool = False):
        """Reconcile the complete native archive into the worldline tree."""
        adapter = self._rewind()
        store = adapter.sync_store(strict=strict)
        self._rewind_store = adapter.store
        return store

    # ── rewind ───────────────────────────────────────────────────
    def rewind_turns(self, *, sid: str | None = None, n: int | None = None) -> dict:
        """Durably drop the most-recent completed turn(s) from this session.

        If ``sid`` is given, that turn AND all later turns are removed.
        Else ``n`` last done turns are removed (1 = undo last).

        Session-scoped by design: the GA archive and worldline are rewritten
        for THIS runtime only. The old global-agent in-memory rewind path is
        gone (2026-09-05 decision — no caller since the session merge).
        """
        if not str(self.session_id or ""):
            raise RuntimeError("rewind requires a session-scoped runtime")
        return self._rewind().rewind_session_turns(sid=sid, n=n)

    # ── hooks ────────────────────────────────────────────────────
    def _on_turn_end(self, ctx: dict) -> None:
        from . import theme_task_runs
        with self._lock:
            handles = [h for h in self._streams.values() if not h.finished and h.run_id]
            handle = handles[-1] if handles else None
        if handle is not None:
            theme_task_runs.turn(handle.session_id, handle.run_id, handle.stream_id, ctx.get("turn"))
        bus.publish(AGENT_TURN, {
            "turn": ctx.get("turn"),
            "summary": ctx.get("summary"),
            "exit_reason": ctx.get("exit_reason"),
        })


# convenience accessor
def get_agent_service() -> AgentService:
    return AgentService.instance()
