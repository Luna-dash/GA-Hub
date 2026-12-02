"""Centralized outbound network & proxy governance for GA-Hub (Gyra).

Policy tiers:
1. Loopback (Sidecar <-> Conductor <-> LocalGateway): always direct (never proxied).
2. Direct-by-default services (MyKey EdgeOne sync, Nova remote access, domestic
   npmmirror font CDN): direct (`trust_env=False`), with optional opt-in proxy for
   MyKey sync / Nova and automatic proxy fallback for overseas font mirrors.
3. Optional-proxy services (GitHub app updates & release downloads): explicit
   `download_proxy` (OS credential vault for auth) > system/env proxy > direct.
4. Mandatory-proxy services (Agy ACP / CLI / CloudCode / OAuth): requires either
   explicit `agy_proxy` or an active OS/env proxy, verified via TCP probe before
   launching `agy` so missing/stopped proxies fail fast with an actionable error.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request as proxy_settings
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import requests

from .. import _paths, constants
from . import credential_store

ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})
LOOPBACK_NO_PROXY = "localhost,127.0.0.1,::1"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
NO_PROXY_KWARGS: dict[str, Any] = {"proxies": {"http": None, "https": None}}
PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")

AgyProxyMode = Literal["system", "custom"]
OptionalChannelMode = Literal["direct", "system", "updates_proxy"]

_DEFAULT_SCHEME_PORTS = {
    "http": 80,
    "https": 443,
    "socks4": 1080,
    "socks4a": 1080,
    "socks5": 1080,
    "socks5h": 1080,
}

# Domestic CDNs that must connect directly and never detour through overseas proxies.
DIRECT_FONT_HOSTS = frozenset({"cdn.npmmirror.com", "registry.npmmirror.com"})


def direct_requests_session() -> requests.Session:
    """Return a requests.Session that never inherits env or OS proxy settings."""
    session = requests.Session()
    session.trust_env = False
    return session


def normalize_proxy_url(raw: str | None) -> str:
    """Validate and normalize an optional HTTP/HTTPS/SOCKS proxy URL."""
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
    if scheme not in ALLOWED_PROXY_SCHEMES:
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


def split_proxy_credentials(normalized: str) -> tuple[str, str]:
    """Split ``scheme://auth@host:port`` into ``(clean_url, auth)``."""
    if not normalized:
        return "", ""
    parts = urlsplit(normalized)
    if "@" not in parts.netloc:
        return normalized, ""
    auth, hostport = parts.netloc.rsplit("@", 1)
    clean_url = urlunsplit((parts.scheme, hostport, "", "", ""))
    return clean_url, auth


def apply_stored_auth(clean_url: str, raw_secret: str | None) -> str:
    if not clean_url or not raw_secret:
        return clean_url
    auth = ""
    try:
        payload = json.loads(raw_secret)
        if isinstance(payload, dict) and payload.get("url") == clean_url and isinstance(payload.get("auth"), str):
            auth = payload["auth"]
    except ValueError:
        auth = raw_secret
    if not auth:
        return clean_url
    parts = urlsplit(clean_url)
    hostport = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, f"{auth}@{hostport}", "", "", ""))


