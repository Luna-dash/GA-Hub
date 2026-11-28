"""Tests for built-in GAMK2 sync engine, secret resolution, and dedicated download proxy."""
from __future__ import annotations

import hashlib
import json
from unittest import mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from server.routes import mykey as mykey_routes
from server.routes import updates as updates_routes
from server.services import download_proxy, mykey_auto_sync, mykey_service, mykey_sync_client
from server.services import update_release


def test_builtin_sync_crypto_matches_cryptography_gamk2_bytes():
    secret = "small-team-passphrase-1234"
    payload = b"oai_config_a = {'name': 'A', 'apikey': 'sk-test'}\n"

    ref_hkdf = lambda info, length: HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=mykey_sync_client.HKDF_SALT,
        info=info,
    ).derive(secret.encode("utf-8"))

    assert mykey_sync_client.derive_storage_key(secret) == ref_hkdf(mykey_sync_client.INFO_KEYNAME, 16).hex()
    assert mykey_sync_client.derive_meta_key(secret) == ref_hkdf(mykey_sync_client.INFO_META_KEY, 32)
    assert mykey_sync_client.derive_data_key(secret) == ref_hkdf(mykey_sync_client.INFO_DATA_KEY, 32)
    assert mykey_sync_client.derive_write_token(secret) == ref_hkdf(mykey_sync_client.INFO_WRITE_AUTH, 32).hex()

    container, meta = mykey_sync_client.build_container(secret, 7, payload)
    parsed_meta, parsed_plain = mykey_sync_client.parse_container(secret, container)
    assert parsed_meta == meta
    assert parsed_plain == payload

    # Cross-check AES-GCM decryption with cryptography's AESGCM.
    meta_len = int.from_bytes(container[5:9], "big")
    meta_ct = container[9:9 + meta_len]
    data_ct = container[9 + meta_len:]
    dec_meta = json.loads(
        AESGCM(ref_hkdf(mykey_sync_client.INFO_META_KEY, 32)).decrypt(
            meta_ct[5:17], meta_ct[17:], b"meta"
        ).decode("utf-8")
    )
    dec_data = AESGCM(ref_hkdf(mykey_sync_client.INFO_DATA_KEY, 32)).decrypt(
        data_ct[5:17], data_ct[17:], b"data/v7"
    )
    assert dec_meta == meta
    assert dec_data == payload


