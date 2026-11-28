"""Built-in encrypted mykey sync client (GAMK2) and passphrase resolution.

Implements byte-compatible HKDF-SHA256 + AES-256-GCM sync directly via
``pycryptodome`` and ``requests`` so Gyra can sync without requiring an
external Python >= 3.11 + cryptography installation or manual keychain CLI
setup when a built-in, local, or user-configured key is present.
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
import struct
import sys
import time
from pathlib import Path
from typing import Any

import requests
from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.Protocol.KDF import HKDF

from .. import _paths, constants
from . import download_proxy
from .mykey_codec import validate_text as _validate_text

log = logging.getLogger(__name__)

HKDF_SALT = b"GA-mykey-sync/v1"
INFO_KEYNAME = b"manifest-path"
INFO_META_KEY = b"manifest-key"
INFO_DATA_KEY = b"blob-key"
INFO_WRITE_AUTH = b"write-auth"

MAGIC = b"GAMK2"
MAGIC_LEGACY = b"GAMK1"
MAX_CONTAINER = 1_000_000
_TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
_READ_DELAYS = (1.0, 2.0)

BUILTIN_BUNDLE_REL = Path("assets") / "mykey_sync_builtin.json"
_BUILTIN_MASK_SEED = b"GA-Hub-builtin-mykey-sync/v1"


class SyncClientError(Exception):
    """Domain failure during built-in mykey sync operations."""

    def __init__(self, status_code: int, error: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.retryable = retryable

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": self.error,
            "message": self.message,
            "returncode": 1,
            "stdout": "",
            "stderr": self.message,
        }


# ── key masking & built-in bundle helpers ──────────────────────────────
def encode_builtin_payload(passphrase: str) -> str:
    """Encode passphrase into a lightweight non-plaintext build asset."""
    raw = passphrase.encode("utf-8")
    mask = hashlib.sha256(_BUILTIN_MASK_SEED).digest()
    xored = bytes(b ^ mask[i % len(mask)] for i, b in enumerate(raw))
    return json.dumps({
        "v": 1,
        "blob": base64.b64encode(xored).decode("ascii"),
    }, separators=(",", ":")) + "\n"


def decode_builtin_payload(text: str) -> str | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    blob_b64 = data.get("blob")
    if not isinstance(blob_b64, str) or not blob_b64:
        return None
    try:
        xored = base64.b64decode(blob_b64.encode("ascii"), validate=True)
    except Exception:
        return None
    mask = hashlib.sha256(_BUILTIN_MASK_SEED).digest()
    raw = bytes(b ^ mask[i % len(mask)] for i, b in enumerate(xored))
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return value or None


def _builtin_bundle_candidates() -> list[Path]:
    out: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        out.append(Path(meipass) / BUILTIN_BUNDLE_REL)
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        out.append(exe_dir / "_internal" / BUILTIN_BUNDLE_REL)
        out.append(exe_dir / BUILTIN_BUNDLE_REL)
    out.append(_paths.ADMIN_ROOT / BUILTIN_BUNDLE_REL)
    return out


def read_builtin_sync_key() -> str | None:
    for candidate in _builtin_bundle_candidates():
        try:
            if not candidate.is_file():
                continue
            value = decode_builtin_payload(candidate.read_text(encoding="utf-8"))
            if value:
                return value
        except OSError:
            continue
    return None


def _read_local_secrets_file() -> str | None:
    candidate = _paths.ADMIN_ROOT / "secrets.json"
    try:
        if not candidate.is_file():
            return None
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("mykey_sync_key", "ga_mykey_sync_key", "sync_key"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def read_ga_keychain_sync_key(home_dir: Path | None = None) -> str | None:
    """Read ``ga_mykey_sync_key`` from GA's ``~/ga_keychain.enc`` if present."""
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
            val = data.get("ga_mykey_sync_key")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def mask_sync_key(value: str | None) -> str:
    if not value:
        return ""
    text = value.strip()
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}***{text[-4:]}"


def resolve_sync_key() -> tuple[str | None, str]:
    """Resolve active mykey sync passphrase and its source label."""
    env_key = os.environ.get(constants.ENV_MYKEY_SYNC_PASSPHRASE, "").strip()
    if env_key:
        return env_key, "env"

    cfg_key = _paths.load_config().get("mykey_sync_key")
    if isinstance(cfg_key, str) and cfg_key.strip():
        return cfg_key.strip(), "config"

    builtin = read_builtin_sync_key()
    if builtin:
        return builtin, "builtin"

    local_secret = _read_local_secrets_file()
    if local_secret:
        return local_secret, "local_secrets"

    keychain_key = read_ga_keychain_sync_key()
    if keychain_key:
        return keychain_key, "keychain"

    return None, "none"