def display_proxy(raw: str | None) -> str:
    """Return proxy URL stripped of any username/password credentials."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(normalize_proxy_url(text))
    except ValueError:
        return "代理地址无效"
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"


def _load_slot_proxy(
    slot: credential_store.CredentialSlot,
    env_name: str | None,
    config_key: str,
) -> dict[str, Any]:
    raw_env = os.environ.get(env_name, "").strip() if env_name else ""
    env_proxy = ""
    if raw_env:
        try:
            env_proxy = normalize_proxy_url(raw_env)
        except ValueError:
            env_proxy = raw_env.rstrip("/")

    raw_cfg = _paths.load_config().get(config_key)
    config_raw = raw_cfg.strip().rstrip("/") if isinstance(raw_cfg, str) and raw_cfg.strip() else ""
    config_proxy = config_raw
    if config_raw:
        try:
            normalized_cfg = normalize_proxy_url(config_raw)
        except ValueError:
            normalized_cfg = config_raw
        clean_url, legacy_auth = split_proxy_credentials(normalized_cfg)
        if legacy_auth:
            try:
                credential_store.write_secret(
                    slot,
                    json.dumps({"url": clean_url, "auth": legacy_auth}, separators=(",", ":")),
                )
                _paths.update_config(lambda cfg: cfg.__setitem__(config_key, clean_url))
            except Exception:
                config_proxy = normalized_cfg
            else:
                config_proxy = apply_stored_auth(clean_url, credential_store.read_secret(slot))
        else:
            config_proxy = apply_stored_auth(clean_url, credential_store.read_secret(slot))

    return {
        "proxy": config_proxy,
        "effective_proxy": env_proxy or config_proxy,
        "env_override": bool(env_proxy),
    }


def _save_slot_proxy(
    slot: credential_store.CredentialSlot,
    config_key: str,
    proxy: str,
) -> None:
    normalized = normalize_proxy_url(proxy)
    clean_url, auth = split_proxy_credentials(normalized)

    if auth:
        credential_store.write_secret(
            slot,
            json.dumps({"url": clean_url, "auth": auth}, separators=(",", ":")),
        )
    else:
        credential_store.delete_secret(slot)

    def _mutate(cfg: dict[str, Any]) -> None:
        if clean_url:
            cfg[config_key] = clean_url
        else:
            cfg.pop(config_key, None)

    _paths.update_config(_mutate)


def get_download_proxy_config() -> dict[str, Any]:
    config = _load_slot_proxy("download_proxy", constants.ENV_DOWNLOAD_PROXY, "download_proxy")
    return {
        "proxy": display_proxy(config["proxy"]),
        "effective_proxy": display_proxy(config["effective_proxy"]),
        "env_override": config["env_override"],
    }


def save_download_proxy_config(proxy: str) -> dict[str, Any]:
    _save_slot_proxy("download_proxy", "download_proxy", proxy)
    return get_download_proxy_config()


def effective_download_proxy() -> str:
    return str(_load_slot_proxy("download_proxy", constants.ENV_DOWNLOAD_PROXY, "download_proxy").get("effective_proxy") or "")


def _normalize_system_entry(proto: str, raw_addr: str) -> str | None:
    value = raw_addr.strip()
    if not value:
        return None
    if "://" not in value:
        scheme = "socks5h" if proto == "socks" else "http"
        value = f"{scheme}://{value}"
    try:
        normalized = normalize_proxy_url(value)
    except ValueError:
        return None
    parts = urlsplit(normalized)
    if parts.port is None:
        return None
    return normalized


def read_windows_registry_proxies(
    *,
    winreg_mod: Any = None,
    proxy_settings_mod: Any = None,
) -> tuple[dict[str, str], bool]:
    """Read Windows Internet Settings manual proxy (HTTP/HTTPS/SOCKS) and PAC flag."""
    if winreg_mod is not None:
        reg = winreg_mod
    else:
        try:
            import winreg as reg
        except ImportError:
            reg = None

    if reg is not None:
        try:
            settings = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
            with reg.OpenKey(reg.HKEY_CURRENT_USER, settings) as key:
                def read(name: str) -> Any:
                    try:
                        return reg.QueryValueEx(key, name)[0]
                    except FileNotFoundError:
                        return None

                pac = bool(read("AutoConfigURL"))
                enabled = read("ProxyEnable") == 1
                server = read("ProxyServer")
                if pac and not (enabled and isinstance(server, str) and server.strip()):
                    return {}, True
                if enabled and isinstance(server, str) and server.strip():
                    if "=" not in server:
                        parsed = _normalize_system_entry("http", server)
                        if parsed:
                            return {"http": parsed, "https": parsed, "all": parsed}, pac
                    else:
                        routes: dict[str, str] = {}
                        for entry in server.split(";"):
                            proto, sep, addr = entry.partition("=")
                            p = proto.strip().lower()
                            if sep and p in {"http", "https", "socks"}:
                                parsed = _normalize_system_entry(p, addr)
                                if parsed:
                                    routes[p] = parsed
                        http = routes.get("http") or routes.get("https") or routes.get("socks")
                        https = routes.get("https") or routes.get("http") or routes.get("socks")
                        all_proxy = routes.get("socks") or https or http
                        out = {}
                        if http:
                            out["http"] = http
                        if https:
                            out["https"] = https
                        if all_proxy:
                            out["all"] = all_proxy
                        if out:
                            return out, pac
                if pac:
                    return {}, True
        except OSError:
            pass

    if proxy_settings_mod is not None:
        try:
            reg_proxies = proxy_settings_mod.getproxies_registry() or {}
        except Exception:
            reg_proxies = {}
        out: dict[str, str] = {}
        for proto in ("http", "https", "socks"):
            val = reg_proxies.get(proto)
            if isinstance(val, str) and val.strip():
                norm = _normalize_system_entry(proto, val)
                if norm:
                    out["all" if proto == "socks" else proto] = norm
        if out:
            if "http" not in out and "all" in out:
                out["http"] = out["all"]
            if "https" not in out and "all" in out:
                out["https"] = out["all"]
            return out, False

    return {}, False


def read_env_proxies(env: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if env is None else env
    out: dict[str, str] = {}
    for key, target in (
        ("HTTPS_PROXY", "https"),
        ("https_proxy", "https"),
        ("HTTP_PROXY", "http"),
        ("http_proxy", "http"),
        ("ALL_PROXY", "all"),
        ("all_proxy", "all"),
    ):
        if target in out:
            continue
        raw = source.get(key)
        if isinstance(raw, str) and raw.strip():
            try:
                out[target] = normalize_proxy_url(raw.strip())
            except ValueError:
                continue
    if "all" in out:
        out.setdefault("http", out["all"])
        out.setdefault("https", out["all"])
    elif "https" in out or "http" in out:
        out["all"] = out.get("https") or out.get("http", "")
    return out


_TCP_PROBE_CACHE_TTL = 10.0
_TCP_PROBE_CACHE_LOCK = threading.Lock()
_TCP_PROBE_CACHE: dict[tuple[str, int], tuple[float, bool, str | None]] = {}


def clear_proxy_probe_cache() -> None:
    with _TCP_PROBE_CACHE_LOCK:
        _TCP_PROBE_CACHE.clear()


def probe_proxy_tcp(
    proxy_url: str,
    *,
    timeout: float = 1.5,
    use_cache: bool = True,
) -> tuple[bool, str | None]:
    """Check whether the configured proxy host:port is accepting TCP connections."""
    try:
        parts = urlsplit(normalize_proxy_url(proxy_url))
    except ValueError as exc:
        return False, str(exc)
    host = parts.hostname
    port = parts.port or _DEFAULT_SCHEME_PORTS.get(parts.scheme.lower())
    if not host or not port:
        return False, "代理地址缺少有效主机或端口"
    cache_key = (host.lower(), int(port))
    now = time.monotonic()
    if use_cache:
        with _TCP_PROBE_CACHE_LOCK:
            cached = _TCP_PROBE_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _TCP_PROBE_CACHE_TTL:
                return cached[1], cached[2]
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            result: tuple[bool, str | None] = (True, None)
    except OSError as exc:
        result = (False, f"无法连接代理 {host}:{port}（{exc.strerror or type(exc).__name__}）")
    with _TCP_PROBE_CACHE_LOCK:
        if len(_TCP_PROBE_CACHE) > 32:
            _TCP_PROBE_CACHE.clear()
        _TCP_PROBE_CACHE[cache_key] = (time.monotonic(), result[0], result[1])
    return result


def _policy_dict() -> dict[str, Any]:
    raw = _paths.load_config().get("network_proxy")
    return dict(raw) if isinstance(raw, dict) else {}


def _agy_mode() -> AgyProxyMode:
    val = str(_policy_dict().get("agy_mode") or "").strip().lower()
    return "custom" if val == "custom" else "system"


def _channel_mode(channel: Literal["mykey_sync", "nova"]) -> OptionalChannelMode:
    val = str(_policy_dict().get(f"{channel}_mode") or "").strip().lower()
    if val in {"direct", "system", "updates_proxy"}:
        return val  # type: ignore[return-value]
    return "direct"


def resolve_system_or_env_proxy(
    *,
    base_env: dict[str, str] | None = None,
    platform_name: str | None = None,
    winreg_mod: Any = None,
    proxy_settings_mod: Any = None,
) -> tuple[dict[str, str], str | None, bool]:
    """Return ``(proxies_dict, source, pac_only)`` from OS registry or env."""
    target_platform = sys.platform if platform_name is None else platform_name
    pac_only = False
    if target_platform == "win32":
        reg_proxies, pac_only = read_windows_registry_proxies(
            winreg_mod=winreg_mod,
            proxy_settings_mod=proxy_settings_mod,
        )
        if reg_proxies:
            return reg_proxies, "system_registry", pac_only
    env_proxies = read_env_proxies(base_env)
    if env_proxies:
        return env_proxies, "env", pac_only
    return {}, None, pac_only


def resolve_agy_proxy(
    *,
    base_env: dict[str, str] | None = None,
    platform_name: str | None = None,
    winreg_mod: Any = None,
    check_reachable: bool = True,
    tcp_probe: Any = None,
) -> dict[str, Any]:
    """Resolve mandatory proxy for Agy and optionally verify TCP reachability."""
    slot_cfg = _load_slot_proxy("agy_proxy", constants.ENV_AGY_PROXY, "agy_proxy")
    mode = _agy_mode()
    selected_url = ""
    source = ""
    pac_only = False
    proxies: dict[str, str] = {}

    if slot_cfg["env_override"]:
        selected_url = str(slot_cfg["effective_proxy"])
        source = "env_override"
    elif mode == "custom" or slot_cfg["proxy"]:
        if slot_cfg["proxy"]:
            selected_url = str(slot_cfg["proxy"])
            source = "custom"
        else:
            return {
                "ok": False,
                "mode": mode,
                "source": "custom",
                "reason": "proxy_missing",
                "display": "",
                "message": "Agy 已切换为自定义代理，但尚未填写代理地址，请在「设置 → 网络与代理」中填写。",
            }

    if selected_url:
        try:
            normalized = normalize_proxy_url(selected_url)
        except ValueError as exc:
            return {
                "ok": False,
                "mode": mode,
                "source": source,
                "reason": "proxy_invalid",
                "display": display_proxy(selected_url),
                "message": f"Agy 代理地址无效：{exc}",
            }
        proxies = {"http": normalized, "https": normalized, "all": normalized}
    else:
        proxies, detected_source, pac_only = resolve_system_or_env_proxy(
            base_env=base_env,
            platform_name=platform_name,
            winreg_mod=winreg_mod,
        )
        source = detected_source or ("pac_only" if pac_only else "none")
        selected_url = proxies.get("https") or proxies.get("http") or proxies.get("all") or ""

    if not selected_url:
        if pac_only:
            msg = (
                "检测到系统使用 PAC 自动代理脚本，Agy CLI 无法自动解析 PAC；"
                "请开启系统手动代理或在「设置 → 网络与代理」中为 Agy 填写代理地址。"
            )
        else:
            msg = (
                "Agy 需要通过代理访问，当前未检测到系统代理或自定义代理。"
                "请先开启系统代理，或在「设置 → 网络与代理」中配置 Agy 代理。"
            )
        return {
            "ok": False,
            "mode": mode,
            "source": source,
            "reason": "proxy_missing",
            "display": "",
            "message": msg,
        }

    probe_fn = probe_proxy_tcp if tcp_probe is None else tcp_probe
    if check_reachable:
        reachable, err = probe_fn(selected_url)
        if not reachable:
            shown = display_proxy(selected_url)
            return {
                "ok": False,
                "mode": mode,
                "source": source,
                "reason": "proxy_unreachable",
                "display": shown,
                "message": (
                    f"Agy 代理未响应（{err or shown}）。"
                    "请先启动代理客户端，或在「设置 → 网络与代理」中修改 Agy 代理设置。"
                ),
            }

    return {
        "ok": True,
        "mode": mode,
        "source": source,
        "reason": None,
        "display": display_proxy(selected_url),
        "http": proxies.get("http") or selected_url,
        "https": proxies.get("https") or selected_url,
        "all": proxies.get("all") or selected_url,
    }


def apply_requests_proxy(
    session: requests.Session,
    url: str,
    *,
    channel: Literal["updates", "fonts", "mykey_sync"] = "updates",
    platform_name: str | None = None,
    proxy_settings_mod: Any = None,
) -> dict[str, Any]:
    """Return per-request ``proxies`` kwargs and adjust ``session.trust_env`` cleanly."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host in LOOPBACK_HOSTS:
        session.trust_env = False
        return dict(NO_PROXY_KWARGS)

    if channel == "fonts" and host in DIRECT_FONT_HOSTS:
        session.trust_env = False
        return dict(NO_PROXY_KWARGS)

    if channel == "mykey_sync":
        mode = _channel_mode("mykey_sync")
        if mode == "direct":
            session.trust_env = False
            return {}
        if mode == "updates_proxy":
            dedicated = effective_download_proxy()
            if dedicated:
                session.trust_env = False
                return {"proxies": {"http": dedicated, "https": dedicated}}
        # mode == "system" or fallback from updates_proxy without explicit proxy
        sys_proxies, _, _ = resolve_system_or_env_proxy(
            platform_name=platform_name,
            proxy_settings_mod=proxy_settings_mod,
        )
        if sys_proxies:
            session.trust_env = False
            return {"proxies": {"http": sys_proxies.get("http"), "https": sys_proxies.get("https")}}
        session.trust_env = False
        return {}

    # "updates" and overseas "fonts" fallback both share update/system proxy policy.
    dedicated = effective_download_proxy()
    if dedicated:
        session.trust_env = False
        return {"proxies": {"http": dedicated, "https": dedicated}}

    target_platform = sys.platform if platform_name is None else platform_name
    settings_mod = proxy_settings if proxy_settings_mod is None else proxy_settings_mod
    system_proxies = settings_mod.getproxies_registry() if target_platform == "win32" else {}
    if system_proxies:
        session.trust_env = False
        bypassed = settings_mod.proxy_bypass_registry(parsed.hostname)
        return {"proxies": {} if bypassed else system_proxies}

    # Neither explicit proxy nor Windows registry proxy is set: preserve env fallback.
    session.trust_env = True
    return {}


