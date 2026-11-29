from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from server import process_utils
from server.routes import mykey as mykey_routes
from server.services import mykey_service


class _StartupInfo:
    def __init__(self) -> None:
        self.dwFlags = 0
        self.wShowWindow = -1


def test_hidden_process_kwargs_are_empty_off_windows():
    with mock.patch.object(process_utils.os, "name", "posix"):
        assert process_utils.hidden_process_kwargs() == {}


def test_hidden_process_kwargs_suppress_console_and_hide_window():
    with (
        mock.patch.object(process_utils.os, "name", "nt"),
        mock.patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
        mock.patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True),
        mock.patch.object(subprocess, "STARTUPINFO", _StartupInfo, create=True),
        mock.patch.object(subprocess, "STARTF_USESHOWWINDOW", 1, create=True),
        mock.patch.object(subprocess, "SW_HIDE", 0, create=True),
    ):
        kwargs = process_utils.hidden_process_kwargs(
            new_process_group=True,
            existing_creationflags=0x10,
        )

    assert kwargs["creationflags"] == 0x08000210
    assert kwargs["startupinfo"].dwFlags == 1
    assert kwargs["startupinfo"].wShowWindow == 0


def test_windows_mykey_open_uses_edit_verb_without_command_shell(tmp_path):
    target = tmp_path / "mykey.py"
    target.write_text("# config", encoding="utf-8")
    startfile = mock.Mock()

    with (
        mock.patch.object(mykey_service, "_mykey_path", return_value=target),
        mock.patch.object(mykey_service.sys, "platform", "win32"),
        mock.patch.object(mykey_service.os, "startfile", startfile, create=True),
        mock.patch.object(mykey_service.subprocess, "Popen") as popen,
    ):
        result = asyncio.run(mykey_routes.open_mykey_file())

    assert result == {"ok": True, "path": str(target)}
    startfile.assert_called_once_with(str(target), "edit")
    popen.assert_not_called()


def test_windows_mykey_open_falls_back_to_notepad_when_no_edit_association(tmp_path):
    target = tmp_path / "mykey.py"
    target.write_text("# config", encoding="utf-8")
    startfile = mock.Mock(side_effect=OSError("No application is associated"))

    with (
        mock.patch.object(mykey_service, "_mykey_path", return_value=target),
        mock.patch.object(mykey_service.sys, "platform", "win32"),
        mock.patch.object(mykey_service.os, "startfile", startfile, create=True),
        mock.patch.object(mykey_service.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
        mock.patch.object(mykey_service.subprocess, "Popen") as popen,
    ):
        result = asyncio.run(mykey_routes.open_mykey_file())

    assert result == {"ok": True, "path": str(target)}
    startfile.assert_called_once_with(str(target), "edit")
    popen.assert_called_once()
    assert popen.call_args.args[0] == ["notepad.exe", str(target)]
    assert popen.call_args.kwargs["creationflags"] == 0x08000000
    assert "startupinfo" not in popen.call_args.kwargs


@pytest.mark.parametrize(
    ("environment", "config_url", "expected_url"),
    [
        ({}, " https://sync.example/ ", "https://sync.example"),
        ({"GA_MYKEY_SYNC_URL": "https://mirror.example/"}, "https://sync.example", "https://mirror.example"),
    ],
)
def test_mykey_upload_route_resolves_sync_url_contract(tmp_path, environment, config_url, expected_url):
    target = tmp_path / "mykey.py"
    target.write_text("# config\n", encoding="utf-8")
    config_file = tmp_path / "config.json"
    config_file.write_text(f'{{"mykey_sync_url": "{config_url}"}}', encoding="utf-8")
    uploader = mock.Mock(return_value={"returncode": 0, "stdout": "ok", "stderr": ""})

    mykey_service._paths.reset_config_cache()
    with (
        mock.patch.object(mykey_service, "_mykey_path", return_value=target),
        mock.patch.object(mykey_service._paths, "CONFIG_FILE", config_file),
        mock.patch.object(mykey_service.mykey_sync_client, "upload_mykey", uploader),
        mock.patch.dict(mykey_service.os.environ, environment, clear=True),
    ):
        result = asyncio.run(mykey_routes.sync_upload_mykey())
    mykey_service._paths.reset_config_cache()

    assert result["ok"] is True
    uploader.assert_called_once_with(expected_url, target, expected_etag=None, force=False)


def test_mykey_sync_requires_local_or_env_url(tmp_path):
    target = tmp_path / "mykey.py"
    target.write_text("# config\n", encoding="utf-8")
    config_file = tmp_path / "config.json"
    config_file.write_text("{}", encoding="utf-8")
    uploader = mock.Mock()

    mykey_service._paths.reset_config_cache()
    with (
        mock.patch.object(mykey_service, "_mykey_path", return_value=target),
        mock.patch.object(mykey_service._paths, "CONFIG_FILE", config_file),
        mock.patch.object(mykey_service.mykey_sync_client, "upload_mykey", uploader),
        mock.patch.dict(mykey_service.os.environ, {}, clear=True),
        pytest.raises(mykey_service.MykeyHttpError) as error,
    ):
        mykey_service.sync_upload()
    mykey_service._paths.reset_config_cache()

    assert error.value.status_code == 400
    assert error.value.detail["error"] == "sync_url_not_configured"
    uploader.assert_not_called()


def test_mykey_sync_config_roundtrip_and_validation(tmp_path):
    config_file = tmp_path / "config.json"
    config_file.write_text('{"ga_root": "D:/ga"}', encoding="utf-8")

    mykey_service._paths.reset_config_cache()
    with (
        mock.patch.object(mykey_service._paths, "CONFIG_FILE", config_file),
        mock.patch.dict(mykey_service.os.environ, {}, clear=True),
    ):
        assert asyncio.run(mykey_routes.get_mykey_sync_config()) == {
            "sync_url": "",
            "effective_url": "",
            "env_override": False,
        }

        saved = asyncio.run(
            mykey_routes.save_mykey_sync_config(mykey_routes.MyKeySyncConfigReq(sync_url="sync.example.com/"))
        )
        assert saved == {
            "sync_url": "https://sync.example.com",
            "effective_url": "https://sync.example.com",
            "env_override": False,
        }
        assert '"ga_root": "D:/ga"' in config_file.read_text(encoding="utf-8")

        with pytest.raises(mykey_service.MykeyHttpError) as bad:
            mykey_service.save_sync_config("ftp://sync.example.com")
        assert bad.value.status_code == 400

        with mock.patch.dict(mykey_service.os.environ, {"GA_MYKEY_SYNC_URL": "https://env.example/"}, clear=True):
            overridden = asyncio.run(mykey_routes.get_mykey_sync_config())
            assert overridden == {
                "sync_url": "https://sync.example.com",
                "effective_url": "https://env.example",
                "env_override": True,
            }

        cleared = asyncio.run(
            mykey_routes.save_mykey_sync_config(mykey_routes.MyKeySyncConfigReq(sync_url="   "))
        )
        assert cleared == {
            "sync_url": "",
            "effective_url": "",
            "env_override": False,
        }
    mykey_service._paths.reset_config_cache()
