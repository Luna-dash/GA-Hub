"""Model catalog fetching/parsing and profile/login management mixin for `AgyRuntimeManager`."""
from __future__ import annotations

import importlib
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from ..process_utils import hidden_process_kwargs
from . import agy_models, agy_pricing, agy_profile, child_job
from .agy_profile import AgyProfileError, CodeLoginFlow
from .agy_protocol import (
    client_info_for_version,
    extract_enriched_model_catalog_from_setup,
    extract_model_catalog_from_setup,
    is_auth_error_text,
)
from .agy_runtime_helpers import _sync_profile_tier_from_setup

log = logging.getLogger("server.services.agy_runtime")


def _rt():
    mod = sys.modules.get("server.services.agy_runtime")
    if mod is None:
        mod = importlib.import_module("server.services.agy_runtime")
    return mod



class _AgyRuntimeModelsAndProfilesMixin:
    """Model catalog discovery and profile/code-login flows mixed into `AgyRuntimeManager`."""

    @staticmethod
    def _parse_models_output(stdout: str) -> list[dict[str, Any]]:
        stripped = (stdout or "").strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            upstream = json.loads(stripped)
            if not isinstance(upstream, list):
                raise AgyProfileError(502, "Agy 返回了无效的模型目录")
            rows: list[tuple[str, str]] = []
            for row in upstream:
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                    rows.append((row["id"], str(row.get("display_name") or row["id"])))
        else:
            rows = []
            for raw_line in stripped.splitlines():
                line = raw_line.strip()
                if not line or line.lower().startswith("fetching available models"):
                    continue
                if "\t" in line:
                    mid, _, label = line.partition("\t")
                else:
                    parts = line.split(None, 1)
                    mid = parts[0]
                    label = parts[1] if len(parts) > 1 else mid
                mid = mid.strip()
                label = label.strip() or mid
                if mid:
                    rows.append((mid, label))
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for mid, label in rows:
            if mid not in seen:
                seen.add(mid)
                entry: dict[str, Any] = {"id": mid, "display_name": label}
                if agy_models.is_orchestrator_model(mid):
                    entry["is_orchestrator"] = True
                items.append(entry)
        return items

    def _fetch_acp_models(self, pid: str) -> list[dict[str, Any]]:
        """Probe official `agy acp` `session/new` for the curated runtime model catalog."""
        executable = agy_profile.agy_executable()
        agy_profile.require_agy_proxy()
        if pid == agy_profile.DEFAULT:
            agy_profile._seed_default_vault_if_empty()
        agy_profile.prepare_profile(pid)
        temp_dir = agy_profile.make_runtime_temp_dir(pid)
        agy_profile.register_runtime_temp_dir(temp_dir)
        probe_ws = temp_dir / "ws"
        probe_ws.mkdir(parents=True, exist_ok=True)
        proc: subprocess.Popen | None = None
        group: child_job.ProcessGroupHandle | None = None
        incoming: queue.Queue[dict[str, Any] | None] = queue.Queue()
        stderr_lines: list[str] = []
        with self._lock:
            known_version = self._cached_version
        try:
            env = agy_profile.clean_agy_env(pid, temp_dir=temp_dir, vault_only=True)
            cmd = [
                executable,
                "acp",
                "--gemini-dir",
                str(agy_profile.profile_vault_gemini_dir(pid)),
                "--app-data-dir",
                agy_profile.APP_DATA_DIR_NAME,
            ]
            proc = child_job.spawn(
                cmd,
                kind="agy-acp-probe",
                marker=executable,
                cwd=str(probe_ws),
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

            def _read_stdout() -> None:
                try:
                    if proc is None or proc.stdout is None:
                        return
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            frame = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(frame, dict):
                            incoming.put(frame)
                except OSError:
                    pass
                finally:
                    incoming.put(None)

            def _read_stderr() -> None:
                try:
                    if proc is None or proc.stderr is None:
                        return
                    for raw_line in proc.stderr:
                        text = raw_line.strip()
                        if text and len(stderr_lines) < 32:
                            stderr_lines.append(text)
                except OSError:
                    pass

            t_out = threading.Thread(target=_read_stdout, name="agy-acp-probe-out", daemon=True)
            t_err = threading.Thread(target=_read_stderr, name="agy-acp-probe-err", daemon=True)
            t_out.start()
            t_err.start()

            def _rpc_once(req_id: int, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
                if proc is None or proc.stdin is None:
                    raise AgyProfileError(503, "Agy ACP 探测通道不可用")
                frame = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False)
                try:
                    proc.stdin.write(frame + "\n")
                    proc.stdin.flush()
                except OSError as exc:
                    raise AgyProfileError(503, f"发送 Agy ACP 探测请求失败: {exc}") from exc
                deadline = time.monotonic() + timeout
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise AgyProfileError(503, f"Agy ACP {method} 探测超时")
                    try:
                        msg = incoming.get(timeout=rem)
                    except queue.Empty as exc:
                        raise AgyProfileError(503, f"Agy ACP {method} 探测超时") from exc
                    if msg is None:
                        detail = "；".join(stderr_lines[-3:]) if stderr_lines else "ACP 进程提前退出"
                        if re.search(r"please sign in|not logged in|login required|authentication required", detail, re.I):
                            raise AgyProfileError(409, "Agy 账号尚未登录，请先完成官方登录后重试")
                        raise AgyProfileError(503, f"Agy ACP 模型探测失败: {detail}")
                    if msg.get("id") != req_id:
                        continue
                    err = msg.get("error")
                    if isinstance(err, dict):
                        err_msg = str(err.get("message") or err)
                        err_code = err.get("code")
                        if err_code in (-32000, -32603) or is_auth_error_text(err_msg):
                            raise AgyProfileError(409, "Agy 账号尚未登录，请先完成官方登录后重试")
                        raise AgyProfileError(503, f"Agy ACP {method} 返回错误: {err_msg}")
                    res = msg.get("result")
                    return res if isinstance(res, dict) else {}

            _rpc_once(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": client_info_for_version(known_version),
                },
                timeout=8.0,
            )
            try:
                _rpc_once(2, "authenticate", {"methodId": "oauth-personal"}, timeout=10.0)
            except AgyProfileError as exc:
                if exc.status == 409:
                    raise
            started = _rpc_once(
                3,
                "session/new",
                {"cwd": str(probe_ws), "mcpServers": []},
                timeout=12.0,
            )
            _sync_profile_tier_from_setup(pid, started)
            items = extract_enriched_model_catalog_from_setup(started)
        except AgyProfileError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise AgyProfileError(503, f"Agy ACP 模型探测失败: {exc}") from exc
        finally:
            if proc is not None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                if group is not None:
                    group.terminate(proc.pid)
                    group.close()
                else:
                    child_job.terminate_tree(proc.pid)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                child_job.forget(proc.pid)
            elif group is not None:
                group.close()
            agy_profile.retire_runtime_temp_dir(temp_dir)
        if not items:
            raise AgyProfileError(502, "Agy ACP 未返回模型目录")
        return items

    def _fetch_cli_models(self, pid: str) -> list[dict[str, Any]]:
        executable = agy_profile.agy_executable()
        agy_profile.require_agy_proxy()
        if pid == agy_profile.DEFAULT:
            agy_profile._seed_default_vault_if_empty()
        agy_profile.prepare_profile(pid)
        temp_dir = agy_profile.make_runtime_temp_dir(pid)
        agy_profile.register_runtime_temp_dir(temp_dir)
        try:
            env = agy_profile.clean_agy_env(pid, temp_dir=temp_dir, vault_only=True)
            result = subprocess.run(
                [executable, "models"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=24,
                check=False,
                **hidden_process_kwargs(),
                env=env,
            )
            if result.returncode != 0:
                combined = f"{result.stdout or ''}\n{getattr(result, 'stderr', '') or ''}"
                if re.search(r"please sign in|not logged in|login required|authentication required", combined, re.I):
                    raise AgyProfileError(409, "Agy 账号尚未登录，请先完成官方登录后重试")
                raise AgyProfileError(503, "读取 Agy 模型目录失败，请检查 agy 安装和登录状态")
            items = self._parse_models_output(result.stdout)
        except AgyProfileError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise AgyProfileError(503, "读取 Agy 模型目录失败，请检查 agy 安装和登录状态") from exc
        finally:
            agy_profile.retire_runtime_temp_dir(temp_dir)
        if not items:
            raise AgyProfileError(502, "Agy 返回了空的模型目录")
        return items

    def models(
        self,
        profile_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        pid = profile_id or agy_profile.snapshot()[0]
        with self._lock:
            self._require_login_closed(pid)
            self._ensure_model_sync_locked()
            cached = self._cached_models.get(pid)
        disk_items, meta = agy_models.profile_catalog(pid)
        if not force_refresh:
            if disk_items and not meta["stale"]:
                with self._lock:
                    self._cached_models[pid] = list(agy_models.profile_catalog(pid, apply_legacy_filter=False)[0])
                return list(disk_items)
            if cached and not disk_items:
                filtered_cached, _ = agy_models.filter_legacy_catalog_items(cached)
                return filtered_cached

        acp_items: list[dict[str, Any]] = []
        acp_error: AgyProfileError | None = None
        try:
            acp_items = self._fetch_acp_models(pid)
        except AgyProfileError as exc:
            acp_error = exc

        if acp_items:
            try:
                saved = agy_models.save_profile_catalog(pid, acp_items, source="acp", prune_missing=True)
            except OSError:
                saved = list(acp_items)
            with self._lock:
                self._cached_models[pid] = list(saved)
            filtered, _ = agy_models.filter_legacy_catalog_items(saved)
            return filtered

        cli_items: list[dict[str, Any]] = []
        cli_error: AgyProfileError | None = None
        try:
            cli_items = self._fetch_cli_models(pid)
        except AgyProfileError as exc:
            cli_error = exc

        if cli_items:
            try:
                saved = agy_models.save_profile_catalog(pid, cli_items, source="cli", prune_missing=True)
            except OSError:
                saved = list(cli_items)
            with self._lock:
                self._cached_models[pid] = list(saved)
            filtered, _ = agy_models.filter_legacy_catalog_items(saved)
            return filtered

        chosen_error = (
            acp_error
            if (acp_error is not None and acp_error.status == 409)
            else (cli_error or acp_error)
        )
        if chosen_error is not None:
            try:
                agy_models.record_sync_error(str(chosen_error))
            except OSError:
                pass
            if not force_refresh and disk_items:
                with self._lock:
                    self._cached_models[pid] = list(agy_models.profile_catalog(pid, apply_legacy_filter=False)[0])
                return list(disk_items)
            raise chosen_error
        raise AgyProfileError(502, "Agy 返回了空的模型目录")

    def models_catalog_info(
        self,
        profile_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        pid = profile_id or agy_profile.snapshot()[0]
        items = self.models(pid, force_refresh=force_refresh)
        _, meta = agy_models.profile_catalog(pid)
        return {
            "items": items,
            "synced_at": meta.get("synced_at"),
            "next_sync_at": meta.get("next_sync_at"),
            "stale": bool(meta.get("stale")),
            "source": meta.get("source"),
            "filtered_legacy_count": int(meta.get("filtered_legacy_count") or 0),
            "default_model": meta.get("default_model"),
            "default_effort": meta.get("default_effort"),
        }

    def sync_models(self, profile_id: str | None = None) -> dict[str, Any]:
        pid = profile_id or agy_profile.snapshot()[0]
        return self.models_catalog_info(pid, force_refresh=True)

    # ── Profile management operations ──

    def add_profile(self, name: str):
        with self._lock:
            return agy_profile.add(name)

    def capture_profile(self, name: str):
        with self._lock:
            self._require_login_closed(agy_profile.DEFAULT)
            return agy_profile.capture_default(name)

    def rename_profile(self, profile_id: str, name: str):
        with self._lock:
            return agy_profile.rename(profile_id, name)

    def set_profile_tier(self, profile_id: str, account_tier: str | None) -> dict[str, Any]:
        with self._lock:
            return agy_profile.set_account_tier(profile_id, account_tier)

    @contextmanager
    def _profile_change(self, profile_id: str):
        with self._lock:
            self._require_login_closed(profile_id)
            if self._has_protected_workers_locked(profile_id=profile_id) is not None:
                raise AgyProfileError(409, "请先等待该 Agy 账号的任务或后台子代理结束")
            self._changing_profiles.add(profile_id)
            workers = self._detach_workers_locked([k for k in self._workers if k[1] == profile_id])
        try:
            self._close_detached(workers)
            with self._lock:
                self._require_workers_available_locked()
                self._require_profile_exited_locked(profile_id)
                self._cached_models.pop(profile_id, None)
                self._cached_commands.pop(profile_id, None)
                yield
        finally:
            with self._lock:
                self._changing_profiles.discard(profile_id)

    def _require_profile_exited_locked(self, profile_id: str) -> None:
        self._prune_retiring_locked()
        if any(key[1] == profile_id for key in self._retiring):
            raise AgyProfileError(409, "Agy 账号的旧进程仍在退出，请稍后重试")

    def delete_profile(self, profile_id: str) -> None:
        with self._profile_change(profile_id):
            agy_profile.delete(profile_id)
        try:
            agy_models.clear_profile_catalog(profile_id)
        except OSError:
            pass

    def set_profile_orchestrator(
        self,
        profile_id: str,
        *,
        planner: str | None = None,
        executor: str | None = None,
    ) -> dict[str, str | None]:
        saved = agy_profile.set_orchestrator_settings(profile_id, planner=planner, executor=executor)
        with self._lock:
            idle_keys = [
                k for k, w in self._workers.items()
                if self._worker_protection_reason(w, refresh_disk=False) is None
            ]
            workers = self._detach_workers_locked(idle_keys)
        self._close_detached(workers)
        return saved

    def ensure_orchestrator_roles(
        self,
        db_key: str,
        profile_id: str,
        session_id: str,
        *,
        planner: str | None,
        executor: str | None,
    ) -> None:
        clean_planner = planner.strip() if isinstance(planner, str) and planner.strip() else None
        clean_executor = executor.strip() if isinstance(executor, str) and executor.strip() else None
        target = (clean_planner, clean_executor)
        current = agy_profile.get_orchestrator_settings(profile_id)
        current_roles = (current.get("planner"), current.get("executor"))
        if current_roles != target:
            agy_profile.set_orchestrator_settings(profile_id, planner=clean_planner, executor=clean_executor)
        target_key = (db_key, profile_id, session_id)
        with self._lock:
            worker = self._workers.get(target_key)
            stale_keys = (
                [target_key]
                if (
                    worker is not None
                    and self._worker_protection_reason(worker, refresh_disk=False) is None
                    and getattr(worker, "proc", None) is not None
                    and getattr(worker, "loaded_orchestrator", None) != target
                )
                else []
            )
            workers = self._detach_workers_locked(stale_keys)
        self._close_detached(workers)

    def clear_profile_credentials(self, profile_id: str) -> dict[str, Any]:
        with self._profile_change(profile_id):
            return agy_profile.clear_credentials(profile_id)

    def switch_profile(self, profile_id: str) -> None:
        with self._lock:
            active, profiles = agy_profile.snapshot()
            if not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到 Agy 账号")
            if active == profile_id:
                return
            self._require_login_closed(active, profile_id)
            if self._has_protected_workers_locked() is not None:
                raise AgyProfileError(409, "当前有正在运行的任务、后台子代理或待审批项，请等待结束或先停止后再切换账号")
            self._switching_profile = True
            workers = self._detach_workers_locked(list(self._workers))
        try:
            self._close_detached(workers)
            with self._lock:
                self._prune_retiring_locked()
                if self._retiring:
                    raise AgyProfileError(409, "Agy 旧会话进程仍在退出，请稍后重试")
                try:
                    agy_profile.sync_workspace_credentials_to_vault(active)
                except Exception:
                    log.debug("Failed syncing previous account credentials before switch", exc_info=True)
                # Activate workspace credentials BEFORE persisting selection so a Windows lock failure
                # never tears profiles.json away from the active workspace credentials.
                agy_profile.activate_profile_in_workspace(profile_id)
                try:
                    agy_profile.select(profile_id)
                except Exception:
                    try:
                        agy_profile.activate_profile_in_workspace(active, force_reload=True)
                    except Exception:
                        log.warning("Failed rolling back workspace credentials to %s after select error", active, exc_info=True)
                    raise
                self._cached_models.pop(profile_id, None)
                self._cached_commands.clear()
        finally:
            with self._lock:
                self._switching_profile = False
        _rt()._append_log(f"Switched active Agy account to {profile_id}")

    @staticmethod
    def _watch_login_process(
        profile_id: str,
        proc: subprocess.Popen,
        flow: CodeLoginFlow | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        # Do not tie lock ownership to manager bookkeeping: cancellation and
        # shutdown may clear their references before the child actually exits.
        def watch() -> None:
            try:
                if flow is not None:
                    flow.watch()
            finally:
                proc.wait()
                child_job.forget(proc.pid)
                try:
                    if on_exit is not None:
                        on_exit()
                except Exception:
                    log.debug("Login post-exit workspace sync skipped", exc_info=True)
                finally:
                    agy_profile.release_profile_lock(profile_id)

        try:
            threading.Thread(target=watch, daemon=True).start()
        except RuntimeError:
            child_job.terminate_tree(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.error("Agy login did not exit; retaining profile lock for %s", profile_id)
            else:
                child_job.forget(proc.pid)
                if flow is not None and flow.temp_dir is not None:
                    agy_profile.retire_runtime_temp_dir(flow.temp_dir)
                agy_profile.release_profile_lock(profile_id)
            raise

    def _on_profile_login_finished(self, profile_id: str) -> None:
        if not agy_profile.has_local_credentials(profile_id):
            return
        agy_profile.record_auth_state(profile_id, "authenticated")
        idle_workers: list[tuple[AgySessionWorker, threading.Event]] = []
        with self._lock:
            active, _ = agy_profile.snapshot()
            can_activate = active == profile_id and self._has_protected_workers_locked() is None
            if can_activate:
                idle_keys = [
                    k for k, w in self._workers.items()
                    if k[1] == profile_id and self._worker_protection_reason(w, refresh_disk=False) is None
                ]
                idle_workers = self._detach_workers_locked(idle_keys)
        if idle_workers:
            try:
                self._close_detached(idle_workers)
            except Exception:
                log.warning("Failed retiring idle Agy workers after profile %s login", profile_id, exc_info=True)
        if can_activate:
            agy_profile.activate_profile_in_workspace(profile_id, force_reload=True)

    def login_profile(self, profile_id: str) -> None:
        with self._lock:
            if os.name != "nt":
                raise AgyProfileError(501, "从 GA-Hub 打开独立窗口仅支持 Windows，请使用应用内 Google 授权码登录")
            _, profiles = agy_profile.snapshot()
            if not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到 Agy 账号")
            self._require_login_closed()
            self._require_login_closed(profile_id)
            self._require_profile_exited_locked(profile_id)
            if self._has_protected_workers_locked() is not None:
                raise AgyProfileError(409, "请等当前任务或后台子代理结束后再打开官方登录窗口")
            executable = agy_profile.agy_executable()
            agy_profile.require_agy_proxy()
            agy_profile.clear_host_import_disabled(profile_id)
            agy_profile.claim_profile_lock(profile_id)
            try:
                agy_profile.prepare_profile(profile_id)
                env = agy_profile.clean_agy_env(profile_id, vault_only=True)
                cwd = agy_profile.profile_vault_home(profile_id)
                proc = child_job.spawn(
                    [executable],
                    kind="agy-login",
                    marker=executable,
                    cwd=str(cwd),
                    env=env,
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
                login_group = child_job.create_process_group(proc)
            except BaseException as exc:
                agy_profile.release_profile_lock(profile_id)
                if isinstance(exc, OSError):
                    raise AgyProfileError(503, "无法打开官方 agy 登录窗口") from exc
                raise
            self._watch_login_process(
                profile_id,
                proc,
                on_exit=lambda pid=profile_id, grp=login_group: (grp.close(), self._on_profile_login_finished(pid)),
            )
            self._login = proc
            self._login_group = login_group
            self._login_profile = profile_id

    def start_code_login(self, profile_id: str) -> dict[str, Any]:
        """Start T3 Code's cross-platform `agy acp --login` flow."""
        with self._lock:
            active, profiles = agy_profile.snapshot()
            if not any(p.id == profile_id for p in profiles):
                raise AgyProfileError(404, "找不到 Agy 账号")
            if active == profile_id and self._has_protected_workers_locked(profile_id=profile_id) is not None:
                raise AgyProfileError(409, "请先等待当前任务或后台子代理结束后再重新登录当前账号")
            self._require_login_closed()
            self._require_login_closed(profile_id)
            self._require_profile_exited_locked(profile_id)
            executable = agy_profile.agy_executable()
            agy_profile.require_agy_proxy()
            agy_profile.clear_host_import_disabled(profile_id)
            agy_profile.claim_profile_lock(profile_id)
            temp_dir = None
            try:
                agy_profile.prepare_profile(profile_id)
                temp_dir = agy_profile.make_runtime_temp_dir(profile_id)
                agy_profile.register_runtime_temp_dir(temp_dir)
                env = agy_profile.clean_agy_env(profile_id, temp_dir=temp_dir, headless_login=True)
                cmd = agy_profile.acp_spawn_command(executable, profile_id, login=True)
                proc = child_job.spawn(
                    cmd,
                    kind="agy-code-login",
                    marker=executable,
                    cwd=str(agy_profile.profile_vault_gemini_dir(profile_id)),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **hidden_process_kwargs(),
                )
            except BaseException as exc:
                if temp_dir is not None:
                    agy_profile.retire_runtime_temp_dir(temp_dir)
                agy_profile.release_profile_lock(profile_id)
                if isinstance(exc, OSError):
                    raise AgyProfileError(503, "无法启动 agy 登录流程") from exc
                raise
            code_group = child_job.create_process_group(proc)
            flow = CodeLoginFlow(
                flow_id=uuid4().hex,
                profile_id=profile_id,
                process=proc,
                temp_dir=temp_dir,
                process_group=code_group,
            )
            self._watch_login_process(
                profile_id,
                proc,
                flow,
                on_exit=lambda pid=profile_id: self._on_profile_login_finished(pid),
            )
            self._code_login = flow

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            state = flow.public_state()
            if state["authorization_url"] or state["phase"] in ("failed", "cancelled", "completed"):
                return state
            time.sleep(0.1)
        return flow.public_state()

    def code_login_status(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            flow = self._code_login
        if flow is None or flow.flow_id != flow_id:
            raise AgyProfileError(404, "登录流程不存在或已失效")
        return flow.public_state()

    def submit_code_login(self, flow_id: str, code: str) -> dict[str, Any]:
        with self._lock:
            flow = self._code_login
        if flow is None or flow.flow_id != flow_id:
            raise AgyProfileError(404, "登录流程不存在或已失效")
        flow.submit_code(code)
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            state = flow.public_state()
            if state["phase"] in ("completed", "failed", "cancelled"):
                return state
            time.sleep(0.15)
        return flow.public_state()

    def cancel_code_login(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            flow = self._code_login
            if flow is None or flow.flow_id != flow_id:
                raise AgyProfileError(404, "登录流程不存在或已失效")
            self._code_login = None
        flow.cancel(reason="已取消 Google 授权码登录")
        return flow.public_state()