def get_sync_key_status() -> dict[str, Any]:
    """Return safe, non-secret status metadata for the sync passphrase."""
    cfg_raw = _paths.load_config().get("mykey_sync_key")
    has_custom = isinstance(cfg_raw, str) and bool(cfg_raw.strip())
    has_builtin = read_builtin_sync_key() is not None
    key, source = resolve_sync_key()
    return {
        "key_configured": bool(key),
        "key_source": source,
        "key_preview": mask_sync_key(key),
        "has_custom_key": has_custom,
        "has_builtin_key": has_builtin,
    }


def save_sync_key(sync_key: str | None, *, clear: bool = False) -> dict[str, Any]:
    """Persist or clear a custom override sync key in config.json."""
    if not clear and sync_key is None:
        return get_sync_key_status()
    cleaned = "" if clear else (sync_key or "").strip()
    if cleaned and any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise SyncClientError(400, "invalid_sync_key", "同步密钥不能包含空白或控制字符")

    def _mutate(cfg: dict) -> None:
        if cleaned:
            cfg["mykey_sync_key"] = cleaned
        else:
            cfg.pop("mykey_sync_key", None)

    _paths.update_config(_mutate)
    return get_sync_key_status()


def require_sync_key() -> str:
    key, _ = resolve_sync_key()
    if not key:
        raise SyncClientError(
            400,
            "sync_key_not_configured",
            "未配置同步密钥：未检测到内置密钥或本机密钥，请在「设置 → 密钥同步」中填写同步密钥",
        )
    return key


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
        raise ValueError("检测到旧版 GAMK1 容器：本工具已升级为 KV 单容器格式，请重新上传一次")
    if not blob.startswith(MAGIC):
        raise ValueError("容器 magic mismatch（口令错误或文件损坏）")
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
        raise ValueError("容器解密校验失败（口令不匹配或数据损坏）") from exc


def build_container(passphrase: str, version: int, data: bytes) -> tuple[bytes, dict[str, Any]]:
    meta = {
        "v": 2,
        "version": version,
        "ts": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source_sha256": sha256_hex(data),
        "size": len(data),
        "alg": "AES-256-GCM/HKDF-SHA256",
    }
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
        raise ValueError("容器 magic mismatch（口令错误或文件损坏）")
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


# ── HTTP transport with dedicated download proxy ───────────────────────
def _transport_error(exc: requests.RequestException) -> SyncClientError:
    # requests exceptions often include the URL (whose path is a storage key).
    if isinstance(exc, requests.exceptions.SSLError):
        return SyncClientError(502, "sync_tls_error", "TLS 连接校验失败，请检查系统时间、证书及代理")
    if isinstance(exc, requests.exceptions.ProxyError):
        return SyncClientError(502, "sync_proxy_error", "无法连接下载代理", retryable=True)
    if isinstance(exc, requests.Timeout):
        return SyncClientError(504, "sync_timeout", "同步请求超时", retryable=True)
    if isinstance(exc, (requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.ContentDecodingError)):
        return SyncClientError(502, "sync_network_error", "同步连接中断或响应未接收完整", retryable=True)
    return SyncClientError(502, "sync_network_error", "同步网络请求失败")


def _session_get(session: requests.Session, url: str, *, headers: dict[str, str], timeout: int, stream: bool = False) -> requests.Response:
    proxy_options = download_proxy.apply_requests_proxy(session, url)
    try:
        return session.get(url, headers=headers, timeout=timeout, stream=stream, **proxy_options)
    except requests.RequestException as exc:
        raise _transport_error(exc) from None


def _read_http_error(status: int) -> SyncClientError:
    return SyncClientError(502, "sync_http_error", f"同步服务返回 HTTP {status}",
                           retryable=status in _TRANSIENT_HTTP)


def _retry_read(phase, read):
    for attempt in range(1, len(_READ_DELAYS) + 2):
        try:
            return read()
        except requests.RequestException as exc:
            # A streaming response may fail after the request has succeeded.
            failure = _transport_error(exc)
        except SyncClientError as exc:
            failure = exc
        if not failure.retryable or attempt > len(_READ_DELAYS):
            count = f"（共尝试 {attempt} 次）" if attempt > 1 else ""
            raise SyncClientError(failure.status_code, failure.error,
                                  f"{phase}：{failure.message}{count}") from None
        time.sleep(_READ_DELAYS[attempt - 1])
    raise AssertionError("unreachable")


def _session_get_with_retry(session, url, *, headers, timeout, phase):
    def read():
        resp = _session_get(session, url, headers=headers, timeout=timeout)
        if resp.status_code not in {200, 404}:
            raise _read_http_error(resp.status_code)
        return resp
    return _retry_read(phase, read)


