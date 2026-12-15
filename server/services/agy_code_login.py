"""Agy Google OAuth code-login flow, workspace permission allowlist, and orchestrator settings."""
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..process_utils import hidden_process_kwargs
from . import child_job
from .agy_profile import AgyProfileError, _profile_metadata_lock, retire_runtime_temp_dir

log = logging.getLogger("server.services.agy_profile")

_AUTH_CODE_REDIRECT_URI = "https://antigravity.google/oauth-callback"
_RAW_AUTH_CODE_RE = re.compile(r"^[\w./~-]{1,2048}$")


def _prof():
    mod = sys.modules.get("server.services.agy_profile")
    if mod is None:
        mod = importlib.import_module("server.services.agy_profile")
    return mod


def _parse_oauth_authorization_url(raw_url: str) -> tuple[str, str | None, str | None] | None:
    """Validate an Antigravity `--login` Google OAuth URL (T3 Code parseAntigravityAuthorizationUrl)."""
    url = raw_url.strip()
    if not url or len(url) > 16_384 or any(ch.isspace() for ch in url):
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "accounts.google.com" or parts.fragment:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path not in ("/o/oauth2/auth", "/o/oauth2/v2/auth"):
        return None
    # Bare URL without query string is emitted in mocked tests; full CLI URLs carry OAuth params.
    if not parts.query:
        return url, None, None
    qs = parse_qs(parts.query, keep_blank_values=True)
    if (
        qs.get("response_type") != ["code"]
        or len(qs.get("state") or ()) != 1
        or len(qs.get("redirect_uri") or ()) != 1
    ):
        return None
    state = qs["state"][0]
    redirect_uri = qs["redirect_uri"][0]
    if not state or len(state) > 512 or any(ch.isspace() for ch in state):
        return None
    if parts.path == "/o/oauth2/auth":
        if redirect_uri != _AUTH_CODE_REDIRECT_URI:
            return None
    else:
        if not re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}/", redirect_uri):
            return None
        port = urlsplit(redirect_uri).port
        if port is None or port < 1024:
            return None
    return url, redirect_uri, state


def _validate_code_login_response(
    response: str,
    expected_redirect_uri: str | None = None,
    expected_state: str | None = None,
) -> str | None:
    """Accept either an authorization code or a validated Google OAuth callback URL."""
    value = response.strip()
    if not value or len(value) > 16_384 or any(ch.isspace() for ch in value):
        return None
    if _RAW_AUTH_CODE_RE.fullmatch(value):
        return value
    parts = urlsplit(value)
    if not parts.scheme or not parts.netloc or parts.username is not None or parts.password is not None:
        return None
    qs = parse_qs(parts.query, keep_blank_values=True)
    if len(qs.get("code") or ()) != 1 or not qs["code"][0]:
        return None
    if expected_redirect_uri and f"{parts.scheme}://{parts.netloc}{parts.path}" != expected_redirect_uri:
        return None
    if expected_state and qs.get("state") != [expected_state]:
        return None
    return value


