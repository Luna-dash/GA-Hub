"""Agy ACP executable discovery, probing, and auto-compact policy configuration."""
from __future__ import annotations

import importlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import _paths
from ..constants import ENV_AGY_PATH
from ..process_utils import hidden_process_kwargs
from .agy_profile import AgyProfileError

log = logging.getLogger("server.services.agy_profile")

ENV_AGY_AUTO_COMPACT_OVERRIDE = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
_UNSET: Any = object()
_AUTO_COMPACT_INT_RE = re.compile(r"^\d+$")
_AUTO_COMPACT_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?)([kKmM])$")
DEFAULT_COMPACT_IDLE_MINUTES = 30
DEFAULT_COMPACT_COLD_MINUTES = 45
MIN_COMPACT_IDLE_MINUTES = 1
MAX_COMPACT_IDLE_MINUTES = 1440
DEFAULT_COMPACT_IDLE_MIN_TOKENS = "256K"
AUTO_COMPACT_PRE_TURN_RATIO_PCT = 95
_COMPACT_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


def _prof():
    mod = sys.modules.get("server.services.agy_profile")
    if mod is None:
        mod = importlib.import_module("server.services.agy_profile")
    return mod


def _parse_agy_version(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(r"(\d+\.\d+\.\d+)", text)
    return match.group(1) if match else None


def _supports_steering(version: str | None) -> bool | None:
    if not version:
        return None
    try:
        parts = tuple(int(p) for p in version.split(".")[:3])
    except ValueError:
        return None
    return parts >= (1, 5, 0) if len(parts) == 3 else None


def _supports_usage_subcommand(version: str | None) -> bool | None:
    if not version:
        return None
    try:
        parts = tuple(int(p) for p in version.split(".")[:3])
    except ValueError:
        return None
    return parts >= (1, 5, 22) if len(parts) == 3 else None


def _saved_agy_path() -> str | None:
    raw = _paths.load_config().get("agy_path")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def normalize_auto_compact_override(raw: str | None) -> str | None:
    """Validate and normalize an AGY_CLI_AUTO_COMPACT_OVERRIDE value.

    Accepts empty/None (use agy default), positive token count (e.g. ``700000``),
    or K/M shorthand (e.g. ``400K``, ``512K``, ``0.8M``). Percentages are rejected
    so the configured threshold maps unambiguously to the context ring denominator.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("%"):
        raise AgyProfileError(
            400,
            "自动压缩阈值仅支持绝对 token 数（如 400K、512K、0.8M 或 700000），不支持百分比",
        )
    if _AUTO_COMPACT_INT_RE.match(text):
        val = int(text)
        if val <= 0:
            raise AgyProfileError(400, "自动压缩阈值必须大于 0（示例：400K、512K、0.8M 或 700000）")
        return str(val)
    m_unit = _AUTO_COMPACT_UNIT_RE.match(text)
    if m_unit:
        num = float(m_unit.group(1))
        if num <= 0:
            raise AgyProfileError(400, "自动压缩阈值必须大于 0（示例：400K、512K、0.8M 或 700000）")
        return f"{m_unit.group(1)}{m_unit.group(2).upper()}"
    raise AgyProfileError(400, "自动压缩阈值格式无效，仅支持绝对值如 400K、512K、0.8M 或 700000（留空恢复默认）")


def normalize_compact_idle_minutes(raw: Any, *, label: str = "缓存超时") -> int:
    """Validate compact idle/cold timeout in positive integer minutes."""
    if raw is None or isinstance(raw, bool):
        raise AgyProfileError(400, f"{label}分钟数须为 {MIN_COMPACT_IDLE_MINUTES}–{MAX_COMPACT_IDLE_MINUTES} 的整数")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise AgyProfileError(400, f"{label}分钟数须为 {MIN_COMPACT_IDLE_MINUTES}–{MAX_COMPACT_IDLE_MINUTES} 的整数") from exc
    if val < MIN_COMPACT_IDLE_MINUTES or val > MAX_COMPACT_IDLE_MINUTES:
        raise AgyProfileError(400, f"{label}分钟数须在 {MIN_COMPACT_IDLE_MINUTES}–{MAX_COMPACT_IDLE_MINUTES} 之间")
    return val


def normalize_compact_idle_model(raw: str | None) -> str | None:
    """Validate optional uncached model ID used for idle/cold compaction."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    lower = text.lower()
    if lower.startswith("orch-preset:") or lower.startswith("gemini-pro-orchestrator"):
        raise AgyProfileError(400, "无缓压缩模型必须选择具体的非编排器模型")
    if not _COMPACT_MODEL_ID_RE.match(text):
        raise AgyProfileError(400, "无缓压缩模型 ID 格式无效")
    return text


def _saved_compact_idle_minutes() -> int:
    raw = _paths.load_config().get("agy_compact_idle_minutes")
    if raw is None:
        return DEFAULT_COMPACT_IDLE_MINUTES
    try:
        return normalize_compact_idle_minutes(raw, label="缓存超时")
    except AgyProfileError:
        return DEFAULT_COMPACT_IDLE_MINUTES


def _saved_compact_cold_minutes() -> int:
    raw = _paths.load_config().get("agy_compact_cold_minutes")
    if raw is None:
        return DEFAULT_COMPACT_COLD_MINUTES
    try:
        return normalize_compact_idle_minutes(raw, label="冷启动超时")
    except AgyProfileError:
        return DEFAULT_COMPACT_COLD_MINUTES


def _saved_compact_idle_model() -> str | None:
    raw = _paths.load_config().get("agy_compact_idle_model")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return normalize_compact_idle_model(raw)
    except AgyProfileError:
        return None


def parse_token_threshold(raw: str | None) -> int | None:
    """Parse an absolute token threshold string (e.g. '150K', '0.2M', '150000') into an integer."""
    text = (raw or "").strip()
    if not text:
        return None
    if _AUTO_COMPACT_INT_RE.match(text):
        val = int(text)
        return val if val > 0 else None
    m_unit = _AUTO_COMPACT_UNIT_RE.match(text)
    if m_unit:
        num = float(m_unit.group(1))
        factor = 1_000_000 if m_unit.group(2).lower() == "m" else 1_000
        val = int(round(num * factor))
        return val if val > 0 else None
    return None


def normalize_compact_idle_min_tokens(raw: str | None) -> str:
    """Validate absolute minimum context token threshold for auto idle pre-compaction."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_COMPACT_IDLE_MIN_TOKENS
    if text.endswith("%"):
        raise AgyProfileError(
            400,
            "自动预压缩最小阈值仅支持绝对 token 数（如 100K、150K、200K 或 150000），不支持百分比",
        )
    if _AUTO_COMPACT_INT_RE.match(text):
        val = int(text)
        if val <= 0:
            raise AgyProfileError(400, "自动预压缩最小阈值必须大于 0（示例：150K、200K 或 150000）")
        return str(val)
    m_unit = _AUTO_COMPACT_UNIT_RE.match(text)
    if m_unit:
        num = float(m_unit.group(1))
        if num <= 0:
            raise AgyProfileError(400, "自动预压缩最小阈值必须大于 0（示例：150K、200K 或 150000）")
        return f"{m_unit.group(1)}{m_unit.group(2).upper()}"
    raise AgyProfileError(400, "自动预压缩最小阈值格式无效，仅支持绝对值如 100K、150K、200K 或 150000")


def _saved_compact_idle_auto() -> bool:
    return bool(_paths.load_config().get("agy_compact_idle_auto", False))


def _saved_compact_idle_min_tokens() -> str:
    raw = _paths.load_config().get("agy_compact_idle_min_tokens")
    if not isinstance(raw, str) or not raw.strip():
        return DEFAULT_COMPACT_IDLE_MIN_TOKENS
    try:
        return normalize_compact_idle_min_tokens(raw)
    except AgyProfileError:
        return DEFAULT_COMPACT_IDLE_MIN_TOKENS


def get_compact_idle_policy() -> dict[str, Any]:
    """Return normalized idle/cold-compaction policy for backend runtime use."""
    min_tokens_str = _saved_compact_idle_min_tokens()
    return {
        "auto": _saved_compact_idle_auto(),
        "idle_minutes": _saved_compact_idle_minutes(),
        "cold_minutes": _saved_compact_cold_minutes(),
        "model": _saved_compact_idle_model(),
        "min_tokens_str": min_tokens_str,
        "min_tokens": parse_token_threshold(min_tokens_str) or 256_000,
    }


def _saved_auto_compact_override() -> str | None:
    raw = _paths.load_config().get("agy_auto_compact_override")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return normalize_auto_compact_override(raw)
    except AgyProfileError:
        return None


def resolve_auto_compact_override(
    *, base_env: dict[str, str] | None = None
) -> tuple[str | None, str | None]:
    """Return ``(value, source)`` where source is ``'env'``, ``'config'``, or ``None``."""
    env_map = os.environ if base_env is None else base_env
    raw_env = env_map.get(ENV_AGY_AUTO_COMPACT_OVERRIDE)
    if isinstance(raw_env, str) and raw_env.strip():
        return raw_env.strip(), "env"
    saved = _saved_auto_compact_override()
    if saved:
        return saved, "config"
    return None, None


def resolve_auto_compact_trigger_tokens(
    *, base_env: dict[str, str] | None = None
) -> int | None:
    """Return the 95% pre-turn auto-compact trigger in tokens, or None when unset."""
    effective, _ = resolve_auto_compact_override(base_env=base_env)
    threshold = parse_token_threshold(effective)
    if threshold is None or threshold <= 0:
        return None
    return max(1, (threshold * AUTO_COMPACT_PRE_TURN_RATIO_PCT) // 100)


def _saved_agy_record() -> dict[str, Any] | None:
    raw = _paths.load_config().get("agy_acp")
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    if isinstance(raw.get("version"), str) and raw["version"].strip():
        out["version"] = raw["version"].strip()
    if isinstance(raw.get("supports_steering"), bool):
        out["supports_steering"] = raw["supports_steering"]
    if isinstance(raw.get("checked_at"), str) and raw["checked_at"].strip():
        out["checked_at"] = raw["checked_at"].strip()
    return out or None


def _agy_candidate_entries(*, include_saved: bool = True) -> list[tuple[str, str]]:
    name = "agy.exe" if os.name == "nt" else "agy"
    raw_entries: list[tuple[str | None, str]] = [
        (os.environ.get(ENV_AGY_PATH), "env"),
        (os.environ.get("ANTICLI_AGY_PATH"), "env"),
    ]
    if include_saved:
        raw_entries.append((_saved_agy_path(), "config"))
    raw_entries.extend([
        (shutil.which(name), "path"),
        (str(Path.home() / ".gemini" / "bin" / name), "home"),
    ])
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        prog_files = os.environ.get("ProgramFiles")
        if local_app:
            raw_entries.extend([
                (str(Path(local_app) / "Programs" / "Antigravity" / "bin" / name), "install"),
                (str(Path(local_app) / "Antigravity" / "bin" / name), "install"),
            ])
        if prog_files:
            raw_entries.append((str(Path(prog_files) / "Antigravity" / "bin" / name), "install"))
    return [(val.strip(), src) for val, src in raw_entries if isinstance(val, str) and val.strip()]


def resolve_agy_executable_with_source() -> tuple[str | None, str | None]:
    """Resolve the active agy CLI binary path and where it came from."""
    for raw_env in (os.environ.get(ENV_AGY_PATH), os.environ.get("ANTICLI_AGY_PATH")):
        if isinstance(raw_env, str) and raw_env.strip():
            candidate = Path(raw_env.strip()).expanduser()
            if candidate.is_file():
                return str(candidate.resolve()), "env"
    saved = _saved_agy_path()
    if saved is not None:
        candidate = Path(saved).expanduser()
        if candidate.is_file():
            return str(candidate.resolve()), "config"
        return None, "config_missing"
    for raw_path, source in _agy_candidate_entries(include_saved=False):
        if source == "env":
            continue
        candidate = Path(raw_path).expanduser()
        if candidate.is_file():
            return str(candidate.resolve()), source
    return None, None


def agy_executable_or_none() -> str | None:
    return resolve_agy_executable_with_source()[0]


def agy_executable() -> str:
    found = _prof().agy_executable_or_none()
    if found is None:
        found, source = resolve_agy_executable_with_source()
        if found is None:
            if source == "config_missing":
                saved = _saved_agy_path() or ""
                raise AgyProfileError(503, f"已记录的 agy CLI 路径不存在：{saved}，请在设置中重新扫描或清除")
            raise AgyProfileError(503, "找不到官方 agy CLI，请先安装")
    return found


_probe_exec_cache_lock = threading.Lock()
_probe_exec_cache: dict[tuple[str, int, int, int], tuple[float, dict[str, Any]]] = {}
_PROBE_EXEC_CACHE_TTL = 30.0


def probe_agy_executable(path: str, *, source: str = "custom") -> dict[str, Any]:
    """Check whether `path` points to a runnable agy CLI and read its version."""
    raw = (path or "").strip()
    if not raw:
        return {
            "path": "",
            "source": source,
            "exists": False,
            "valid": False,
            "version": None,
            "supports_steering": None,
            "error": "路径不能为空",
        }
    try:
        candidate = Path(raw).expanduser()
        exists = candidate.is_file()
        resolved = str(candidate.resolve()) if exists else str(candidate)
    except OSError as exc:
        return {
            "path": raw,
            "source": source,
            "exists": False,
            "valid": False,
            "version": None,
            "supports_steering": None,
            "error": f"路径无效: {exc}",
        }
    if not exists:
        return {
            "path": resolved,
            "source": source,
            "exists": False,
            "valid": False,
            "version": None,
            "supports_steering": None,
            "error": "文件不存在",
        }
    cache_key: tuple[str, int, int, int] | None = None
    try:
        st = candidate.stat()
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
        cache_key = (
            resolved.lower() if os.name == "nt" else resolved,
            mtime_ns,
            int(st.st_size),
            id(subprocess.run),
        )
        now = time.monotonic()
        with _probe_exec_cache_lock:
            cached = _probe_exec_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < _PROBE_EXEC_CACHE_TTL:
                return {**cached[1], "source": source}
    except OSError:
        cache_key = None
    try:
        proc = subprocess.run(
            [resolved, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            check=False,
            **hidden_process_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return {
            "path": resolved,
            "source": source,
            "exists": True,
            "valid": False,
            "version": None,
            "supports_steering": None,
            "error": "探测超时",
        }
    except OSError as exc:
        return {
            "path": resolved,
            "source": source,
            "exists": True,
            "valid": False,
            "version": None,
            "supports_steering": None,
            "error": f"无法启动进程: {exc}",
        }
    version = _parse_agy_version(proc.stdout) or _parse_agy_version(proc.stderr)
    valid = proc.returncode == 0 and version is not None
    error = None
    if not valid:
        error = "无法识别 agy 版本输出" if proc.returncode == 0 else f"进程退出码 {proc.returncode}"
    result = {
        "path": resolved,
        "source": source,
        "exists": True,
        "valid": valid,
        "version": version,
        "supports_steering": _supports_steering(version),
        "error": error,
    }
    if valid and cache_key is not None:
        with _probe_exec_cache_lock:
            if len(_probe_exec_cache) >= 32:
                _probe_exec_cache.clear()
            _probe_exec_cache[cache_key] = (time.monotonic(), dict(result))
    return result


def discover_agy_candidates() -> list[dict[str, Any]]:
    """Scan local locations for runnable agy executables without mutating config."""
    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    for raw_path, source in _agy_candidate_entries(include_saved=True):
        try:
            candidate = Path(raw_path).expanduser()
            if not candidate.is_file():
                continue
            resolved = str(candidate.resolve())
        except OSError:
            continue
        key = resolved.lower() if os.name == "nt" else resolved
        if key in seen:
            continue
        seen.add(key)
        results.append(probe_agy_executable(resolved, source=source))
    return results


def get_agy_acp_config(*, probe: bool = True) -> dict[str, Any]:
    """Return persisted config.json Agy ACP path/record and active resolution."""
    saved_path = _saved_agy_path()
    saved_exists = True
    if saved_path is not None:
        try:
            saved_exists = Path(saved_path).expanduser().is_file()
        except OSError:
            saved_exists = False
    recorded = _saved_agy_record()
    env_override = any(
        isinstance(os.environ.get(name), str) and os.environ.get(name, "").strip()
        for name in (ENV_AGY_PATH, "ANTICLI_AGY_PATH")
    )
    resolved_path, resolved_source = resolve_agy_executable_with_source()
    version = recorded.get("version") if recorded else None
    supports_steering = recorded.get("supports_steering") if recorded else None
    if probe and resolved_path:
        probed = probe_agy_executable(resolved_path, source=resolved_source or "custom")
        if probed["valid"]:
            version = probed["version"]
            supports_steering = probed["supports_steering"]
    effective_auto_compact, auto_compact_source = resolve_auto_compact_override()
    return {
        "saved_path": saved_path,
        "saved_exists": saved_exists,
        "resolved_path": resolved_path,
        "resolved_source": resolved_source,
        "env_override": env_override,
        "version": version,
        "supports_steering": supports_steering,
        "recorded": recorded,
        "auto_compact_override": _saved_auto_compact_override(),
        "effective_auto_compact_override": effective_auto_compact,
        "auto_compact_env_override": auto_compact_source == "env",
        "compact_idle_minutes": _saved_compact_idle_minutes(),
        "compact_cold_minutes": _saved_compact_cold_minutes(),
        "compact_idle_model": _saved_compact_idle_model(),
        "compact_idle_auto": _saved_compact_idle_auto(),
        "compact_idle_min_tokens": _saved_compact_idle_min_tokens(),
    }


def save_agy_acp_config(
    agy_path: str | None = None,
    *,
    auto_compact_override: str | None = _UNSET,
    compact_idle_minutes: int | None = _UNSET,
    compact_cold_minutes: int | None = _UNSET,
    compact_idle_model: str | None = _UNSET,
    compact_idle_auto: bool | None = _UNSET,
    compact_idle_min_tokens: str | None = _UNSET,
) -> dict[str, Any]:
    """Validate and persist Agy ACP settings in local config.json."""
    normalized_compact: str | None = None
    update_compact = auto_compact_override is not _UNSET
    if update_compact:
        normalized_compact = normalize_auto_compact_override(auto_compact_override)

    normalized_idle_minutes: int | None = None
    update_idle_minutes = compact_idle_minutes is not _UNSET
    if update_idle_minutes:
        normalized_idle_minutes = (
            DEFAULT_COMPACT_IDLE_MINUTES
            if compact_idle_minutes is None
            else normalize_compact_idle_minutes(compact_idle_minutes, label="缓存超时")
        )

    normalized_cold_minutes: int | None = None
    update_cold_minutes = compact_cold_minutes is not _UNSET
    if update_cold_minutes:
        normalized_cold_minutes = (
            DEFAULT_COMPACT_COLD_MINUTES
            if compact_cold_minutes is None
            else normalize_compact_idle_minutes(compact_cold_minutes, label="冷启动超时")
        )

    normalized_idle_model: str | None = None
    update_idle_model = compact_idle_model is not _UNSET
    if update_idle_model:
        normalized_idle_model = normalize_compact_idle_model(compact_idle_model)

    normalized_idle_auto: bool | None = None
    update_idle_auto = compact_idle_auto is not _UNSET
    if update_idle_auto:
        normalized_idle_auto = bool(compact_idle_auto)

    normalized_idle_min_tokens: str | None = None
    update_idle_min_tokens = compact_idle_min_tokens is not _UNSET
    if update_idle_min_tokens:
        normalized_idle_min_tokens = normalize_compact_idle_min_tokens(compact_idle_min_tokens)

    update_path = agy_path is not None
    raw_path = (agy_path or "").strip() if update_path else ""
    probed: dict[str, Any] | None = None
    record: dict[str, Any] | None = None
    if update_path and raw_path:
        probed = probe_agy_executable(raw_path, source="config")
        if not probed["exists"]:
            raise AgyProfileError(400, f"找不到 agy 可执行文件：{probed['path'] or raw_path}")
        if not probed["valid"]:
            raise AgyProfileError(400, f"所选文件不是可用的 agy CLI：{probed['error'] or '校验失败'}")
        record = {
            "version": probed["version"],
            "supports_steering": probed["supports_steering"],
            "checked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        }

    def _apply(cfg: dict[str, Any]) -> None:
        if update_path:
            if not raw_path:
                cfg.pop("agy_path", None)
                cfg.pop("agy_acp", None)
            elif probed is not None and record is not None:
                cfg["agy_path"] = probed["path"]
                cfg["agy_acp"] = record
        if update_compact:
            if normalized_compact is None:
                cfg.pop("agy_auto_compact_override", None)
            else:
                cfg["agy_auto_compact_override"] = normalized_compact
        if update_idle_minutes:
            cfg["agy_compact_idle_minutes"] = normalized_idle_minutes
        if update_cold_minutes:
            cfg["agy_compact_cold_minutes"] = normalized_cold_minutes
        if update_idle_model:
            if normalized_idle_model is None:
                cfg.pop("agy_compact_idle_model", None)
            else:
                cfg["agy_compact_idle_model"] = normalized_idle_model
        if update_idle_auto:
            cfg["agy_compact_idle_auto"] = bool(normalized_idle_auto)
        if update_idle_min_tokens and normalized_idle_min_tokens is not None:
            cfg["agy_compact_idle_min_tokens"] = normalized_idle_min_tokens

    if update_path or update_compact or update_idle_minutes or update_cold_minutes or update_idle_model or update_idle_auto or update_idle_min_tokens:
        _paths.update_config(_apply)
    return get_agy_acp_config(probe=not (update_path and bool(raw_path)))


def discover_and_record_agy_acp(*, auto_record: bool = False) -> dict[str, Any]:
    """Scan local Agy ACP candidates and optionally persist the best valid match."""
    candidates = discover_agy_candidates()
    if auto_record:
        first_valid = next((item for item in candidates if item["valid"]), None)
        if first_valid is not None:
            config = save_agy_acp_config(first_valid["path"])
            return {"candidates": candidates, "config": config}
    return {"candidates": candidates, "config": get_agy_acp_config(probe=True)}

