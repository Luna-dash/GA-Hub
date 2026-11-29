"""mykey.py 域服务 — read / structured mutation / backup-restore / sync.

mykey.py 是 GA 的核心配置：所有 LLM 链路、apikey、apibase、第三方平台 token
都在这里。终端编辑门槛太高，把它搬到 webui；本模块持有全部业务逻辑，
``routes/mykey.py`` 只做 HTTP 适配（线程投递 + 错误翻译）。

GA 已经支持 mykey.py 热更新；GA-Hub 通过稳定 model bridge 触发刷新，
配置落盘后无需重启进程。

安全约束：
    * apikey 永远 mask（前 4 + ``***`` + 后 4），仅 raw 文本视图能看到完整值
    * 路径只能是 ``GA_ROOT/mykey.py``
    * 写入前 ast.parse + compile 双重校验，失败一律拒写
    * 备份落到 admin 数据目录，不污染 GA 仓库

错误模型：本模块不 import fastapi（服务层家规）。表单型失败以
:class:`MykeyHttpError` 抛出，携带与旧路由逐字节一致的 (status_code, detail)，
路由层一对一翻译成 HTTPException。
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import _paths, constants
from ..process_utils import hidden_process_kwargs
from . import mykey_sync_client
from .llm_registry import LlmRegistry
from .mykey_codec import (
    AssignmentConflictError,
    AssignmentNotFoundError,
    InvalidSourceError,
    InvalidVariableNameError,
    classify_config as _classify,
    delete_base_assignment,
    mutate_session_assignment,
    update_proxy_assignment,
    structurize as _structurize,
    validate_text as _validate_text,
)

log = logging.getLogger(__name__)


class MykeyHttpError(Exception):
    """HTTP-shaped domain failure; routes translate it to HTTPException."""

    def __init__(self, status_code: int, detail: str | dict):
        super().__init__(detail.get("error", "mykey error") if isinstance(detail, dict) else str(detail))
        self.status_code = status_code
        self.detail = detail


# ── locations ───────────────────────────────────────────────────────────
def _mykey_path() -> Path:
    if _paths.GA_ROOT is None:
        raise MykeyHttpError(503, "GA_ROOT 未配置")
    return _paths.ga_mykey_path()


def _backup_dir() -> Path:
    return _paths.ADMIN_DATA / "mykey-backups"


def _ensure_backup_dir() -> Path:
    p = _backup_dir()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _backup_current(path: Path) -> str | None:
    """Snapshot the current file before overwrite. Returns backup name or None."""
    if not path.is_file():
        return None
    name = f"mykey.py.{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}.bak"
    try:
        bdir = _ensure_backup_dir()
        target = bdir / name
        with target.open("xb") as snapshot:
            snapshot.write(path.read_bytes())
            snapshot.flush()
            os.fsync(snapshot.fileno())
    except Exception as e:
        log.warning("mykey backup failed: %s", e)
        raise MykeyHttpError(500, {
            "error": "backup_failed",
            "message": "备份失败，配置未保存；请检查磁盘空间和备份目录权限。",
        }) from e
    snapshots = sorted(bdir.glob("mykey.py.*.bak"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in snapshots[10:]:
        try:
            old.unlink()
        except Exception:
            pass
    return name


def _atomic_write(path: Path, text: str) -> None:
    """tmp -> fsync -> replace, without platform newline conversion."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _trigger_reload() -> tuple[list[dict], list[str]]:
    """Force GA to re-read mykey.py + return resulting llm list + warnings."""
    try:
        from .agent_service import get_agent_service
    except Exception as e:
        return [], [f"无法 import agent_service: {e}"]
    try:
        svc = get_agent_service()
    except Exception as e:
        return [], [f"agent_service 实例化失败: {e}"]
    try:
        llms = svc.list_llms()
    except Exception as e:
        return [], [f"list_llms 抛出: {type(e).__name__}: {e}"]
    return llms, []


def read_mykey() -> dict:
    p = _mykey_path()
    if not p.is_file():
        return {
            "path": str(p),
            "exists": False,
            "raw": "",
            "structured": {"sessions": [], "mixins": [], "globals": {}},
            "mtime": 0,
        }
    raw = p.read_text(encoding="utf-8")
    return {
        "path": str(p),
        "exists": True,
        "raw": raw,
        "structured": _structurize(raw),
        "mtime": int(p.stat().st_mtime),
    }