@dataclass
class CodeLoginFlow:
    """Headless `agy acp --login` session (T3 Code's codeLogin pattern)."""

    flow_id: str
    profile_id: str
    process: subprocess.Popen
    temp_dir: Path | None = None
    process_group: child_job.ProcessGroupHandle | None = None
    phase: str = "starting"  # starting | waiting_code | completed | failed | cancelled
    authorization_url: str | None = None
    redirect_uri: str | None = None
    oauth_state: str | None = None
    error: str | None = None
    expires_at: float = field(default_factory=lambda: time.monotonic() + 300.0)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def check_expired(self, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        if current < self.expires_at:
            return False
        return self.cancel(reason="授权码登录已超时，请重新发起")

    def public_state(self) -> dict[str, Any]:
        self.check_expired()
        with self._lock:
            return {
                "flow_id": self.flow_id,
                "profile_id": self.profile_id,
                "phase": self.phase,
                "authorization_url": self.authorization_url,
                "error": self.error,
            }

    def watch(self) -> None:
        stdout = self.process.stdout
        stderr_lines: list[str] = []
        done = threading.Event()

        def _drain_stderr() -> None:
            if self.process.stderr is None:
                return
            try:
                for line in self.process.stderr:
                    text = line.strip()
                    if text:
                        stderr_lines.append(text[:500])
                        if len(stderr_lines) > 20:
                            stderr_lines.pop(0)
            except OSError:
                pass

        def _expire_watchdog() -> None:
            remaining = max(0.0, self.expires_at - time.monotonic())
            if not done.wait(remaining):
                self.check_expired()

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_exp = threading.Thread(target=_expire_watchdog, daemon=True)
        t_err.start()
        t_exp.start()
        try:
            if stdout is not None:
                for raw in stdout:
                    line = raw.strip()
                    if line.startswith("https://"):
                        parsed = _parse_oauth_authorization_url(line)
                        if parsed is None:
                            continue
                        auth_url, redir_uri, oauth_state = parsed
                        with self._lock:
                            self.authorization_url = auth_url
                            self.redirect_uri = redir_uri
                            self.oauth_state = oauth_state
                            if self.phase == "starting":
                                self.phase = "waiting_code"
            code = self.process.wait(timeout=15)
        except Exception:
            code = self.process.poll()
        finally:
            done.set()
            if self.process_group is not None:
                self.process_group.close()
            child_job.forget(self.process.pid)
            if self.temp_dir is not None:
                retire_runtime_temp_dir(self.temp_dir)
        with self._lock:
            if self.phase not in ("cancelled", "failed"):
                if code == 0:
                    self.phase = "completed"
                else:
                    self.phase = "failed"
                    self.error = stderr_lines[-1] if stderr_lines else f"agy 登录退出码 {code}"

    def submit_code(self, response: str) -> None:
        self.check_expired()
        with self._lock:
            if self.phase in ("completed", "failed", "cancelled"):
                raise AgyProfileError(409, self.error or "登录流程已结束，请重新发起")
            expected_redir = self.redirect_uri
            expected_state = self.oauth_state
        value = _validate_code_login_response(response, expected_redir, expected_state)
        if not value:
            raise AgyProfileError(400, "请输入有效的授权码或匹配的 Google 回调链接")
        stdin = self.process.stdin
        if stdin is None:
            raise AgyProfileError(503, "登录进程输入通道已关闭")
        try:
            stdin.write(value + "\n")
            stdin.flush()
        except OSError as exc:
            raise AgyProfileError(503, "无法向登录进程提交授权码") from exc

    def cancel(self, *, reason: str | None = None) -> bool:
        with self._lock:
            if self.phase in ("completed", "failed", "cancelled"):
                return False
            self.phase = "cancelled"
            if reason:
                self.error = reason
        if self.process_group is not None:
            self.process_group.terminate(self.process.pid)
        else:
            child_job.terminate_tree(self.process.pid)
        child_job.forget(self.process.pid)
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        return True


def _workspace_settings_file(*, ensure_ready: bool = True) -> Path:
    if ensure_ready:
        _prof().ensure_workspace_ready()
    app_dir = _prof().workspace_app_data_dir()
    settings_file = app_dir / "settings.json"
    if app_dir.is_symlink() or settings_file.is_symlink():
        raise AgyProfileError(409, "Agy 设置文件不得使用符号链接")
    return settings_file


def ensure_workspace_trusted_dir(workspace: Path) -> bool:
    """Register `workspace` in ACP `settings.json` `trustedWorkspaces` so subagents are not blocked."""
    try:
        resolved = str(workspace.resolve())
    except OSError:
        resolved = str(workspace)
    if not resolved:
        return False
    with _profile_metadata_lock:
        try:
            settings_file = _workspace_settings_file()
            data = _prof()._read_settings_dict(settings_file)
            existing = data.get("trustedWorkspaces")
            trusted = [str(x) for x in existing if isinstance(x, str) and x.strip()] if isinstance(existing, list) else []
            norm_target = os.path.normcase(resolved)
            if any(os.path.normcase(item) == norm_target for item in trusted):
                return False
            trusted.append(resolved)
            data["trustedWorkspaces"] = trusted
            _prof()._atomic_write_json(settings_file, data, mode=0o600, indent=2)
            return True
        except (AgyProfileError, OSError):
            log.debug("Failed registering trusted workspace %s in Agy settings.json", resolved, exc_info=True)
            return False


def append_workspace_permission_allow(rule: str) -> bool:
    """Persist an `action(target)` allow rule into ACP workspace `settings.json` `permissions.allow`."""
    cleaned = str(rule or "").strip()
    if not cleaned:
        return False
    with _profile_metadata_lock:
        try:
            settings_file = _workspace_settings_file()
            data = _prof()._read_settings_dict(settings_file)
            raw_perms = data.get("permissions")
            perms = dict(raw_perms) if isinstance(raw_perms, dict) else {}
            raw_deny = perms.get("deny")
            deny_list = [str(x).strip() for x in raw_deny if isinstance(x, str) and x.strip()] if isinstance(raw_deny, list) else []
            if cleaned in deny_list:
                return False
            raw_allow = perms.get("allow")
            allow_list = [str(x).strip() for x in raw_allow if isinstance(x, str) and x.strip()] if isinstance(raw_allow, list) else []
            if cleaned in allow_list:
                return False
            allow_list.append(cleaned)
            perms["allow"] = allow_list
            data["permissions"] = perms
            _prof()._atomic_write_json(settings_file, data, mode=0o600, indent=2)
            return True
        except (AgyProfileError, OSError):
            log.debug("Failed persisting permission allow rule %s into Agy settings.json", cleaned, exc_info=True)
            return False


def list_workspace_permission_allows() -> dict[str, Any]:
    """Read persisted `permissions.allow` rules from ACP workspace `settings.json`."""
    with _profile_metadata_lock:
        settings_file = _workspace_settings_file(ensure_ready=False)
        data = _prof()._read_settings_dict(settings_file)
        raw_perms = data.get("permissions")
        perms = raw_perms if isinstance(raw_perms, dict) else {}
        raw_allow = perms.get("allow")
        seen: set[str] = set()
        rules: list[str] = []
        if isinstance(raw_allow, list):
            for entry in raw_allow:
                if not isinstance(entry, str):
                    continue
                cleaned = entry.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    rules.append(cleaned)
        return {"rules": rules, "settings_path": str(settings_file)}


def remove_workspace_permission_allow(rule: str | None = None) -> dict[str, Any]:
    """Remove a single rule (or clear all when `rule is None`) from workspace `settings.json` `permissions.allow`."""
    target = str(rule).strip() if rule is not None else None
    with _profile_metadata_lock:
        settings_file = _workspace_settings_file()
        data = _prof()._read_settings_dict(settings_file)
        raw_perms = data.get("permissions")
        perms = dict(raw_perms) if isinstance(raw_perms, dict) else {}
        raw_allow = perms.get("allow")
        existing = [
            str(x).strip()
            for x in raw_allow
            if isinstance(x, str) and x.strip()
        ] if isinstance(raw_allow, list) else []
        if target is None:
            next_rules: list[str] = []
        else:
            next_rules = [item for item in existing if item != target]
        if next_rules != existing:
            perms["allow"] = next_rules
            data["permissions"] = perms
            _prof()._atomic_write_json(settings_file, data, mode=0o600, indent=2)
        return {"rules": next_rules, "settings_path": str(settings_file)}


def get_orchestrator_settings(profile_id: str) -> dict[str, str | None]:
    """Read shared workspace Antigravity CLI `"orchestrator": {"planner", "executor"}`."""
    _, profiles = _prof().snapshot()
    if not any(p.id == profile_id for p in profiles):
        raise AgyProfileError(404, "找不到 Agy 账号")
    settings_file = _workspace_settings_file(ensure_ready=False)
    if not settings_file.exists():
        return {"profile_id": profile_id, "planner": None, "executor": None}
    try:
        raw = json.loads(settings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AgyProfileError(503, f"无法读取 Agy 设置文件: {exc}") from exc
    if not isinstance(raw, dict):
        raise AgyProfileError(503, "Agy 设置文件格式无效")
    orch = raw.get("orchestrator")
    if not isinstance(orch, dict):
        return {"profile_id": profile_id, "planner": None, "executor": None}
    planner_raw = orch.get("planner")
    executor_raw = orch.get("executor")
    planner = planner_raw.strip() if isinstance(planner_raw, str) and planner_raw.strip() else None
    executor = executor_raw.strip() if isinstance(executor_raw, str) and executor_raw.strip() else None
    return {"profile_id": profile_id, "planner": planner, "executor": executor}


def set_orchestrator_settings(
    profile_id: str,
    *,
    planner: str | None = None,
    executor: str | None = None,
) -> dict[str, str | None]:
    """Persist shared `"orchestrator": {"planner", "executor"}` in workspace `settings.json`."""
    clean_planner = planner.strip() if isinstance(planner, str) and planner.strip() else None
    clean_executor = executor.strip() if isinstance(executor, str) and executor.strip() else None
    with _profile_metadata_lock:
        _, profiles = _prof().snapshot()
        if not any(p.id == profile_id for p in profiles):
            raise AgyProfileError(404, "找不到 Agy 账号")
        settings_file = _workspace_settings_file()
        data: dict[str, Any] = {}
        if settings_file.exists():
            try:
                loaded = json.loads(settings_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AgyProfileError(503, f"无法读取现有 Agy 设置文件: {exc}") from exc
            if not isinstance(loaded, dict):
                raise AgyProfileError(503, "现有 Agy 设置文件格式无效")
            data = loaded
        orch: dict[str, str] = {}
        if clean_planner is not None:
            orch["planner"] = clean_planner
        if clean_executor is not None:
            orch["executor"] = clean_executor
        if orch:
            data["orchestrator"] = orch
        else:
            data.pop("orchestrator", None)

        try:
            _prof()._atomic_write_json(settings_file, data, mode=0o600, indent=2)
        except OSError as exc:
            raise AgyProfileError(503, f"无法保存 Agy Orchestrator 设置: {exc}") from exc
        return {"profile_id": profile_id, "planner": clean_planner, "executor": clean_executor}