def test_sync_key_resolution_priority_and_status_masking(monkeypatch, tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    builtin_file = tmp_path / "assets" / "mykey_sync_builtin.json"
    builtin_file.parent.mkdir(parents=True)
    builtin_file.write_text(mykey_sync_client.encode_builtin_payload("builtin-secret-value"), encoding="utf-8")

    monkeypatch.setattr(mykey_sync_client._paths, "CONFIG_FILE", cfg)
    mykey_sync_client._paths.reset_config_cache()
    monkeypatch.setattr(mykey_sync_client, "_builtin_bundle_candidates", lambda: [builtin_file])
    monkeypatch.setattr(mykey_sync_client, "_read_local_secrets_file", lambda: None)
    monkeypatch.setattr(mykey_sync_client, "read_ga_keychain_sync_key", lambda: "keychain-secret-value")
    monkeypatch.delenv("GA_MYKEY_SYNC_PASSPHRASE", raising=False)

    assert mykey_sync_client.resolve_sync_key() == ("builtin-secret-value", "builtin")
    status = mykey_sync_client.get_sync_key_status()
    assert status["key_configured"] is True
    assert status["key_source"] == "builtin"
    assert status["has_builtin_key"] is True
    assert status["has_custom_key"] is False
    assert "builtin-secret-value" not in status["key_preview"]

    # Custom key in Settings overrides built-in cleanly and clears back to built-in.
    saved = mykey_service.save_sync_key("custom-override-9876")
    assert saved["key_source"] == "config"
    assert saved["has_custom_key"] is True
    assert mykey_sync_client.resolve_sync_key() == ("custom-override-9876", "config")

    restored = mykey_service.save_sync_key("", clear=True)
    assert restored["key_source"] == "builtin"
    assert restored["has_custom_key"] is False

    # Env var takes highest priority.
    monkeypatch.setenv("GA_MYKEY_SYNC_PASSPHRASE", "env-override-1111")
    assert mykey_sync_client.resolve_sync_key() == ("env-override-1111", "env")
    mykey_sync_client._paths.reset_config_cache()


def test_proxy_api_omits_credentials_without_changing_runtime_proxy(monkeypatch):
    from server.desktop_auth import require_desktop_instance

    local = "http://local-user:local-placeholder@127.0.0.1:16981"
    env = "socks5h://env-user:env-placeholder@[::1]:16982"
    cfg = {"download_proxy": local}
    monkeypatch.setattr(download_proxy._paths, "load_config", lambda: cfg)
    monkeypatch.setattr(download_proxy._paths, "update_config", lambda mutate: mutate(cfg))
    monkeypatch.setenv(download_proxy.constants.ENV_DOWNLOAD_PROXY, env)
    route = next(r for r in updates_routes.router.routes if r.path == "/api/updates/proxy" and "GET" in r.methods)
    assert any(d.call is require_desktop_instance for d in route.dependant.dependencies)
    assert route.endpoint() == {
        "proxy": "http://127.0.0.1:16981",
        "effective_proxy": "socks5h://[::1]:16982",
        "env_override": True,
    }
    assert download_proxy.effective_download_proxy() == env
    replacement = "http://next-user:next-placeholder@127.0.0.1:16983"
    assert download_proxy.save_download_proxy_config(replacement)["proxy"] == "http://127.0.0.1:16983"
    assert cfg["download_proxy"] == replacement
    monkeypatch.delenv(download_proxy.constants.ENV_DOWNLOAD_PROXY)
    assert download_proxy.effective_download_proxy() == replacement


def test_download_proxy_validation_and_update_release_override(monkeypatch, tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(download_proxy._paths, "CONFIG_FILE", cfg)
    download_proxy._paths.reset_config_cache()
    monkeypatch.delenv("GA_HUB_DOWNLOAD_PROXY", raising=False)

    assert updates_routes.get_download_proxy() == {"proxy": "", "effective_proxy": "", "env_override": False}
    saved = updates_routes.save_download_proxy(updates_routes.DownloadProxyReq(proxy="127.0.0.1:7890"))
    assert saved == {"proxy": "http://127.0.0.1:7890", "effective_proxy": "http://127.0.0.1:7890", "env_override": False}

    with pytest.raises(Exception):
        download_proxy.normalize_download_proxy("ftp://127.0.0.1:7890")
    with pytest.raises(Exception):
        download_proxy.normalize_download_proxy("http://127.0.0.1:99999")

    seen_calls = []

    class Resp:
        status_code = 200
        is_redirect = False
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def raise_for_status(self): pass
        def iter_content(self, size): return iter([b"release-zip-bytes"])

    class Session:
        trust_env = True
        def get(self, url, **kwargs):
            seen_calls.append((self.trust_env, kwargs.get("proxies")))
            return Resp()
        def close(self): pass

    monkeypatch.setattr(update_release.requests, "Session", Session)
    dest = tmp_path / "asset.zip"
    update_release.fetch("https://github.com/test/asset.zip", dest, 1024)
    assert dest.read_bytes() == b"release-zip-bytes"
    assert seen_calls == [(False, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})]

    cleared = updates_routes.save_download_proxy(updates_routes.DownloadProxyReq(proxy="   "))
    assert cleared["effective_proxy"] == ""
    download_proxy._paths.reset_config_cache()


def test_builtin_probe_upload_and_fetch_route_through_dedicated_proxy(monkeypatch, tmp_path):
    secret = "team-sync-key-alpha"
    cfg = tmp_path / "config.json"
    cfg.write_text('{"download_proxy": "socks5h://127.0.0.1:1080"}', encoding="utf-8")
    monkeypatch.setattr(download_proxy._paths, "CONFIG_FILE", cfg)
    download_proxy._paths.reset_config_cache()
    monkeypatch.setenv("GA_MYKEY_SYNC_PASSPHRASE", secret)

    mykey_path = tmp_path / "mykey.py"
    mykey_path.write_text("oai_config_a = {'name': 'Alpha', 'apikey': 'sk-1'}\n", encoding="utf-8")

    kv_store: dict[str, bytes] = {}
    proxy_records: list[dict | None] = []

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", headers: dict | None = None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def iter_content(self, chunk_size: int = 1024):
            yield self.content

    class FakeSession:
        trust_env = True
        def get(self, url, headers=None, timeout=None, stream=False, **kwargs):
            proxy_records.append(kwargs.get("proxies"))
            key = url.rsplit("/", 1)[-1]
            blob = kv_store.get(key)
            if blob is None:
                return FakeResp(404)
            rng = (headers or {}).get("Range", "")
            if rng.startswith("bytes="):
                start, end = map(int, rng.removeprefix("bytes=").split("-"))
                slice_bytes = blob[start:end + 1]
                return FakeResp(206, slice_bytes, {"Content-Range": f"bytes {start}-{start + len(slice_bytes) - 1}/{len(blob)}"})
            return FakeResp(200, blob)
        def put(self, url, data=None, headers=None, timeout=None, **kwargs):
            proxy_records.append(kwargs.get("proxies"))
            assert headers["Authorization"] == f"Bearer {mykey_sync_client.derive_write_token(secret)}"
            key = url.rsplit("/", 1)[-1]
            kv_store[key] = data
            return FakeResp(200, b"ok")
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", FakeSession)
    monkeypatch.setattr(mykey_service, "_mykey_path", lambda: mykey_path)
    monkeypatch.setattr(mykey_service, "_sync_base_url", lambda: "https://sync.example.com")
    monkeypatch.setattr(mykey_service._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_service, "_trigger_reload", lambda: ([], []))

    # Missing remote returns explicit 404 before any upload.
    with pytest.raises(mykey_service.MykeyHttpError) as not_found:
        mykey_auto_sync.checked_fetch()
    assert not_found.value.status_code == 404
    assert not_found.value.detail["error"] == "sync_remote_not_found"

    # Upload works natively without external GA/assets/mykey_sync.py.
    up = mykey_service.sync_upload()
    assert up["ok"] is True

    # Remote probe reports matching sha256 and skips redundant fetch.
    local_sha = hashlib.sha256(mykey_path.read_bytes()).hexdigest()
    assert mykey_auto_sync.remote_fingerprint() == local_sha
    skipped = mykey_auto_sync.checked_fetch()
    assert skipped["changed"] is False

    # When local differs, checked_fetch pulls and updates via staging + commit.
    mykey_path.write_text("oai_config_a = {'name': 'OldLocal'}\n", encoding="utf-8")
    fetched = mykey_auto_sync.checked_fetch()
    assert fetched["changed"] is True
    assert "Alpha" in mykey_path.read_text(encoding="utf-8")

    # Every request went through the dedicated download proxy.
    expected_proxies = {"http": "socks5h://127.0.0.1:1080", "https": "socks5h://127.0.0.1:1080"}
    assert proxy_records and all(p == expected_proxies for p in proxy_records)
    download_proxy._paths.reset_config_cache()


def test_upload_waits_for_kv_read_after_write_propagation(monkeypatch, tmp_path):
    source = tmp_path / "mykey.py"
    source.write_text("oai_config_a = {'name': 'Alpha'}\n", encoding="utf-8")
    sleep_calls: list[float] = []
    reads = 0
    puts = 0
    stored: bytes | None = None

    class Resp:
        def __init__(self, status_code: int, content: bytes = b""):
            self.status_code = status_code
            self.content = content

    class Session:
        trust_env = True
        def get(self, url, **kwargs):
            nonlocal reads
            reads += 1
            if reads == 1:  # Initial status probe: no existing remote container.
                return Resp(404)
            verification_read = reads - 1
            if verification_read == 1:
                return Resp(404)  # KV has not propagated yet.
            if verification_read == 2:
                return Resp(200, b"previous container")
            return Resp(200, stored or b"")
        def put(self, url, data=None, **kwargs):
            nonlocal puts, stored
            puts += 1
            stored = data
            return Resp(200, b"ok")
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    monkeypatch.setattr(mykey_sync_client.download_proxy, "apply_requests_proxy", lambda *args: {})
    monkeypatch.setattr(mykey_sync_client.time, "sleep", sleep_calls.append)

    result = mykey_sync_client.upload_mykey("https://sync.example", source, "test-sync-secret")

    assert result["returncode"] == 0
    assert "待确认" not in result["stdout"]
    assert "[upload] OK" in result["stdout"]
    assert puts == 1
    assert reads == 4  # Initial probe, then 404 / stale / exact read-back.
    assert sleep_calls == [1.0, 2.0]


def test_upload_reports_accepted_but_unconfirmed_after_bounded_polling(monkeypatch, tmp_path):
    source = tmp_path / "mykey.py"
    source.write_text("oai_config_a = {'name': 'Alpha'}\n", encoding="utf-8")
    sleep_calls: list[float] = []
    reads = 0
    puts = 0

    class Resp:
        def __init__(self, status_code: int, content: bytes = b""):
            self.status_code = status_code
            self.content = content

    class Session:
        trust_env = True
        def get(self, url, **kwargs):
            nonlocal reads
            reads += 1
            return Resp(404)  # Initial probe and all read-back attempts lag.
        def put(self, url, data=None, **kwargs):
            nonlocal puts
            puts += 1
            return Resp(200, b"accepted")
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    monkeypatch.setattr(mykey_sync_client.download_proxy, "apply_requests_proxy", lambda *args: {})
    monkeypatch.setattr(mykey_sync_client.time, "sleep", sleep_calls.append)

    result = mykey_sync_client.upload_mykey("https://sync.example", source, "test-sync-secret")

    assert result["returncode"] == 0
    assert "云端已接收（状态：待确认）" in result["stdout"]
    assert "HTTP 404" in result["stdout"]
    assert "请勿立即重复上传" in result["stdout"]
    assert "test-sync-secret" not in result["stdout"]
    assert puts == 1  # Never retry the potentially destructive PUT.
    assert reads == 8  # One status probe plus seven bounded verification reads.
    assert sleep_calls == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]


