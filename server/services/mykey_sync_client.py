"""Built-in direct encrypted mykey sync client (GAMK2) with read/write separation.

Architecture (EdgeOne + self-hosted SV origin):
- Direct HTTPS transport (never uses download_proxy or system proxies).
- Read key (``sync_key``) derives storage path + AES-256-GCM meta/data keys only.
- Independent upload token (``write_token``) authorizes PUT/POST writes.
- Secrets are stored in OS credential storage (Windows Credential Manager via
  ``credential_store``) instead of plaintext ``config.json``.
- Single-round GET with ETag / If-None-Match (304) and If-Match / If-None-Match: *
  optimistic locking (412 conflict detection).
"""
from __future__ import annotations

import base64
import datetime as dt
import getpass
import hashlib
import json
import logging
import os
import secrets
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.Protocol.KDF import HKDF

from .. import _paths, constants
from . import credential_store, network_proxy
from .mykey_codec import structurize as _structurize, validate_text as _validate_text

log = logging.getLogger(__name__)

HKDF_SALT = b"GA-mykey-sync/v1"
INFO_KEYNAME = b"manifest-path"
INFO_META_KEY = b"manifest-key"
INFO_DATA_KEY = b"blob-key"
INFO_WRITE_AUTH = b"write-auth"

MAGIC = b"GAMK2"
MAGIC_LEGACY = b"GAMK1"
MAX_CONTAINER = 1_000_000
ONBOARDING_PREFIX = "gamk1:"
_TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
_READ_DELAYS = (1.0, 2.0)


class SyncClientError(Exception):
    """Domain failure during built-in mykey sync operations."""

    def __init__(
        self,
        status_code: int,
        error: str,
        message: str,
        *,
        retryable: bool = False,
        request_id: str | None = None,
        remote_code: str | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.retryable = retryable
        self.request_id = request_id
        self.remote_code = remote_code

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "error": self.error,
            "message": self.message,
            "returncode": 1,
            "stdout": "",
            "stderr": self.message,
        }
        if self.request_id:
            detail["request_id"] = self.request_id
        if self.remote_code:
            detail["remote_code"] = self.remote_code
        return detail


@dataclass(slots=True)
class RemoteSnapshot:
    exists: bool
    not_modified: bool = False
    etag: str | None = None
    container: bytes | None = None
    meta: dict[str, Any] | None = None
    plain: bytes | None = None
    request_id: str | None = None
    origin: str | None = None
    latency_ms: int = 0


# ── local non-secret sync state cache ───────────────────────────────────
def _sync_state_path() -> Path:
    return Path(_paths.ADMIN_DATA) / "mykey-sync-state.json"


def _bucket_for_storage_key(storage_key: str) -> str:
    return hashlib.sha256(storage_key.encode("ascii")).hexdigest()[:16]


def _load_sync_state(storage_key: str) -> dict[str, Any]:
    path = _sync_state_path()
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            bucket = data.get(_bucket_for_storage_key(storage_key))
            if isinstance(bucket, dict):
                return dict(bucket)
    except (OSError, ValueError):
        return {}
    return {}


def _save_sync_state(storage_key: str, entry: dict[str, Any]) -> None:
    path = _sync_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _paths.config_rmw_lock():
        root: dict[str, Any] = {}
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    root = loaded
        except (OSError, ValueError):
            root = {}
        root[_bucket_for_storage_key(storage_key)] = entry
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(root, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)


