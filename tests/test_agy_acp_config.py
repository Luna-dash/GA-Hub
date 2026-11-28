"""Tests for Agy ACP executable discovery, probing, and config.json persistence."""
from __future__ import annotations

import json
import subprocess
from unittest import mock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server.routes import anti
from server.services import agy_profile
from server.services.anti_daemon import daemon


def _fake_runner_factory(valid_paths: dict[str, str]):
    def _run(cmd, **kwargs):
        exe = str(cmd[0])
        if exe in valid_paths:
            return subprocess.CompletedProcess(cmd, 0, valid_paths[exe], "")
        return subprocess.CompletedProcess(cmd, 1, "", "not agy")

    return _run


def test_agy_acp_discover_save_clear_and_missing_saved_path(tmp_path, monkeypatch):
    config_file = tmp_path / "config.json"
    config_file.write_text('{"ga_root": "D:/ga"}', encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy_one = bin_dir / ("agy.exe" if agy_profile.os.name == "nt" else "agy")
    agy_one.write_text("stub", encoding="utf-8")
    agy_two = tmp_path / ("agy-custom.exe" if agy_profile.os.name == "nt" else "agy-custom")
    agy_two.write_text("stub", encoding="utf-8")
    bad_file = tmp_path / "not_agy.exe"
    bad_file.write_text("bad", encoding="utf-8")

    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", config_file)
    agy_profile._paths.reset_config_cache()
    monkeypatch.delenv(agy_profile.ENV_AGY_PATH, raising=False)
    monkeypatch.delenv("ANTICLI_AGY_PATH", raising=False)
    monkeypatch.setattr(agy_profile.shutil, "which", lambda _name: str(agy_one))
    monkeypatch.setattr(
        agy_profile.subprocess,
        "run",
        _fake_runner_factory({
            str(agy_one.resolve()): "1.5.18\n",
            str(agy_two.resolve()): "1.4.2\n",
        }),
    )

    try:
        # 1. Auto-discovery before any config is saved.
        initial = agy_profile.get_agy_acp_config(probe=True)
        assert initial["saved_path"] is None
        assert initial["resolved_path"] == str(agy_one.resolve())
        assert initial["resolved_source"] == "path"
        assert initial["version"] == "1.5.18"
        assert initial["supports_steering"] is True

        # 2. Discover with auto_record=True persists agy_path and agy_acp snapshot.
        discovered = agy_profile.discover_and_record_agy_acp(auto_record=True)
        assert discovered["config"]["saved_path"] == str(agy_one.resolve())
        assert discovered["config"]["resolved_source"] == "config"
        assert discovered["config"]["recorded"]["version"] == "1.5.18"
        persisted = json.loads(config_file.read_text(encoding="utf-8"))
        assert persisted["ga_root"] == "D:/ga"
        assert persisted["agy_path"] == str(agy_one.resolve())
        assert persisted["agy_acp"]["supports_steering"] is True

        # 3. Switching to another valid binary updates saved config and version capabilities.
        updated = agy_profile.save_agy_acp_config(str(agy_two))
        assert updated["saved_path"] == str(agy_two.resolve())
        assert updated["version"] == "1.4.2"
        assert updated["supports_steering"] is False

        # 4. Invalid executable is rejected without mutating saved config.
        with pytest.raises(agy_profile.AgyProfileError) as bad_err:
            agy_profile.save_agy_acp_config(str(bad_file))
        assert bad_err.value.status == 400
        assert agy_profile._saved_agy_path() == str(agy_two.resolve())

        # 5. Deleting saved binary flags saved_exists=False instead of silently masking it.
        agy_two.unlink()
        broken = agy_profile.get_agy_acp_config(probe=True)
        assert broken["saved_exists"] is False
        assert broken["resolved_path"] is None
        assert broken["resolved_source"] == "config_missing"
        assert agy_profile.agy_executable_or_none() is None

        # 6. Env var still overrides saved config when set.
        monkeypatch.setenv(agy_profile.ENV_AGY_PATH, str(agy_one))
        overridden = agy_profile.get_agy_acp_config(probe=True)
        assert overridden["env_override"] is True
        assert overridden["resolved_path"] == str(agy_one.resolve())
        assert overridden["resolved_source"] == "env"
        monkeypatch.delenv(agy_profile.ENV_AGY_PATH)

        # 7. Clearing saved record restores automatic discovery.
        cleared = agy_profile.save_agy_acp_config("")
        assert cleared["saved_path"] is None
        assert cleared["recorded"] is None
        assert cleared["resolved_path"] == str(agy_one.resolve())
        assert cleared["resolved_source"] == "path"
    finally:
        agy_profile._paths.reset_config_cache()


def _make_request(*, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (b"host", b"127.0.0.1:8000"),
        *((k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()),
    ]
    return Request({"type": "http", "headers": raw_headers})


def test_anti_acp_routes_enforce_action_header_and_invalidate_cache(tmp_path, monkeypatch):
    config_file = tmp_path / "config.json"
    config_file.write_text("{}", encoding="utf-8")
    exe = tmp_path / ("agy.exe" if agy_profile.os.name == "nt" else "agy")
    exe.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", config_file)
    agy_profile._paths.reset_config_cache()
    monkeypatch.delenv(agy_profile.ENV_AGY_PATH, raising=False)
    monkeypatch.delenv("ANTICLI_AGY_PATH", raising=False)
    monkeypatch.setattr(agy_profile.shutil, "which", lambda _name: str(exe))
    monkeypatch.setattr(
        agy_profile.subprocess,
        "run",
        _fake_runner_factory({str(exe.resolve()): "1.5.18\n"}),
    )

    try:
        cfg = anti.get_acp_config()
        assert cfg["resolved_path"] == str(exe.resolve())

        with pytest.raises(HTTPException) as err_discover:
            anti.discover_acp_candidates(_make_request(), anti.AgyAcpDiscoverReq(auto_record=True))
        assert err_discover.value.status_code == 403

        with pytest.raises(HTTPException) as err_update:
            anti.update_acp_config(anti.AgyAcpConfigUpdateReq(agy_path=str(exe)), _make_request())
        assert err_update.value.status_code == 403

        req = _make_request(headers={"X-GA-Hub-Action": "manage-anti-gateway"})
        with mock.patch.object(daemon, "invalidate_executable_cache") as inv:
            res = anti.discover_acp_candidates(req, anti.AgyAcpDiscoverReq(auto_record=True))
            assert res["config"]["saved_path"] == str(exe.resolve())
            inv.assert_called_once()

            res_put = anti.update_acp_config(anti.AgyAcpConfigUpdateReq(agy_path=""), req)
            assert res_put["saved_path"] is None
            assert inv.call_count == 2
    finally:
        agy_profile._paths.reset_config_cache()
