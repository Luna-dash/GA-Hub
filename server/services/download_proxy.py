"""Compatibility facade delegating update download proxy logic to network_proxy."""
from __future__ import annotations

import urllib.request as proxy_settings
from typing import Any

import requests

from .. import _paths, constants
from . import network_proxy


def normalize_download_proxy(raw: str | None) -> str:
    return network_proxy.normalize_proxy_url(raw)


def _split_proxy_credentials(normalized: str) -> tuple[str, str]:
    return network_proxy.split_proxy_credentials(normalized)


def _apply_stored_auth(clean_url: str, raw_secret: str | None) -> str:
    return network_proxy.apply_stored_auth(clean_url, raw_secret)


def _load_download_proxy_config() -> dict[str, Any]:
    return network_proxy._load_slot_proxy("download_proxy", constants.ENV_DOWNLOAD_PROXY, "download_proxy")


def _display_proxy(raw: str) -> str:
    return network_proxy.display_proxy(raw)


def get_download_proxy_config() -> dict[str, Any]:
    return network_proxy.get_download_proxy_config()


def save_download_proxy_config(proxy: str) -> dict[str, Any]:
    return network_proxy.save_download_proxy_config(proxy)


def effective_download_proxy() -> str:
    return network_proxy.effective_download_proxy()


def apply_requests_proxy(
    session: requests.Session,
    url: str,
    *,
    platform_name: str | None = None,
    proxy_settings_mod: Any = None,
) -> dict[str, Any]:
    return network_proxy.apply_requests_proxy(
        session,
        url,
        channel="updates",
        platform_name=platform_name,
        proxy_settings_mod=proxy_settings if proxy_settings_mod is None else proxy_settings_mod,
    )