def test_upload_retries_transient_probe_timeout_without_repeating_put(monkeypatch, tmp_path):
    secret = "test-sync-secret"
    source = tmp_path / "mykey.py"
    source.write_text("oai_config_a = {'name': 'Alpha'}\n", encoding="utf-8")
    sleep_calls: list[float] = []
    reads = 0
    puts = 0
    stored: bytes | None = None

    class Resp:
        def __init__(self, status_code: int, content: bytes = b""):
            self.status_code = status_code
            self.content = content

    class Session:
        trust_env = True
        def get(self, url, **kwargs):
            nonlocal reads
            reads += 1
            if reads <= 2:
                raise mykey_sync_client.requests.exceptions.Timeout("simulated timeout")
            if reads == 3:
                return Resp(404)
            return Resp(200, stored or b"")
        def put(self, url, data=None, **kwargs):
            nonlocal puts, stored
            puts += 1
            stored = data
            return Resp(200, b"ok")
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    monkeypatch.setattr(mykey_sync_client.download_proxy, "apply_requests_proxy", lambda *args: {})
    monkeypatch.setattr(mykey_sync_client.time, "sleep", sleep_calls.append)

    result = mykey_sync_client.upload_mykey("https://sync.example", source, secret)

    assert result["returncode"] == 0
    assert "[upload] OK" in result["stdout"]
    assert reads == 4  # Two transient failures, one status probe, one read-back.
    assert puts == 1  # The write is never repeated after transport recovery.
    assert stored is not None
    stored_meta, stored_plain = mykey_sync_client.parse_container(secret, stored)
    assert stored_plain == source.read_bytes()
    assert stored_meta["version"] == 1
    assert sleep_calls == [1.0, 2.0]