def _commit_text(path: Path, text: str, error: str = "syntax_error") -> dict:
    """Validate, snapshot, atomically replace and reload under the caller's lock."""
    ok, msg, line, col = _validate_text(text)
    if not ok:
        raise MykeyHttpError(400, {
            "error": error, "message": msg, "line": line, "col": col,
        })
    backup = _backup_current(path)
    _atomic_write(path, text)
    llms, warnings = _trigger_reload()
    return {
        "ok": True, "backup": backup, "llms": llms, "warnings": warnings,
        "structured": _structurize(text),
    }


def write_raw(text: str) -> dict:
    p = _mykey_path()
    if not text.endswith("\n"):
        text += "\n"
    with LlmRegistry.synchronized():
        return _commit_text(p, text)


def mutate_mykey(
    action: str,
    var: str | None = None,
    new_var: str | None = None,
    fields: dict[str, Any] | None = None,
    session_type: str | None = None,
    expected_raw: str | None = None,
) -> dict:
    """Apply one structured mutation as a single locked file transaction."""
    p = _mykey_path()
    removed_references = 0
    with LlmRegistry.synchronized():
        if p.is_file():
            with p.open(encoding="utf-8", newline="") as source:
                original_raw = source.read()
        else:
            original_raw = ""
        raw = original_raw.replace("\r\n", "\n").replace("\r", "\n")
        try:
            if action == "proxy":
                if expected_raw is None or raw != expected_raw:
                    raise MykeyHttpError(409, "配置已被外部更新，请刷新后重试；草稿未保存")
                value = (fields or {}).get("proxy")
                if not isinstance(value, str):
                    raise MykeyHttpError(400, "proxy 必须是字符串")
                new_text = update_proxy_assignment(raw, value)
            elif action in {"create", "update", "rename", "duplicate"}:
                new_text = mutate_session_assignment(raw, action, var, new_var, fields, session_type)
            elif action == "delete":
                if not var:
                    raise MykeyHttpError(400, "缺少变量名")
                new_text, removed_references = delete_base_assignment(raw, var)
            else:
                raise MykeyHttpError(400, f"不支持的 mykey 操作：{action}")
        except MykeyHttpError:
            raise
        except InvalidSourceError as e:
            raise MykeyHttpError(400, {
                "error": "syntax_error_before_mutation",
                "message": str(e),
            }) from e
        except AssignmentNotFoundError as e:
            raise MykeyHttpError(404, f"找不到变量 {e}") from e
        except InvalidVariableNameError as e:
            raise MykeyHttpError(400, f"非法变量名：{e}") from e
        except AssignmentConflictError as e:
            raise MykeyHttpError(409, {
                "error": "assignment_conflict",
                "var": str(e),
                "message": f"变量 {e} 已存在",
            }) from e

        if "\r\n" in original_raw:
            new_text = new_text.replace("\n", "\r\n")
        result = _commit_text(p, new_text, "syntax_error_after_mutation")
    result["action"] = action
    if action == "delete":
        result["removed_mixin_references"] = removed_references
    return result


def test_session_sync(var: str) -> dict:
    """Ping a single mykey session by variable name."""
    if _classify(var) == "mixin":
        return {"ok": False, "error": "mixin session cannot be ping-tested here"}

    try:
        from llmcore import resolve_client
        client = resolve_client(var)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "name": var}

    backend = getattr(client, "backend", None)
    if backend is None:
        return {"ok": False, "error": "client has no backend", "name": var}

    saved_history = list(getattr(backend, "history", []))
    saved_tools = getattr(backend, "tools", None)
    saved_log = getattr(client, "log_path", None)
    try:
        if hasattr(backend, "history"):
            backend.history = []
        if hasattr(backend, "tools"):
            backend.tools = None
        if hasattr(client, "log_path"):
            client.log_path = False

        messages = [
            {"role": "system", "content": "Reply with exactly: pong"},
            {"role": "user", "content": "ping"},
        ]
        text = ""
        start = time.time()
        gen = client.chat(messages=messages, tools=None)
        for chunk in gen:
            if isinstance(chunk, str):
                text += chunk
            if len(text) > 80:
                break
        elapsed_ms = int((time.time() - start) * 1000)
        name = f"{type(backend).__name__}/{getattr(backend, 'name', var)}"
        return {
            "ok": True,
            "latency_ms": elapsed_ms,
            "preview": (text or "").strip()[:120],
            "model": getattr(backend, "model", None),
            "name": name,
        }
    except Exception as e:
        return {
            "ok": False,
            "error": f"{type(e).__name__}: {e}",
            "name": f"{type(backend).__name__}/{getattr(backend, 'name', var)}",
        }
    finally:
        try:
            if hasattr(backend, "history"):
                backend.history = saved_history
            if hasattr(backend, "tools"):
                backend.tools = saved_tools
            if hasattr(client, "log_path"):
                client.log_path = saved_log
        except Exception:
            pass


