"""Tests for holistic outbound proxy governance and Agy mandatory proxy guards."""
from __future__ import annotations

import json
import socket

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import requests

from server import _paths, constants
from server.routes import network as network_routes
from server.services import (
    agy_profile,
    agy_runtime,
    agy_usage,
    conductor_client,
    download_proxy,
    network_proxy,
)

DESKTOP_HEADER = "x-ga-hub-instance"


def _isolate_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(_paths, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(_paths, "_config_cache", None)


def _with_desktop_client():
    app = FastAPI()
    app.state.desktop_instance_token = "test-token"
    app.include_router(network_routes.router)
    return TestClient(app)


def test_agy_mandatory_proxy_blocks_missing_and_unreachable_proxy(monkeypatch, tmp_path):
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.delenv(constants.ENV_AGY_PROXY, raising=False)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        network_proxy,
        "resolve_system_or_env_proxy",
        lambda **kw: ({}, None, False),
    )

    state = agy_profile.agy_proxy_status(check_reachable=True)
    assert state["ok"] is False
    assert state["reason"] == "proxy_missing"

    with pytest.raises(agy_profile.AgyProfileError) as exc:
        agy_profile.require_agy_proxy()
    assert exc.value.status == 503
    assert "代理" in exc.value.detail

    # Configured custom proxy with unreachable TCP port must fail fast too.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    network_proxy.save_network_governance_config(
        agy_mode="custom",
        agy_proxy=f"http://127.0.0.1:{dead_port}",
        check_agy_tcp=False,
    )
    dead_state = agy_profile.agy_proxy_status(check_reachable=True)
    assert dead_state["ok"] is False
    assert dead_state["reason"] == "proxy_unreachable"

    # When proxy port accepts TCP, resolve & require pass and sanitize credentials for display.
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        live_port = srv.getsockname()[1]
        network_proxy.save_network_governance_config(
            agy_mode="custom",
            agy_proxy=f"http://alice:s3cr3t@127.0.0.1:{live_port}",
            check_agy_tcp=False,
        )
        ok_state = agy_profile.require_agy_proxy()
        assert ok_state["ok"] is True
        assert ok_state["display"] == f"http://127.0.0.1:{live_port}"
        assert "s3cr3t" not in (ok_state.get("message") or "")
        assert "s3cr3t" in ok_state["https"]
        public_view = network_proxy.get_network_governance_config(check_agy_tcp=True)
        assert "s3cr3t" not in json.dumps(public_view)


def test_agy_runtime_and_usage_reject_without_proxy(monkeypatch, tmp_path):
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(
        agy_profile,
        "agy_proxy_status",
        lambda **kw: {
            "ok": False,
            "mode": "system",
            "source": None,
            "reason": "proxy_missing",
            "display": "",
            "message": "Agy 必须通过可用代理连接",
        },
    )

    def fail_require(**kw):
        raise agy_profile.AgyProfileError(503, "Agy 必须通过可用代理连接")

    monkeypatch.setattr(agy_profile, "require_agy_proxy", fail_require)

    mgr = agy_runtime.AgyRuntimeManager()
    st = mgr.status()
    assert st.state == "unavailable"
    assert "代理" in (st.detail or "")

    with pytest.raises(agy_profile.AgyProfileError) as exc:
        mgr.start()
    assert exc.value.status == 503

    monkeypatch.setattr(agy_profile, "has_local_credentials", lambda pid: True)
    usage = agy_usage.probe_account_usage("default")
    assert usage["state"] == "unverified"
    assert "代理" in usage["detail"]


