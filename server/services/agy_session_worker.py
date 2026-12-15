"""Persistent per-session `agy acp` stdio worker (lifecycle, JSON-RPC transport, permissions)."""
from __future__ import annotations

import importlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..process_utils import hidden_process_kwargs
from . import agy_models, agy_profile, child_job
from .agy_profile import AgyProfileError
from .agy_protocol import (
    AgyModelSelectionError,
    ApprovalBroker,
    PROMPT_ACTIVITY_UPDATES,
    PendingApproval,
    ReadRepair,
    RuntimeGrants,
    build_prompt_blocks,
    client_info_for_version,
    default_permission_mode,
    evaluate_permission,
    extract_enriched_model_catalog_from_setup,
    extract_permission_prompt,
    find_model_config_option,
    handle_read_text_file,
    inspect_session_subagents_on_disk,
    is_auth_error_text,
    make_pre_edit_reader,
    map_acp_mode_to_hub_mode,
    read_pre_edit_file,
    resolve_model_target,
    select_effort_call_for_config,
    select_model_and_effort_calls,
    session_mode_for_policy,
    should_skip_permissions,
    supports_prompt_steering,
)
from .agy_runtime_helpers import (
    _ActiveTurn,
    _MAX_WATCH_BUFFER_FRAMES,
    _drain_stderr_pipe,
    _format_elapsed_cn,
    _get_rpc_executor,
    _serialize_subagent_summary,
    _submit_rpc_task,
    _sync_profile_tier_from_setup,
)
from .agy_subagent_tracker import SubagentSessionTracker, summarize_descendant_subagents_on_disk
from .agy_worker_turns import _AgyWorkerTurnsMixin

log = logging.getLogger("server.services.agy_runtime")

_WATCH_PERMISSION_ATTACH_TIMEOUT = 5.0
_CONSOLE_HELPER_PROCESS_NAMES = frozenset({"conhost.exe", "openconsole.exe"})
INIT_TIMEOUT = 120.0
RESUME_TIMEOUT = 120.0


def _rt():
    mod = sys.modules.get("server.services.agy_runtime")
    if mod is None:
        mod = importlib.import_module("server.services.agy_runtime")
    return mod


