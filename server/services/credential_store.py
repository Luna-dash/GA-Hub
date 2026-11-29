"""Secure credential storage backed by Windows Credential Manager (win32cred).

Secrets (mykey read key, mykey upload token, and optional download proxy auth)
are stored per-user in Windows Credential Manager rather than plaintext
``config.json``. Target names are scoped to the resolved ``(ADMIN_DATA,
CONFIG_FILE)`` pair so tests and isolated data directories never read or
overwrite the user's real desktop credentials.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Literal

from .. import _paths

log = logging.getLogger(__name__)

CredentialSlot = Literal["mykey_sync_read", "mykey_sync_write", "download_proxy", "agy_proxy"]

_DEFAULT_ADMIN_DATA = (Path.home() / ".genericagent-admin").resolve()
_DEFAULT_CONFIG_FILE = _DEFAULT_ADMIN_DATA / "config.json"

# Windows CREDENTIAL_MAX_CREDENTIAL_BLOB_SIZE is 512 bytes (UTF-16-LE).
MAX_WINCRED_BLOB_BYTES = 512

_SLOT_TARGETS: dict[CredentialSlot, tuple[str, str]] = {
    "mykey_sync_read": ("GA-Hub/mykey/sync-read-key", "gyra-mykey-read"),
    "mykey_sync_write": ("GA-Hub/mykey/sync-write-token", "gyra-mykey-write"),
    "download_proxy": ("GA-Hub/network/download-proxy", "gyra-download-proxy"),
    "agy_proxy": ("GA-Hub/network/agy-proxy", "gyra-agy-proxy"),
}


class CredentialStorageError(RuntimeError):
    """Raised when reading or writing OS credential storage fails."""


def _is_windows() -> bool:
    return sys.platform == "win32"


def backend_source() -> str:
    return "wincred" if _is_windows() else "vault"


def _wincred_modules():
    import win32cred  # type: ignore[import-not-found]
    import win32timezone  # type: ignore[import-not-found]  # noqa: F401
    return win32cred


def _scope_suffix() -> str:
    admin_data = os.path.normcase(str(Path(_paths.ADMIN_DATA).resolve()))
    cfg_file = os.path.normcase(str(Path(_paths.CONFIG_FILE).resolve()))
    default_pair = (
        os.path.normcase(str(_DEFAULT_ADMIN_DATA)),
        os.path.normcase(str(_DEFAULT_CONFIG_FILE)),
    )
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    if (admin_data, cfg_file) == default_pair and not in_pytest:
        return ""
    seed = f"{admin_data}\0{cfg_file}\0{'pytest' if in_pytest else ''}".encode("utf-8")
    digest = hashlib.blake2b(seed, digest_size=6).hexdigest()
    return f"#{digest}"


def _target_and_user(slot: CredentialSlot) -> tuple[str, str]:
    base_target, username = _SLOT_TARGETS[slot]
    return f"{base_target}{_scope_suffix()}", username


def _vault_path() -> Path:
    return Path(_paths.ADMIN_DATA) / "credentials.json"


def _read_vault() -> dict[str, str]:
    path = _vault_path()
    try:
        if not path.is_file():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v}
    except (OSError, ValueError):
        return {}
    return {}


def _write_vault(data: dict[str, str]) -> None:
    path = _vault_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def validate_secret_length(secret: str) -> None:
    if _is_windows() and len(secret.encode("utf-16-le")) > MAX_WINCRED_BLOB_BYTES:
        raise CredentialStorageError("密钥长度超过 Windows 凭据管理器限制（最多 256 个字符 / 512 字节）")


def read_secret(slot: CredentialSlot) -> str | None:
    target, _ = _target_and_user(slot)
    if _is_windows():
        try:
            win32cred = _wincred_modules()
            cred = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:
            if getattr(exc, "winerror", None) == 1168:
                return None
            log.warning("win32cred.CredRead failed for %s (%s)", slot, type(exc).__name__)
            return None
        blob = cred.get("CredentialBlob")
        if isinstance(blob, bytes):
            text = blob.decode("utf-16-le", errors="strict").strip()
        elif isinstance(blob, str):
            text = blob.strip()
        else:
            return None
        return text or None

    with _paths.config_rmw_lock():
        val = _read_vault().get(target, "").strip()
        return val or None


def write_secret(slot: CredentialSlot, secret: str) -> None:
    cleaned = secret.strip()
    if not cleaned:
        delete_secret(slot)
        return
    validate_secret_length(cleaned)
    target, username = _target_and_user(slot)
    if _is_windows():
        try:
            win32cred = _wincred_modules()
            win32cred.CredWrite(
                {
                    "Type": win32cred.CRED_TYPE_GENERIC,
                    "TargetName": target,
                    "UserName": username,
                    "CredentialBlob": cleaned,
                    "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                },
                0,
            )
            return
        except Exception as exc:
            log.warning("win32cred.CredWrite failed for %s (%s)", slot, type(exc).__name__)
            raise CredentialStorageError("写入 Windows 凭据管理器失败") from None

    with _paths.config_rmw_lock():
        data = _read_vault()
        data[target] = cleaned
        _write_vault(data)


def delete_secret(slot: CredentialSlot) -> None:
    target, _ = _target_and_user(slot)
    if _is_windows():
        try:
            win32cred = _wincred_modules()
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:
            if getattr(exc, "winerror", None) == 1168:
                return
            log.warning("win32cred.CredDelete failed for %s (%s)", slot, type(exc).__name__)
        return

    with _paths.config_rmw_lock():
        data = _read_vault()
        if target in data:
            data.pop(target, None)
            _write_vault(data)


def has_secret(slot: CredentialSlot) -> bool:
    return read_secret(slot) is not None