def test_channel_proxy_policies_for_fonts_mykey_updates_nova_and_loopback(monkeypatch, tmp_path):
    _isolate_paths(monkeypatch, tmp_path)
    network_proxy.save_network_governance_config(
        download_proxy="http://127.0.0.1:7890",
        mykey_sync_mode="direct",
        nova_mode="direct",
        check_agy_tcp=False,
    )

    sess = requests.Session()
    # Domestic font mirrors must ALWAYS bypass proxies.
    kw_cn = network_proxy.apply_requests_proxy(
        sess,
        "https://cdn.npmmirror.com/packages/font.woff2",
        channel="fonts",
    )
    assert kw_cn == network_proxy.NO_PROXY_KWARGS
    assert sess.trust_env is False

    # Overseas font fallback reuses download_proxy.
    kw_global = network_proxy.apply_requests_proxy(
        sess,
        "https://cdn.jsdelivr.net/npm/font.woff2",
        channel="fonts",
    )
    assert kw_global == {"proxies": {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}}

    # MyKey sync defaults to direct and ignores download/system proxies.
    kw_mykey_direct = network_proxy.apply_requests_proxy(
        sess,
        "https://sync.lunadash.me/v1/manifest",
        channel="mykey_sync",
    )
    assert kw_mykey_direct == {}
    assert sess.trust_env is False

    # Opting MyKey sync into updates_proxy routes it through download_proxy.
    network_proxy.save_network_governance_config(mykey_sync_mode="updates_proxy", check_agy_tcp=False)
    kw_mykey_proxy = network_proxy.apply_requests_proxy(
        sess,
        "https://sync.lunadash.me/v1/manifest",
        channel="mykey_sync",
    )
    assert kw_mykey_proxy == {"proxies": {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}}

    # Nova defaults to direct, and respects opt-in updates_proxy / system modes.
    assert network_proxy.effective_nova_proxy_url() is None
    network_proxy.save_network_governance_config(nova_mode="updates_proxy", check_agy_tcp=False)
    assert network_proxy.effective_nova_proxy_url() == "http://127.0.0.1:7890"

    # Backward-compatible download_proxy facade agrees with updates channel.
    kw_updates = download_proxy.apply_requests_proxy(sess, "https://api.github.com/repos/a/b/releases")
    assert kw_updates == {"proxies": {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}}

    # Conductor child env always preserves loopback exclusions in NO_PROXY.
    spawn_env = conductor_client._engine_spawn_env()
    for host in ("localhost", "127.0.0.1", "::1"):
        assert host in spawn_env["NO_PROXY"]
    assert conductor_client.NO_PROXY_KWARGS == {"proxies": {"http": None, "https": None}}


def test_network_proxy_routes_roundtrip_and_probe(monkeypatch, tmp_path):
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(
        network_proxy,
        "resolve_system_or_env_proxy",
        lambda **kw: ({"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}, "system_registry", False),
    )
    monkeypatch.setattr(
        network_proxy,
        "probe_proxy_tcp",
        lambda url, **kw: (True, None),
    )

    client = _with_desktop_client()
    headers = {DESKTOP_HEADER: "test-token"}

    assert client.get("/api/network/proxy").status_code == 403
    res = client.get("/api/network/proxy", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body["system_proxy"] == "http://127.0.0.1:7890"
    assert body["agy_probe"]["ok"] is True
    assert body["mykey_sync_mode"] == "direct"
    assert body["nova_mode"] == "direct"
    channel_ids = [ch["id"] for ch in body["channels"]]
    assert {"agy", "updates", "fonts_cn", "mykey_sync", "nova", "loopback", "ga_chat"} <= set(channel_ids)

    bad = client.put("/api/network/proxy", headers=headers, json={"agy_proxy": "ftp://127.0.0.1:21"})
    assert bad.status_code == 400

    updated = client.put(
        "/api/network/proxy",
        headers=headers,
        json={
            "agy_mode": "custom",
            "agy_proxy": "socks5h://user:secret@127.0.0.1:7891",
            "mykey_sync_mode": "system",
            "nova_mode": "updates_proxy",
            "download_proxy": "http://127.0.0.1:7892",
        },
    )
    assert updated.status_code == 200
    ubody = updated.json()
    assert ubody["agy_mode"] == "custom"
    assert ubody["agy_proxy"] == "socks5h://127.0.0.1:7891"
    assert "secret" not in json.dumps(ubody)
    assert ubody["mykey_sync_mode"] == "system"
    assert ubody["nova_mode"] == "updates_proxy"

    probe = client.post("/api/network/probe-agy", headers=headers)
    assert probe.status_code == 200
    assert probe.json()["ok"] is True