class AgySessionWorker(_AgyWorkerTurnsMixin):
    """Long-lived JSON-RPC over stdio worker bound to one `(profile_id, session_id)`."""

    def __init__(
        self,
        *,
        profile_id: str,
        session_id: str,
        workspace: Path,
        executable: str,
        version: str | None,
        skip_permissions: bool = False,
        grants: RuntimeGrants | None = None,
        on_models: Callable[[list[dict[str, str]]], None] | None = None,
        on_commands: Callable[[list[dict[str, Any]]], None] | None = None,
        on_retire: Callable[["AgySessionWorker"], None] | None = None,
        on_async_wakeup: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None,
        on_async_disconnect: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None,
        on_approval_changed: Callable[["AgySessionWorker"], None] | None = None,
        on_watch_state_changed: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None,
        on_session_title: Callable[["AgySessionWorker", str], None] | None = None,
        on_session_mode: Callable[["AgySessionWorker", str], None] | None = None,
        on_session_context: Callable[["AgySessionWorker", int, int], None] | None = None,
    ):
        self.profile_id = profile_id
        self.session_id = session_id
        self.workspace = workspace
        self.executable = executable
        self.version = version
        self.skip_permissions = bool(skip_permissions)
        self._on_models = on_models
        self._on_commands = on_commands
        self._on_retire = on_retire
        self._on_async_wakeup = on_async_wakeup
        self._on_async_disconnect = on_async_disconnect
        self._on_approval_changed = on_approval_changed
        self._on_watch_state_changed = on_watch_state_changed
        self._on_session_title = on_session_title
        self._on_session_mode = on_session_mode
        self._on_session_context = on_session_context
        self.last_context: tuple[int, int] | None = None

        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._watch_lock = threading.Lock()
        self._next_id = 1
        self._pending_rpcs: dict[int, tuple[threading.Event, dict[str, Any], threading.Event | None]] = {}

        self.proc: subprocess.Popen | None = None
        self._process_group: child_job.ProcessGroupHandle | None = None
        self._baseline_child_pids: set[int] = set()
        self.temp_dir: Path | None = None
        self._lock_id: str = profile_id
        self._profile_lock_held = False
        self.acp_session_id: str | None = None
        self.init_result: dict[str, Any] = {}
        self.setup_result: dict[str, Any] = {}
        self.grants = grants if grants is not None else RuntimeGrants()
        self.approvals = ApprovalBroker()
        self.subagent_tracker = SubagentSessionTracker()
        self._policy_mode: str = "accept-edits"
        self._policy_permission_mode: str = "full-access" if self.skip_permissions else "auto-accept-edits"
        self._pre_plan_permission_mode: str | None = None
        self._policy_allowed_roots: list[Path] = [workspace]
        self.active_turn: _ActiveTurn | None = None
        self.add_dirs: tuple[str, ...] = ()
        self.last_used = time.monotonic()
        self._closed = False
        self._retired = False
        self._dirty = False
        self.resumed_fallback = False
        self._resume_fallback_reason: str | None = None
        self.loaded_orchestrator: tuple[str | None, str | None] | None = None
        self._abort_event = threading.Event()
        self._disconnected_event = threading.Event()
        self._exit_pending: threading.Event | None = None
        self._reader_thread: threading.Thread | None = None
        self._watch_state: Literal["none", "handoff_pending", "watching", "waking"] = "none"
        self._watch_buffer: list[dict[str, Any]] = []
        self._watch_context: dict[str, Any] | None = None
        self._watch_entered_at: float = 0.0
        self._last_watch_reported_state: str | None = None
        self._last_watch_reported_sig: Any = None
        self._watch_attach_event = threading.Event()

    def is_alive(self) -> bool:
        return (
            not self._closed
            and not self._disconnected_event.is_set()
            and self.proc is not None
            and self.proc.poll() is None
            and bool(self.acp_session_id)
        )

    def _list_worker_descendant_pids(self) -> list[int] | None:
        """Return live descendant PIDs of the ACP worker, or None when OS probing is unavailable."""
        with self._proc_lock:
            proc = self.proc
            group = self._process_group
        if proc is None:
            return None
        root_pid = getattr(proc, "pid", None)
        if not isinstance(root_pid, int) or root_pid <= 0:
            return None
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn):
            try:
                if poll_fn() is not None:
                    return []
            except Exception:
                pass
        if group is not None and group.has_job:
            member_pids = group.live_member_pids()
            if member_pids is not None:
                return [p for p in member_pids if p > 0 and p != root_pid]
        if not isinstance(proc, subprocess.Popen):
            return None
        try:
            import psutil

            children = psutil.Process(root_pid).children(recursive=True)
        except Exception as exc:
            if exc.__class__.__name__ == "NoSuchProcess":
                return []
            return None
        out: list[int] = []
        for child in children:
            c_pid = getattr(child, "pid", None)
            if isinstance(c_pid, int) and c_pid > 0 and c_pid != root_pid:
                out.append(c_pid)
        return out

    def _snapshot_baseline_children(self) -> None:
        pids = self._list_worker_descendant_pids()
        self._baseline_child_pids = set(pids) if pids else set()

    def _probe_live_command_children(self) -> bool | None:
        """Return True if the ACP worker has live non-baseline, non-console child processes.

        Returns False when OS inspection cleanly finds zero active command children,
        or None when OS inspection is unavailable (e.g. mocked test workers / access denied).
        """
        pids = self._list_worker_descendant_pids()
        if pids is None:
            return None
        baseline = self._baseline_child_pids
        candidates = [p for p in pids if p not in baseline]
        if not candidates:
            return False
        try:
            import psutil
        except Exception:
            return True
        zombie_status = getattr(psutil, "STATUS_ZOMBIE", "zombie")
        for pid in candidates:
            try:
                proc_info = psutil.Process(pid)
                if proc_info.status() == zombie_status:
                    continue
                name = str(proc_info.name() or "").strip().lower()
                if name in _CONSOLE_HELPER_PROCESS_NAMES:
                    continue
                return True
            except psutil.NoSuchProcess:
                continue
            except getattr(psutil, "ZombieProcess", Exception):
                continue
            except psutil.AccessDenied:
                return True
            except Exception:
                return True
        return False

    def is_background_watching(self) -> bool:
        with self._watch_lock:
            return self._watch_state in ("handoff_pending", "watching", "waking")

    def apply_live_policy(
        self,
        mode: str | None = None,
        permission_mode: str | None = None,
    ) -> dict[str, Any]:
        """Hot-update in-memory permission policy on a live worker when safe.

        Asymmetric security invariant:
        - Downgrading a `--dangerously-skip-permissions` worker (`skip_permissions=True`)
          to a restricted policy cannot be enforced in-process and must wait for process replacement.
        - Updating a restricted worker (`skip_permissions=False`) — including upgrading to
          `full-access` — is safe because every tool call already routes through GA-Hub's
          `evaluate_permission()`. Any queued non-question approvals now permitted by the new
          policy are auto-approved immediately to unblock stalled subagents.
        """
        eff_mode = mode if mode in ("plan", "accept-edits") else self._policy_mode
        eff_perm = default_permission_mode(eff_mode, permission_mode if permission_mode is not None else self._policy_permission_mode)
        if self.skip_permissions and eff_perm != "full-access":
            if self.protection_reason(refresh_disk=False) is None:
                self._dirty = True
            return {"applied": False, "requires_restart": True, "auto_approved": 0}

        self._policy_mode = eff_mode
        self._policy_permission_mode = eff_perm
        if eff_mode != "plan":
            self._pre_plan_permission_mode = eff_perm
        turn = self.active_turn
        if turn is not None:
            turn.mode = eff_mode
            turn.permission_mode = eff_perm
        with self._watch_lock:
            if isinstance(self._watch_context, dict):
                self._watch_context["mode"] = eff_mode
                self._watch_context["permission_mode"] = eff_perm

        eff_roots = list(turn.allowed_roots) if turn is not None else list(self._policy_allowed_roots)
        eff_workspace = turn.workspace if turn is not None else self.workspace

        def _now_allowed(item: Any) -> bool:
            raw_params = getattr(item, "raw_params", None)
            if isinstance(raw_params, dict):
                return evaluate_permission(
                    eff_mode,
                    eff_perm,
                    raw_params,
                    self.grants,
                    eff_workspace,
                    eff_roots[1:],
                ) == "allow"
            return eff_perm == "full-access"

        auto_approved = self.approvals.auto_approve_matching(_now_allowed)
        return {"applied": True, "requires_restart": False, "auto_approved": auto_approved}

    def protection_reason(self, *, refresh_disk: bool = False) -> str | None:
        """Unified guard predicate used by reaper, stop/restart, profile switch, orchestrator, GC, and login."""
        if self._closed or self._dirty:
            return None
        if self.active_turn is not None:
            return "active_turn"
        if self.approvals.has_pending():
            return "pending_approval"
        if self.is_background_watching():
            return "background_watching"
        summary = (
            self.subagent_tracker.snapshot(agy_profile.workspace_app_data_dir(), self.acp_session_id)
            if refresh_disk
            else self.subagent_tracker.cached_summary()
        )
        if summary.state == "blocked":
            return "subagent_blocked"
        if summary.state == "working":
            return "subagent_working"
        return None

    def arm_watch_wakeup(self) -> bool:
        """Phase-2 handoff completion: open wakeup dispatch only after caller finalized SQLite run status."""
        wake_cb: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None
        wake_ctx: dict[str, Any] | None = None
        with self._watch_lock:
            if self._watch_state != "handoff_pending":
                return self._watch_state in ("watching", "waking")
            if self._closed or self._dirty or self._abort_event.is_set() or self._disconnected_event.is_set():
                self._watch_state = "none"
                self._watch_buffer.clear()
                self._watch_context = None
                self._watch_attach_event.set()
                return False
            self._watch_state = "watching"
            if self._watch_buffer and self._on_async_wakeup is not None:
                wake_cb, wake_ctx = self._trigger_watch_wakeup_locked()
        if wake_cb is not None and wake_ctx is not None:
            threading.Thread(
                target=wake_cb,
                args=(self, wake_ctx),
                name="agy-async-wakeup",
                daemon=True,
            ).start()
        return True

    def cancel_watch_mode(self) -> None:
        with self._watch_lock:
            self._watch_state = "none"
            self._watch_buffer.clear()
            self._watch_context = None
            self._last_watch_reported_state = None
            self._last_watch_reported_sig = None
            self._watch_attach_event.set()

    def abort_watch_waking(self) -> None:
        with self._watch_lock:
            if self._watch_state == "waking":
                self._watch_state = "none"
                # Keep _watch_buffer intact when preempted by a concurrent submit() so
                # run_turn() can still replay any buffered frames; clear only when no turn is imminent.
                self._watch_context = None
                self._last_watch_reported_state = None
                self._last_watch_reported_sig = None
                self._watch_attach_event.set()

    def _trigger_watch_wakeup_locked(
        self,
    ) -> tuple[Callable[["AgySessionWorker", dict[str, Any]], None] | None, dict[str, Any] | None]:
        if self._watch_state == "watching" and self._on_async_wakeup is not None:
            self._watch_state = "waking"
            self._watch_attach_event.clear()
            return self._on_async_wakeup, dict(self._watch_context or {})
        return None, None

    def _send_frame(self, frame: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise AgyProfileError(503, "Agy ACP 进程未运行")
        line = json.dumps(frame, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError as exc:
                raise AgyProfileError(503, "Agy ACP 输入通道已断开") from exc

    def _wake_pending_rpcs(self, message: str) -> None:
        with self._rpc_lock:
            items = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for entry in items:
            ev, box = entry[0], entry[1]
            wake_ev = entry[2] if len(entry) > 2 else None
            box.setdefault("error", {"code": -32000, "message": message})
            ev.set()
            if wake_ev is not None:
                wake_ev.set()

    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = INIT_TIMEOUT,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if self._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            self._dirty = True
            raise AgyProfileError(499, "Agy 任务已取消")
        wake_ev = threading.Event()
        with self._rpc_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending_rpcs[req_id] = (ev, box, wake_ev)
        try:
            self._send_frame({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except BaseException:
            with self._rpc_lock:
                self._pending_rpcs.pop(req_id, None)
            raise
        deadline = time.monotonic() + timeout
        while not ev.is_set():
            if self._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                with self._rpc_lock:
                    self._pending_rpcs.pop(req_id, None)
                self._dirty = True
                raise AgyProfileError(499, "Agy 任务已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._rpc_lock:
                    self._pending_rpcs.pop(req_id, None)
                raise AgyProfileError(504, f"Agy ACP {method} 超时")
            step = min(remaining, 0.05 if cancel_event is not None else 0.2)
            ev.wait(step)
        if "error" in box:
            err = box["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else None
            if self._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                self._dirty = True
                raise AgyProfileError(499, "Agy 任务已取消")
            raise AgyProfileError(502, f"Agy ACP {method} 失败 ({code}): {msg}")
        return box.get("result") or {}

    def _reply(self, req_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> None:
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            frame["error"] = error
        else:
            frame["result"] = result
        try:
            self._send_frame(frame)
        except AgyProfileError:
            pass

    def _read_loop(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                if self._closed:
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if "id" in frame and "method" not in frame:
                    rid = frame["id"]
                    with self._rpc_lock:
                        entry = self._pending_rpcs.pop(rid, None)
                    if entry is not None:
                        ev, box = entry[0], entry[1]
                        wake_ev = entry[2] if len(entry) > 2 else None
                        if "error" in frame:
                            box["error"] = frame["error"]
                        else:
                            box["result"] = frame.get("result")
                        ev.set()
                        if wake_ev is not None:
                            wake_ev.set()
                    continue

                method = frame.get("method")
                params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                if "id" in frame:
                    # Dispatch incoming requests onto bounded executors split between
                    # fast I/O RPCs and blocking approvals so stdout never blocks and
                    # tool bursts never spawn unbounded OS threads.
                    if method == "session/request_permission":
                        # Evaluate fast allow/deny & enqueue UI approvals on the non-blocking I/O pool
                        # so saturated blocking approval slots never starve unrelated sessions or hide prompts.
                        _submit_rpc_task("session/request_permission:eval", self._dispatch_permission_request, frame["id"], params)
                    else:
                        _submit_rpc_task(method, self._handle_incoming_request, frame["id"], method, params)
                elif method == "session/update":
                    self._handle_session_update(params)
        except OSError:
            pass
        except Exception:
            log.exception("Unhandled error in Agy ACP read loop for session %s", self.session_id)
        finally:
            rc = None
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn):
                try:
                    rc = poll_fn()
                except Exception:
                    rc = None
            turn = self.active_turn
            _rt()._append_log(
                f"acp reader eof session={self.session_id} acp_sid={self.acp_session_id} "
                f"rc={rc} active_turn={turn is not None} abort={self._abort_event.is_set()} closed={self._closed}"
            )
            if not self._closed:
                self._dirty = True
            self._disconnected_event.set()
            with self._watch_lock:
                was_watching = self._watch_state in ("handoff_pending", "watching", "waking")
                disc_ctx = dict(self._watch_context or {}) if was_watching else None
                disc_cb = self._on_async_disconnect if was_watching else None
                self._watch_state = "none"
                self._watch_buffer.clear()
                self._watch_context = None
                self._last_watch_reported_state = None
                self._watch_attach_event.set()
            # Wake any pending RPC callers and approvals on unexpected exit.
            self._wake_pending_rpcs("Agy ACP 连接已关闭")
            self.approvals.cancel_all()
            if turn is not None:
                if self._abort_event.is_set():
                    turn.cancel_pending(force=True)
                else:
                    turn.wake_on_disconnect()
            elif was_watching and not self._closed:
                self._dirty = True
                if disc_cb is not None and disc_ctx is not None:
                    threading.Thread(
                        target=disc_cb,
                        args=(self, disc_ctx),
                        name="agy-async-disconnect",
                        daemon=True,
                    ).start()

    @staticmethod
    def _deliver_update_to_turn(turn: _ActiveTurn, update: dict[str, Any]) -> None:
        update_kind = update.get("sessionUpdate")
        if update_kind in PROMPT_ACTIVITY_UPDATES:
            turn.touch()
        lock = getattr(turn, "event_lock", None)
        if lock is not None:
            with lock:
                repaired = turn.read_repair.track_update(update)
                for evt in turn.normalizer.normalize(repaired):
                    try:
                        turn.on_event(evt)
                    except Exception:
                        log.debug("Failed to deliver ACP session update", exc_info=True)
        else:
            repaired = turn.read_repair.track_update(update)
            for evt in turn.normalizer.normalize(repaired):
                try:
                    turn.on_event(evt)
                except Exception:
                    log.debug("Failed to deliver ACP session update", exc_info=True)
        if update_kind == "usage_update" and getattr(turn.normalizer, "prompt_settled", False):
            wake_ev = getattr(turn, "wake_event", None)
            if wake_ev is not None:
                wake_ev.set()

    def _handle_session_update(self, params: dict[str, Any]) -> None:
        update = params.get("update")
        if not isinstance(update, dict):
            return
        # Command snapshots may arrive before, during, or between active turns.
        update_kind = update.get("sessionUpdate")
        if update_kind == "available_commands_update":
            cmds = update.get("availableCommands")
            if isinstance(cmds, list) and self._on_commands:
                self._on_commands(cmds)
        idle_title: str | None = None
        idle_mode: str | None = None
        idle_context: tuple[int, int] | None = None
        parsed_context: tuple[int, int] | None = None
        if update_kind == "usage_update":
            raw_used = update.get("used")
            raw_size = update.get("size")
            if (
                isinstance(raw_used, int)
                and not isinstance(raw_used, bool)
                and isinstance(raw_size, int)
                and not isinstance(raw_size, bool)
                and raw_used >= 0
                and raw_size > 0
            ):
                parsed_context = (raw_used, raw_size)
        mapped_mode = (
            map_acp_mode_to_hub_mode(update.get("currentModeId"))
            if update_kind == "current_mode_update"
            else None
        )
        wake_cb: Callable[["AgySessionWorker", dict[str, Any]], None] | None = None
        wake_ctx: dict[str, Any] | None = None
        with self._watch_lock:
            turn = self.active_turn
            if parsed_context is not None:
                if turn is None:
                    if parsed_context != self.last_context:
                        self.last_context = parsed_context
                        idle_context = parsed_context
                else:
                    self.last_context = parsed_context
            if mapped_mode is not None:
                prev_mode = self._policy_mode
                prev_perm = self._policy_permission_mode
                self._policy_mode = mapped_mode
                if mapped_mode == "plan":
                    if prev_mode != "plan" and prev_perm != "approval-required":
                        self._pre_plan_permission_mode = prev_perm
                    new_perm = "approval-required"
                    self._policy_permission_mode = new_perm
                    if self.skip_permissions and self._watch_state == "none":
                        # A --dangerously-skip-permissions worker cannot intercept tool approvals;
                        # mark dirty when not actively background-watching so protection isn't dropped mid-watch.
                        self._dirty = True
                elif prev_mode == "plan":
                    restored = self._pre_plan_permission_mode
                    if restored not in ("auto-accept-edits", "approval-required", "full-access"):
                        restored = "full-access" if self.skip_permissions else "auto-accept-edits"
                    self._policy_permission_mode = restored
                if turn is not None:
                    turn.mode = mapped_mode
                    turn.permission_mode = self._policy_permission_mode
            if turn is None:
                if update_kind == "session_info_update":
                    raw_title = update.get("title")
                    if isinstance(raw_title, str):
                        cleaned = " ".join(raw_title.split()).strip()
                        if cleaned:
                            idle_title = cleaned[:120]
                elif mapped_mode is not None:
                    idle_mode = mapped_mode
                if self._watch_state in ("handoff_pending", "watching", "waking") and update_kind in PROMPT_ACTIVITY_UPDATES:
                    if len(self._watch_buffer) >= _MAX_WATCH_BUFFER_FRAMES:
                        self._watch_buffer.pop(0)
                    self._watch_buffer.append(dict(update))
                    if self._watch_state == "watching":
                        wake_cb, wake_ctx = self._trigger_watch_wakeup_locked()
                elif idle_title is None and idle_mode is None and idle_context is None:
                    return
        if turn is not None:
            self._deliver_update_to_turn(turn, update)
        elif idle_title is not None:
            cb = self._on_session_title
            if cb is not None:
                try:
                    cb(self, idle_title)
                except Exception:
                    log.debug("Failed notifying session title update for session %s", self.session_id, exc_info=True)
        elif idle_mode is not None:
            cb_mode = self._on_session_mode
            if cb_mode is not None:
                try:
                    cb_mode(self, idle_mode)
                except Exception:
                    log.debug("Failed notifying session mode update for session %s", self.session_id, exc_info=True)
        elif idle_context is not None:
            cb_ctx = self._on_session_context
            if cb_ctx is not None:
                try:
                    cb_ctx(self, idle_context[0], idle_context[1])
                except Exception:
                    log.debug("Failed notifying session context update for session %s", self.session_id, exc_info=True)
        elif wake_cb is not None and wake_ctx is not None:
            threading.Thread(
                target=wake_cb,
                args=(self, wake_ctx),
                name="agy-async-wakeup",
                daemon=True,
            ).start()

    def _notify_approval_changed(self) -> None:
        cb = self._on_approval_changed
        if cb is not None:
            try:
                cb(self)
            except Exception:
                log.debug("Failed notifying approval queue change for session %s", self.session_id, exc_info=True)

    def _handle_incoming_request(self, req_id: Any, method: Any, params: dict[str, Any]) -> None:
        turn = self.active_turn
        if method == "fs/read_text_file":
            if turn is not None:
                turn.begin_incoming_request()
            try:
                roots = turn.allowed_roots if turn else list(self._policy_allowed_roots)
                res, err = handle_read_text_file(params, roots)
                target_path = str(params.get("path") or "")
                if turn is not None and target_path:
                    lock = getattr(turn, "event_lock", None)
                    if lock is not None:
                        with lock:
                            completed_tid = turn.read_repair.attempted(target_path, err is None)
                            if completed_tid:
                                for evt in turn.normalizer.normalize({
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": completed_tid,
                                    "status": "completed",
                                }):
                                    turn.on_event(evt)
                    else:
                        completed_tid = turn.read_repair.attempted(target_path, err is None)
                        if completed_tid:
                            for evt in turn.normalizer.normalize({
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": completed_tid,
                                "status": "completed",
                            }):
                                turn.on_event(evt)
                self._reply(req_id, result=res, error=err)
            finally:
                if turn is not None:
                    turn.end_incoming_request()
            return

        if method == "session/request_permission":
            self._handle_permission_request(req_id, params, async_wait=False)
            return

        self._reply(req_id, error={"code": -32601, "message": f"Method not implemented: {method}"})

    def _dispatch_permission_request(self, req_id: Any, params: dict[str, Any]) -> None:
        self._handle_permission_request(req_id, params, async_wait=True)

    def _handle_permission_request(
        self,
        req_id: Any,
        params: dict[str, Any],
        *,
        async_wait: bool,
    ) -> None:
        turn = self.active_turn
        if self._closed or self._abort_event.is_set():
            return
        if turn is not None and turn.cancelled:
            self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
            return

        eff_mode = turn.mode if turn is not None else self._policy_mode
        eff_perm = turn.permission_mode if turn is not None else self._policy_permission_mode
        eff_roots = list(turn.allowed_roots) if turn is not None else list(self._policy_allowed_roots)
        eff_workspace = turn.workspace if turn is not None else self.workspace

        if turn is not None:
            turn.begin_incoming_request()
        handed_off = False
        try:
            disposition = evaluate_permission(
                eff_mode,
                eff_perm,
                params,
                self.grants,
                eff_workspace,
                eff_roots[1:],
            )
            prompt_info = extract_permission_prompt(
                params,
                make_pre_edit_reader(eff_workspace),
                app_data_dir=agy_profile.workspace_app_data_dir(),
                root_session_id=self.acp_session_id,
                workspace=eff_workspace,
            )
            option_map = prompt_info["option_map"]

            if disposition == "allow":
                allow_oid = option_map.get("allow") or option_map.get("allow_always")
                if allow_oid:
                    self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": allow_oid}})
                    return
            if disposition == "deny":
                if turn is not None:
                    turn.had_denied_approval = True
                if prompt_info.get("prompt_type") == "question":
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                    return
                allow_oids = {
                    oid
                    for oid in (option_map.get("allow"), option_map.get("allow_always"))
                    if oid
                }
                default_oid = prompt_info.get("default_option")
                reject_oid = (
                    option_map.get("reject")
                    or option_map.get("reject_always")
                    or (default_oid if default_oid and default_oid not in allow_oids else None)
                )
                log.warning(
                    "Agy ACP auto-denied catastrophic request session=%s kind=%s title=%s command=%s",
                    self.acp_session_id or "",
                    prompt_info.get("tool_kind"),
                    prompt_info.get("title"),
                    str(prompt_info.get("command") or "")[:200],
                )
                if reject_oid:
                    self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": reject_oid}})
                else:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return

            # Concurrent FIFO queue on worker: supports parallel subagents & background watch without overwrite.
            pending = self.approvals.enqueue(prompt_info, raw_params=params)
            view = pending.public_view()
            queue_views = self.approvals.list_views()
            active_turn = self.active_turn
            if active_turn is not None and not active_turn.cancelled:
                active_turn.touch()
                active_turn.on_event({"seq": 0, "type": "approval.requested", "approval": view})
                active_turn.on_event({"seq": 0, "type": "approval.queue_updated", "approvals": queue_views})
            self._notify_approval_changed()

            if async_wait:
                handed_off = True
                try:
                    _get_rpc_executor("session/request_permission").submit(
                        self._await_and_reply_permission,
                        req_id,
                        pending,
                        prompt_info,
                        turn,
                    )
                except RuntimeError:
                    handed_off = False
                    self.approvals.remove(pending.id)
                    self._notify_approval_changed()
                return

            handed_off = True
            self._await_and_reply_permission(req_id, pending, prompt_info, turn)
        except Exception:
            log.exception("Unhandled error handling session/request_permission for session %s", self.session_id)
            if not self._closed:
                try:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                except Exception:
                    pass
        finally:
            if turn is not None and not handed_off:
                turn.end_incoming_request()

    def _await_and_reply_permission(
        self,
        req_id: Any,
        pending: Any,
        prompt_info: dict[str, Any],
        turn: _ActiveTurn | None,
    ) -> None:
        option_map = prompt_info["option_map"]
        try:
            timed_out = False
            try:
                timed_out = not pending.event.wait(_rt().APPROVAL_TIMEOUT)
            finally:
                self.approvals.remove(pending.id)
                active_turn = self.active_turn
                if active_turn is not None:
                    active_turn.touch()
                    if not active_turn.cancelled:
                        active_turn.on_event({
                            "seq": 0,
                            "type": "approval.queue_updated",
                            "approvals": self.approvals.list_views(),
                        })
                self._notify_approval_changed()

            active_turn = self.active_turn
            if pending.decision == "cancel" or self._closed or self._abort_event.is_set() or (active_turn is not None and active_turn.cancelled):
                if active_turn is not None and pending.decision == "cancel":
                    active_turn.had_denied_approval = True
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return

            if timed_out and pending.decision is None and not pending.option_id:
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                    active_turn.had_timed_out_approval = True
                is_question = prompt_info.get("prompt_type") == "question"
                title = str(prompt_info.get("title") or "").strip()
                wait_label = _format_elapsed_cn(int(round(_rt().APPROVAL_TIMEOUT)))
                subject = "问题回答" if is_question else "审批"
                suffix = f"（{title}）" if title else ""
                notice_msg = f"{subject}等待超过 {wait_label} 未响应，已自动取消该操作{suffix}"
                reject_oid: str | None = None
                if not is_question:
                    allow_oids = {
                        oid
                        for oid in (option_map.get("allow"), option_map.get("allow_always"))
                        if oid
                    }
                    default_oid = prompt_info.get("default_option")
                    reject_oid = (
                        option_map.get("reject")
                        or option_map.get("reject_always")
                        or (default_oid if default_oid and default_oid not in allow_oids else None)
                    )
                _rt()._append_log(
                    f"approval timeout ({_rt().APPROVAL_TIMEOUT:.0f}s) auto-{'rejected' if reject_oid else 'cancelled'} "
                    f"for session {self.session_id}: {title or pending.id}"
                )
                if active_turn is not None and not active_turn.cancelled:
                    with active_turn.event_lock:
                        evt = active_turn.normalizer.emit_notice("runtime_notice", notice_msg)
                        active_turn.on_event(evt)
                if not self._closed:
                    if reject_oid:
                        # Reject only this timed-out tool call instead of sending ACP outcome="cancelled",
                        # which aborts the entire prompt turn and drops any completed background work.
                        self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": reject_oid}})
                    else:
                        self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return

            allow_oids = {
                oid
                for oid in (option_map.get("allow"), option_map.get("allow_always"))
                if oid
            }
            default_oid = prompt_info.get("default_option")
            safe_default_reject = default_oid if default_oid and default_oid not in allow_oids else None

            chosen_oid: str | None = None
            if pending.option_id and pending.option_id in option_map:
                chosen_oid = option_map[pending.option_id]
            elif prompt_info.get("prompt_type") == "question":
                # Interactive questions without a valid chosen option must always cancel rather than
                # accidentally selecting the last option.
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return
            elif pending.decision == "allow_always":
                chosen_oid = option_map.get("allow_always") or option_map.get("allow")
                if chosen_oid:
                    granted_kind = str(prompt_info.get("tool_kind") or "other")
                    self.grants.record(granted_kind)
                    if pending.persist:
                        rule = prompt_info.get("persistable_rule")
                        if isinstance(rule, str) and rule.strip():
                            try:
                                agy_profile.append_workspace_permission_allow(rule)
                            except Exception:
                                log.warning(
                                    "Failed persisting workspace permission rule %r for session %s",
                                    rule,
                                    self.session_id,
                                    exc_info=True,
                                )
                    # Unblock any other queued approvals already permitted by the newly recorded grant.
                    eff_m = active_turn.mode if active_turn is not None else self._policy_mode
                    eff_p = active_turn.permission_mode if active_turn is not None else self._policy_permission_mode
                    eff_r = list(active_turn.allowed_roots) if active_turn is not None else list(self._policy_allowed_roots)
                    eff_ws = active_turn.workspace if active_turn is not None else self.workspace

                    def _matches_new_grant(item: Any) -> bool:
                        raw_p = getattr(item, "raw_params", None)
                        if isinstance(raw_p, dict):
                            return evaluate_permission(eff_m, eff_p, raw_p, self.grants, eff_ws, eff_r[1:]) == "allow"
                        return False

                    self.approvals.auto_approve_matching(_matches_new_grant)
            elif pending.decision == "allow":
                chosen_oid = option_map.get("allow") or option_map.get("allow_always")
            elif pending.decision in ("reject", "reject_always", "deny"):
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                if pending.decision == "reject_always":
                    chosen_oid = option_map.get("reject_always") or option_map.get("reject") or safe_default_reject
                else:
                    chosen_oid = option_map.get("reject") or option_map.get("reject_always") or safe_default_reject
                if not chosen_oid:
                    if not self._closed:
                        self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                    return
            elif pending.decision is None and not pending.option_id:
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return
            if not chosen_oid:
                chosen_oid = safe_default_reject
            if not chosen_oid:
                if active_turn is not None:
                    active_turn.had_denied_approval = True
                if not self._closed:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                return
            if active_turn is not None and (
                pending.decision in ("reject", "reject_always", "deny")
                or (
                    chosen_oid in (option_map.get("reject"), option_map.get("reject_always"), "reject")
                    and chosen_oid not in allow_oids
                )
            ):
                active_turn.had_denied_approval = True

            self._reply(req_id, result={"outcome": {"outcome": "selected", "optionId": chosen_oid}})
        except Exception:
            log.exception("Unhandled error handling session/request_permission for session %s", self.session_id)
            if not self._closed:
                try:
                    self._reply(req_id, result={"outcome": {"outcome": "cancelled"}})
                except Exception:
                    pass
        finally:
            if turn is not None:
                turn.end_incoming_request()

    def ensure_started(self, *, resume_conversation: str | None, add_dirs: tuple[str, ...]) -> str:
        """Start (or reuse) the persistent ACP process and return the native sessionId."""
        with self._lock:
            if self._abort_event.is_set():
                self._dirty = True
                raise AgyProfileError(499, "Agy 任务已取消")
            if self._retired or self.exit_pending() or self._closed:
                raise AgyProfileError(409, "Agy 正在关闭旧会话，请稍后重试")
            if self.is_alive() and set(add_dirs).issubset(set(self.add_dirs)):
                self.last_used = time.monotonic()
                assert self.acp_session_id is not None
                return self.acp_session_id
            if self.proc is not None:
                self._teardown_locked()
                if self.exit_pending():
                    raise AgyProfileError(409, "Agy 正在关闭旧会话，请稍后重试")

            self.resumed_fallback = False
            self._resume_fallback_reason = None
            agy_profile.claim_workspace_lock()
            self._lock_id = agy_profile.WORKSPACE_LOCK_ID
            self._profile_lock_held = True
            try:
                agy_profile.prepare_workspace(self.profile_id)
                agy_profile.ensure_workspace_trusted_dir(self.workspace)
                if self._abort_event.is_set():
                    self._dirty = True
                    raise AgyProfileError(499, "Agy 任务已取消")
                try:
                    orch = agy_profile.get_orchestrator_settings(self.profile_id)
                    self.loaded_orchestrator = (orch.get("planner"), orch.get("executor"))
                except AgyProfileError:
                    self.loaded_orchestrator = (None, None)
                self.temp_dir = agy_profile.make_runtime_temp_dir(agy_profile.WORKSPACE_LOCK_ID)
                agy_profile.register_runtime_temp_dir(self.temp_dir)
                self.add_dirs = tuple(dict.fromkeys(add_dirs))
                agy_profile.require_agy_proxy()
                cmd = agy_profile.acp_spawn_command(
                    self.executable,
                    self.profile_id,
                    add_dirs=self.add_dirs,
                    sandbox=False,
                    skip_permissions=self.skip_permissions,
                )
                env = agy_profile.clean_agy_env(self.profile_id, temp_dir=self.temp_dir)
                _rt()._append_log(
                    f"spawn acp profile={self.profile_id} session={self.session_id} "
                    f"skip_permissions={self.skip_permissions} cwd={self.workspace}"
                )

                try:
                    proc = child_job.spawn(
                        cmd,
                        kind="agy-acp",
                        marker=self.executable,
                        cwd=str(self.workspace),
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        **hidden_process_kwargs(),
                    )
                    group = child_job.create_process_group(proc)
                    with self._proc_lock:
                        self.proc = proc
                        self._process_group = group
                except OSError as exc:
                    if self.temp_dir:
                        agy_profile.retire_runtime_temp_dir(self.temp_dir)
                        self.temp_dir = None
                    raise AgyProfileError(503, f"无法启动 agy acp 进程: {exc}") from exc

                self._closed = False
                self._disconnected_event.clear()
                stderr_stream = getattr(proc, "stderr", None)
                if stderr_stream is not None:
                    threading.Thread(
                        target=_drain_stderr_pipe,
                        args=(stderr_stream, self.session_id),
                        daemon=True,
                        name=f"agy-stderr-{self.session_id[:8]}",
                    ).start()
                self._reader_thread = threading.Thread(target=self._read_loop, args=(self.proc,), daemon=True)
                self._reader_thread.start()

                self.init_result = self._rpc(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                        "clientInfo": client_info_for_version(self.version),
                    },
                    timeout=INIT_TIMEOUT,
                )
                try:
                    self._rpc("authenticate", {"methodId": "oauth-personal"}, timeout=60.0)
                except AgyProfileError as exc:
                    if exc.status == 499 or self._abort_event.is_set():
                        raise
                    msg = str(exc)
                    if "-32000" in msg or "-32603" in msg or is_auth_error_text(msg):
                        raise AgyProfileError(409, "Agy 账号未登录或凭据已失效，请先完成登录。") from exc
                    # Older builds or already-authenticated setups may return non-fatal auth notices.
                    _rt()._append_log(f"authenticate note: {msg}")

                base_session: dict[str, Any] = {
                    "cwd": str(self.workspace),
                    "mcpServers": [],
                }
                if self.add_dirs:
                    base_session["additionalDirectories"] = list(self.add_dirs)

                started: dict[str, Any] | None = None
                if resume_conversation:
                    try:
                        started = self._rpc(
                            "session/resume",
                            {**base_session, "sessionId": resume_conversation},
                            timeout=RESUME_TIMEOUT,
                        )
                        if not isinstance(started.get("sessionId"), str) or not started["sessionId"]:
                            started = {"sessionId": resume_conversation, **started}
                    except AgyProfileError as exc:
                        if exc.status == 499 or self._abort_event.is_set():
                            raise
                        caps = self.init_result.get("agentCapabilities") if isinstance(self.init_result, dict) else None
                        if isinstance(caps, dict) and caps.get("loadSession") is True:
                            try:
                                started = self._rpc(
                                    "session/load",
                                    {**base_session, "sessionId": resume_conversation},
                                    timeout=RESUME_TIMEOUT,
                                )
                                if not isinstance(started.get("sessionId"), str) or not started["sessionId"]:
                                    started = {"sessionId": resume_conversation, **started}
                                _rt()._append_log(f"session/resume recovered via session/load ({resume_conversation})")
                            except AgyProfileError as load_exc:
                                if load_exc.status == 499 or self._abort_event.is_set():
                                    raise
                                started = None
                                self.resumed_fallback = True
                                self._resume_fallback_reason = str(exc)
                                _rt()._append_log(f"session/resume+load fallback to session/new ({resume_conversation}): {exc}; load={load_exc}")
                        else:
                            self.resumed_fallback = True
                            self._resume_fallback_reason = str(exc)
                            _rt()._append_log(f"session/resume fallback to session/new ({resume_conversation}): {exc}")
                            started = None

                if started is None:
                    started = self._rpc("session/new", base_session, timeout=60.0)

                sid = started.get("sessionId")
                if not isinstance(sid, str) or not sid:
                    raise AgyProfileError(502, "Agy ACP 未返回有效的 sessionId")
                self.acp_session_id = sid
                self.setup_result = started
                self._snapshot_baseline_children()
                _sync_profile_tier_from_setup(self.profile_id, started)
                models = extract_enriched_model_catalog_from_setup(started)
                if models and self._on_models:
                    self._on_models(models)
                self.last_used = time.monotonic()
                return sid
            except BaseException:
                self._teardown_locked(force=self._abort_event.is_set())
                raise


    def _retire(self, *, force: bool = True) -> None:
        _rt()._append_log(
            f"retire acp worker session={self.session_id} acp_sid={self.acp_session_id} "
            f"force={force} dirty={self._dirty}"
        )
        if self._on_retire is not None:
            self._on_retire(self)
        else:
            self.close(force=force)

    def _dispatch_prompt(
        self,
        turn: _ActiveTurn,
        acp_sid: str,
        blocks: list[dict[str, Any]],
    ) -> tuple[int, threading.Event, dict[str, Any]]:
        with self._rpc_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending_rpcs[req_id] = (ev, box, turn.wake_event)

        with turn.prompt_lock:
            prev = (
                (turn.current_prompt_req_id, turn.current_prompt_event, turn.current_prompt_box)
                if turn.current_prompt_req_id is not None and turn.current_prompt_event is not None
                else None
            )
            if prev is not None:
                turn.superseded_prompts.append(prev)
            prev_seq = turn.prompt_seq
            prev_settled = turn.normalizer.prompt_settled
            prev_reply_open = turn.normalizer.reply_open
            turn.prompt_seq += 1
            turn.current_prompt_req_id = req_id
            turn.current_prompt_event = ev
            turn.current_prompt_box = box
            turn.normalizer.prompt_settled = False
            turn.normalizer.reply_open = False

        turn.prompt_dispatching.set()
        with turn.event_lock:
            turn.normalizer.mark_llm_wait_start()
        try:
            self._send_frame({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/prompt",
                "params": {"sessionId": acp_sid, "prompt": blocks},
            })
        except BaseException:
            turn.prompt_dispatching.clear()
            with turn.event_lock:
                turn.normalizer.clear_llm_wait()
            with self._rpc_lock:
                self._pending_rpcs.pop(req_id, None)
            with turn.prompt_lock:
                if turn.current_prompt_req_id == req_id:
                    if prev is not None:
                        if turn.superseded_prompts and turn.superseded_prompts[-1][0] == prev[0]:
                            turn.superseded_prompts.pop()
                        turn.current_prompt_req_id, turn.current_prompt_event, turn.current_prompt_box = prev
                    else:
                        turn.current_prompt_req_id = None
                        turn.current_prompt_event = None
                        turn.current_prompt_box = {}
                    turn.prompt_seq = prev_seq
                    turn.normalizer.prompt_settled = prev_settled
                    turn.normalizer.reply_open = prev_reply_open
            raise

        turn.prompt_queued.set()
        turn.prompt_dispatching.clear()
        turn.touch()
        return req_id, ev, box

    def steer_turn(
        self,
        *,
        prompt_text: str,
        staged_paths: list[Path],
        attachments: list[dict[str, Any]],
        allowed_roots: list[Path],
    ) -> dict[str, Any]:
        """Steer the active ACP turn via a new `session/prompt` (`agy >= 1.5.0`)."""
        if self._closed or self._abort_event.is_set() or not self.is_alive() or not self.acp_session_id:
            raise AgyProfileError(409, "当前会话进程未运行，请重试或重连会话。")
        turn = self.active_turn
        if turn is None or turn.cancelled or not turn.prompt_queued.is_set():
            raise AgyProfileError(409, "当前任务尚未就绪或已结束，请直接发送新消息。")

        init_info = self.init_result.get("agentInfo") if isinstance(self.init_result, dict) else None
        probe_init = (
            self.init_result
            if isinstance(init_info, dict) and isinstance(init_info.get("version"), str) and init_info.get("version")
            else {"agentInfo": {"version": self.version}}
        )
        if not supports_prompt_steering(probe_init):
            raise AgyProfileError(409, "当前 agy 版本不支持运行中插话纠偏，请加入排队等待本轮结束。")

        with turn._perm_lock:
            for root in allowed_roots:
                if root not in turn.allowed_roots:
                    turn.allowed_roots.append(root)

        caps = self.init_result.get("agentCapabilities") if isinstance(self.init_result, dict) else {}
        prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else {}
        blocks = build_prompt_blocks(prompt_text, staged_paths, attachments, prompt_caps)

        lock = getattr(turn, "event_lock", None)
        if lock is not None:
            with lock:
                for evt in turn.normalizer.emit_steer(prompt_text):
                    turn.on_event(evt)
        else:
            for evt in turn.normalizer.emit_steer(prompt_text):
                turn.on_event(evt)

        if not (prompt_text or "").strip().lower().startswith("/compact"):
            turn.is_compact_prompt = False

        self._dispatch_prompt(turn, self.acp_session_id, blocks)
        return {"steered": True, "prompt_seq": turn.prompt_seq}

    def _switch_model_rpc(
        self,
        acp_sid: str,
        model_id: str,
        config_option_id: str | None,
        turn: _ActiveTurn,
    ) -> None:
        if config_option_id:
            res = self._rpc(
                "session/set_config_option",
                {"sessionId": acp_sid, "configId": config_option_id, "value": model_id},
                timeout=20.0,
                cancel_event=turn.cancel_event,
            )
            if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
                self.setup_result = {**self.setup_result, "configOptions": res["configOptions"]}
                with turn.event_lock:
                    turn.normalizer.config_options = res["configOptions"]
        else:
            res = self._rpc(
                "session/set_model",
                {"sessionId": acp_sid, "modelId": model_id},
                timeout=20.0,
                cancel_event=turn.cancel_event,
            )
            if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
                self.setup_result = {**self.setup_result, "configOptions": res["configOptions"]}
                with turn.event_lock:
                    turn.normalizer.config_options = res["configOptions"]

    def _apply_model_and_effort(
        self,
        turn: _ActiveTurn,
        acp_sid: str,
        model: str,
        effort: str,
        allow_auto_fallback: bool | None,
        notices: list[str],
    ) -> tuple[str | None, dict[str, Any] | None]:
        cfg = agy_models.load_models_config()
        defs = cfg.get("defaults") or {}
        auto_fb = bool(defs.get("allow_auto_fallback", True)) if allow_auto_fallback is None else bool(allow_auto_fallback)
        default_model = str(defs.get("model") or agy_models.DEFAULT_MODEL_ID)
        aliases = cfg.get("aliases") or {}

        try:
            plan = resolve_model_target(
                self.setup_result,
                model,
                effort,
                default_model=default_model,
                aliases=aliases,
                allow_auto_fallback=auto_fb,
            )
        except AgyModelSelectionError as exc:
            _rt()._append_log(f"model selection rejected ({model}): {exc}")
            with turn.event_lock:
                for evt in turn.normalizer.finish_turn():
                    turn.on_event(evt)
            return None, {
                "status": "rejected",
                "conversation_id": acp_sid,
                "answer": None,
                "progress_messages": [],
                "error": str(exc),
                "effective_model": model,
                "fallback_notice": None,
                "usage": {},
            }

        target_model = str(plan["target_model"])
        resolved_effort = str(plan["resolved_effort"])
        use_cfg_id: str | None = plan["use_config_option_id"]
        if plan["alias_from"]:
            msg = f"模型「{plan['alias_from']}」已按本地映射切换为「{target_model}」"
            notices.append(msg)
            evt = turn.normalizer.emit_notice("runtime_notice", msg)
            with turn.event_lock:
                turn.on_event(evt)
        if plan["fallback_reason"]:
            msg = f"{plan['fallback_reason']}，已自动回退至「{target_model}」执行"
            notices.append(msg)
            _rt()._append_log(f"model auto-fallback: {model} -> {target_model} ({plan['fallback_reason']})")
            evt = turn.normalizer.emit_notice("runtime_notice", msg)
            with turn.event_lock:
                turn.on_event(evt)

        if turn.cancelled or self._abort_event.is_set():
            return None, {
                "status": "cancelled",
                "conversation_id": acp_sid,
                "answer": None,
                "progress_messages": [],
                "effective_model": target_model,
                "fallback_notice": "；".join(notices) if notices else None,
                "usage": {},
            }

        effective_model = target_model
        try:
            self._switch_model_rpc(acp_sid, target_model, use_cfg_id, turn)
        except AgyProfileError as exc:
            if exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                self._dirty = True
                return None, {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": effective_model,
                    "fallback_notice": "；".join(notices) if notices else None,
                    "usage": {},
                }
            switched_fb = False
            model_opt = find_model_config_option(turn.normalizer.config_options or self.setup_result.get("configOptions"))
            if use_cfg_id is None and isinstance(model_opt, dict) and isinstance(model_opt.get("id"), str):
                try:
                    self._switch_model_rpc(acp_sid, target_model, str(model_opt["id"]), turn)
                    switched_fb = True
                except AgyProfileError as cfg_exc:
                    if cfg_exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                        self._dirty = True
                        return None, {
                            "status": "cancelled",
                            "conversation_id": acp_sid,
                            "answer": None,
                            "progress_messages": [],
                            "effective_model": effective_model,
                            "fallback_notice": "；".join(notices) if notices else None,
                            "usage": {},
                        }
            if auto_fb and not switched_fb:
                for fb in plan["fallback_candidates"]:
                    if turn.cancelled or self._abort_event.is_set():
                        break
                    try:
                        self._switch_model_rpc(acp_sid, fb, use_cfg_id, turn)
                    except AgyProfileError as fb_exc:
                        if fb_exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                            self._dirty = True
                            return None, {
                                "status": "cancelled",
                                "conversation_id": acp_sid,
                                "answer": None,
                                "progress_messages": [],
                                "effective_model": fb,
                                "fallback_notice": "；".join(notices) if notices else None,
                                "usage": {},
                            }
                        continue
                    effective_model = fb
                    switched_fb = True
                    msg = f"模型「{target_model}」切换失败，已自动回退至「{fb}」执行（{exc}）"
                    notices.append(msg)
                    _rt()._append_log(f"session/set_model fallback {target_model} -> {fb}: {exc}")
                    evt = turn.normalizer.emit_notice("runtime_notice", msg)
                    with turn.event_lock:
                        turn.on_event(evt)
                    break
            if not switched_fb:
                _rt()._append_log(f"session/set_model({target_model}) rejected: {exc}")
                with turn.event_lock:
                    for evt in turn.normalizer.finish_turn():
                        turn.on_event(evt)
                return None, {
                    "status": "rejected",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "error": f"当前账号拒绝使用模型「{model}」：{exc}。请切换其他可用模型后重试。",
                    "effective_model": model,
                    "fallback_notice": None,
                    "usage": {},
                }

        live_config = turn.normalizer.config_options or self.setup_result.get("configOptions")
        effort_call, effort_notice = select_effort_call_for_config(live_config, effective_model, resolved_effort)
        effective_effort = resolved_effort
        if effort_notice:
            notices.append(effort_notice)
            _rt()._append_log(effort_notice)
            evt = turn.normalizer.emit_notice("runtime_notice", effort_notice)
            with turn.event_lock:
                turn.on_event(evt)
        if effort_call is not None:
            if turn.cancelled or self._abort_event.is_set():
                return None, {
                    "status": "cancelled",
                    "conversation_id": acp_sid,
                    "answer": None,
                    "progress_messages": [],
                    "effective_model": effective_model,
                    "fallback_notice": "；".join(notices) if notices else None,
                    "usage": {},
                }
            rpc_method, rpc_params = effort_call
            try:
                self._rpc(
                    rpc_method,
                    {"sessionId": acp_sid, **rpc_params},
                    timeout=20.0,
                    cancel_event=turn.cancel_event,
                )
                if isinstance(rpc_params.get("value"), str) and rpc_params["value"].strip():
                    effective_effort = rpc_params["value"].strip().lower()
            except AgyProfileError as exc:
                if exc.status == 499 or turn.cancelled or self._abort_event.is_set():
                    self._dirty = True
                    return None, {
                        "status": "cancelled",
                        "conversation_id": acp_sid,
                        "answer": None,
                        "progress_messages": [],
                        "effective_model": effective_model,
                        "fallback_notice": "；".join(notices) if notices else None,
                        "usage": {},
                    }
                msg = f"模型「{effective_model}」不支持思考档位「{resolved_effort}」，已沿用模型默认档位（{exc}）"
                notices.append(msg)
                _rt()._append_log(f"{rpc_method} skipped: {exc}")
                evt = turn.normalizer.emit_notice("runtime_notice", msg)
                with turn.event_lock:
                    turn.on_event(evt)
        turn.effective_effort = effective_effort
        return effective_model, None

    def _maybe_backfill_disk_answer(
        self,
        turn: _ActiveTurn,
        disk_tracker: DiskTaskActivityTracker,
        acp_sid: str,
        *,
        is_compact: bool = False,
    ) -> bool:
        """Backfill the final terminal PLANNER_RESPONSE from disk when ACP stopped streaming updates (e.g. post-subagent wake)."""
        if is_compact:
            return False
        try:
            disk_tracker.poll()
            disk_reply = disk_tracker.read_terminal_reply()
        except Exception:
            log.debug("Failed polling disk terminal reply for session %s", self.session_id, exc_info=True)
            return False
        if not isinstance(disk_reply, str) or not disk_reply.strip():
            return False
        with turn.event_lock:
            mem_ans = turn.normalizer.final_answer.strip()
            should_backfill = (not mem_ans) or (
                disk_tracker.terminal_reply_after_wake and disk_reply.strip() != mem_ans
            )
            if not should_backfill:
                return False
            backfill_events = turn.normalizer.backfill_disk_final_answer(disk_reply)
            for evt in backfill_events:
                turn.on_event(evt)
        if backfill_events:
            _rt()._append_log(
                f"backfilled final answer from disk session={self.session_id} acp_sid={acp_sid} "
                f"after_wake={disk_tracker.terminal_reply_after_wake} chars={len(disk_reply)}"
            )
            return True
        return False


    def force_abort(self, reason: str = "Agy 任务已强制终止") -> None:
        """Immediately abort active RPCs, approvals, and child processes without waiting on `_lock`."""
        self._closed = True
        self._retired = True
        self._dirty = True
        self._abort_event.set()
        self.cancel_watch_mode()
        self.approvals.cancel_all()
        turn = self.active_turn
        if turn is not None:
            turn.cancel_pending(force=True)
        self._wake_pending_rpcs(reason)
        with self._proc_lock:
            proc = self.proc
            group = self._process_group
            self._process_group = None
        if group is not None:
            group.terminate(getattr(proc, "pid", None))
        elif proc is not None and proc.poll() is None:
            child_job.terminate_tree(getattr(proc, "pid", None))

    def cancel_turn(self, *, force: bool = False) -> None:
        if force:
            self.force_abort("Agy 任务已强制终止")
            return
        turn = self.active_turn
        if turn is None:
            self.force_abort("Agy 启动阶段已取消")
            return
        turn.cancel_pending(force=False)
        if not turn.prompt_queued.is_set() and turn.prompt_dispatching.is_set() and self.is_alive():
            wait_deadline = time.monotonic() + 2.0
            while (
                turn.prompt_dispatching.is_set()
                and not turn.prompt_queued.is_set()
                and not turn.done_event.is_set()
                and not turn.force_cancelled
                and self.is_alive()
                and time.monotonic() < wait_deadline
            ):
                turn.prompt_queued.wait(0.05)
        if turn.prompt_queued.is_set() and self.acp_session_id and self.is_alive():
            try:
                self._send_frame({
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.acp_session_id},
                })
            except AgyProfileError:
                pass

    def _teardown_locked(self, *, force: bool = False) -> None:
        try:
            self._closed = True
            if force:
                self._retired = True
                self._abort_event.set()
            turn = self.active_turn
            if turn is not None:
                turn.cancel_pending(force=force)
            self._wake_pending_rpcs("Agy ACP 会话已关闭")
            with self._proc_lock:
                proc = self.proc
                self.proc = None
                group = self._process_group
                self._process_group = None
                self._baseline_child_pids.clear()
            sid = self.acp_session_id
            self.acp_session_id = None
            self.last_context = None
            if proc is not None:
                if not force and sid and proc.stdin and proc.poll() is None:
                    try:
                        proc.stdin.write(json.dumps({
                            "jsonrpc": "2.0",
                            "id": 999999,
                            "method": "session/close",
                            "params": {"sessionId": sid},
                        }) + "\n")
                        proc.stdin.flush()
                    except OSError:
                        pass
                if group is not None:
                    if force or proc.poll() is None:
                        group.terminate(proc.pid)
                        for _ in range(10):
                            if proc.poll() is not None:
                                break
                            time.sleep(0.01)
                    else:
                        group.close()
                elif proc.poll() is None:
                    child_job.terminate_tree(proc.pid)
                if proc.poll() is None:
                    # The worker may already have been evicted. Transfer its
                    # lock reference and temp directory to the exit waiter.
                    lock_id = self._lock_id
                    held = self._profile_lock_held
                    temp_dir = self.temp_dir
                    self._profile_lock_held = False
                    self.temp_dir = None
                    exited = self._exit_pending = threading.Event()
                    for stream in (proc.stdin, proc.stdout):
                        close_fn = getattr(stream, "close", None)
                        if callable(close_fn):
                            try:
                                close_fn()
                            except OSError:
                                pass

                    def wait_for_exit() -> None:
                        wait_fn = getattr(proc, "wait", None)
                        if callable(wait_fn):
                            wait_fn()
                        child_job.forget(proc.pid)
                        if temp_dir is not None:
                            agy_profile.retire_runtime_temp_dir(temp_dir)
                        if held:
                            agy_profile.release_profile_lock(lock_id)
                        exited.set()

                    try:
                        threading.Thread(target=wait_for_exit, name="agy-acp-exit", daemon=True).start()
                    except RuntimeError:
                        log.error("Cannot monitor Agy worker exit; retaining lock for %s", lock_id)
                    return
                for stream in (proc.stdin, proc.stdout):
                    close_fn = getattr(stream, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except OSError:
                            pass
                child_job.forget(proc.pid)
            elif group is not None:
                group.close()
            if self.temp_dir is not None:
                agy_profile.retire_runtime_temp_dir(self.temp_dir)
                self.temp_dir = None
        finally:
            if self._profile_lock_held:
                self._profile_lock_held = False
                agy_profile.release_profile_lock(self._lock_id)


    def exit_pending(self) -> bool:
        exited = self._exit_pending
        return exited is not None and not exited.is_set()

    def close(self, *, force: bool = False) -> None:
        if force:
            self.force_abort()
        with self._lock:
            self._teardown_locked(force=force)

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        current = time.monotonic() if now is None else now
        with self._proc_lock:
            pid = getattr(self.proc, "pid", None) if self.proc is not None else None
            proc_alive = self.proc is not None and self.proc.poll() is None
        turn = self.active_turn
        exit_pending = self.exit_pending()
        busy = turn is not None
        if self._retired or exit_pending:
            state = "retiring"
        elif busy:
            state = "running"
        elif self.is_alive():
            state = "idle"
        else:
            state = "stopped"
        sub_info = _serialize_subagent_summary(
            self.subagent_tracker.snapshot(agy_profile.workspace_app_data_dir(), self.acp_session_id)
            if (proc_alive and not self._closed and not self._dirty and isinstance(self.acp_session_id, str) and self.acp_session_id)
            else None
        )
        return {
            "profile_id": self.profile_id,
            "session_id": self.session_id,
            "workspace": str(self.workspace),
            "pid": int(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None,
            "alive": bool(proc_alive and not self._closed),
            "busy": busy,
            "state": state,
            "active_run_id": turn.run_id if turn is not None else None,
            "idle_seconds": max(0, int(current - self.last_used)) if not busy else 0,
            "dirty": bool(self._dirty),
            "retired": bool(self._retired),
            "exit_pending": bool(exit_pending),
            "background_watching": self.is_background_watching(),
            **sub_info,
        }