def effective_nova_proxy_url() -> str | None:
    """Return optional HTTP/HTTPS proxy URL for Nova cloud endpoints, or None for direct."""
    mode = _channel_mode("nova")
    if mode == "direct":
        return None
    if mode == "updates_proxy":
        dedicated = effective_download_proxy()
        if dedicated:
            return dedicated
    proxies, _, _ = resolve_system_or_env_proxy()
    return proxies.get("https") or proxies.get("http") or None


def get_network_governance_config(*, check_agy_tcp: bool = True) -> dict[str, Any]:
    """Return complete proxy governance status across all Gyra outbound channels."""
    dl = get_download_proxy_config()
    agy_slot = _load_slot_proxy("agy_proxy", constants.ENV_AGY_PROXY, "agy_proxy")
    sys_proxies, sys_source, pac_only = resolve_system_or_env_proxy()
    sys_display = display_proxy(sys_proxies.get("https") or sys_proxies.get("http") or sys_proxies.get("all"))
    agy_state = resolve_agy_proxy(check_reachable=check_agy_tcp)

    return {
        "system_proxy": sys_display,
        "system_proxy_source": sys_source,
        "system_pac_detected": pac_only,
        "download_proxy": dl["proxy"],
        "effective_download_proxy": dl["effective_proxy"],
        "download_env_override": dl["env_override"],
        "agy_mode": _agy_mode(),
        "agy_proxy": display_proxy(agy_slot["proxy"]),
        "effective_agy_proxy": agy_state.get("display") or "",
        "agy_env_override": agy_slot["env_override"],
        "agy_probe": {
            "ok": bool(agy_state["ok"]),
            "reason": agy_state.get("reason"),
            "source": agy_state.get("source"),
            "message": agy_state.get("message") or "",
        },
        "mykey_sync_mode": _channel_mode("mykey_sync"),
        "nova_mode": _channel_mode("nova"),
        "channels": [
            {
                "id": "agy",
                "label": "Agy ACP（对话 / 额度 / 登录）",
                "requirement": "mandatory",
                "effective_mode": "proxy" if agy_state["ok"] else "blocked",
                "effective_proxy": agy_state.get("display") or "",
                "detail": agy_state.get("message") or f"已就绪（{agy_state.get('display')}）",
            },
            {
                "id": "updates",
                "label": "程序更新（GitHub）& 海外字体回退",
                "requirement": "optional",
                "effective_mode": "custom" if dl["effective_proxy"] else ("system" if sys_display else "direct"),
                "effective_proxy": dl["effective_proxy"] or sys_display,
                "detail": dl["effective_proxy"] or (f"跟随系统 ({sys_display})" if sys_display else "当前无系统代理，将直连"),
            },
            {
                "id": "fonts_cn",
                "label": "字体包国内主源（npmmirror）",
                "requirement": "always_direct",
                "effective_mode": "direct",
                "effective_proxy": "",
                "detail": "强制直连国内镜像，避免被海外代理拖慢",
            },
            {
                "id": "mykey_sync",
                "label": "MyKey 云端同步",
                "requirement": "direct_default",
                "effective_mode": _channel_mode("mykey_sync"),
                "effective_proxy": (
                    dl["effective_proxy"] if _channel_mode("mykey_sync") == "updates_proxy"
                    else (sys_display if _channel_mode("mykey_sync") == "system" else "")
                ),
                "detail": "EdgeOne 直连源站" if _channel_mode("mykey_sync") == "direct" else f"按策略走代理（{_channel_mode('mykey_sync')}）",
            },
            {
                "id": "nova",
                "label": "Nova 远程连接",
                "requirement": "direct_default",
                "effective_mode": _channel_mode("nova"),
                "effective_proxy": display_proxy(effective_nova_proxy_url()),
                "detail": "自有域名直连" if _channel_mode("nova") == "direct" else f"按策略走代理（{_channel_mode('nova')}）",
            },
            {
                "id": "loopback",
                "label": "本机内部通信（Sidecar / 引擎 / 网关）",
                "requirement": "always_direct",
                "effective_mode": "direct",
                "effective_proxy": "",
                "detail": "永久强制直连 127.0.0.1 / localhost",
            },
            {
                "id": "ga_chat",
                "label": "GA Chat 模型 API",
                "requirement": "per_model",
                "effective_mode": "per_model",
                "effective_proxy": "",
                "detail": "默认直连；请在「LLM 管理」中为需要代理的模型单独设置 proxy",
            },
        ],
    }


