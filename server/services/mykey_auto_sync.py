"""Daily cloud model sync; single-round ETag/GET before atomic replacement."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from .. import _paths
from . import mykey_service

log = logging.getLogger(__name__)


def fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "missing"


def checked_fetch() -> dict:
    """Fetch remote config in a single round-trip and apply only if changed."""
    local = fingerprint(mykey_service._mykey_path())
    result = mykey_service.sync_fetch(expected_sha256=local, check_only_if_unchanged=True)
    return {**result, "changed": result.get("changed", True)}


class MykeyAutoSync:
    """Owned by SchedulerHost, one persisted attempt per local calendar day."""

    def __init__(self, *, scheduler_runtime, path: Path | None = None, now=None):
        self.runtime = scheduler_runtime
        self.path = path or _paths.ADMIN_DATA / "mykey-auto-sync.json"
        self.now = now or (lambda: datetime.now().astimezone())
        self.lock = __import__("threading").RLock()
        self.running = False
        self.stopped = True
        self.state = {
            "enabled": False,
            "mode": "auto",
            "last_attempt_day": None,
            "last_checked": None,
            "last_updated": None,
            "result": "never",
            "message": "尚未检查",
        }
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text("utf-8"))
                self.state.update({k: data[k] for k in self.state if k in data})
                if self.state.get("mode") not in {"auto", "notify"}:
                    self.state["mode"] = "auto"
            except (ValueError, OSError):
                log.warning("mykey auto sync state unreadable; disabled until explicitly enabled")
                self.state.update(enabled=False, result="error", message="同步状态不可读，请重新启用")

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def status(self):
        with self.lock:
            now = self.now()
            next_check = now.replace(hour=12, minute=0, second=0, microsecond=0)
            if now >= next_check:
                next_check += timedelta(days=1)
            return {
                **self.state,
                "running": self.running,
                "schedule": "每天 12:00（本机时间）",
                "next_check": next_check.isoformat() if self.state["enabled"] and not self.stopped else None,
            }

    def _sync_job_registration(self) -> None:
        if not self.stopped and self.state.get("enabled"):
            # Minute tick catches sleep/resume and app startup after noon when enabled.
            self.runtime.add_job(
                self.tick,
                "interval",
                minutes=1,
                id="mykey-auto-sync",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                next_run_time=self.now(),
            )
        else:
            try:
                self.runtime.remove_job("mykey-auto-sync")
            except Exception:
                pass

    def configure(self, enabled: bool, mode: str | None = None):
        with self.lock:
            self.state["enabled"] = enabled
            if mode in {"auto", "notify"}:
                self.state["mode"] = mode
            self._save()
            self._sync_job_registration()
        return self.status()

    def start(self):
        with self.lock:
            self.stopped = False
            self._sync_job_registration()

    def tick(self):
        with self.lock:
            now = self.now()
            day = now.date().isoformat()
            if (
                self.stopped
                or self.running
                or not self.state["enabled"]
                or now.hour < 12
                or self.state["last_attempt_day"] == day
            ):
                return
            mode = self.state.get("mode", "auto")
            self.state.update(last_attempt_day=day, last_checked=now.isoformat())
            self._save()  # reserve before network IO; restarts must not repeat today's attempt
            self.running = True
        try:
            if mode == "notify":
                st = mykey_service.sync_status()
                if st.get("in_sync"):
                    outcome, message = "unchanged", "云端与本地一致，无需下载"
                elif not st.get("remote_exists"):
                    outcome, message = "unchanged", "云端尚无配置，请先在主设备上传"
                else:
                    ver = (st.get("remote_meta") or {}).get("version")
                    ver_text = f"（v{ver}）" if ver else ""
                    outcome, message = "update_available", f"发现云端新配置{ver_text}，可在 LLM 管理页对比差异后下载"
            else:
                result = checked_fetch()
                if result["changed"]:
                    outcome, message = "updated", "已从云端更新模型配置"
                else:
                    outcome, message = "unchanged", "云端与本地一致，无需下载"
            with self.lock:
                self.state.update(result=outcome, message=message)
                if outcome == "updated":
                    self.state["last_updated"] = self.now().isoformat()
        except Exception as exc:
            message = "自动同步未完成，请检查本机配置状态与同步设置"
            detail = exc.detail if isinstance(exc, mykey_service.MykeyHttpError) else None
            if (
                isinstance(detail, dict)
                and detail.get("error")
                in {
                    "sync_timeout",
                    "sync_network_error",
                    "sync_tls_error",
                    "sync_http_error",
                    "sync_remote_not_found",
                    "sync_key_not_configured",
                    "sync_url_not_configured",
                }
                and isinstance(detail.get("message"), str)
            ):
                message = f"自动同步未完成：{detail['message']}"
            elif isinstance(detail, dict) and detail.get("error") == "sync_decrypt_failed":
                message = "自动同步未完成：云端配置未通过解密校验，请检查同步密钥"
            log.warning("daily model sync failed")
            with self.lock:
                self.state.update(result="error", message=message)
        finally:
            with self.lock:
                self.running = False
                self._save()

    def shutdown(self, timeout=5.0):
        with self.lock:
            self.stopped = True
        try:
            self.runtime.remove_job("mykey-auto-sync")
        except Exception:
            pass
        return not self.running
