"""Unified Antigravity ACP runtime manager and facade.

Sub-modules:
- `agy_runtime_helpers`: `AntiDaemonStatus`, `_ActiveTurn`, `_LiveCommandMonitor`, wait-heartbeat & usage helpers
- `agy_session_worker`: per-session `AgySessionWorker` transport, lifecycle, and permission handling
- `agy_worker_turns`: `run_turn` / `run_continuation_turn` execution loops
- `agy_runtime_models`: model catalog fetching and profile/code-login management

All timeout constants and public runtime classes remain exported from this module
so existing callers and test monkeypatches keep working unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, get_args
from uuid import uuid4

from .. import _paths
from ..process_utils import hidden_process_kwargs
from . import agy_models, agy_pricing, agy_profile, agy_usage, child_job
from .agy_profile import AgyProfileError, CodeLoginFlow
from .agy_protocol import (
    AgyModelSelectionError,
    ApprovalBroker,
    DiskActivitySnapshot,
    DiskTaskActivityTracker,
    PROMPT_ACTIVITY_UPDATES,
    PendingApproval,
    PromptOutcomeWatcher,
    ReadRepair,
    RuntimeGrants,
    SessionUpdateNormalizer,
    SubagentDiskSummary,
    build_prompt_blocks,
    classify_poisoned_thread_error,
    client_info_for_version,
    default_permission_mode,
    evaluate_permission,
    extract_enriched_model_catalog_from_setup,
    extract_model_catalog_from_setup,
    extract_permission_prompt,
    extract_usage_fields,
    find_model_config_option,
    handle_read_text_file,
    has_pending_reply_on_disk,
    inspect_session_subagents_on_disk,
    is_auth_error_text,
    is_rate_limit_error_text,
    make_pre_edit_reader,
    map_acp_mode_to_hub_mode,
    normalize_usage_payload,
    parse_reset_seconds,
    parse_version,
    read_awakened_subagents_at_work,
    read_detached_children_at_work,
    read_pre_edit_file,
    resolve_model_target,
    select_effort_call_for_config,
    select_model_and_effort_calls,
    session_mode_for_policy,
    should_skip_permissions,
    summarize_session_subagents_on_disk,
    supports_prompt_steering,
)
from .agy_runtime_helpers import (  # noqa: F401
    AntiAuthState,
    AntiDaemonState,
    AntiDaemonStatus,
    _ActiveTurn,
    _LiveCommandMonitor,
    _RPC_APPROVAL_MAX_WORKERS,
    _RPC_IO_MAX_WORKERS,
    _backfill_usage_from_step_usages,
    _close_non_sticky_wait_heartbeat_on_progress,
    _close_wait_heartbeat_if_active,
    _compute_background_timeout,
    _drain_stderr_pipe,
    _emit_wait_heartbeat_if_due,
    _format_elapsed_cn,
    _format_subagent_labels,
    _format_wait_heartbeat,
    _get_rpc_executor,
    _merge_prompt_usage,
    _merge_subagent_usage,
    _serialize_subagent_summary,
    _submit_rpc_task,
    _supports_native_subagent_prompt_hold,
    _sync_profile_tier_from_setup,
    _wait_heartbeat_initial_delay,
    _wait_heartbeat_meta,
    _wait_heartbeat_wake_step,
    collect_usage_from_watcher,
)
from .agy_runtime_models import _AgyRuntimeModelsAndProfilesMixin
from .agy_session_worker import AgySessionWorker  # noqa: F401
from .agy_subagent_tracker import SubagentSessionTracker, summarize_descendant_subagents_on_disk

log = logging.getLogger(__name__)

INACTIVITY_TIMEOUT = 900.0
ACTIVE_TOOL_SILENT_TIMEOUT = 1800.0
LIVE_COMMAND_SILENT_TIMEOUT = 21600.0
LIVE_COMMAND_PROBE_INTERVAL = 5.0
LOOP1_DISK_SETTLE_GRACE = 15.0
POST_SETTLE_DEBOUNCE = 3.0
POST_SETTLE_REPLY_QUIET_LIMIT = 120.0
POST_SETTLE_COMMAND_HOLD_TIMEOUT = 1800.0
POST_SETTLE_DB_RECONCILE_GRACE = 15.0
POST_SETTLE_INLINE_SUBAGENT_GRACE = 15.0
BLANK_REPLY_RECOVERY_PROMPT = (
    "你刚才的回复仅输出了空白字符，没有给出可见正文。"
    "请不要重复调用工具，直接输出你已经整理好的最终结论和完整答复。"
)
BLANK_REPLY_UNRESOLVED_NOTICE = "模型本次未返回可见正文（仅输出空白），可发送「继续」让其重述结论"
_MAX_WATCH_BUFFER_FRAMES = 512
_WATCH_PERMISSION_ATTACH_TIMEOUT = 5.0
SCHEDULE_WAIT_GRACE = 120.0
MAX_BACKGROUND_WAIT_TIMEOUT = 21600.0
_CONSOLE_HELPER_PROCESS_NAMES = frozenset({"conhost.exe", "openconsole.exe"})
DISK_PROGRESS_POLL_INTERVAL = 1.0
WAIT_HEARTBEAT_INITIAL_DELAY = 60.0
WAIT_HEARTBEAT_LONG_SCHEDULE_THRESHOLD = 60.0
WAIT_HEARTBEAT_SCHEDULE_EARLY_DELAY = 3.0
WAIT_HEARTBEAT_INTERVAL = 30.0
SUBAGENT_QUIET_NOTICE_SECONDS = 180.0
USAGE_SNAPSHOT_INTERVAL = 30.0
USAGE_SNAPSHOT_FALLBACK_INTERVAL = 45.0
APPROVAL_TIMEOUT = 900.0
INIT_TIMEOUT = 120.0
RESUME_TIMEOUT = 120.0
IDLE_SESSION_TTL = 600.0
MAX_IDLE_WORKERS = 2
STANDBY_SUBAGENT_IDLE_TTL = 900.0
MAX_STANDBY_IDLE_WORKERS = 2
STALE_PROTECTION_TTL = 7200.0
CANCEL_GRACE_TIMEOUT = 2.0
CANCEL_SUBAGENT_GRACE_TIMEOUT = 8.0
INACTIVITY_SLICE = 60.0
HOST_SLEEP_TOLERANCE = 30.0
WATCH_PATROL_INTERVAL = 5.0
WATCH_ORPHAN_EXIT_GRACE = 15.0

_LOG_LOCK = threading.Lock()


def _log_path() -> Path:
    return _paths.ADMIN_DATA / "logs" / "agy-acp.log"


def _append_log(line: str) -> None:
    try:
        path = _log_path()
        with _LOG_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                backup = path.with_suffix(".log.1")
                try:
                    path.replace(backup)
                except OSError:
                    pass
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with path.open("a", encoding="utf-8", errors="replace") as fp:
                fp.write(f"[{stamp}] {line}\n")
    except OSError:
        pass


class AgyRuntimeManager(_AgyRuntimeModelsAndProfilesMixin):
    """Process-wide manager for standalone Agy ACP workers, models, and logins."""

    def __init__(
        self,
        *,
        idle_ttl: float = IDLE_SESSION_TTL,
        max_idle_workers: int = MAX_IDLE_WORKERS,
        standby_idle_ttl: float = STANDBY_SUBAGENT_IDLE_TTL,
        max_standby_idle_workers: int = MAX_STANDBY_IDLE_WORKERS,
        reaper_interval: float | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._workers: dict[tuple[str, str, str], AgySessionWorker] = {}
        # Keep detached sessions reserved until close() and any exit waiter finish.
        self._retiring: dict[tuple[str, str, str], tuple[AgySessionWorker, threading.Event]] = {}
        self._changing_profiles: set[str] = set()
        self._switching_profile = False
        self._session_grants: dict[tuple[str, str], RuntimeGrants] = {}
        self._active_turns: dict[tuple[Path, str], AgySessionWorker] = {}
        self._async_wakeup_handlers: dict[str, Callable[[AgySessionWorker, dict[str, Any]], None]] = {}
        self._async_disconnect_handlers: dict[str, Callable[[AgySessionWorker, dict[str, Any]], None]] = {}
        self._approval_changed_handlers: dict[str, Callable[[AgySessionWorker], None]] = {}
        self._watch_state_handlers: dict[str, Callable[[AgySessionWorker, dict[str, Any]], None]] = {}
        self._session_title_handlers: dict[str, Callable[[AgySessionWorker, str], None]] = {}
        self._session_mode_handlers: dict[str, Callable[[AgySessionWorker, str], None]] = {}
        self._session_context_handlers: dict[str, Callable[[AgySessionWorker, int, int], None]] = {}
        self._stopped_manually = False
        self._draining_workers = False
        self._active_submissions = 0
        self._lifecycle_lock = threading.Lock()
        self._cached_version: str | None = None
        self._version_checked = False
        self._version_epoch = 0
        self._config_epoch = 0
        self._cached_models: dict[str, list[dict[str, str]]] = {}
        self._cached_commands: dict[str, list[dict[str, Any]]] = {}
        self._login: subprocess.Popen | None = None
        self._login_group: child_job.ProcessGroupHandle | None = None
        self._login_profile: str | None = None
        self._code_login: CodeLoginFlow | None = None
        self._idle_ttl = max(0.0, float(idle_ttl))
        self._max_idle_workers = max(0, int(max_idle_workers))
        self._standby_idle_ttl = max(0.0, float(standby_idle_ttl))
        self._max_standby_idle_workers = max(0, int(max_standby_idle_workers))
        self._reaper_interval = (
            float(reaper_interval)
            if reaper_interval is not None
            else min(60.0, max(5.0, self._idle_ttl / 6.0 if self._idle_ttl > 0 else 60.0))
        )
        self._shutdown_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        self._model_sync_thread: threading.Thread | None = None
        self._storage_gc_thread: threading.Thread | None = None

    def invalidate_executable_cache(self) -> None:
        """Drop cached CLI version metadata after agy_path changes."""
        with self._lock:
            self._cached_version = None
            self._version_checked = False
            self._version_epoch += 1

    def invalidate_runtime_config(self, *, recycle_idle: bool = True) -> int:
        """Advance runtime config epoch and optionally recycle idle unprotected workers."""
        with self._lock:
            self._config_epoch += 1
            if not recycle_idle:
                return 0
            epoch = self._config_epoch
            candidates: list[tuple[tuple[str, str, str], Any]] = []
            for key, worker in self._workers.items():
                if worker in self._active_turns.values() or getattr(worker, "active_turn", None) is not None:
                    continue
                if getattr(worker, "_closed", False):
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                if getattr(worker, "_config_epoch", epoch) != epoch:
                    candidates.append((key, worker))
        if not candidates:
            return 0
        # Inspect disk subagent state outside self._lock before detaching idle workers.
        detach_keys: list[tuple[str, str, str]] = []
        for key, worker in candidates:
            try:
                has_live_sub, has_busy_sub = self._worker_subagent_state(worker)
            except Exception:
                has_live_sub, has_busy_sub = (False, False)
            if not has_live_sub and not has_busy_sub:
                detach_keys.append(key)
        if not detach_keys:
            return 0
        with self._lock:
            verified_keys = [
                key
                for key in detach_keys
                if (w := self._workers.get(key)) is not None
                and not getattr(w, "_closed", False)
                and self._worker_protection_reason(w, refresh_disk=False) is None
            ]
            detached = self._detach_workers_locked(verified_keys)
        if detached:
            threading.Thread(
                target=self._close_detached,
                args=(detached,),
                name="agy-config-recycle",
                daemon=True,
            ).start()
        return len(detached)

    def _probe_version_once(self, executable: str) -> str | None:
        with self._lock:
            if self._version_checked:
                return self._cached_version
            self._version_checked = True
            epoch = self._version_epoch
        version = None
        try:
            res = subprocess.run(
                [executable, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                **hidden_process_kwargs(),
            )
            if res.returncode == 0:
                m = re.search(r"(\d+\.\d+\.\d+)", res.stdout or res.stderr or "")
                if m:
                    version = m.group(1)
        except (OSError, subprocess.SubprocessError):
            pass
        with self._lock:
            if epoch == self._version_epoch:
                self._cached_version = version
            return self._cached_version

    def _active_turn_count(self) -> int:
        with self._lock:
            return sum(1 for w in self._active_turns.values() if w.active_turn is not None)

    def _auth_state_fast(self, profile_id: str) -> AntiAuthState:
        if not agy_profile.has_local_credentials(profile_id):
            return "login_required"
        return "login_required" if agy_profile.effective_auth_state(profile_id) == "login_required" else "authenticated"

    @staticmethod
    def _supports_steering_for_version(version: str | None) -> bool | None:
        parsed = parse_version(version)
        return parsed >= (1, 5, 0) if parsed is not None else None

    def status(self, *, verify_auth: bool = False) -> AntiDaemonStatus:
        """Fast, non-spawning runtime snapshot (T3 Code health-check discipline)."""
        executable = agy_profile.agy_executable_or_none()
        if executable is None:
            return AntiDaemonStatus(
                state="unavailable",
                detail="找不到官方 agy CLI，请先安装 agy 并加入 PATH",
                agy_available=False,
                active_count=0,
                auth_state="unverified" if verify_auth else None,
                managed=True,
                supports_steering=None,
            )
        with self._lock:
            stopped = self._stopped_manually
            version = self._cached_version
        if not stopped and version is None:
            version = self._probe_version_once(executable)
        steering = self._supports_steering_for_version(version)
        with self._lock:
            if self._stopped_manually:
                return AntiDaemonStatus(
                    state="stopped",
                    detail="Agy 运行时已手动停止",
                    agy_available=True,
                    active_count=0,
                    auth_state=None,
                    managed=True,
                    version=version,
                    supports_steering=steering,
                )
        proxy_state = agy_profile.agy_proxy_status(check_reachable=True)
        if not proxy_state["ok"]:
            return AntiDaemonStatus(
                state="unavailable",
                detail=proxy_state["message"],
                agy_available=True,
                active_count=0,
                auth_state="unverified" if verify_auth else None,
                managed=True,
                version=version,
                supports_steering=steering,
            )
        active_id = agy_profile.snapshot()[0]
        auth_state = self._auth_state_fast(active_id) if verify_auth else None
        with self._lock:
            if self._stopped_manually:
                return AntiDaemonStatus(
                    state="stopped",
                    detail="Agy 运行时已手动停止",
                    agy_available=True,
                    active_count=0,
                    auth_state=None,
                    managed=True,
                    version=version,
                    supports_steering=steering,
                )
            active_count = self._active_turn_count()
        return AntiDaemonStatus(
            state="ready",
            detail=None,
            agy_available=True,
            active_count=active_count,
            auth_state=auth_state,
            managed=True,
            version=version,
            supports_steering=steering,
        )

    def panel_status(self) -> AntiDaemonStatus:
        return self.status(verify_auth=False)

    def start(self) -> AntiDaemonStatus:
        with self._lock:
            self._require_workers_available_locked()
            executable = agy_profile.agy_executable_or_none()
            if executable is None:
                raise AgyProfileError(
                    503,
                    "找不到官方 agy CLI，请先安装 agy 并加入 PATH",
                    code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                    retryable=False,
                )
            agy_profile.require_agy_proxy()
            self._shutdown_event.clear()
            self._stopped_manually = False
            self._cached_version = None
            self._version_checked = False
            self._version_epoch += 1
            self._ensure_model_sync_locked()
            _append_log("Agy ACP runtime enabled")
        return self.status(verify_auth=True)

    def _require_workers_available_locked(self) -> None:
        if self._draining_workers:
            raise AgyProfileError(
                409,
                "Agy 正在关闭旧会话，请稍后重试",
                code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                retryable=True,
            )
        if self._switching_profile:
            raise AgyProfileError(
                409,
                "正在切换 Agy 账号，请稍后重试",
                code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                retryable=True,
            )

    def stop(self, *, force: bool = False) -> AntiDaemonStatus:
        return self._stop_or_restart(restart=False, force=force)

    def restart(self, *, force: bool = False) -> AntiDaemonStatus:
        return self._stop_or_restart(restart=True, force=force)

    def _stop_or_restart(self, *, restart: bool, force: bool = False) -> AntiDaemonStatus:
        with self._lifecycle_lock:
            with self._lock:
                # Include registered runs, background watchers, pending approvals, and busy subagents.
                if not force and self._has_protected_workers_locked() is not None:
                    raise AgyProfileError(
                        409,
                        "当前有正在运行的 Anti 任务、后台子代理或待审批项，请先停止或等待任务结束",
                        code=agy_profile.AGY_ERR_RUN_ACTIVE,
                    )
                active_workers = list(dict.fromkeys(self._active_turns.values())) if force else []
                self._draining_workers = True
                workers = self._detach_workers_locked(list(self._workers))
                code_login = self._code_login
                self._code_login = None
            try:
                for active_worker in active_workers:
                    try:
                        active_worker.force_abort("Agy 运行时已强制重置" if restart else "Agy 运行时已强制停止")
                    except Exception:
                        log.debug("Failed to force_abort active worker", exc_info=True)
                try:
                    self._close_detached(workers, force=force)
                finally:
                    try:
                        agy_profile.sync_workspace_credentials_to_vault()
                    except Exception:
                        pass
                    if code_login is not None:
                        code_login.cancel()
            finally:
                with self._lock:
                    self._stopped_manually = not restart
                    if restart:
                        self._shutdown_event.clear()
                        self._cached_models.clear()
                        self._cached_commands.clear()
                        self._cached_version = None
                        self._version_checked = False
                        self._version_epoch += 1
                    self._draining_workers = False
            _append_log("Agy ACP runtime restarted" if restart else "Agy ACP runtime stopped")
        return self.status(verify_auth=restart)

    def _prune_retiring_locked(self) -> None:
        for key, (worker, closed) in list(self._retiring.items()):
            if closed.is_set() and not worker.exit_pending():
                del self._retiring[key]

    def _detach_workers_locked(self, keys: list[tuple[str, str, str]]) -> list[tuple[AgySessionWorker, threading.Event]]:
        detached = []
        for key in keys:
            worker = self._workers.pop(key)
            # Do not acquire the worker lock here: startup may call back into us.
            worker._retired = True
            entry = self._retiring[key] = (worker, threading.Event())
            detached.append(entry)
        return detached

    def _close_detached(
        self,
        workers: list[tuple[AgySessionWorker, threading.Event]],
        *,
        force: bool = False,
    ) -> None:
        first_error = None
        for worker, closed in workers:
            try:
                if force:
                    try:
                        worker.close(force=True)
                    except TypeError:
                        worker.force_abort()
                        worker.close()
                else:
                    worker.close()
            except Exception as exc:
                # Attempt force_abort and always mark closed so _retiring cannot stay locked forever.
                log.exception("Failed to close Agy session %s", worker.session_id)
                try:
                    worker.force_abort()
                except Exception:
                    pass
                if first_error is None:
                    first_error = exc
            finally:
                closed.set()
        with self._lock:
            self._prune_retiring_locked()
        if first_error is not None:
            raise first_error

    def _worker_protection_reason(self, worker: Any, *, refresh_disk: bool = False) -> str | None:
        if worker in self._active_turns.values() or getattr(worker, "active_turn", None) is not None:
            return "active_turn"
        fn = getattr(worker, "protection_reason", None)
        if callable(fn):
            try:
                reason = fn(refresh_disk=refresh_disk)
            except TypeError:
                reason = fn()
            return str(reason) if reason else None
        if getattr(worker, "_closed", False) or getattr(worker, "_dirty", False):
            return None
        if getattr(worker, "is_background_watching", lambda: False)():
            return "background_watching"
        approvals = getattr(worker, "approvals", None)
        if approvals is not None and getattr(approvals, "has_pending", lambda: False)():
            return "pending_approval"
        if refresh_disk:
            _, has_busy = self._worker_subagent_state(worker)
            if has_busy:
                return "subagent_working"
        return None

    def _has_protected_workers_locked(self, *, profile_id: str | None = None) -> str | None:
        if self._active_submissions > 0:
            return "submitting"
        for worker in self._active_turns.values():
            if profile_id is None or getattr(worker, "profile_id", None) == profile_id:
                return "active_turn"
        for key, worker in self._workers.items():
            if profile_id is not None and key[1] != profile_id:
                continue
            reason = self._worker_protection_reason(worker, refresh_disk=True)
            if reason is not None:
                return reason
        return None

    def _worker_subagent_state(self, worker: Any) -> tuple[bool, bool]:
        acp_sid = getattr(worker, "acp_session_id", None)
        if (
            not isinstance(acp_sid, str)
            or not acp_sid
            or getattr(worker, "_closed", False)
            or getattr(worker, "_dirty", False)
        ):
            return (False, False)
        tracker = getattr(worker, "subagent_tracker", None)
        if tracker is not None:
            summary = tracker.snapshot(agy_profile.workspace_app_data_dir(), acp_sid)
            return (summary.has_live, summary.has_busy)
        return inspect_session_subagents_on_disk(agy_profile.workspace_app_data_dir(), acp_sid)

    def _evict_excess_idle_workers(
        self,
        *,
        exclude: set[tuple[str, str, str]] | None = None,
    ) -> int:
        """Evict excess idle workers above _max_idle_workers while doing disk subagent checks outside self._lock."""
        protected = exclude or set()
        with self._lock:
            candidates: list[tuple[tuple[str, str, str], Any]] = []
            for key, worker in self._workers.items():
                if key in protected or getattr(worker, "_closed", False):
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                candidates.append((key, worker))
        if len(candidates) <= self._max_idle_workers:
            return 0
        # Perform disk subagent inspection OUTSIDE self._lock.
        disk_states: dict[tuple[str, str, str], tuple[bool, bool]] = {}
        for key, worker in candidates:
            try:
                disk_states[key] = self._worker_subagent_state(worker)
            except Exception:
                disk_states[key] = (False, False)
        with self._lock:
            plain_idle: list[tuple[float, tuple[str, str, str]]] = []
            standby_idle: list[tuple[float, tuple[str, str, str]]] = []
            for key, worker in candidates:
                if self._workers.get(key) is not worker or getattr(worker, "_closed", False):
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                has_live, has_busy = disk_states.get(key, (False, False))
                if has_busy:
                    continue
                if has_live:
                    standby_idle.append((worker.last_used, key))
                else:
                    plain_idle.append((worker.last_used, key))
            evict_keys: list[tuple[str, str, str]] = []
            if len(plain_idle) > self._max_idle_workers:
                plain_idle.sort(key=lambda item: item[0])
                evict_keys.extend(key for _, key in plain_idle[: len(plain_idle) - self._max_idle_workers])
            if len(standby_idle) > self._max_standby_idle_workers:
                standby_idle.sort(key=lambda item: item[0])
                evict_keys.extend(key for _, key in standby_idle[: len(standby_idle) - self._max_standby_idle_workers])
            if not evict_keys:
                return 0
            evicted = self._detach_workers_locked(evict_keys)
        if evicted:
            self._close_detached(evicted)
        return len(evicted)

    def reap_idle_workers(self, *, now: float | None = None) -> int:
        """Close idle ACP child workers exceeding IDLE_SESSION_TTL or MAX_IDLE_WORKERS without disk I/O under lock."""
        current = time.monotonic() if now is None else now
        with self._lock:
            self._prune_retiring_locked()
            candidates: list[tuple[tuple[str, str, str], Any]] = []
            closed_keys: list[tuple[str, str, str]] = []
            for key, worker in self._workers.items():
                if worker in self._active_turns.values() or getattr(worker, "active_turn", None) is not None:
                    continue
                if getattr(worker, "_closed", False):
                    closed_keys.append(key)
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                candidates.append((key, worker))

        # Inspect disk subagent state OUTSIDE self._lock so slow filesystems never stall API requests.
        disk_states: dict[tuple[str, str, str], tuple[bool, bool]] = {}
        for key, worker in candidates:
            try:
                disk_states[key] = self._worker_subagent_state(worker)
            except Exception:
                disk_states[key] = (False, False)

        with self._lock:
            self._prune_retiring_locked()
            stale_keys: list[tuple[str, str, str]] = []
            seen_stale: set[tuple[str, str, str]] = set()
            for key in closed_keys:
                w = self._workers.get(key)
                if w is not None and getattr(w, "_closed", False) and w not in self._active_turns.values() and getattr(w, "active_turn", None) is None:
                    stale_keys.append(key)
                    seen_stale.add(key)

            remaining_idle: list[tuple[float, tuple[str, str, str]]] = []
            remaining_standby: list[tuple[float, tuple[str, str, str]]] = []
            for key, worker in candidates:
                if key in seen_stale or self._workers.get(key) is not worker:
                    continue
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    continue
                has_live_sub, has_busy_sub = disk_states.get(key, (False, False))
                if has_busy_sub:
                    # Hard ceiling so an abandoned/crashed RUNNING subagent cannot pin an agy.exe forever.
                    if STALE_PROTECTION_TTL > 0 and (current - worker.last_used) >= STALE_PROTECTION_TTL:
                        stale_keys.append(key)
                        seen_stale.add(key)
                    continue
                effective_ttl = (
                    max(self._standby_idle_ttl, self._idle_ttl)
                    if (self._idle_ttl > 0 and has_live_sub)
                    else self._idle_ttl
                )
                config_stale = getattr(worker, "_config_epoch", self._config_epoch) != self._config_epoch
                if (not has_live_sub and config_stale) or (effective_ttl > 0 and (current - worker.last_used) >= effective_ttl):
                    stale_keys.append(key)
                    seen_stale.add(key)
                elif has_live_sub:
                    remaining_standby.append((worker.last_used, key))
                else:
                    remaining_idle.append((worker.last_used, key))
            if len(remaining_idle) > self._max_idle_workers:
                remaining_idle.sort(key=lambda item: item[0])
                overflow = len(remaining_idle) - self._max_idle_workers
                stale_keys.extend(key for _, key in remaining_idle[:overflow] if key not in seen_stale)
            if len(remaining_standby) > self._max_standby_idle_workers:
                remaining_standby.sort(key=lambda item: item[0])
                overflow = len(remaining_standby) - self._max_standby_idle_workers
                stale_keys.extend(key for _, key in remaining_standby[:overflow] if key not in seen_stale)
            stale = self._detach_workers_locked(stale_keys)
        self._close_detached(stale)
        if stale:
            _append_log(f"Reaped {len(stale)} idle Agy ACP worker(s)")
        return len(stale)

    def patrol_background_watchers(self, *, now: float | None = None) -> int:
        """Patrol background-watching workers outside self._lock to surface state changes and exit orphaned watches."""
        current = time.monotonic() if now is None else now
        watchers: list[tuple[str, Any]] = []
        with self._lock:
            for (w_db, _, _), worker in list(self._workers.items()):
                if (
                    getattr(worker, "_closed", False)
                    or getattr(worker, "_dirty", False)
                    or getattr(worker, "active_turn", None) is not None
                ):
                    continue
                watch_lock = getattr(worker, "_watch_lock", None)
                if watch_lock is None:
                    continue
                with watch_lock:
                    if getattr(worker, "_watch_state", "none") == "watching":
                        watchers.append((w_db, worker))
        if not watchers:
            return 0

        app_data_dir = agy_profile.workspace_app_data_dir()
        transitions = 0
        for db_key, worker in watchers:
            acp_sid = getattr(worker, "acp_session_id", None)
            if not isinstance(acp_sid, str) or not acp_sid:
                continue
            tracker = getattr(worker, "subagent_tracker", None)
            if tracker is not None:
                summary = tracker.snapshot(app_data_dir, acp_sid, force=True)
            else:
                summary = summarize_session_subagents_on_disk(app_data_dir, acp_sid)
            sub_info = _serialize_subagent_summary(summary if summary.has_live else None)
            approvals = getattr(worker, "approvals", None)
            has_pending_approval = bool(approvals is not None and approvals.has_pending())
            entered_at = float(getattr(worker, "_watch_entered_at", current) or current)
            elapsed = max(0.0, current - entered_at)

            if (
                not summary.has_busy
                and not has_pending_approval
                and elapsed >= WATCH_ORPHAN_EXIT_GRACE
                and not has_pending_reply_on_disk(app_data_dir, acp_sid)
            ):
                exited = False
                with worker._watch_lock:
                    if (
                        worker._watch_state == "watching"
                        and not worker._watch_buffer
                        and worker.active_turn is None
                    ):
                        worker._watch_state = "none"
                        worker._watch_context = None
                        worker._last_watch_reported_state = None
                        worker._last_watch_reported_sig = None
                        worker._watch_attach_event.set()
                        exited = True
                if exited:
                    _append_log(
                        f"background watch orphan exit session={worker.session_id} acp_sid={acp_sid} "
                        f"elapsed={elapsed:.1f}s"
                    )
                    self._dispatch_watch_state_changed(
                        db_key,
                        worker,
                        {**sub_info, "background_watching": False, "orphan_exited": True},
                    )
                    transitions += 1
                continue

            new_state = summary.state if summary.has_live else "none"
            new_sig = (
                new_state,
                sub_info.get("subagent_count", 0),
                tuple(
                    (
                        item.get("conversation_id") or item.get("id"),
                        item.get("state"),
                        item.get("latest_activity"),
                        item.get("blocked_reason"),
                    )
                    for item in (sub_info.get("active_subagents") or ())
                ),
            )
            prev_sig = getattr(worker, "_last_watch_reported_sig", None)
            prev_state = getattr(worker, "_last_watch_reported_state", None)
            if new_sig != prev_sig or new_state != prev_state:
                still_watching = False
                with worker._watch_lock:
                    if worker._watch_state == "watching" and worker.active_turn is None:
                        worker._last_watch_reported_state = new_state
                        worker._last_watch_reported_sig = new_sig
                        still_watching = True
                if still_watching:
                    self._dispatch_watch_state_changed(
                        db_key,
                        worker,
                        {**sub_info, "background_watching": True, "orphan_exited": False},
                    )
                    transitions += 1
        return transitions

    def _reaper_loop(self) -> None:
        while True:
            with self._lock:
                has_watching = any(
                    getattr(w, "is_background_watching", lambda: False)()
                    for w in self._workers.values()
                )
            wait_sec = min(WATCH_PATROL_INTERVAL, self._reaper_interval) if has_watching else self._reaper_interval
            if self._shutdown_event.wait(wait_sec):
                return
            try:
                self.patrol_background_watchers()
            except Exception:
                log.debug("Agy background watch patrol failed", exc_info=True)
            try:
                self.reap_idle_workers()
            except Exception:
                log.debug("Agy idle reaper iteration failed", exc_info=True)
            with self._lock:
                if not self._workers:
                    self._reaper_thread = None
                    return

    def _ensure_reaper_locked(self) -> None:
        if self._idle_ttl <= 0 or self._shutdown_event.is_set():
            return
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop,
            name="agy-acp-reaper",
            daemon=True,
        )
        self._reaper_thread.start()
        self._ensure_model_sync_locked()

    def _sync_models_if_due(self) -> None:
        with self._lock:
            if self._stopped_manually:
                return
            active_id, _ = agy_profile.snapshot()
        if agy_profile.agy_executable_or_none() is None:
            return
        if not agy_models.is_profile_catalog_stale(active_id):
            return
        try:
            self.sync_models(active_id)
        except Exception:
            log.debug("Scheduled Agy upstream model sync failed", exc_info=True)

    def _model_sync_loop(self) -> None:
        while not self._shutdown_event.is_set():
            cfg = agy_models.load_models_config()
            if not cfg.get("sync", {}).get("auto_sync", True):
                if self._shutdown_event.wait(60.0):
                    return
                continue
            now = agy_models._local_now()
            hours = cfg.get("sync", {}).get("schedule_hours")
            target = agy_models.next_scheduled_slot(now, hours)
            wait_sec = max(1.0, (target - now).total_seconds())
            while wait_sec > 0 and not self._shutdown_event.is_set():
                step = min(60.0, wait_sec)
                if self._shutdown_event.wait(step):
                    return
                now = agy_models._local_now()
                wait_sec = (target - now).total_seconds()
            if self._shutdown_event.is_set():
                return
            self._sync_models_if_due()

    def _storage_gc_loop(self) -> None:
        # Delay initial check so app startup is never slowed down.
        if self._shutdown_event.wait(60.0):
            return
        from . import agy_storage_gc

        while not self._shutdown_event.is_set():
            wait_sec = 1800.0
            try:
                if agy_storage_gc.is_scheduled_gc_due():
                    with self._lock:
                        busy = (
                            self._has_protected_workers_locked() is not None
                            or self._switching_profile
                            or self._draining_workers
                        )
                    if busy:
                        wait_sec = 900.0
                    else:
                        res = agy_storage_gc.run_scheduled_gc(runtime=self)
                        if isinstance(res, dict) and res.get("reclaimed_bytes", 0) > 0:
                            mb = res["reclaimed_bytes"] / (1024 * 1024)
                            _append_log(
                                f"Scheduled Agy storage GC reclaimed {mb:.1f} MB "
                                f"({res.get('removed_entries', 0)} entries)"
                            )
            except Exception:
                log.debug("Scheduled Agy storage GC iteration failed", exc_info=True)
            if self._shutdown_event.wait(wait_sec):
                return

    def _ensure_storage_gc_locked(self) -> None:
        if self._idle_ttl <= 0 or self._shutdown_event.is_set():
            return
        if self._storage_gc_thread is not None and self._storage_gc_thread.is_alive():
            return
        self._storage_gc_thread = threading.Thread(
            target=self._storage_gc_loop,
            name="agy-storage-gc",
            daemon=True,
        )
        self._storage_gc_thread.start()

    def start_background_maintenance(self) -> None:
        """Start lightweight background storage GC loop on app startup."""
        with self._lock:
            self._ensure_storage_gc_locked()

    def _ensure_model_sync_locked(self) -> None:
        if self._idle_ttl <= 0 or self._shutdown_event.is_set():
            return
        self._ensure_storage_gc_locked()
        if self._model_sync_thread is not None and self._model_sync_thread.is_alive():
            return
        self._model_sync_thread = threading.Thread(
            target=self._model_sync_loop,
            name="agy-model-sync",
            daemon=True,
        )
        self._model_sync_thread.start()

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            self._shutdown()

    def _shutdown(self) -> None:
        self._shutdown_event.set()
        with self._lock:
            self._draining_workers = True
            workers = self._detach_workers_locked(list(self._workers))
            self._active_turns.clear()
            login, login_group, code_login = self._login, self._login_group, self._code_login
            self._login = self._login_group = self._code_login = None
            self._login_profile = None
            reaper = self._reaper_thread
            self._reaper_thread = None
            sync_thread = self._model_sync_thread
            self._model_sync_thread = None
            gc_thread = self._storage_gc_thread
            self._storage_gc_thread = None
        try:
            try:
                self._close_detached(workers)
            finally:
                try:
                    agy_profile.sync_workspace_credentials_to_vault()
                except Exception:
                    pass
                if code_login is not None:
                    code_login.cancel()
                if login is not None and login.poll() is None:
                    if login_group is not None:
                        login_group.terminate(login.pid)
                    else:
                        child_job.terminate_tree(login.pid)
                    child_job.forget(login.pid)
                elif login_group is not None:
                    login_group.close()
                if reaper is not None and reaper.is_alive() and threading.current_thread() is not reaper:
                    reaper.join(timeout=1.0)
                if sync_thread is not None and sync_thread.is_alive() and threading.current_thread() is not sync_thread:
                    sync_thread.join(timeout=1.0)
                if gc_thread is not None and gc_thread.is_alive() and threading.current_thread() is not gc_thread:
                    gc_thread.join(timeout=1.0)
        finally:
            with self._lock:
                self._stopped_manually = True
                self._draining_workers = False

    @staticmethod
    def _log_path() -> Path:
        return _log_path()

    def tail_logs(self, lines: int = 80) -> tuple[list[str], str]:
        from .file_tail import read_tail_lines

        path = _log_path()
        try:
            if not path.is_file():
                return [], str(path)
            return read_tail_lines(path, lines, max_limit=500), str(path)
        except OSError:
            return [], str(path)

    def _require_login_closed(self, *profiles: str) -> None:
        self._require_workers_available_locked()
        if any(profile in self._changing_profiles for profile in profiles):
            raise AgyProfileError(409, "Agy 账号正在更新，请稍后重试")
        # No profile filter when starting a new login: only one flow is tracked.
        if self._login is not None:
            if self._login.poll() is None:
                if not profiles or self._login_profile in profiles:
                    raise AgyProfileError(409, "请完成官方 agy 登录并关闭登录窗口后再操作")
            else:
                child_job.forget(self._login.pid)
                self._login = None
                self._login_profile = None
        if self._code_login is not None:
            st = self._code_login.public_state()
            if st["phase"] in ("starting", "waiting_code") and (not profiles or st["profile_id"] in profiles):
                raise AgyProfileError(409, "请先完成当前 Agy 授权码登录")

    def active_login_profile(self) -> str | None:
        with self._lock:
            if self._login is not None:
                if self._login.poll() is None:
                    return self._login_profile
                child_job.forget(self._login.pid)
                self._login = None
                self._login_profile = None
            if self._code_login is not None:
                st = self._code_login.public_state()
                if st["phase"] in ("starting", "waiting_code"):
                    return st["profile_id"]
            return None

    @contextmanager
    def submission(self, profile_id: str | None = None):
        with self._lock:
            active, profiles = agy_profile.snapshot()
            if profile_id is not None and not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(
                    404,
                    "找不到指定的 Agy 账号",
                    code=agy_profile.AGY_ERR_PROFILE_UNAVAILABLE,
                )
            target = active
            self._require_login_closed(target)
            if self._stopped_manually:
                raise AgyProfileError(
                    409,
                    "Agy 运行时已停止，请先在顶部状态栏重新启用",
                    code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                    retryable=False,
                )
            agy_profile.agy_executable()
            self._active_submissions += 1
        try:
            yield target
        finally:
            with self._lock:
                self._active_submissions = max(0, self._active_submissions - 1)

    _retire_wait_timeout: float = 1.2

    def _wait_session_retiring(self, db_key: str, profile_id: str, session_id: str) -> None:
        timeout = max(0.0, float(self._retire_wait_timeout))
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if (
                    self._stopped_manually
                    or self._draining_workers
                    or self._switching_profile
                    or profile_id in self._changing_profiles
                ):
                    return
                self._prune_retiring_locked()
                pending = [
                    (worker, closed)
                    for key, (worker, closed) in self._retiring.items()
                    if key[0] == db_key
                    and key[2] == session_id
                    and (worker._dirty or worker._abort_event.is_set())
                ]
            if not pending:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for worker, closed in pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return
                if not closed.is_set():
                    closed.wait(min(0.05, rem))
                exited = worker._exit_pending
                if exited is not None and not exited.is_set():
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return
                    exited.wait(min(0.05, rem))

    def _require_session_available_locked(self, db_key: str, profile_id: str, session_id: str) -> None:
        self._require_login_closed(profile_id)
        if self._stopped_manually:
            raise AgyProfileError(
                409,
                "Agy 运行时已停止，请先在顶部状态栏重新启用",
                code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                retryable=False,
            )
        self._prune_retiring_locked()
        if any(key[0] == db_key and key[2] == session_id for key in self._retiring):
            raise AgyProfileError(
                409,
                "Agy 正在关闭旧会话，请稍后重试",
                code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                retryable=True,
            )

    def get_worker(
        self,
        db_key: str,
        profile_id: str,
        session_id: str,
        workspace: Path,
        *,
        skip_permissions: bool = False,
    ) -> AgySessionWorker:
        key = (db_key, profile_id, session_id)
        want_skip = bool(skip_permissions)
        self._wait_session_retiring(db_key, profile_id, session_id)
        with self._lock:
            self._require_session_available_locked(*key)
            grants = self._session_grants.setdefault((db_key, session_id), RuntimeGrants())
            worker = self._workers.get(key)
            if (
                worker is not None
                and worker.workspace == workspace
                and bool(getattr(worker, "skip_permissions", False)) == want_skip
                and not worker._closed
                and not worker._dirty
                and not worker._retired
                and not worker._abort_event.is_set()
                and (
                    getattr(worker, "_config_epoch", self._config_epoch) == self._config_epoch
                    or self._worker_protection_reason(worker, refresh_disk=False) is not None
                )
            ):
                return worker
        executable = agy_profile.agy_executable()
        version = self._probe_version_once(executable)
        while True:
            self._wait_session_retiring(db_key, profile_id, session_id)
            with self._lock:
                self._require_session_available_locked(*key)
                grants = self._session_grants.setdefault((db_key, session_id), RuntimeGrants())
                worker = self._workers.get(key)
                if worker is None:
                    worker = AgySessionWorker(
                        profile_id=profile_id,
                        session_id=session_id,
                        workspace=workspace,
                        executable=executable,
                        version=version,
                        skip_permissions=want_skip,
                        grants=grants,
                        on_models=lambda models, pid=profile_id: self._record_models(pid, models),
                        on_commands=lambda cmds, pid=profile_id: self._record_commands(pid, cmds),
                        on_retire=lambda w, key_db=db_key: self.retire_worker(key_db, w),
                        on_async_wakeup=(
                            (lambda w, ctx, key_db=db_key: self._dispatch_async_wakeup(key_db, w, ctx))
                            if db_key in self._async_wakeup_handlers
                            else None
                        ),
                        on_async_disconnect=(
                            (lambda w, ctx, key_db=db_key: self._dispatch_async_disconnect(key_db, w, ctx))
                            if db_key in self._async_disconnect_handlers
                            else None
                        ),
                        on_approval_changed=(
                            (lambda w, key_db=db_key: self._dispatch_approval_changed(key_db, w))
                            if db_key in self._approval_changed_handlers
                            else None
                        ),
                        on_watch_state_changed=(
                            (lambda w, info, key_db=db_key: self._dispatch_watch_state_changed(key_db, w, info))
                            if db_key in self._watch_state_handlers
                            else None
                        ),
                        on_session_title=(
                            (lambda w, title, key_db=db_key: self._dispatch_session_title(key_db, w, title))
                            if db_key in self._session_title_handlers
                            else None
                        ),
                        on_session_mode=(
                            (lambda w, mode, key_db=db_key: self._dispatch_session_mode(key_db, w, mode))
                            if db_key in self._session_mode_handlers
                            else None
                        ),
                        on_session_context=(
                            (lambda w, used, size, key_db=db_key: self._dispatch_session_context(key_db, w, used, size))
                            if db_key in self._session_context_handlers
                            else None
                        ),
                    )
                    worker._config_epoch = self._config_epoch
                    self._workers[key] = worker
                    self._ensure_reaper_locked()
                    break
                if (
                    worker.workspace == workspace
                    and bool(getattr(worker, "skip_permissions", False)) == want_skip
                    and not worker._closed
                    and not worker._dirty
                    and not worker._retired
                    and not worker._abort_event.is_set()
                    and (
                        getattr(worker, "_config_epoch", self._config_epoch) == self._config_epoch
                        or self._worker_protection_reason(worker, refresh_disk=False) is not None
                    )
                ):
                    worker.last_used = time.monotonic()
                    return worker
                if self._worker_protection_reason(worker, refresh_disk=False) is not None:
                    # Asymmetric boundary rule:
                    # - Upgrading a restricted worker (`skip_permissions=False`) to `full-access`
                    #   (`want_skip=True`) while protected is safe because every tool call still
                    #   routes through GA-Hub's `evaluate_permission()`. Hot-upgrade in place so
                    #   active/background subagents and follow-up messages are never deadlocked.
                    # - Downgrading a `--dangerously-skip-permissions` worker while protected
                    #   MUST still be rejected because GA-Hub cannot intercept its tool calls.
                    if (
                        worker.workspace == workspace
                        and not worker._closed
                        and not worker._dirty
                        and not worker._retired
                        and not worker._abort_event.is_set()
                        and not getattr(worker, "skip_permissions", False)
                        and want_skip
                    ):
                        worker.last_used = time.monotonic()
                        upgraded_worker = worker
                    elif getattr(worker, "skip_permissions", False) and not want_skip:
                        raise AgyProfileError(
                            409,
                            "当前全放行进程仍有活跃任务、后台子代理或待审批项，无法直接降级权限，请先停止后台子代理或强制重连会话。",
                            code=agy_profile.AGY_ERR_RUN_ACTIVE,
                        )
                    else:
                        raise AgyProfileError(
                            409,
                            "当前会话仍有活跃任务、后台子代理或待审批项，无法切换运行进程，请等待完成或先停止。",
                            code=agy_profile.AGY_ERR_RUN_ACTIVE,
                        )
                else:
                    upgraded_worker = None
                    detached = self._detach_workers_locked([key])
            if upgraded_worker is not None:
                upgraded_worker.apply_live_policy("accept-edits", "full-access")
                return upgraded_worker
            self._close_detached(detached)
        try:
            evicted_count = self._evict_excess_idle_workers(exclude={key})
            if evicted_count:
                _append_log(f"Evicted {evicted_count} excess idle Agy ACP worker(s)")
        except Exception:
            log.debug("Failed closing evicted idle Agy ACP worker(s)", exc_info=True)
        return worker

    def _record_models(self, profile_id: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        try:
            saved = agy_models.save_profile_catalog(profile_id, items, source="acp", prune_missing=True)
        except OSError:
            saved = [dict(i) for i in items]
        with self._lock:
            if saved:
                self._cached_models[profile_id] = saved

    def _record_commands(self, profile_id: str, commands: list[dict[str, Any]]) -> None:
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for cmd in commands:
            if not isinstance(cmd, dict):
                continue
            name = str(cmd.get("name") or "").strip().lstrip("/")
            if not name or name in seen:
                continue
            seen.add(name)
            entry: dict[str, Any] = {"name": name}
            desc = str(cmd.get("description") or "").strip()
            if desc:
                entry["description"] = desc
            inp = cmd.get("input")
            if isinstance(inp, dict) and str(inp.get("hint") or "").strip():
                entry["hint"] = str(inp["hint"]).strip()
            cleaned.append(entry)
        with self._lock:
            self._cached_commands[profile_id] = cleaned

    def has_cached_commands(self, profile_id: str | None = None) -> bool:
        pid = profile_id or agy_profile.snapshot()[0]
        with self._lock:
            return pid in self._cached_commands

    def commands(self, profile_id: str | None = None) -> list[dict[str, Any]]:
        pid = profile_id or agy_profile.snapshot()[0]
        with self._lock:
            cached = self._cached_commands.get(pid)
            if cached is not None:
                return list(cached)
        return [
            {"name": "plan", "description": "先进行调研并生成结构化方案", "hint": "<目标>"},
            {"name": "compact", "description": "压缩当前对话上下文以节省额度"},
        ]

    def session_connected(self, db_key: str, session_id: str) -> bool:
        with self._lock:
            return any(
                k[0] == db_key and k[2] == session_id and w.is_alive()
                for k, w in self._workers.items()
            )

    def set_async_wakeup_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, dict[str, Any]], None] | None,
        *,
        on_disconnect: Callable[[AgySessionWorker, dict[str, Any]], None] | None = None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._async_wakeup_handlers.pop(db_key, None)
            else:
                self._async_wakeup_handlers[db_key] = handler
            if on_disconnect is None:
                self._async_disconnect_handlers.pop(db_key, None)
            else:
                self._async_disconnect_handlers[db_key] = on_disconnect
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_async_wakeup = (
                    (lambda w, ctx, key_db=db_key: self._dispatch_async_wakeup(key_db, w, ctx))
                    if handler is not None
                    else None
                )
                worker._on_async_disconnect = (
                    (lambda w, ctx, key_db=db_key: self._dispatch_async_disconnect(key_db, w, ctx))
                    if on_disconnect is not None
                    else None
                )

    def _dispatch_async_wakeup(self, db_key: str, worker: AgySessionWorker, ctx: dict[str, Any]) -> None:
        with self._lock:
            handler = self._async_wakeup_handlers.get(db_key)
        if handler is None:
            worker.abort_watch_waking()
            return
        try:
            handler(worker, ctx)
        except Exception:
            log.exception("Async subagent wakeup handler failed for session %s", worker.session_id)
            worker.abort_watch_waking()

    def set_approval_changed_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._approval_changed_handlers.pop(db_key, None)
            else:
                self._approval_changed_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_approval_changed = (
                    (lambda w, key_db=db_key: self._dispatch_approval_changed(key_db, w))
                    if handler is not None
                    else None
                )

    def _dispatch_approval_changed(self, db_key: str, worker: AgySessionWorker) -> None:
        with self._lock:
            handler = self._approval_changed_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker)
            except Exception:
                log.debug("Approval changed handler failed for session %s", worker.session_id, exc_info=True)

    def set_session_title_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, str], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._session_title_handlers.pop(db_key, None)
            else:
                self._session_title_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_session_title = (
                    (lambda w, title, key_db=db_key: self._dispatch_session_title(key_db, w, title))
                    if handler is not None
                    else None
                )

    def _dispatch_session_title(self, db_key: str, worker: AgySessionWorker, title: str) -> None:
        with self._lock:
            handler = self._session_title_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, title)
            except Exception:
                log.debug("Session title handler failed for session %s", worker.session_id, exc_info=True)

    def set_session_mode_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, str], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._session_mode_handlers.pop(db_key, None)
            else:
                self._session_mode_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_session_mode = (
                    (lambda w, mode, key_db=db_key: self._dispatch_session_mode(key_db, w, mode))
                    if handler is not None
                    else None
                )

    def _dispatch_session_mode(self, db_key: str, worker: AgySessionWorker, mode: str) -> None:
        with self._lock:
            handler = self._session_mode_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, mode)
            except Exception:
                log.debug("Session mode handler failed for session %s", worker.session_id, exc_info=True)

    def set_session_context_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, int, int], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._session_context_handlers.pop(db_key, None)
            else:
                self._session_context_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_session_context = (
                    (lambda w, used, size, key_db=db_key: self._dispatch_session_context(key_db, w, used, size))
                    if handler is not None
                    else None
                )

    def _dispatch_session_context(
        self,
        db_key: str,
        worker: AgySessionWorker,
        used: int,
        size: int,
    ) -> None:
        with self._lock:
            handler = self._session_context_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, used, size)
            except Exception:
                log.debug("Session context handler failed for session %s", worker.session_id, exc_info=True)

    def set_watch_state_handler(
        self,
        db_key: str,
        handler: Callable[[AgySessionWorker, dict[str, Any]], None] | None,
    ) -> None:
        with self._lock:
            if handler is None:
                self._watch_state_handlers.pop(db_key, None)
            else:
                self._watch_state_handlers[db_key] = handler
            for (w_db, _, _), worker in self._workers.items():
                if w_db != db_key:
                    continue
                worker._on_watch_state_changed = (
                    (lambda w, info, key_db=db_key: self._dispatch_watch_state_changed(key_db, w, info))
                    if handler is not None
                    else None
                )

    def _dispatch_watch_state_changed(
        self,
        db_key: str,
        worker: AgySessionWorker,
        info: dict[str, Any],
    ) -> None:
        with self._lock:
            handler = self._watch_state_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, info)
            except Exception:
                log.debug("Watch state handler failed for session %s", worker.session_id, exc_info=True)

    def _dispatch_async_disconnect(self, db_key: str, worker: AgySessionWorker, ctx: dict[str, Any]) -> None:
        with self._lock:
            handler = self._async_disconnect_handlers.get(db_key)
        if handler is not None:
            try:
                handler(worker, ctx)
            except Exception:
                log.debug("Async disconnect handler failed for session %s", worker.session_id, exc_info=True)

    def session_subagent_summary(self, db_key: str, session_id: str) -> dict[str, Any]:
        target_worker: AgySessionWorker | None = None
        acp_sid: str | None = None
        watching = False
        with self._lock:
            for (w_db, _, w_sid), worker in self._workers.items():
                if w_db == db_key and w_sid == session_id and worker.is_alive() and not worker._dirty:
                    watching = worker.is_background_watching()
                    target_worker = worker
                    if isinstance(worker.acp_session_id, str) and worker.acp_session_id:
                        acp_sid = worker.acp_session_id
                        break
        if not acp_sid:
            out = _serialize_subagent_summary(None)
            out["background_watching"] = watching
            return out
        tracker = getattr(target_worker, "subagent_tracker", None) if target_worker is not None else None
        summary = (
            tracker.snapshot(agy_profile.workspace_app_data_dir(), acp_sid)
            if tracker is not None
            else summarize_session_subagents_on_disk(agy_profile.workspace_app_data_dir(), acp_sid)
        )
        out = _serialize_subagent_summary(summary if summary.has_live else None)
        out["background_watching"] = watching
        return out

    def session_grants(self, db_key: str, session_id: str) -> list[str]:
        grants: set[str] = set()
        with self._lock:
            stored = self._session_grants.get((db_key, session_id))
            if stored is not None:
                snap = stored.snapshot()
                if "*" in snap:
                    return ["*"]
                grants.update(snap)
            for (w_db, _, w_sid), worker in self._workers.items():
                if w_db == db_key and w_sid == session_id:
                    snap = worker.grants.snapshot()
                    if "*" in snap:
                        return ["*"]
                    grants.update(snap)
        return sorted(grants)

    def clear_session_grants(self, db_key: str, session_id: str, kind: str | None = None) -> list[str]:
        with self._lock:
            stored = self._session_grants.get((db_key, session_id))
            if stored is not None:
                stored.clear(kind)
            for (w_db, _, w_sid), worker in self._workers.items():
                if w_db == db_key and w_sid == session_id:
                    worker.grants.clear(kind)
        return self.session_grants(db_key, session_id)

    def forget_session_grants(self, db_key: str, session_id: str) -> None:
        with self._lock:
            self._session_grants.pop((db_key, session_id), None)

    def register_turn(self, db_path: Path, run_id: str, worker: AgySessionWorker) -> None:
        with self._lock:
            self._require_workers_available_locked()
            if self._workers.get((str(db_path), worker.profile_id, worker.session_id)) is not worker:
                raise AgyProfileError(
                    409,
                    "Agy 会话已关闭，请重试",
                    code=agy_profile.AGY_ERR_RUNTIME_NOT_READY,
                    retryable=True,
                )
            self._active_turns[(db_path, run_id)] = worker

    def unregister_turn(self, db_path: Path, run_id: str) -> None:
        with self._lock:
            self._active_turns.pop((db_path, run_id), None)

    def active_turn_approval(self, db_path: Path, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
            if worker is None:
                return None
            approvals = getattr(worker, "approvals", None)
            if approvals is not None:
                return approvals.first_view()
            turn = worker.active_turn
            return turn.current_approval() if turn else None

    def session_pending_approvals(self, db_key: str, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            workers = [
                w
                for (w_db, _, w_sid), w in self._workers.items()
                if w_db == db_key and w_sid == session_id and not getattr(w, "_closed", False)
            ]
        views: list[dict[str, Any]] = []
        for worker in workers:
            approvals = getattr(worker, "approvals", None)
            if approvals is not None:
                views.extend(approvals.list_views())
            elif worker.active_turn is not None:
                single = worker.active_turn.current_approval()
                if single is not None:
                    views.append(single)
        return views

    def update_session_policy(
        self,
        db_key: str,
        session_id: str,
        *,
        mode: str | None = None,
        permission_mode: str | None = None,
    ) -> dict[str, Any]:
        """Synchronize updated session execution/permission policy onto live worker(s)."""
        with self._lock:
            workers = [
                w
                for (w_db, _, w_sid), w in self._workers.items()
                if w_db == db_key and w_sid == session_id and not getattr(w, "_closed", False)
            ]
        applied = False
        requires_restart = False
        auto_approved = 0
        for worker in workers:
            fn = getattr(worker, "apply_live_policy", None)
            if not callable(fn):
                continue
            res = fn(mode, permission_mode)
            if res.get("applied"):
                applied = True
            if res.get("requires_restart"):
                requires_restart = True
            auto_approved += int(res.get("auto_approved") or 0)
        return {
            "applied": applied,
            "requires_restart": requires_restart,
            "auto_approved": auto_approved,
        }

    def approve_session(
        self,
        db_key: str,
        session_id: str,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> bool:
        with self._lock:
            workers = [
                w
                for (w_db, _, w_sid), w in self._workers.items()
                if w_db == db_key and w_sid == session_id and not getattr(w, "_closed", False)
            ]
        for worker in workers:
            approvals = getattr(worker, "approvals", None)
            if approvals is not None and approvals.decide(approval_id, decision, option_id=option_id, persist=persist):
                return True
            if worker.active_turn is not None and worker.active_turn.decide(approval_id, decision, option_id=option_id):
                return True
        return False

    def approve_turn(
        self,
        db_path: Path,
        run_id: str,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> bool:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
        if worker is None:
            return False
        approvals = getattr(worker, "approvals", None)
        if approvals is not None and approvals.decide(approval_id, decision, option_id=option_id, persist=persist):
            return True
        turn = worker.active_turn
        if turn is None:
            return False
        return turn.decide(approval_id, decision, option_id=option_id)

    def retire_worker(self, db_key: str, worker: AgySessionWorker, *, force: bool = True) -> None:
        key = (db_key, worker.profile_id, worker.session_id)
        _append_log(
            f"manager retire_worker session={worker.session_id} acp_sid={worker.acp_session_id} "
            f"force={force} dirty={worker._dirty}"
        )
        with self._lock:
            detached = self._detach_workers_locked([key]) if self._workers.get(key) is worker else []
        if detached:
            self._close_detached(detached, force=force)
        else:
            if force:
                try:
                    worker.close(force=True)
                except TypeError:
                    worker.force_abort()
                    worker.close()
            else:
                worker.close()

    def cancel_turn(self, db_path: Path, run_id: str, *, force: bool = False) -> bool:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
            if worker is None:
                return False
            key = (str(db_path), worker.profile_id, worker.session_id)
            detached = (
                self._detach_workers_locked([key])
                if force and self._workers.get(key) is worker
                else []
            )
        if force:
            worker.force_abort("Agy 任务已强制终止")
            if detached:
                self._close_detached(detached, force=True)
            else:
                self.retire_worker(str(db_path), worker, force=True)
            return True
        worker.cancel_turn(force=False)
        if worker._dirty:
            threading.Thread(
                target=self.retire_worker,
                args=(str(db_path), worker),
                kwargs={"force": True},
                daemon=True,
            ).start()
        return True

    def close_session(self, db_key: str, session_id: str, *, force: bool = False) -> None:
        with self._lock:
            keys = [k for k in self._workers if k[0] == db_key and k[2] == session_id]
            protected_workers = [
                self._workers[k]
                for k in keys
                if self._worker_protection_reason(self._workers[k], refresh_disk=False) is not None
            ]
            if protected_workers and not force:
                raise AgyProfileError(
                    409,
                    "当前有正在运行的任务、后台子代理或待审批项，请先停止后再重连会话。",
                    code=agy_profile.AGY_ERR_RUN_ACTIVE,
                )
            workers = self._detach_workers_locked(keys)
        if force:
            for protected_worker in protected_workers:
                protected_worker.force_abort("Agy 会话已强制重连")
        self._close_detached(workers, force=force)

    def steer_turn(
        self,
        db_path: Path,
        run_id: str,
        *,
        prompt_text: str,
        staged_paths: list[Path],
        attachments: list[dict[str, Any]],
        allowed_roots: list[Path],
    ) -> dict[str, Any]:
        with self._lock:
            worker = self._active_turns.get((db_path, run_id))
        if worker is None:
            raise AgyProfileError(409, "当前任务已结束，请直接发送新消息。")
        return worker.steer_turn(
            prompt_text=prompt_text,
            staged_paths=staged_paths,
            attachments=attachments,
            allowed_roots=allowed_roots,
        )

    def list_workers(self, db_key: str | None = None, *, now: float | None = None) -> list[dict[str, Any]]:
        current = time.monotonic() if now is None else now
        candidates: list[tuple[AgySessionWorker, bool]] = []
        seen_workers: set[int] = set()
        idle_ttl = int(self._idle_ttl)
        with self._lock:
            self._prune_retiring_locked()
            for (w_db, _, _), worker in list(self._workers.items()):
                if db_key is not None and w_db != db_key:
                    continue
                seen_workers.add(id(worker))
                candidates.append((worker, False))
            for (w_db, _, _), (worker, _) in list(self._retiring.items()):
                if db_key is not None and w_db != db_key:
                    continue
                if id(worker) in seen_workers:
                    continue
                candidates.append((worker, True))
        items: list[dict[str, Any]] = []
        for worker, is_retiring in candidates:
            snap = worker.snapshot(now=current)
            if is_retiring:
                snap["state"] = "retiring"
            snap["idle_ttl"] = idle_ttl
            items.append(snap)
        order = {"running": 0, "retiring": 1, "idle": 2, "stopped": 3}
        items.sort(key=lambda item: (order.get(item["state"], 9), -item["idle_seconds"]))
        return items



runtime = AgyRuntimeManager()