# ── secret storage & resolution (read key vs write token) ───────────────
def _read_local_secrets_entry(names: tuple[str, ...]) -> str | None:
    candidates = [Path(_paths.ADMIN_ROOT) / "secrets.json", Path(_paths.ADMIN_DATA) / "secrets.json"]
    for path in candidates:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for name in names:
            val = data.get(name)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def read_ga_keychain_entry(entry_name: str, home_dir: Path | None = None) -> str | None:
    """Read one named entry from GA's ``~/ga_keychain.enc`` if present."""
    enc_path = (home_dir or Path.home()) / "ga_keychain.enc"
    try:
        if not enc_path.is_file():
            return None
        blob = enc_path.read_bytes()
    except OSError:
        return None

    users: list[str] = []
    try:
        users.append(os.getlogin())
    except OSError:
        pass
    try:
        fallback_user = getpass.getuser()
        if fallback_user and fallback_user not in users:
            users.append(fallback_user)
    except Exception:
        pass

    for user in users:
        mask = hashlib.sha256(f"{user}@ga_keychain".encode()).digest()
        plain = bytes(b ^ mask[i % len(mask)] for i, b in enumerate(blob))
        try:
            data = json.loads(plain.decode("utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            val = data.get(entry_name)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def read_ga_keychain_sync_key(home_dir: Path | None = None) -> str | None:
    """Read ``ga_mykey_sync_key`` from GA's ``~/ga_keychain.enc`` if present."""
    return read_ga_keychain_entry("ga_mykey_sync_key", home_dir=home_dir)


def read_ga_keychain_write_token(home_dir: Path | None = None) -> str | None:
    """Read ``ga_mykey_write_token`` from GA's ``~/ga_keychain.enc`` if present."""
    return read_ga_keychain_entry("ga_mykey_write_token", home_dir=home_dir)


def mask_sync_key(value: str | None) -> str:
    if not value:
        return ""
    text = value.strip()
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}***{text[-4:]}"


def _migrate_legacy_config_sync_key() -> str | None:
    """Move legacy ``config.json['mykey_sync_key']`` into OS credential storage."""
    raw = _paths.load_config().get("mykey_sync_key")
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    try:
        credential_store.write_secret("mykey_sync_read", cleaned)
    except credential_store.CredentialStorageError:
        return cleaned
    _paths.update_config(lambda cfg: cfg.pop("mykey_sync_key", None))
    return cleaned


def _erase_legacy_config_sync_key() -> None:
    if "mykey_sync_key" in _paths.load_config():
        _paths.update_config(lambda cfg: cfg.pop("mykey_sync_key", None))


def resolve_sync_key() -> tuple[str | None, str]:
    """Resolve active read-only sync passphrase and its source label."""
    env_key = os.environ.get(constants.ENV_MYKEY_SYNC_PASSPHRASE, "").strip()
    if env_key:
        return env_key, "env"

    stored = credential_store.read_secret("mykey_sync_read")
    if stored:
        _erase_legacy_config_sync_key()
        return stored, credential_store.backend_source()

    migrated = _migrate_legacy_config_sync_key()
    if migrated:
        return migrated, credential_store.backend_source()

    local_secret = _read_local_secrets_entry(("mykey_sync_key", "ga_mykey_sync_key", "sync_key"))
    if local_secret:
        return local_secret, "local_secrets"

    keychain_key = read_ga_keychain_sync_key()
    if keychain_key:
        return keychain_key, "keychain"

    return None, "none"


def resolve_write_token() -> tuple[str | None, str]:
    """Resolve independent upload/write token (never derived from read key)."""
    env_token = os.environ.get(constants.ENV_MYKEY_UPLOAD_TOKEN, "").strip()
    if env_token:
        return env_token, "env"

    stored = credential_store.read_secret("mykey_sync_write")
    if stored:
        return stored, credential_store.backend_source()

    local_secret = _read_local_secrets_entry(("mykey_write_token", "ga_mykey_write_token", "write_token"))
    if local_secret:
        return local_secret, "local_secrets"

    keychain_token = read_ga_keychain_write_token()
    if keychain_token:
        return keychain_token, "keychain"

    return None, "none"


def get_sync_key_status() -> dict[str, Any]:
    """Return safe, non-secret metadata for read key & upload token."""
    read_key, read_source = resolve_sync_key()
    write_token, write_source = resolve_write_token()
    has_custom_read = credential_store.has_secret("mykey_sync_read")
    has_custom_write = credential_store.has_secret("mykey_sync_write")
    return {
        "key_configured": bool(read_key),
        "key_source": read_source,
        "key_preview": mask_sync_key(read_key),
        "has_custom_key": has_custom_read,
        "has_builtin_key": False,
        "write_key_configured": bool(write_token),
        "write_key_source": write_source,
        "write_key_preview": mask_sync_key(write_token),
        "has_custom_write_key": has_custom_write,
        "can_upload": bool(read_key and write_token),
    }


def _validate_secret_input(cleaned: str, *, error_code: str, label: str) -> None:
    if cleaned and any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise SyncClientError(400, error_code, f"{label}不能包含空白或控制字符")
    if cleaned:
        try:
            credential_store.validate_secret_length(cleaned)
        except credential_store.CredentialStorageError as exc:
            raise SyncClientError(400, error_code, str(exc)) from None


def save_sync_key(sync_key: str | None, *, clear: bool = False) -> dict[str, Any]:
    """Persist or clear the read-only sync key in OS credential storage."""
    if not clear and sync_key is None:
        return get_sync_key_status()
    cleaned = "" if clear else (sync_key or "").strip()
    _validate_secret_input(cleaned, error_code="invalid_sync_key", label="同步密钥")
    try:
        if cleaned:
            credential_store.write_secret("mykey_sync_read", cleaned)
        else:
            credential_store.delete_secret("mykey_sync_read")
    except credential_store.CredentialStorageError as exc:
        raise SyncClientError(500, "credential_storage_error", str(exc)) from None
    _erase_legacy_config_sync_key()
    return get_sync_key_status()


def save_write_token(write_token: str | None, *, clear: bool = False) -> dict[str, Any]:
    """Persist or clear the independent upload token in OS credential storage."""
    if not clear and write_token is None:
        return get_sync_key_status()
    cleaned = "" if clear else (write_token or "").strip()
    _validate_secret_input(cleaned, error_code="invalid_write_token", label="上传口令")
    try:
        if cleaned:
            credential_store.write_secret("mykey_sync_write", cleaned)
        else:
            credential_store.delete_secret("mykey_sync_write")
    except credential_store.CredentialStorageError as exc:
        raise SyncClientError(500, "credential_storage_error", str(exc)) from None
    return get_sync_key_status()


def require_sync_key() -> str:
    key, _ = resolve_sync_key()
    if not key:
        raise SyncClientError(
            400,
            "sync_key_not_configured",
            "未配置同步密钥：请在「设置 → 密钥同步」中填写只读同步密钥或导入接入码",
        )
    return key


def require_write_token() -> str:
    token, _ = resolve_write_token()
    if not token:
        raise SyncClientError(
            403,
            "sync_write_key_not_configured",
            "当前设备为只读模式：未配置上传口令（高级口令），不能覆盖云端配置",
        )
    return token


# ── single read-only onboarding code (gamk1:...) ────────────────────────
def export_onboarding_code(sync_url: str, passphrase: str | None = None) -> str:
    """Encode sync URL + read-only key into a single onboarding code (never includes write token)."""
    url = (sync_url or "").strip().rstrip("/")
    if not url:
        raise SyncClientError(400, "sync_url_not_configured", "请先填写并保存同步服务域名，再导出接入码")
    key = passphrase or require_sync_key()
    payload = json.dumps({"v": 1, "url": url, "key": key}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{ONBOARDING_PREFIX}{encoded}"


def parse_onboarding_code(raw: str) -> tuple[str, str]:
    """Decode and validate a read-only onboarding code ``(sync_url, read_key)``."""
    text = (raw or "").strip()
    if not text.startswith(ONBOARDING_PREFIX):
        raise SyncClientError(400, "invalid_onboarding_code", "接入码格式无效（应以 gamk1: 开头）")
    body = text[len(ONBOARDING_PREFIX):].strip()
    if not body:
        raise SyncClientError(400, "invalid_onboarding_code", "接入码内容为空")
    padded = body + "=" * (-len(body) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        raise SyncClientError(400, "invalid_onboarding_code", "接入码无法解析，请确认复制完整") from None
    if not isinstance(data, dict) or data.get("v") != 1:
        raise SyncClientError(400, "invalid_onboarding_code", "接入码版本不受支持")
    url = data.get("url")
    key = data.get("key")
    if not isinstance(url, str) or not url.strip() or not isinstance(key, str) or not key.strip():
        raise SyncClientError(400, "invalid_onboarding_code", "接入码缺少同步域名或只读密钥")
    cleaned_key = key.strip()
    _validate_secret_input(cleaned_key, error_code="invalid_onboarding_code", label="接入码中的密钥")
    return url.strip(), cleaned_key


# ── HKDF-SHA256 & GAMK2 container protocol ─────────────────────────────
def _hkdf(passphrase: str, info: bytes, length: int) -> bytes:
    return HKDF(
        passphrase.encode("utf-8"),
        length,
        HKDF_SALT,
        SHA256,
        num_keys=1,
        context=info,
    )


def derive_storage_key(passphrase: str) -> str:
    return _hkdf(passphrase, INFO_KEYNAME, 16).hex()


def derive_meta_key(passphrase: str) -> bytes:
    return _hkdf(passphrase, INFO_META_KEY, 32)


def derive_data_key(passphrase: str) -> bytes:
    return _hkdf(passphrase, INFO_DATA_KEY, 32)


def derive_write_token(passphrase: str) -> str:
    """Legacy helper retained for reference vector tests; never used for upload auth."""
    return _hkdf(passphrase, INFO_WRITE_AUTH, 32).hex()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encrypt(key: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    nonce = secrets.token_bytes(12)
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    if aad:
        cipher.update(aad)
    ciphertext, tag = cipher.encrypt_and_digest(plaintext)
    return MAGIC + nonce + ciphertext + tag


def decrypt(key: bytes, blob: bytes, aad: bytes = b"") -> bytes:
    if blob.startswith(MAGIC_LEGACY):
        raise ValueError("检测到旧版 GAMK1 容器：请重新上传一次")
    if not blob.startswith(MAGIC):
        raise ValueError("容器 magic mismatch（密钥错误或文件损坏）")
    min_len = len(MAGIC) + 12 + 16
    if len(blob) < min_len:
        raise ValueError("容器长度不完整")
    nonce = blob[len(MAGIC):len(MAGIC) + 12]
    ciphertext = blob[len(MAGIC) + 12:-16]
    tag = blob[-16:]
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    if aad:
        cipher.update(aad)
    try:
        return cipher.decrypt_and_verify(ciphertext, tag)
    except ValueError as exc:
        raise ValueError("容器解密校验失败（同步密钥不匹配或数据损坏）") from exc


def build_container(
    passphrase: str,
    version: int,
    data: bytes,
    *,
    device: str | None = None,
    client: str | None = None,
    base_sha256: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    meta: dict[str, Any] = {
        "v": 2,
        "version": version,
        "ts": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source_sha256": sha256_hex(data),
        "size": len(data),
        "alg": "AES-256-GCM/HKDF-SHA256",
    }
    if device:
        meta["device"] = device
    if client:
        meta["client"] = client
    if base_sha256:
        meta["base_sha256"] = base_sha256
    meta_ct = encrypt(
        derive_meta_key(passphrase),
        json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        aad=b"meta",
    )
    data_ct = encrypt(
        derive_data_key(passphrase),
        data,
        aad=f"data/v{version}".encode("utf-8"),
    )
    container = MAGIC + struct.pack(">I", len(meta_ct)) + meta_ct + data_ct
    return container, meta


def parse_container(passphrase: str, container: bytes) -> tuple[dict[str, Any], bytes]:
    if not container.startswith(MAGIC):
        if container.startswith(MAGIC_LEGACY):
            raise ValueError("远端仍是旧版 GAMK1 数据，请先上传更新一次")
        raise ValueError("容器 magic mismatch（密钥错误或文件损坏）")
    off = len(MAGIC)
    if len(container) < off + 4:
        raise ValueError("容器元数据头损坏")
    (meta_len,) = struct.unpack(">I", container[off:off + 4])
    off += 4
    if meta_len < 33 or off + meta_len > len(container):
        raise ValueError("容器元数据长度非法")
    meta_ct = container[off:off + meta_len]
    data_ct = container[off + meta_len:]
    meta = json.loads(decrypt(derive_meta_key(passphrase), meta_ct, aad=b"meta").decode("utf-8"))
    version = meta["version"]
    data = decrypt(derive_data_key(passphrase), data_ct, aad=f"data/v{version}".encode("utf-8"))
    return meta, data


# ── direct HTTP transport (no proxy) ────────────────────────────────────
def _direct_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    return session


def _norm_etag(value: str | None) -> str:
    if not value:
        return ""
    s = value.strip()
    if s.startswith("W/"):
        s = s[2:].strip()
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        s = s[1:-1]
    return s


def _response_diag(resp: requests.Response) -> tuple[str | None, str | None]:
    headers = getattr(resp, "headers", None) or {}
    req_id = headers.get("X-Request-ID") or headers.get("x-request-id")
    remote_code: str | None = None
    content = getattr(resp, "content", b"")
    if isinstance(content, (bytes, bytearray)) and content.lstrip().startswith(b"{"):
        try:
            payload = json.loads(content.decode("utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("code"), str):
                remote_code = payload["code"]
        except Exception:
            pass
    return (str(req_id) if req_id else None), remote_code


def _transport_error(exc: requests.RequestException) -> SyncClientError:
    if isinstance(exc, requests.exceptions.SSLError):
        return SyncClientError(502, "sync_tls_error", "TLS 连接校验失败，请检查系统时间或证书")
    if isinstance(exc, requests.Timeout):
        return SyncClientError(504, "sync_timeout", "同步请求超时", retryable=True)
    if isinstance(
        exc,
        (
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
        ),
    ):
        return SyncClientError(502, "sync_network_error", "同步连接中断或响应未接收完整", retryable=True)
    return SyncClientError(502, "sync_network_error", "同步网络请求失败")


def _session_get(
    session: requests.Session,
    url: str,
    *,
    headers: dict[str, str],
    timeout: int,
) -> requests.Response:
    proxy_kwargs = network_proxy.apply_requests_proxy(session, url, channel="mykey_sync")
    try:
        return session.get(url, headers=headers, timeout=timeout, **proxy_kwargs)
    except requests.RequestException as exc:
        raise _transport_error(exc) from None


def _read_http_error(resp: requests.Response) -> SyncClientError:
    req_id, remote_code = _response_diag(resp)
    status = resp.status_code
    return SyncClientError(
        502,
        "sync_http_error",
        f"同步服务返回 HTTP {status}",
        retryable=status in _TRANSIENT_HTTP,
        request_id=req_id,
        remote_code=remote_code,
    )


def _retry_read(phase: str, read):
    for attempt in range(1, len(_READ_DELAYS) + 2):
        try:
            return read()
        except requests.RequestException as exc:
            failure = _transport_error(exc)
        except SyncClientError as exc:
            failure = exc
        if not failure.retryable or attempt > len(_READ_DELAYS):
            count = f"（共尝试 {attempt} 次）" if attempt > 1 else ""
            raise SyncClientError(
                failure.status_code,
                failure.error,
                f"{phase}：{failure.message}{count}",
                request_id=failure.request_id,
                remote_code=failure.remote_code,
            ) from None
        time.sleep(_READ_DELAYS[attempt - 1])
    raise AssertionError("unreachable")


def _session_get_with_retry(
    session: requests.Session,
    url: str,
    *,
    headers: dict[str, str],
    timeout: int,
    phase: str,
) -> requests.Response:
    def read():
        resp = _session_get(session, url, headers=headers, timeout=timeout)
        if resp.status_code not in {200, 304, 404}:
            raise _read_http_error(resp)
        return resp

    return _retry_read(phase, read)


def _session_put(
    session: requests.Session,
    url: str,
    *,
    data: bytes,
    token: str,
    timeout: int,
    extra_headers: dict[str, str] | None = None,
) -> requests.Response:
    headers = {
        "User-Agent": "GA-mykey-sync/3.0",
        "Content-Type": "application/octet-stream",
        "Authorization": f"Bearer {token}",
    }
    if extra_headers:
        headers.update(extra_headers)
    proxy_kwargs = network_proxy.apply_requests_proxy(session, url, channel="mykey_sync")
    try:
        # Never follow redirects on PUT so a 307/308 cannot silently replay writes.
        return session.put(url, data=data, headers=headers, timeout=timeout, allow_redirects=False, **proxy_kwargs)
    except requests.RequestException as exc:
        raise _transport_error(exc) from None


def _device_label() -> str:
    try:
        host = socket.gethostname().strip()
        return host[:64] if host else "desktop"
    except OSError:
        return "desktop"


def _client_label() -> str:
    return "gyra"


# ── single-round read & structured diff ─────────────────────────────────
def fetch_remote_container(
    base_url: str,
    passphrase: str | None = None,
    *,
    if_none_match: str | None = None,
    timeout: int = 12,
) -> RemoteSnapshot:
    secret = passphrase or require_sync_key()
    storage_key = derive_storage_key(secret)
    url = f"{base_url.rstrip('/')}/{storage_key}"
    headers = {
        "User-Agent": "GA-mykey-sync/3.0",
        "Cache-Control": "no-cache",
        "Accept": "application/octet-stream",
    }
    if if_none_match:
        headers["If-None-Match"] = f'"{_norm_etag(if_none_match)}"'

    started = time.perf_counter()
    with _direct_session() as session:
        resp = _session_get_with_retry(session, url, headers=headers, timeout=timeout, phase="读取云端配置")
    latency_ms = int((time.perf_counter() - started) * 1000)

    resp_headers = getattr(resp, "headers", None) or {}
    req_id = resp_headers.get("X-Request-ID") or resp_headers.get("x-request-id")
    origin = resp_headers.get("X-MyKey-Origin") or resp_headers.get("x-mykey-origin")
    etag = _norm_etag(resp_headers.get("ETag") or resp_headers.get("etag"))

    if resp.status_code == 304:
        return RemoteSnapshot(
            exists=True,
            not_modified=True,
            etag=etag or _norm_etag(if_none_match),
            request_id=req_id,
            origin=origin,
            latency_ms=latency_ms,
        )
    if resp.status_code == 404:
        return RemoteSnapshot(
            exists=False,
            request_id=req_id,
            origin=origin,
            latency_ms=latency_ms,
        )

    container = resp.content
    if not etag:
        etag = sha256_hex(container)
    try:
        meta, plain = parse_container(secret, container)
    except ValueError as exc:
        raise SyncClientError(
            400,
            "sync_decrypt_failed",
            f"未能解密云端配置：{exc}",
            request_id=req_id,
        ) from exc

    remote_sha = meta.get("source_sha256")
    if not isinstance(remote_sha, str) or sha256_hex(plain) != remote_sha:
        raise SyncClientError(
            400,
            "sync_decrypt_failed",
            "云端明文校验和与元数据不一致，已拒绝使用",
            request_id=req_id,
        )

    _save_sync_state(
        storage_key,
        {
            "etag": etag,
            "source_sha256": remote_sha,
            "version": int(meta.get("version", 0)),
            "ts": meta.get("ts"),
            "device": meta.get("device"),
            "client": meta.get("client"),
            "checked_at": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        },
    )

    return RemoteSnapshot(
        exists=True,
        not_modified=False,
        etag=etag,
        container=container,
        meta=meta,
        plain=plain,
        request_id=req_id,
        origin=origin,
        latency_ms=latency_ms,
    )


def summarize_structured_diff(base_text: str | None, target_text: str | None) -> dict[str, Any]:
    """Compute a safe, masked diff summary of ``base_text -> target_text``."""
    base_struct = _structurize(base_text or "")
    target_struct = _structurize(target_text or "")

    def _entry_map(struct: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for item in list(struct.get("mixins") or []) + list(struct.get("sessions") or []):
            var = item.get("var")
            if isinstance(var, str):
                out[var] = item
        return out

    base_map = _entry_map(base_struct)
    target_map = _entry_map(target_struct)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []
    unchanged_count = 0

    for var, target_item in target_map.items():
        fields = target_item.get("fields") or {}
        summary = {
            "var": var,
            "type": target_item.get("type") or "oai",
            "name": str(fields.get("name") or var),
            "model": str(fields.get("model") or "") or None,
        }
        if var not in base_map:
            added.append(summary)
            continue
        base_fields = base_map[var].get("fields") or {}
        if base_map[var].get("type") != target_item.get("type"):
            changed_fields = ["type"]
        else:
            all_keys = sorted(set(base_fields.keys()) | set(fields.keys()))
            changed_fields = [k for k in all_keys if base_fields.get(k) != fields.get(k)]
        if changed_fields:
            modified.append({**summary, "changed_fields": changed_fields})
        else:
            unchanged_count += 1

    for var, base_item in base_map.items():
        if var in target_map:
            continue
        fields = base_item.get("fields") or {}
        removed.append({
            "var": var,
            "type": base_item.get("type") or "oai",
            "name": str(fields.get("name") or var),
            "model": str(fields.get("model") or "") or None,
        })

    base_proxy = (base_struct.get("globals") or {}).get("proxy")
    target_proxy = (target_struct.get("globals") or {}).get("proxy")
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "unchanged_count": unchanged_count,
        "proxy_changed": base_proxy != target_proxy,
    }


def _safe_remote_meta_view(meta: dict[str, Any] | None, etag: str | None) -> dict[str, Any] | None:
    if not meta:
        return None
    sha = str(meta.get("source_sha256") or "")
    return {
        "version": int(meta.get("version", 0)),
        "ts": meta.get("ts"),
        "size": meta.get("size"),
        "device": meta.get("device"),
        "client": meta.get("client"),
        "sha256_short": sha[:12] if sha else None,
        "etag": etag,
    }


def inspect_sync_status(
    base_url: str,
    target: Path,
    passphrase: str | None = None,
    *,
    timeout: int = 12,
) -> dict[str, Any]:
    """Inspect remote vs local sync state and produce bidirectional diff previews."""
    secret = passphrase or require_sync_key()
    storage_key = derive_storage_key(secret)
    cached = _load_sync_state(storage_key)

    local_exists = target.is_file()
    local_text = target.read_text(encoding="utf-8") if local_exists else ""
    local_sha = sha256_hex(local_text.encode("utf-8")) if local_exists else None

    snap = fetch_remote_container(base_url, secret, timeout=timeout)
    write_token, _ = resolve_write_token()
    can_upload = bool(write_token)

    if not snap.exists:
        return {
            "state": "remote_empty",
            "in_sync": False,
            "local_exists": local_exists,
            "local_sha256_short": local_sha[:12] if local_sha else None,
            "remote_exists": False,
            "remote_meta": None,
            "can_upload": can_upload,
            "latency_ms": snap.latency_ms,
            "origin": snap.origin,
            "request_id": snap.request_id,
            "fetch_diff": None,
            "upload_diff": summarize_structured_diff("", local_text) if local_exists else None,
        }

    assert snap.meta is not None and snap.plain is not None
    remote_text = snap.plain.decode("utf-8", errors="replace")
    remote_sha = str(snap.meta.get("source_sha256") or "")
    last_synced_sha = cached.get("source_sha256")

    if local_exists and local_sha == remote_sha:
        state = "in_sync"
    elif not local_exists:
        state = "local_missing"
    elif last_synced_sha and local_sha == last_synced_sha and remote_sha != last_synced_sha:
        state = "remote_newer"
    elif last_synced_sha and remote_sha == last_synced_sha and local_sha != last_synced_sha:
        state = "local_ahead"
    else:
        state = "diverged"

    return {
        "state": state,
        "in_sync": state == "in_sync",
        "local_exists": local_exists,
        "local_sha256_short": local_sha[:12] if local_sha else None,
        "remote_exists": True,
        "remote_meta": _safe_remote_meta_view(snap.meta, snap.etag),
        "can_upload": can_upload,
        "latency_ms": snap.latency_ms,
        "origin": snap.origin,
        "request_id": snap.request_id,
        "fetch_diff": summarize_structured_diff(local_text, remote_text),
        "upload_diff": summarize_structured_diff(remote_text, local_text) if local_exists else None,
    }


def test_sync_connection(
    base_url: str,
    passphrase: str | None = None,
    write_token: str | None = None,
    *,
    timeout: int = 12,
) -> dict[str, Any]:
    """Read-only diagnostic check for URL, TLS/origin reachability, key decryption, and permissions."""
    steps: list[dict[str, Any]] = []
    steps.append({"id": "url", "label": "同步地址", "ok": True, "detail": base_url})

    secret = passphrase
    if secret is None:
        secret, _ = resolve_sync_key()
    if write_token is None:
        write_token, _ = resolve_write_token()

    if not secret:
        # Even without a read key, probe the origin with a fixed synthetic 32-hex path
        # so the user can still verify DNS/TLS/SV reachability independently.
        probe_url = f"{base_url.rstrip('/')}/{'0' * 32}"
        started = time.perf_counter()
        try:
            with _direct_session() as session:
                resp = _session_get_with_retry(
                    session,
                    probe_url,
                    headers={"User-Agent": "GA-mykey-sync/3.0", "Cache-Control": "no-cache"},
                    timeout=timeout,
                    phase="连接测试",
                )
        except SyncClientError as exc:
            steps.append({"id": "network", "label": "连接与 TLS", "ok": False, "detail": exc.message, "request_id": exc.request_id})
            return {"ok": False, "can_upload": bool(write_token), "steps": steps}
        latency_ms = int((time.perf_counter() - started) * 1000)
        hdrs = getattr(resp, "headers", None) or {}
        origin = hdrs.get("X-MyKey-Origin") or hdrs.get("x-mykey-origin")
        req_id = hdrs.get("X-Request-ID") or hdrs.get("x-request-id")
        detail = f"直连可达（{latency_ms} ms" + (f"，源站 {origin}" if origin else "") + "）"
        steps.append({"id": "network", "label": "连接与 TLS", "ok": True, "detail": detail, "latency_ms": latency_ms, "origin": origin, "request_id": req_id})
        steps.append({"id": "decrypt", "label": "同步密钥校验", "ok": False, "detail": "尚未配置只读同步密钥"})
        steps.append({"id": "permission", "label": "设备权限", "ok": True, "detail": "未配置同步密钥"})
        return {"ok": False, "can_upload": False, "steps": steps}

    try:
        snap = fetch_remote_container(base_url, secret, timeout=timeout)
    except SyncClientError as exc:
        if exc.error == "sync_decrypt_failed":
            steps.append({"id": "network", "label": "连接与 TLS", "ok": True, "detail": "连接正常", "request_id": exc.request_id})
            steps.append({"id": "decrypt", "label": "云端容器解密", "ok": False, "detail": exc.message, "request_id": exc.request_id})
        else:
            steps.append({"id": "network", "label": "连接与 TLS", "ok": False, "detail": exc.message, "request_id": exc.request_id})
        return {"ok": False, "can_upload": bool(write_token), "steps": steps}

    net_detail = f"直连可达（{snap.latency_ms} ms" + (f"，源站 {snap.origin}" if snap.origin else "") + "）"
    steps.append({"id": "network", "label": "连接与 TLS", "ok": True, "detail": net_detail, "latency_ms": snap.latency_ms, "origin": snap.origin, "request_id": snap.request_id})
    if snap.exists and snap.meta is not None:
        steps.append({
            "id": "decrypt",
            "label": "云端容器与解密",
            "ok": True,
            "detail": f"校验通过（v{snap.meta.get('version')}，{snap.meta.get('size')} B）",
        })
    else:
        steps.append({
            "id": "decrypt",
            "label": "云端容器与解密",
            "ok": True,
            "detail": "服务可达，当前云端尚为空（404），可由主设备首次上传",
        })
    perm_detail = "读写权限（已配置高级上传口令）" if write_token else "只读权限（仅可下载）"
    steps.append({"id": "permission", "label": "设备权限", "ok": True, "detail": perm_detail})
    return {
        "ok": True,
        "remote_exists": snap.exists,
        "remote_meta": _safe_remote_meta_view(snap.meta, snap.etag),
        "can_upload": bool(write_token),
        "latency_ms": snap.latency_ms,
        "origin": snap.origin,
        "request_id": snap.request_id,
        "steps": steps,
    }


def upload_mykey(
    base_url: str,
    source: Path,
    passphrase: str | None = None,
    write_token: str | None = None,
    *,
    expected_etag: str | None = None,
    force: bool = False,
    timeout: int = 25,
    retries: int = 4,
) -> dict[str, Any]:
    secret = passphrase or require_sync_key()
    token = write_token or require_write_token()

    text = source.read_text(encoding="utf-8")
    ok, msg, _, _ = _validate_text(text)
    if not ok:
        raise SyncClientError(400, "syntax_error", f"本地 mykey.py 语法不通过，拒绝上传：{msg}")

    src_bytes = source.read_bytes()
    source_sha = sha256_hex(src_bytes)
    storage_key = derive_storage_key(secret)
    url = f"{base_url.rstrip('/')}/{storage_key}"
    get_headers = {
        "User-Agent": "GA-mykey-sync/3.0",
        "Cache-Control": "no-cache",
        "Accept": "application/octet-stream",
    }

    with _direct_session() as session:
        remote_version = 0
        rmeta: dict[str, Any] = {}
        current_etag: str | None = None

        cur_resp = _session_get_with_retry(session, url, headers=get_headers, timeout=12, phase="上传前读取云端版本")
        cur_bytes = None if cur_resp.status_code == 404 else cur_resp.content
        if cur_resp.status_code == 200:
            hdrs = getattr(cur_resp, "headers", None) or {}
            current_etag = _norm_etag(hdrs.get("ETag") or hdrs.get("etag")) or (
                sha256_hex(cur_bytes) if cur_bytes else None
            )

        if cur_bytes:
            try:
                rmeta, _ = parse_container(secret, cur_bytes)
                remote_version = int(rmeta.get("version", 0))
            except Exception as exc:
                log.warning("existing remote container unreadable during upload (%s); overwriting as v1", type(exc).__name__)
                rmeta = {}

        if expected_etag is not None and not force:
            want_base = _norm_etag(expected_etag)
            if current_etag is None or want_base != current_etag:
                raise SyncClientError(
                    409,
                    "sync_conflict",
                    "云端配置在你确认之后已被其他设备更新，请刷新对比差异后再决定是否覆盖",
                )

        if not force and remote_version and rmeta.get("source_sha256") == source_sha:
            if current_etag:
                _save_sync_state(
                    storage_key,
                    {
                        "etag": current_etag,
                        "source_sha256": source_sha,
                        "version": remote_version,
                        "ts": rmeta.get("ts"),
                        "device": rmeta.get("device"),
                        "client": rmeta.get("client"),
                        "checked_at": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                    },
                )
            return {
                "returncode": 0,
                "stdout": f"[upload] 远端已是最新 version={remote_version} sha256={source_sha[:12]}，无需重发布",
                "stderr": "",
            }

        version = remote_version + 1
        container, meta = build_container(
            secret,
            version,
            src_bytes,
            device=_device_label(),
            client=_client_label(),
            base_sha256=rmeta.get("source_sha256") if rmeta else None,
        )
        if len(container) > MAX_CONTAINER:
            raise SyncClientError(400, "sync_container_too_large", f"加密容器超过上限（{len(container)}B > {MAX_CONTAINER}B）")

        put_extra_headers: dict[str, str] = {}
        if not force:
            if current_etag:
                put_extra_headers["If-Match"] = f'"{current_etag}"'
            elif cur_resp.status_code == 404:
                put_extra_headers["If-None-Match"] = "*"

        want = sha256_hex(container)
        write_uncertain: str | None = None
        put_req_id: str | None = None
        put_confirmed = False

        try:
            put_resp = _session_put(
                session,
                url,
                data=container,
                token=token,
                timeout=timeout,
                extra_headers=put_extra_headers,
            )
        except SyncClientError as exc:
            if exc.error == "sync_tls_error":
                raise
            # Never retry PUT on ambiguous transport outcome; verify via GET below.
            write_uncertain = exc.message
        else:
            put_req_id, put_remote_code = _response_diag(put_resp)
            status = put_resp.status_code
            if status in {401, 403}:
                raise SyncClientError(
                    403,
                    "sync_auth_failed",
                    f"上传口令认证失败（HTTP {status}），请确认高级上传口令与服务端匹配",
                    request_id=put_req_id,
                    remote_code=put_remote_code,
                )
            if status == 412:
                raise SyncClientError(
                    409,
                    "sync_conflict",
                    "云端配置已被其他设备抢先更新（HTTP 412），请先下载查看差异后再决定是否覆盖",
                    request_id=put_req_id,
                    remote_code=put_remote_code or "conflict",
                )
            if status == 413:
                raise SyncClientError(
                    413,
                    "sync_container_too_large",
                    "服务端拒绝接收：请求体超过 1 MiB 上限",
                    request_id=put_req_id,
                    remote_code=put_remote_code,
                )
            if status == 408 or 500 <= status < 600:
                write_uncertain = f"同步服务返回 HTTP {status}"
            elif not 200 <= status < 300:
                raise SyncClientError(
                    502,
                    "sync_upload_failed",
                    f"云端未确认接收上传：HTTP {status}",
                    request_id=put_req_id,
                    remote_code=put_remote_code,
                )
            else:
                # Single-origin SV returns matching ETag directly on 200.
                hdrs = getattr(put_resp, "headers", None) or {}
                resp_etag = _norm_etag(hdrs.get("ETag") or hdrs.get("etag"))
                if not resp_etag:
                    content = getattr(put_resp, "content", b"")
                    if isinstance(content, (bytes, bytearray)) and content.lstrip().startswith(b"{"):
                        try:
                            body_json = json.loads(content.decode("utf-8"))
                            if isinstance(body_json, dict) and isinstance(body_json.get("etag"), str):
                                resp_etag = _norm_etag(body_json["etag"])
                        except Exception:
                            pass
                if resp_etag == want:
                    put_confirmed = True

        if not put_confirmed:
            verified = False
            last_observation = "尚未回读"
            delays = (0.5, 1.0, 2.0, 4.0) if not write_uncertain else (1.0, 2.0, 4.0, 8.0)
            attempts = max(1, min(int(retries), len(delays)))
            for attempt in range(attempts):
                try:
                    verify_resp = _session_get(session, url, headers=get_headers, timeout=8)
                    if verify_resp.status_code == 200:
                        if sha256_hex(verify_resp.content) == want:
                            verified = True
                            break
                        last_observation = f"HTTP 200，回读内容尚未匹配（{len(verify_resp.content)}B）"
                    else:
                        vstatus = verify_resp.status_code
                        last_observation = f"HTTP {vstatus}"
                        if vstatus != 404 and vstatus not in _TRANSIENT_HTTP:
                            break
                except SyncClientError as exc:
                    last_observation = exc.message
                    if not exc.retryable:
                        break
                if attempt + 1 < attempts:
                    time.sleep(delays[attempt])
            if not verified:
                observation = f"回读 {attempt + 1} 次，最后结果：{last_observation}"
                if write_uncertain:
                    raise SyncClientError(
                        502,
                        "sync_write_unconfirmed",
                        f"上传写入结果未知：{write_uncertain}；{observation}。请勿立即重复上传，稍后先检查同步状态核对。",
                        request_id=put_req_id,
                    )
                return {
                    "returncode": 0,
                    "stdout": (
                        f"[upload] 云端已接收（状态：待确认）version={version} "
                        f"sha256={source_sha[:12]}；回读暂未确认（{observation}）。"
                        "请勿立即重复上传，稍后先检查同步状态核对。"
                    ),
                    "stderr": "",
                }

    _save_sync_state(
        storage_key,
        {
            "etag": want,
            "source_sha256": source_sha,
            "version": version,
            "ts": meta.get("ts"),
            "device": meta.get("device"),
            "client": meta.get("client"),
            "checked_at": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        },
    )

    return {
        "returncode": 0,
        "stdout": f"[upload] OK version={version} size={len(container)}B source_sha256={source_sha[:12]}",
        "stderr": "",
    }


def fetch_mykey(
    base_url: str,
    target: Path,
    passphrase: str | None = None,
    *,
    local_sha256: str | None = None,
    timeout: int = 12,
) -> dict[str, Any]:
    secret = passphrase or require_sync_key()
    storage_key = derive_storage_key(secret)
    cached = _load_sync_state(storage_key)

    # Use If-None-Match only when the current local file still matches our last synced snapshot.
    if_none_match = None
    if local_sha256 and cached.get("etag") and cached.get("source_sha256") == local_sha256:
        if_none_match = str(cached["etag"])

    snap = fetch_remote_container(base_url, secret, if_none_match=if_none_match, timeout=timeout)
    if not snap.exists:
        raise SyncClientError(
            404,
            "sync_remote_not_found",
            "云端暂无 mykey 配置（404），请先在主设备上传一次",
            request_id=snap.request_id,
        )
    if snap.not_modified:
        return {
            "returncode": 0,
            "changed": False,
            "stdout": "[fetch] 已是最新（304），无需下载",
            "stderr": "",
        }

    assert snap.meta is not None and snap.plain is not None
    remote_sha = str(snap.meta.get("source_sha256") or "")
    version = snap.meta.get("version")
    if local_sha256 and local_sha256 == remote_sha:
        return {
            "returncode": 0,
            "changed": False,
            "stdout": f"[fetch] 已是最新 version={version} sha256={remote_sha[:12]}",
            "stderr": "",
        }

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(snap.plain)
    return {
        "returncode": 0,
        "changed": True,
        "stdout": f"[fetch] updated version={version} sha256={remote_sha[:12]}",
        "stderr": "",
    }