def _session_put(session: requests.Session, url: str, *, data: bytes, token: str, timeout: int) -> requests.Response:
    proxy_options = download_proxy.apply_requests_proxy(session, url)
    headers = {
        "User-Agent": "GA-mykey-sync/2.0",
        "Content-Type": "application/octet-stream",
        "Authorization": f"Bearer {token}",
    }
    try:
        # A 307/308 would otherwise replay the PUT automatically.
        return session.put(url, data=data, headers=headers, timeout=timeout, allow_redirects=False, **proxy_options)
    except requests.RequestException as exc:
        raise _transport_error(exc) from None


def _read_exact(resp: requests.Response, size: int) -> bytes:
    buf = bytearray()
    for chunk in resp.iter_content(chunk_size=max(size, 1)):
        if not chunk:
            continue
        need = size - len(buf)
        buf.extend(chunk[:need])
        if len(buf) >= size:
            return bytes(buf)
    raise SyncClientError(502, "sync_network_error", "云端元数据响应不完整", retryable=True)


def probe_remote_sha256(base_url: str, passphrase: str | None = None, *, timeout: int = 12) -> str:
    secret = passphrase or require_sync_key()
    storage_key = derive_storage_key(secret)
    url = f"{base_url.rstrip('/')}/{storage_key}"

    def read_range_once(session: requests.Session, start: int, size: int) -> bytes:
        headers = {
            "Range": f"bytes={start}-{start + size - 1}",
            "Cache-Control": "no-cache",
            "Accept-Encoding": "identity",
            "User-Agent": "GA-Hub-mykey-probe/2.0",
        }
        with _session_get(session, url, headers=headers, timeout=timeout, stream=True) as resp:
            if resp.status_code == 404:
                raise SyncClientError(404, "sync_remote_not_found", "云端暂无 mykey 配置（404），请先在主设备上传一次")
            if resp.status_code == 206:
                content_range = resp.headers.get("Content-Range", "")
                if content_range and not content_range.startswith(f"bytes {start}-"):
                    raise ValueError("invalid content range")
                return _read_exact(resp, size)
            if resp.status_code == 200:
                if start > 0:
                    _read_exact(resp, start)
                return _read_exact(resp, size)
            raise _read_http_error(resp.status_code)

    with requests.Session() as session:
        try:
            header = _retry_read("读取云端版本头", lambda: read_range_once(session, 0, 9))
            if header[:5] != MAGIC:
                if header.startswith(MAGIC_LEGACY):
                    raise ValueError("远端仍是旧版 GAMK1 数据，请先上传更新一次")
                raise ValueError("unsupported container")
            length = struct.unpack(">I", header[5:9])[0]
            if not 33 <= length <= 16384:
                raise ValueError("invalid metadata length")
            meta_ct = _retry_read("读取云端版本元数据", lambda: read_range_once(session, 9, length))
            meta = json.loads(decrypt(derive_meta_key(secret), meta_ct, aad=b"meta").decode("utf-8"))
        except SyncClientError:
            raise
        except ValueError as exc:
            raise SyncClientError(400, "sync_decrypt_failed", f"未能解密云端配置：{exc}") from exc

    sha = meta.get("source_sha256")
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise SyncClientError(400, "sync_decrypt_failed", "云端元数据缺少有效的校验指纹")
    return sha