def test_fetch_retries_transient_timeout_then_writes(monkeypatch, tmp_path):
    secret = "test-sync-secret"
    payload = b"oai_config_a = {'name': 'Alpha'}\n"
    container, _ = mykey_sync_client.build_container(secret, 3, payload)
    sleep_calls: list[float] = []
    reads = 0

    class Resp:
        status_code = 200
        content = container

    class Session:
        trust_env = True
        def get(self, url, **kwargs):
            nonlocal reads
            reads += 1
            if reads == 1:
                raise mykey_sync_client.requests.exceptions.Timeout("simulated timeout")
            return Resp()
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    monkeypatch.setattr(mykey_sync_client.download_proxy, "apply_requests_proxy", lambda *args: {})
    monkeypatch.setattr(mykey_sync_client.time, "sleep", sleep_calls.append)

    target = tmp_path / "download" / "mykey.py"
    result = mykey_sync_client.fetch_mykey("https://sync.example", target, secret)

    assert result["returncode"] == 0
    assert target.read_bytes() == payload
    assert reads == 2
    assert sleep_calls == [1.0]


@pytest.mark.parametrize("persisted", [True, False])
def test_upload_reply_lost_checks_write_without_replaying(monkeypatch, tmp_path, persisted):
    source = tmp_path / "mykey.py"
    source.write_text("alpha = 1\n", encoding="utf-8")
    writes = []
    reads = []
    class Session:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, **kwargs):
            reads.append(url)
            resp = mykey_sync_client.requests.Response()
            resp.status_code = 200 if writes and persisted else 404
            resp._content = writes[0] if resp.status_code == 200 else b""
            return resp
        def put(self, url, *, data, allow_redirects, **kwargs):
            assert allow_redirects is False
            writes.append(data)
            raise mykey_sync_client.requests.ReadTimeout(f"private URL: {url}")

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    monkeypatch.setattr(mykey_sync_client.download_proxy, "apply_requests_proxy", lambda *args: {})
    if persisted:
        result = mykey_sync_client.upload_mykey("https://sync.example", source, "secret", retries=1)
        assert "[upload] OK" in result["stdout"]
    else:
        with pytest.raises(mykey_sync_client.SyncClientError) as err:
            mykey_sync_client.upload_mykey("https://sync.example", source, "secret", retries=1)
        assert err.value.error == "sync_write_unconfirmed"
        assert "回读 1 次" in str(err.value)
        assert "HTTP 404" in str(err.value)
        assert "sync.example" not in str(err.value)
    assert len(writes) == 1
    assert len(reads) == 2


