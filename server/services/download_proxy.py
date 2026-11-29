"""Dedicated download proxy resolution for app updates.

Proxy connection strings (scheme://host:port) live in ``config.json`` while
any embedded username/password credentials are stored in OS credential storage
via :mod:`credential_store`.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request as proxy_settings
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from .. import _paths, constants
from . import credential_store

_ALLOWED_SCHEMES = {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}


def normalize_download_proxy(raw: str | None) -> str:
    """Validate and normalize an optional proxy URL for updates."""
    value = (raw or "").strip()
    if not value:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError("代理地址不能包含空格或控制字符")
    if "://" not in value:
        value = f"http://{value}"
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ValueError("请输入有效的代理地址（例如 http://127.0.0.1:7890）") from exc
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError("代理协议仅支持 http://、https:// 或 socks5://")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("代理端口无效（需在 1–65535 之间）") from exc
    if not parts.netloc or not parts.hostname or parts.query or parts.fragment or parts.path not in {"", "/"}:
        raise ValueError("请输入有效的代理地址（例如 http://127.0.0.1:7890）")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("代理端口无效（需在 1–65535 之间）")
    return f"{scheme}://{parts.netloc}"


def _split_proxy_credentials(normalized: str) -> tuple[str, str]:
    """Split ``scheme://auth@host:port`` into ``(clean_url, auth)``."""
    if not normalized:
        return "", ""
    parts = urlsplit(normalized)
    if "@" not in parts.netloc:
        return normalized, ""
    auth, hostport = parts.netloc.rsplit("@", 1)
    clean_url = urlunsplit((parts.scheme, hostport, "", "", ""))
    return clean_url, auth


def _apply_stored_auth(clean_url: str, raw_secret: str | None) -> str:
    if not clean_url or not raw_secret:
        return clean_url
    auth = ""
    target_url = clean_url
    try:
        payload = json.loads(raw_secret)
        if isinstance(payload, dict) and payload.get("url") == clean_url and isinstance(payload.get("auth"), str):
            auth = payload["auth"]
    except ValueError:
        auth = raw_secret
    if not auth:
        return clean_url
    parts = urlsplit(target_url)
    hostport = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, f"{auth}@{hostport}", "", "", ""))


def _load_download_proxy_config() -> dict[str, Any]:
    """Load local and effective runtime URLs (these may contain credentials)."""
    raw_env = os.environ.get(constants.ENV_DOWNLOAD_PROXY, "").strip()
    env_proxy = ""
    if raw_env:
        try:
            env_proxy = normalize_download_proxy(raw_env)
        except ValueError:
            env_proxy = raw_env.rstrip("/")

    raw_cfg = _paths.load_config().get("download_proxy")
    config_raw = raw_cfg.strip().rstrip("/") if isinstance(raw_cfg, str) and raw_cfg.strip() else ""
    config_proxy = config_raw
    if config_raw:
        try:
            normalized_cfg = normalize_download_proxy(config_raw)
        except ValueError:
            normalized_cfg = config_raw
        clean_url, legacy_auth = _split_proxy_credentials(normalized_cfg)
        if legacy_auth:
            # One-time silent migration of proxy credentials out of config.json.
            try:
                credential_store.write_secret(
                    "download_proxy",
                    json.dumps({"url": clean_url, "auth": legacy_auth}, separators=(",", ":")),
                )
                _paths.update_config(lambda cfg: cfg.__setitem__("download_proxy", clean_url))
            except Exception:
                config_proxy = normalized_cfg
            else:
                config_proxy = _apply_stored_auth(clean_url, credential_store.read_secret("download_proxy"))
        else:
            config_proxy = _apply_stored_auth(clean_url, credential_store.read_secret("download_proxy"))

    return {
        "proxy": config_proxy,
        "effective_proxy": env_proxy or config_proxy,
        "env_override": bool(env_proxy),
    }


def _display_proxy(raw: str) -> str:
    if not raw:
        return ""
    try:
        parts = urlsplit(normalize_download_proxy(raw))
    except ValueError:
        return "代理地址无效"
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"


def get_download_proxy_config() -> dict[str, Any]:
    """Return display-only URLs; credentials never leave through this API."""
    config = _load_download_proxy_config()
    return {
        "proxy": _display_proxy(config["proxy"]),
        "effective_proxy": _display_proxy(config["effective_proxy"]),
        "env_override": config["env_override"],
    }


def save_download_proxy_config(proxy: str) -> dict[str, Any]:
    """Validate and persist proxy address in config.json and credentials in OS store."""
    normalized = normalize_download_proxy(proxy)
    clean_url, auth = _split_proxy_credentials(normalized)

    if auth:
        credential_store.write_secret(
            "download_proxy",
            json.dumps({"url": clean_url, "auth": auth}, separators=(",", ":")),
        )
    else:
        credential_store.delete_secret("download_proxy")

    def _mutate(cfg: dict) -> None:
        if clean_url:
            cfg["download_proxy"] = clean_url
        else:
            cfg.pop("download_proxy", None)

    _paths.update_config(_mutate)
    return get_download_proxy_config()


def effective_download_proxy() -> str:
    """Return configured download proxy if any, else empty string."""
    return str(_load_download_proxy_config().get("effective_proxy") or "")


def apply_requests_proxy(
    session: requests.Session,
    url: str,
    *,
    platform_name: str | None = None,
    proxy_settings_mod: Any = None,
) -> dict[str, Any]:
    """Return per-request ``proxies`` kwargs for app updates.

    When an explicit dedicated download proxy is configured, bypass environment
    proxy settings so both HTTP and HTTPS targets route strictly through it.
    Otherwise retain the existing Windows registry / environment proxy policy.
    """
    dedicated = effective_download_proxy()
    if dedicated:
        session.trust_env = False
        return {"proxies": {"http": dedicated, "https": dedicated}}

    target_platform = sys.platform if platform_name is None else platform_name
    settings_mod = proxy_settings if proxy_settings_mod is None else proxy_settings_mod
    system_proxies = settings_mod.getproxies_registry() if target_platform == "win32" else {}
    if system_proxies:
        session.trust_env = False
        parsed = urlsplit(url)
        bypassed = settings_mod.proxy_bypass_registry(parsed.hostname)
        return {"proxies": {} if bypassed else system_proxies}
    return {}