def save_network_governance_config(
    *,
    download_proxy: str | None = None,
    agy_mode: str | None = None,
    agy_proxy: str | None = None,
    mykey_sync_mode: str | None = None,
    nova_mode: str | None = None,
    check_agy_tcp: bool = True,
) -> dict[str, Any]:
    """Validate and persist proxy governance updates to config.json + OS store."""
    if download_proxy is not None:
        _save_slot_proxy("download_proxy", "download_proxy", download_proxy)

    if agy_mode is not None:
        if agy_mode not in {"system", "custom"}:
            raise ValueError("Agy 代理模式仅支持 system 或 custom")

    if agy_proxy is not None:
        _save_slot_proxy("agy_proxy", "agy_proxy", agy_proxy)

    for label, val in (("mykey_sync_mode", mykey_sync_mode), ("nova_mode", nova_mode)):
        if val is not None and val not in {"direct", "system", "updates_proxy"}:
            raise ValueError(f"{label} 仅支持 direct、system 或 updates_proxy")

    if any(x is not None for x in (agy_mode, mykey_sync_mode, nova_mode)):
        def _mutate_policy(cfg: dict[str, Any]) -> None:
            policy = dict(cfg.get("network_proxy") or {}) if isinstance(cfg.get("network_proxy"), dict) else {}
            if agy_mode is not None:
                policy["agy_mode"] = agy_mode
            if mykey_sync_mode is not None:
                policy["mykey_sync_mode"] = mykey_sync_mode
            if nova_mode is not None:
                policy["nova_mode"] = nova_mode
            cfg["network_proxy"] = policy

        _paths.update_config(_mutate_policy)

    clear_proxy_probe_cache()
    return get_network_governance_config(check_agy_tcp=check_agy_tcp)