def test_probe_retries_http_and_interrupted_range_body(monkeypatch):
    payload = b"alpha = 1\n"
    container, _ = mykey_sync_client.build_container("secret", 1, payload)
    sleeps = []
    ranges = []
    closed = []
    class Resp:
        status_code = 206
        def __init__(self, start, end, index):
            self.headers = {"Content-Range": f"bytes {start}-{end}/{len(container)}"}
            self.start, self.end, self.index = start, end, index
            if index == 1: self.status_code = 503
        def __enter__(self): return self
        def __exit__(self, *args): closed.append(self.index)
        def iter_content(self, chunk_size):
            if self.index == 3:
                yield container[self.start:self.start + 1]
                raise mykey_sync_client.requests.exceptions.ChunkedEncodingError("private URL")
            yield container[self.start:self.end + 1]
    class Session:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, *, headers, stream, **kwargs):
            assert stream
            start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
            ranges.append((start, end))
            return Resp(start, end, len(ranges))

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    monkeypatch.setattr(mykey_sync_client.download_proxy, "apply_requests_proxy", lambda *args: {})
    monkeypatch.setattr(mykey_sync_client.time, "sleep", sleeps.append)
    assert mykey_sync_client.probe_remote_sha256("https://sync.example", "secret") == hashlib.sha256(payload).hexdigest()
    assert ranges[:2] == [(0, 8)] * 2
    assert ranges[2][0] == 9 and ranges[2:] == [ranges[2]] * 2
    assert closed == [1, 2, 3, 4]
    assert sleeps == [1.0, 1.0]