def upload_mykey(base_url: str, source: Path, passphrase: str | None = None, *, timeout: int = 25, retries: int = 7) -> dict[str, Any]:
    secret = passphrase or require_sync_key()
    text = source.read_text(encoding="utf-8")
    ok, msg, _, _ = _validate_text(text)
    if not ok:
        raise SyncClientError(400, "syntax_error", f"本地 mykey.py 语法不通过，拒绝上传：{msg}")

    src_bytes = source.read_bytes()
    source_sha = sha256_hex(src_bytes)
    storage_key = derive_storage_key(secret)
    write_token = derive_write_token(secret)
    url = f"{base_url.rstrip('/')}/{storage_key}"

    with requests.Session() as session:
        remote_version = 0
        rmeta: dict[str, Any] = {}
        get_headers = {
            "User-Agent": "GA-mykey-sync/2.0",
            "Cache-Control": "no-cache",
            "Accept": "application/octet-stream",
        }
        cur_resp = _session_get_with_retry(session, url, headers=get_headers, timeout=12, phase="上传前读取云端版本")
        cur_bytes = None if cur_resp.status_code == 404 else cur_resp.content

        if cur_bytes:
            try:
                rmeta, _ = parse_container(secret, cur_bytes)
                remote_version = int(rmeta.get("version", 0))
            except Exception as exc:
                log.warning("existing remote container unreadable during upload (%s); overwriting as v1", type(exc).__name__)
                rmeta = {}

        if remote_version and rmeta.get("source_sha256") == source_sha:
            return {
                "returncode": 0,
                "stdout": f"[upload] 远端已是最新 version={remote_version} sha256={source_sha[:12]}，无需重发布",
                "stderr": "",
            }

        version = remote_version + 1
        container, _ = build_container(secret, version, src_bytes)
        if len(container) > MAX_CONTAINER:
            raise SyncClientError(400, "sync_container_too_large", f"加密容器超过上限（{len(container)}B > {MAX_CONTAINER}B）")

        write_uncertain = None
        try:
            put_resp = _session_put(session, url, data=container, token=write_token, timeout=timeout)
        except SyncClientError as exc:
            if exc.error == "sync_tls_error":
                raise
            # No response is not proof the server did not write. Only GET from here.
            write_uncertain = exc.message
        else:
            status = put_resp.status_code
            if status in {401, 403}:
                raise SyncClientError(403, "sync_auth_failed", f"云端写入认证失败（HTTP {status}），请确认同步密钥与服务端匹配")
            if status == 408 or 500 <= status < 600:
                write_uncertain = f"同步服务返回 HTTP {status}"
            elif not 200 <= status < 300:
                raise SyncClientError(502, "sync_upload_failed", f"云端未确认接收上传：HTTP {status}")

        want = sha256_hex(container)
        # KV writes may take time to propagate to other edges. A successful
        # PUT means the write was accepted; a lagging read-back is not a failed
        # upload. Poll with bounded backoff and never repeat the PUT here.
        verified = False
        last_observation = "尚未回读"
        delays = (1.0, 2.0, 4.0, 8.0, 8.0, 8.0, 8.0)
        attempts = max(1, min(int(retries), len(delays)))
        for attempt in range(attempts):
            try:
                verify_resp = _session_get(session, url, headers=get_headers, timeout=5)
                if verify_resp.status_code == 200:
                    if sha256_hex(verify_resp.content) == want:
                        verified = True
                        break
                    last_observation = f"HTTP 200，回读内容尚未匹配（{len(verify_resp.content)}B）"
                else:
                    status = verify_resp.status_code
                    last_observation = f"HTTP {status}"
                    if status != 404 and status not in _TRANSIENT_HTTP:
                        break
            except SyncClientError as exc:
                # Keep diagnostics useful without echoing URLs or credentials.
                last_observation = exc.message
                if not exc.retryable:
                    break
            if attempt + 1 < attempts:
                time.sleep(delays[attempt])
        if not verified:
            observation = f"回读 {attempt + 1} 次，最后结果：{last_observation}"
            if write_uncertain:
                raise SyncClientError(502, "sync_write_unconfirmed",
                                      f"上传写入结果未知：{write_uncertain}；{observation}。"
                                      "请勿立即重复上传，稍后先在其他设备下载核对。")
            return {
                "returncode": 0,
                "stdout": (
                    f"[upload] 云端已接收（状态：待确认）version={version} "
                    f"sha256={source_sha[:12]}；回读暂未确认（{observation}）。"
                    "请勿立即重复上传，稍后先检查同步状态或在其他设备下载验证。"
                ),
                "stderr": "",
            }

    return {
        "returncode": 0,
        "stdout": f"[upload] OK version={version} size={len(container)}B source_sha256={source_sha[:12]}",
        "stderr": "",
    }


def fetch_mykey(base_url: str, target: Path, passphrase: str | None = None, *, timeout: int = 12) -> dict[str, Any]:
    secret = passphrase or require_sync_key()
    storage_key = derive_storage_key(secret)
    url = f"{base_url.rstrip('/')}/{storage_key}"
    headers = {
        "User-Agent": "GA-mykey-sync/2.0",
        "Cache-Control": "no-cache",
        "Accept": "application/octet-stream",
    }
    with requests.Session() as session:
        resp = _session_get_with_retry(session, url, headers=headers, timeout=timeout, phase="下载云端配置")
        if resp.status_code == 404:
            raise SyncClientError(404, "sync_remote_not_found", "云端暂无 mykey 配置（404），请先在主设备上传一次")
        container = resp.content

    try:
        meta, plain = parse_container(secret, container)
    except ValueError as exc:
        raise SyncClientError(400, "sync_decrypt_failed", f"未能解密云端配置：{exc}") from exc

    remote_sha = meta.get("source_sha256")
    if sha256_hex(plain) != remote_sha:
        raise SyncClientError(400, "sync_decrypt_failed", "云端明文校验和与元数据不一致，已拒绝写入")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(plain)
    version = meta.get("version")
    return {
        "returncode": 0,
        "stdout": f"[fetch] updated version={version} sha256={str(remote_sha)[:12]}",
        "stderr": "",
    }
