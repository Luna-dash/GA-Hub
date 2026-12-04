"""Tests for direct GAMK2 sync, OS credential storage, R/W separation, and download proxy."""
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
from server.services import credential_store, download_proxy, mykey_auto_sync, mykey_service, mykey_sync_client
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

    container, meta = mykey_sync_client.build_container(secret, 7, payload, device="workstation", client="gyra")
    parsed_meta, parsed_plain = mykey_sync_client.parse_container(secret, container)
    assert parsed_meta == meta
    assert parsed_meta["device"] == "workstation"
    assert parsed_plain == payload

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


def test_sync_key_resolution_migration_and_rw_separation(monkeypatch, tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mykey_sync_key": "legacy-cfg-secret"}), encoding="utf-8")

    monkeypatch.setattr(credential_store._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(credential_store._paths, "CONFIG_FILE", cfg)
    monkeypatch.setattr(mykey_sync_client._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_sync_client._paths, "CONFIG_FILE", cfg)
    mykey_sync_client._paths.reset_config_cache()
    monkeypatch.setattr(mykey_sync_client, "_read_local_secrets_entry", lambda names: None)
    monkeypatch.setattr(
        mykey_sync_client,
        "read_ga_keychain_entry",
        lambda name, home_dir=None: "keychain-read-key" if name == "ga_mykey_sync_key" else None,
    )
    monkeypatch.delenv("GA_MYKEY_SYNC_PASSPHRASE", raising=False)
    monkeypatch.delenv("GA_MYKEY_UPLOAD_TOKEN", raising=False)

    # First read migrates legacy config.json secret into credential_store and removes plaintext.
    try:
        resolved_key, resolved_src = mykey_sync_client.resolve_sync_key()
        assert resolved_key == "legacy-cfg-secret"
        assert resolved_src == credential_store.backend_source()
        assert "legacy-cfg-secret" not in cfg.read_text(encoding="utf-8")
        assert "mykey_sync_key" not in json.loads(cfg.read_text(encoding="utf-8"))

        status = mykey_sync_client.get_sync_key_status()
        assert status["key_configured"] is True
        assert status["has_custom_key"] is True
        assert status["has_builtin_key"] is False
        assert status["write_key_configured"] is False
        assert status["can_upload"] is False
        assert "legacy-cfg-secret" not in status["key_preview"]

        # Clearing read key falls back to keychain; saving new write key enables upload.
        cleared = mykey_service.save_sync_key("", clear=True)
        assert cleared["key_source"] == "keychain"
        assert cleared["has_custom_key"] is False
        assert cleared["can_upload"] is False

        saved_write = mykey_service.save_write_token("admin-write-token-8888")
        assert saved_write["write_key_configured"] is True
        assert saved_write["has_custom_write_key"] is True
        assert saved_write["can_upload"] is True
        assert "admin-write-token-8888" not in saved_write["write_key_preview"]
        assert "admin-write-token-8888" not in cfg.read_text(encoding="utf-8")

        cleared_write = mykey_service.save_write_token("", clear=True)
        assert cleared_write["write_key_configured"] is False
        assert cleared_write["can_upload"] is False

        monkeypatch.setenv("GA_MYKEY_SYNC_PASSPHRASE", "env-read-1111")
        monkeypatch.setenv("GA_MYKEY_UPLOAD_TOKEN", "env-write-2222")
        assert mykey_sync_client.resolve_sync_key() == ("env-read-1111", "env")
        assert mykey_sync_client.resolve_write_token() == ("env-write-2222", "env")
    finally:
        credential_store.delete_secret("mykey_sync_read")
        credential_store.delete_secret("mykey_sync_write")
        mykey_sync_client._paths.reset_config_cache()


def test_upload_refuses_readonly_device_without_write_token(monkeypatch, tmp_path):
    source = tmp_path / "mykey.py"
    source.write_text("oai_config_a = {'name': 'Alpha'}\n", encoding="utf-8")
    monkeypatch.setattr(mykey_sync_client._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_sync_client._paths, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(mykey_sync_client, "resolve_write_token", lambda: (None, "none"))
    monkeypatch.setenv("GA_MYKEY_SYNC_PASSPHRASE", "readonly-passphrase")

    with pytest.raises(mykey_sync_client.SyncClientError) as exc:
        mykey_sync_client.upload_mykey("https://sync.example", source)
    assert exc.value.status_code == 403
    assert exc.value.error == "sync_write_key_not_configured"


def test_onboarding_code_exports_only_url_and_read_key_never_write_token(monkeypatch, tmp_path):
    # Simulate a clean device without consulting the developer's real secrets.
    monkeypatch.delenv(mykey_sync_client.constants.ENV_MYKEY_UPLOAD_TOKEN, raising=False)
    monkeypatch.delenv(mykey_sync_client.constants.ENV_MYKEY_SYNC_PASSPHRASE, raising=False)
    monkeypatch.setattr(mykey_sync_client, "_read_local_secrets_entry", lambda _names: None)
    monkeypatch.setattr(mykey_sync_client, "read_ga_keychain_write_token", lambda: None)
    monkeypatch.setattr(mykey_sync_client, "read_ga_keychain_sync_key", lambda: None)
    monkeypatch.setattr(credential_store, "_is_windows", lambda: False)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mykey_sync_url": "https://sync.example.com"}), encoding="utf-8")
    monkeypatch.setattr(credential_store._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(credential_store._paths, "CONFIG_FILE", cfg)
    monkeypatch.setattr(mykey_sync_client._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_sync_client._paths, "CONFIG_FILE", cfg)
    monkeypatch.setattr(mykey_service._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_service._paths, "CONFIG_FILE", cfg)
    mykey_service._paths.reset_config_cache()

    try:
        mykey_service.save_sync_key("read-only-secret-xyz")
        mykey_service.save_write_token("top-secret-write-token")
        exported = mykey_service.export_onboarding_code()["code"]
        assert exported.startswith("gamk1:")
        url, key = mykey_sync_client.parse_onboarding_code(exported)
        assert url == "https://sync.example.com"
        assert key == "read-only-secret-xyz"
        assert "top-secret-write-token" not in exported

        # Importing onto a clean device sets URL + read key only, never write token.
        credential_store.delete_secret("mykey_sync_read")
        credential_store.delete_secret("mykey_sync_write")
        cfg.write_text("{}", encoding="utf-8")
        mykey_service._paths.reset_config_cache()
        imported = mykey_service.import_onboarding_code(exported)
        assert imported["config"]["sync_url"] == "https://sync.example.com"
        assert imported["key"]["key_configured"] is True
        assert imported["key"]["write_key_configured"] is False
        assert imported["key"]["can_upload"] is False
    finally:
        credential_store.delete_secret("mykey_sync_read")
        credential_store.delete_secret("mykey_sync_write")
        mykey_service._paths.reset_config_cache()


def test_proxy_api_omits_credentials_and_keeps_passwords_out_of_config(monkeypatch, tmp_path):
    from server.desktop_auth import require_desktop_instance

    cfg_file = tmp_path / "config.json"
    local = "http://local-user:local-placeholder@127.0.0.1:16981"
    env = "socks5h://env-user:env-placeholder@[::1]:16982"
    cfg_file.write_text(json.dumps({"download_proxy": local}), encoding="utf-8")
    monkeypatch.setattr(credential_store._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(credential_store._paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(download_proxy._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(download_proxy._paths, "CONFIG_FILE", cfg_file)
    download_proxy._paths.reset_config_cache()
    monkeypatch.setenv(download_proxy.constants.ENV_DOWNLOAD_PROXY, env)

    try:
        route = next(r for r in updates_routes.router.routes if r.path == "/api/updates/proxy" and "GET" in r.methods)
        assert any(d.call is require_desktop_instance for d in route.dependant.dependencies)
        assert route.endpoint() == {
            "proxy": "http://127.0.0.1:16981",
            "effective_proxy": "socks5h://[::1]:16982",
            "env_override": True,
        }
        assert "local-placeholder" not in cfg_file.read_text(encoding="utf-8")
        assert download_proxy.effective_download_proxy() == env

        replacement = "http://next-user:next-placeholder@127.0.0.1:16983"
        assert download_proxy.save_download_proxy_config(replacement)["proxy"] == "http://127.0.0.1:16983"
        assert "next-placeholder" not in cfg_file.read_text(encoding="utf-8")
        assert json.loads(cfg_file.read_text(encoding="utf-8"))["download_proxy"] == "http://127.0.0.1:16983"
        monkeypatch.delenv(download_proxy.constants.ENV_DOWNLOAD_PROXY)
        assert download_proxy.effective_download_proxy() == replacement
    finally:
        credential_store.delete_secret("download_proxy")
        download_proxy._paths.reset_config_cache()


def test_download_proxy_validation_and_update_release_override(monkeypatch, tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(credential_store._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(credential_store._paths, "CONFIG_FILE", cfg)
    monkeypatch.setattr(download_proxy._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(download_proxy._paths, "CONFIG_FILE", cfg)
    download_proxy._paths.reset_config_cache()
    monkeypatch.delenv("GA_HUB_DOWNLOAD_PROXY", raising=False)

    try:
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
    finally:
        credential_store.delete_secret("download_proxy")
        download_proxy._paths.reset_config_cache()


def test_direct_sync_ignores_proxy_uses_etag_and_checks_status_diff(monkeypatch, tmp_path):
    read_key = "team-sync-key-alpha"
    write_token = "team-write-token-beta"
    cfg = tmp_path / "config.json"
    cfg.write_text('{"download_proxy": "socks5h://127.0.0.1:1080"}', encoding="utf-8")
    monkeypatch.setattr(credential_store._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(credential_store._paths, "CONFIG_FILE", cfg)
    monkeypatch.setattr(mykey_sync_client._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_sync_client._paths, "CONFIG_FILE", cfg)
    monkeypatch.setattr(mykey_service._paths, "ADMIN_DATA", tmp_path)
    monkeypatch.setattr(mykey_service._paths, "CONFIG_FILE", cfg)
    monkeypatch.setenv("GA_MYKEY_SYNC_PASSPHRASE", read_key)
    monkeypatch.setenv("GA_MYKEY_UPLOAD_TOKEN", write_token)

    mykey_path = tmp_path / "mykey.py"
    mykey_path.write_text(
        "oai_config_a = {'name': 'Alpha', 'apikey': 'sk-super-secret-1234', 'model': 'gpt-4'}\n",
        encoding="utf-8",
    )

    kv_store: dict[str, bytes] = {}
    session_flags: list[tuple[bool, object]] = []

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", headers: dict | None = None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}

    class FakeSession:
        def __init__(self):
            self.trust_env = True
        def get(self, url, headers=None, timeout=None, **kwargs):
            session_flags.append((self.trust_env, kwargs.get("proxies")))
            key = url.rsplit("/", 1)[-1]
            blob = kv_store.get(key)
            if blob is None:
                return FakeResp(404, b'{"code":"not_found"}', {"X-Request-ID": "req-404", "X-MyKey-Origin": "sv"})
            etag = f'"{hashlib.sha256(blob).hexdigest()}"'
            if (headers or {}).get("If-None-Match") == etag:
                return FakeResp(304, b"", {"ETag": etag, "X-Request-ID": "req-304", "X-MyKey-Origin": "sv"})
            return FakeResp(200, blob, {"ETag": etag, "X-Request-ID": "req-200", "X-MyKey-Origin": "sv"})
        def put(self, url, data=None, headers=None, timeout=None, **kwargs):
            session_flags.append((self.trust_env, kwargs.get("proxies")))
            assert headers["Authorization"] == f"Bearer {write_token}"
            assert headers["Authorization"] != f"Bearer {mykey_sync_client.derive_write_token(read_key)}"
            key = url.rsplit("/", 1)[-1]
            existing = kv_store.get(key)
            cur_etag = f'"{hashlib.sha256(existing).hexdigest()}"' if existing else None
            if headers.get("If-None-Match") == "*" and existing is not None:
                return FakeResp(412, b'{"code":"conflict"}', {"ETag": cur_etag, "X-Request-ID": "req-412"})
            if "If-Match" in headers and headers["If-Match"] != cur_etag:
                return FakeResp(412, b'{"code":"conflict"}', {"X-Request-ID": "req-412"})
            kv_store[key] = data
            new_hash = hashlib.sha256(data).hexdigest()
            return FakeResp(
                200,
                json.dumps({"ok": True, "etag": new_hash}).encode("utf-8"),
                {"ETag": f'"{new_hash}"', "X-Request-ID": "req-put"},
            )
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", FakeSession)
    monkeypatch.setattr(mykey_service, "_mykey_path", lambda: mykey_path)
    monkeypatch.setattr(mykey_service, "_sync_base_url", lambda: "https://sync.example.com")
    monkeypatch.setattr(mykey_service, "_trigger_reload", lambda: ([], []))

    # Missing remote returns explicit 404 on fetch and remote_empty on status.
    st_empty = mykey_service.sync_status()
    assert st_empty["state"] == "remote_empty"
    assert st_empty["origin"] == "sv"
    with pytest.raises(mykey_service.MykeyHttpError) as not_found:
        mykey_auto_sync.checked_fetch()
    assert not_found.value.status_code == 404

    # Upload works directly with independent write_token and confirms via ETag without extra readbacks.
    up = mykey_service.sync_upload()
    assert up["ok"] is True
    assert "[upload] OK" in up["stdout"]

    # Subsequent checked_fetch sends If-None-Match and receives 304 without downloading body.
    skipped = mykey_auto_sync.checked_fetch()
    assert skipped["changed"] is False
    assert "304" in skipped["stdout"]

    # Status diff detects local edit without ever leaking raw apikey values.
    mykey_path.write_text(
        "oai_config_a = {'name': 'Alpha', 'apikey': 'sk-new-secret-9999', 'model': 'gpt-5'}\n"
        "oai_config_b = {'name': 'Beta', 'apikey': 'sk-beta-5678'}\n",
        encoding="utf-8",
    )
    st_ahead = mykey_service.sync_status()
    assert st_ahead["state"] == "local_ahead"
    assert [x["var"] for x in st_ahead["upload_diff"]["added"]] == ["oai_config_b"]
    assert st_ahead["upload_diff"]["modified"][0]["changed_fields"] == ["apikey", "model"]
    dumped = json.dumps(st_ahead)
    assert "sk-super-secret-1234" not in dumped
    assert "sk-new-secret-9999" not in dumped

    # Fetch restores remote Alpha and discards local Beta.
    fetched = mykey_auto_sync.checked_fetch()
    assert fetched["changed"] is True
    assert "gpt-4" in mykey_path.read_text(encoding="utf-8")

    # Connection diagnostic passes all steps.
    diag = mykey_service.test_sync_connection()
    assert diag["ok"] is True
    assert diag["can_upload"] is True
    assert all(step["ok"] for step in diag["steps"])

    # Every sync request bypassed env/download proxies.
    assert session_flags and all(flag == (False, None) for flag in session_flags)


def test_upload_412_conflict_is_reported_and_never_retried(monkeypatch, tmp_path):
    source = tmp_path / "mykey.py"
    source.write_text("oai_config_a = {'name': 'Alpha'}\n", encoding="utf-8")
    puts = 0

    class Resp:
        def __init__(self, status_code: int, content: bytes = b"", headers: dict | None = None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}

    class Session:
        trust_env = True
        def get(self, url, **kwargs):
            return Resp(404)
        def put(self, url, **kwargs):
            nonlocal puts
            puts += 1
            return Resp(412, b'{"code":"conflict"}', {"X-Request-ID": "req-conflict-1"})
        def __enter__(self): return self
        def __exit__(self, *args): pass

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    with pytest.raises(mykey_sync_client.SyncClientError) as exc:
        mykey_sync_client.upload_mykey("https://sync.example", source, "read-key", "write-token")
    assert exc.value.status_code == 409
    assert exc.value.error == "sync_conflict"
    assert exc.value.request_id == "req-conflict-1"
    assert puts == 1


def test_upload_reply_lost_verifies_via_get_without_replaying(monkeypatch, tmp_path):
    source = tmp_path / "mykey.py"
    source.write_text("alpha = 1\n", encoding="utf-8")
    monkeypatch.setattr(mykey_sync_client._paths, "ADMIN_DATA", tmp_path)
    writes = []
    reads = []

    class Session:
        trust_env = True
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, **kwargs):
            reads.append(url)
            resp = mykey_sync_client.requests.Response()
            resp.status_code = 200 if writes else 404
            resp._content = writes[0] if writes else b""
            return resp
        def put(self, url, *, data, allow_redirects, **kwargs):
            assert allow_redirects is False
            writes.append(data)
            raise mykey_sync_client.requests.ReadTimeout(f"private URL: {url}")

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    result = mykey_sync_client.upload_mykey("https://sync.example", source, "secret", "write-token", retries=1)
    assert "[upload] OK" in result["stdout"]
    assert len(writes) == 1
    assert len(reads) == 2


def test_upload_reply_lost_and_404_raises_unconfirmed_with_request_id(monkeypatch, tmp_path):
    source = tmp_path / "mykey.py"
    source.write_text("alpha = 1\n", encoding="utf-8")
    writes = []

    class Resp:
        status_code = 404
        content = b""
        headers = {}

    class Session:
        trust_env = True
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, **kwargs):
            return Resp()
        def put(self, url, *, data, **kwargs):
            writes.append(data)
            raise mykey_sync_client.requests.ReadTimeout(f"private URL: {url}")

    monkeypatch.setattr(mykey_sync_client.requests, "Session", Session)
    with pytest.raises(mykey_sync_client.SyncClientError) as err:
        mykey_sync_client.upload_mykey("https://sync.example", source, "secret", "write-token", retries=1)
    assert err.value.error == "sync_write_unconfirmed"
    assert "回读 1 次" in str(err.value)
    assert "sync.example" not in str(err.value)
    assert len(writes) == 1


def test_fetch_retries_transient_timeout_then_writes(monkeypatch, tmp_path):
    secret = "test-sync-secret"
    payload = b"oai_config_a = {'name': 'Alpha'}\n"
    container, _ = mykey_sync_client.build_container(secret, 3, payload)
    monkeypatch.setattr(mykey_sync_client._paths, "ADMIN_DATA", tmp_path)
    sleep_calls: list[float] = []
    reads = 0

    class Resp:
        status_code = 200
        content = container
        headers = {"ETag": f'"{hashlib.sha256(container).hexdigest()}"'}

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
    monkeypatch.setattr(mykey_sync_client.time, "sleep", sleep_calls.append)

    target = tmp_path / "download" / "mykey.py"
    result = mykey_sync_client.fetch_mykey("https://sync.example", target, secret)
    assert result["returncode"] == 0
    assert result["changed"] is True
    assert target.read_bytes() == payload
    assert reads == 2
    assert sleep_calls == [1.0]