def list_backups() -> dict:
    bdir = _backup_dir()
    out = []
    for f in sorted(bdir.glob("mykey.py.*.bak"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = f.stat()
        out.append({"name": f.name, "mtime": int(st.st_mtime), "size": st.st_size})
    return {"backups": out}


def restore_backup(name: str) -> dict:
    if "/" in name or ".." in name or not name.startswith("mykey.py.") or not name.endswith(".bak"):
        raise MykeyHttpError(400, "非法备份名")
    bdir = _backup_dir()
    src = bdir / name
    if not src.is_file():
        raise MykeyHttpError(404, "备份不存在")
    p = _mykey_path()
    with src.open(encoding="utf-8", newline="") as source:
        text = source.read()
    with LlmRegistry.synchronized():
        return _commit_text(p, text, "backup_invalid")


# ── built-in encrypted sync configuration & actions ─────────────────────
def _normalize_sync_url(raw: str | None) -> str:
    """Validate and normalize a user-configured sync service URL or domain."""
    value = (raw or "").strip()
    if not value:
        return ""
    if any(ch.isspace() for ch in value):
        raise MykeyHttpError(400, "同步服务地址不能包含空格")
    if "://" not in value:
        value = f"https://{value}"
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"}:
        raise MykeyHttpError(400, "同步服务地址必须使用 https:// 或 http://")
    if not parts.netloc or not parts.hostname or parts.query or parts.fragment:
        raise MykeyHttpError(400, "请输入有效的同步服务域名或 URL")
    return f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")


def get_sync_config() -> dict[str, Any]:
    """Return local config.json sync URL and effective runtime URL."""
    env_url = os.environ.get(constants.ENV_MYKEY_SYNC_URL, "").strip().rstrip("/")
    raw_cfg = _paths.load_config().get("mykey_sync_url")
    config_url = raw_cfg.strip().rstrip("/") if isinstance(raw_cfg, str) and raw_cfg.strip() else ""
    return {
        "sync_url": config_url,
        "effective_url": env_url or config_url,
        "env_override": bool(env_url),
    }


def save_sync_config(sync_url: str) -> dict[str, Any]:
    """Persist mykey_sync_url in local config.json."""
    normalized = _normalize_sync_url(sync_url)

    def _mutate(cfg: dict) -> None:
        if normalized:
            cfg["mykey_sync_url"] = normalized
        else:
            cfg.pop("mykey_sync_url", None)

    _paths.update_config(_mutate)
    return get_sync_config()


def _sync_base_url() -> str:
    """Resolve the mykey sync service root URL from env or local config.json."""
    env_url = os.environ.get(constants.ENV_MYKEY_SYNC_URL, "").strip()
    if env_url:
        return env_url.rstrip("/")
    cfg_url = _paths.load_config().get("mykey_sync_url")
    if isinstance(cfg_url, str) and cfg_url.strip():
        return cfg_url.strip().rstrip("/")
    raise MykeyHttpError(400, {
        "error": "sync_url_not_configured",
        "message": (
            "未配置同步服务地址：请在「设置 → 密钥同步」中填写同步域名，"
            f"或在环境变量 {constants.ENV_MYKEY_SYNC_URL} 中设置"
        ),
    })


def get_sync_key_status() -> dict[str, Any]:
    return mykey_sync_client.get_sync_key_status()


def save_sync_key(sync_key: str, *, clear: bool = False) -> dict[str, Any]:
    try:
        return mykey_sync_client.save_sync_key(sync_key, clear=clear)
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc


def save_write_token(write_token: str, *, clear: bool = False) -> dict[str, Any]:
    try:
        return mykey_sync_client.save_write_token(write_token, clear=clear)
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc


def export_onboarding_code() -> dict[str, str]:
    base_url = _sync_base_url()
    try:
        code = mykey_sync_client.export_onboarding_code(base_url)
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc
    return {"code": code}


def import_onboarding_code(raw_code: str) -> dict[str, Any]:
    try:
        raw_url, read_key = mykey_sync_client.parse_onboarding_code(raw_code)
        normalized_url = _normalize_sync_url(raw_url)
        if not normalized_url:
            raise MykeyHttpError(400, "接入码缺少有效的同步域名")
        key_status = mykey_sync_client.save_sync_key(read_key, clear=False)
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc
    config_status = save_sync_config(normalized_url)
    return {"config": config_status, "key": key_status}


def sync_status() -> dict[str, Any]:
    p = _mykey_path()
    base_url = _sync_base_url()
    try:
        return mykey_sync_client.inspect_sync_status(base_url, p)
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc


def test_sync_connection() -> dict[str, Any]:
    base_url = _sync_base_url()
    try:
        return mykey_sync_client.test_sync_connection(base_url)
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc


def sync_upload(*, expected_etag: str | None = None, force: bool = False) -> dict:
    """Encrypt and upload current GA_ROOT/mykey.py to the configured sync server."""
    p = _mykey_path()
    if not p.is_file():
        raise MykeyHttpError(404, "mykey.py 不存在")
    base_url = _sync_base_url()
    try:
        result = mykey_sync_client.upload_mykey(
            base_url,
            p,
            expected_etag=expected_etag,
            force=force,
        )
    except mykey_sync_client.SyncClientError as exc:
        raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc
    return {"ok": True, "action": "upload", "path": str(p), **result}


def sync_fetch(*, expected_sha256: str | None = None, check_only_if_unchanged: bool = True) -> dict:
    """Single-round fetch into staging; only the shared transaction can replace mykey.py."""
    p = _mykey_path()
    local_sha = None if expected_sha256 in (None, "missing") else expected_sha256
    if local_sha is None and expected_sha256 is None and check_only_if_unchanged:
        local_sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None

    _paths.ADMIN_DATA.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mykey-fetch-", dir=_paths.ADMIN_DATA) as staging:
        target = Path(staging) / "mykey.py"
        base_url = _sync_base_url()
        try:
            result = mykey_sync_client.fetch_mykey(base_url, target, local_sha256=local_sha)
        except mykey_sync_client.SyncClientError as exc:
            raise MykeyHttpError(exc.status_code, exc.to_detail()) from exc

        if result.get("changed") is False:
            return {"ok": True, "action": "fetch", "path": str(p), **result}
        if not target.is_file():
            raise MykeyHttpError(500, {"error": "sync_output_missing"})

        with target.open(encoding="utf-8", newline="") as source:
            raw = source.read()
        with LlmRegistry.synchronized():
            if expected_sha256 is not None:
                current = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "missing"
                if current != expected_sha256:
                    raise MykeyHttpError(409, {"error": "sync_local_changed"})
                if hashlib.sha256(target.read_bytes()).hexdigest() == current:
                    return {"ok": True, "action": "fetch", "path": str(p), **result, "changed": False}
            committed = _commit_text(p, raw, "sync_invalid")
    return {**committed, "action": "fetch", "path": str(p), **result}


def open_mykey_file() -> dict:
    """Open mykey.py in an editor without ever executing it."""
    p = _mykey_path()
    if not p.is_file():
        raise MykeyHttpError(404, "mykey.py 不存在")

    try:
        if sys.platform == "win32":
            try:
                os.startfile(str(p), "edit")  # type: ignore[attr-defined]
            except OSError:
                subprocess.Popen(
                    ["notepad.exe", str(p)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-t", str(p)], **hidden_process_kwargs())
        else:
            subprocess.Popen(["xdg-open", str(p)], **hidden_process_kwargs())
        return {"ok": True, "path": str(p)}
    except Exception as e:
        raise MykeyHttpError(500, f"打开文件失败: {str(e)}")
