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
from server.services.agy_runtime import runtime as daemon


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


def test_auto_compact_override_validation_persistence_env_and_recycle(tmp_path, monkeypatch):
    from server.services.agy_runtime import AgyRuntimeManager

    config_file = tmp_path / "config.json"
    config_file.write_text('{"ga_root": "D:/ga"}', encoding="utf-8")
    exe = tmp_path / ("agy.exe" if agy_profile.os.name == "nt" else "agy")
    exe.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", config_file)
    agy_profile._paths.reset_config_cache()
    monkeypatch.delenv(agy_profile.ENV_AGY_AUTO_COMPACT_OVERRIDE, raising=False)
    monkeypatch.delenv(agy_profile.ENV_AGY_PATH, raising=False)
    monkeypatch.delenv("ANTICLI_AGY_PATH", raising=False)
    monkeypatch.setattr(agy_profile.shutil, "which", lambda _name: str(exe))
    monkeypatch.setattr(
        agy_profile.subprocess,
        "run",
        _fake_runner_factory({str(exe.resolve()): "1.5.21\n"}),
    )

    try:
        # 1. Valid absolute formats normalize cleanly and preserve agy_path
        agy_profile.save_agy_acp_config(str(exe))
        for raw, expected in [
            ("800k", "800K"),
            ("0.85m", "0.85M"),
            ("700000", "700000"),
        ]:
            cfg = agy_profile.save_agy_acp_config(auto_compact_override=raw)
            assert cfg["saved_path"] == str(exe.resolve())
            assert cfg["auto_compact_override"] == expected
            assert cfg["effective_auto_compact_override"] == expected
            assert cfg["auto_compact_env_override"] is False
            assert cfg["compact_idle_minutes"] == 30
            assert cfg["compact_cold_minutes"] == 45
            assert cfg["compact_idle_model"] is None
            assert cfg["compact_idle_min_tokens"] == "256K"

        # 2. Invalid formats (including percentages) are rejected with HTTP 400 cleanly via route & service
        req = _make_request(headers={"X-GA-Hub-Action": "manage-anti-gateway"})
        for bad in ("0", "-100", "80%", "0%", "101%", "512G", "invalid"):
            with pytest.raises(HTTPException) as http_err:
                anti.update_acp_config(anti.AgyAcpConfigUpdateReq(auto_compact_override=bad), req)
            assert http_err.value.status_code == 400
        assert agy_profile._saved_auto_compact_override() == "700000"

        # 2b. Idle-compact settings persist cleanly, reject invalid values, and do not recycle workers
        with mock.patch.object(daemon, "invalidate_runtime_config") as no_recycle_mock:
            res_idle = anti.update_acp_config(
                anti.AgyAcpConfigUpdateReq(
                    compact_idle_minutes=20,
                    compact_cold_minutes=60,
                    compact_idle_model="gemini-3.8-flash",
                    compact_idle_auto=True,
                    compact_idle_min_tokens="200k",
                ),
                req,
            )
            assert res_idle["compact_idle_minutes"] == 20
            assert res_idle["compact_cold_minutes"] == 60
            assert res_idle["compact_idle_model"] == "gemini-3.8-flash"
            assert res_idle["compact_idle_auto"] is True
            assert res_idle["compact_idle_min_tokens"] == "200K"
            assert res_idle["auto_compact_override"] == "700000"
            no_recycle_mock.assert_not_called()

            res_clear_model = anti.update_acp_config(
                anti.AgyAcpConfigUpdateReq(compact_idle_model=""),
                req,
            )
            assert res_clear_model["compact_idle_minutes"] == 20
            assert res_clear_model["compact_cold_minutes"] == 60
            assert res_clear_model["compact_idle_model"] is None
            assert res_clear_model["compact_idle_auto"] is True
            no_recycle_mock.assert_not_called()

        for bad_min in ("80%", "0", "-50K", "invalid"):
            with pytest.raises(HTTPException) as bad_min_err:
                anti.update_acp_config(
                    anti.AgyAcpConfigUpdateReq(compact_idle_min_tokens=bad_min),
                    req,
                )
            assert bad_min_err.value.status_code == 400

        with pytest.raises(HTTPException) as bad_orch:
            anti.update_acp_config(
                anti.AgyAcpConfigUpdateReq(compact_idle_model="gemini-pro-orchestrator"),
                req,
            )
        assert bad_orch.value.status_code == 400

        # 3. clean_agy_env injects saved AGY_CLI_AUTO_COMPACT_OVERRIDE unless process env overrides
        monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
        agy_profile.prepare_profile(agy_profile.DEFAULT)
        injected = agy_profile.clean_agy_env(agy_profile.DEFAULT, {"PATH": ""})
        assert injected[agy_profile.ENV_AGY_AUTO_COMPACT_OVERRIDE] == "700000"

        monkeypatch.setenv(agy_profile.ENV_AGY_AUTO_COMPACT_OVERRIDE, "900K")
        cfg_env = agy_profile.get_agy_acp_config(probe=False)
        assert cfg_env["auto_compact_override"] == "700000"
        assert cfg_env["effective_auto_compact_override"] == "900K"
        assert cfg_env["auto_compact_env_override"] is True
        env_win = agy_profile.clean_agy_env(agy_profile.DEFAULT, dict(agy_profile.os.environ))
        assert env_win[agy_profile.ENV_AGY_AUTO_COMPACT_OVERRIDE] == "900K"
        monkeypatch.delenv(agy_profile.ENV_AGY_AUTO_COMPACT_OVERRIDE)

        # 4. Route update triggers invalidate_runtime_config(recycle_idle=True) and clears when empty
        with mock.patch.object(daemon, "invalidate_runtime_config") as recycle_mock:
            res_set = anti.update_acp_config(
                anti.AgyAcpConfigUpdateReq(auto_compact_override="850K"),
                req,
            )
            assert res_set["auto_compact_override"] == "850K"
            assert res_set["saved_path"] == str(exe.resolve())
            recycle_mock.assert_called_once_with(recycle_idle=True)

            res_clear = anti.update_acp_config(
                anti.AgyAcpConfigUpdateReq(auto_compact_override=""),
                req,
            )
            assert res_clear["auto_compact_override"] is None
            assert res_clear["effective_auto_compact_override"] is None
            assert recycle_mock.call_count == 2

        # 5. AgyRuntimeManager.invalidate_runtime_config recycles idle workers but protects watching/busy workers
        mgr = AgyRuntimeManager()

        class _StubWorker:
            def __init__(self, sid: str, *, watching: bool = False):
                self.profile_id = "default"
                self.session_id = sid
                self.acp_session_id = f"acp-{sid}"
                self._closed = False
                self._dirty = False
                self._retired = False
                self.active_turn = None
                self.last_used = 0.0
                self._config_epoch = mgr._config_epoch
                self._watching = watching
                self.closed_calls = 0

            def protection_reason(self, *, refresh_disk: bool = False):
                return "background_watching" if self._watching else None

            def exit_pending(self):
                return False

            def close(self, *, force: bool = False):
                self._closed = True
                self.closed_calls += 1

        idle_w = _StubWorker("idle-1", watching=False)
        watch_w = _StubWorker("watch-1", watching=True)
        with mgr._lock:
            mgr._workers[("db1", "default", "idle-1")] = idle_w
            mgr._workers[("db1", "default", "watch-1")] = watch_w
        with mock.patch.object(mgr, "_worker_subagent_state", return_value=(False, False)):
            recycled = mgr.invalidate_runtime_config(recycle_idle=True)
        assert recycled == 1
        assert ("db1", "default", "idle-1") not in mgr._workers
        assert ("db1", "default", "watch-1") in mgr._workers
        assert watch_w._config_epoch < mgr._config_epoch
    finally:
        agy_profile._paths.reset_config_cache()


def test_perf_phase2_nonblocking_status_lock_probe_cache_and_artifact_cache(tmp_path, monkeypatch):
    import threading
    from server.services.agy_runtime import AgyRuntimeManager
    from server.services.anti_engine import AntiSessions

    # 1. probe_agy_executable caches valid probes by (path, mtime, size)
    exe = tmp_path / ("agy.exe" if agy_profile.os.name == "nt" else "agy")
    exe.write_text("v1", encoding="utf-8")
    probe_calls = 0

    def _counting_run(cmd, **kwargs):
        nonlocal probe_calls
        probe_calls += 1
        return subprocess.CompletedProcess(cmd, 0, "1.5.21\n", "")

    monkeypatch.setattr(agy_profile.subprocess, "run", _counting_run)
    r1 = agy_profile.probe_agy_executable(str(exe), source="path")
    r2 = agy_profile.probe_agy_executable(str(exe), source="config")
    assert r1["valid"] is True and r1["version"] == "1.5.21"
    assert r2["valid"] is True and r2["source"] == "config"
    assert probe_calls == 1

    # 2. AgyRuntimeManager.status() does NOT hold self._lock across agy_proxy_status()
    mgr = AgyRuntimeManager()
    mgr._cached_version = "1.5.21"
    monkeypatch.setattr(agy_profile, "agy_executable_or_none", lambda: str(exe))
    monkeypatch.setattr(agy_profile, "snapshot", lambda: ("default", []))
    lock_free_during_proxy_probe: list[bool] = []

    def _check_lock_free(**kwargs):
        acquired_in_other_thread = False

        def _try_acquire():
            nonlocal acquired_in_other_thread
            if mgr._lock.acquire(blocking=False):
                acquired_in_other_thread = True
                mgr._lock.release()

        t = threading.Thread(target=_try_acquire)
        t.start()
        t.join(timeout=2)
        lock_free_during_proxy_probe.append(acquired_in_other_thread)
        return {"ok": True, "message": ""}

    monkeypatch.setattr(agy_profile, "agy_proxy_status", _check_lock_free)
    st = mgr.status(verify_auth=False)
    assert st.state == "ready"
    assert lock_free_during_proxy_probe == [True]

    # 3. AntiSessions._list_artifacts_for_conversation caches by dir mtime and refreshes on change
    conv_id = "11111111-2222-3333-4444-555555555555"
    brain_dir = tmp_path / "app_data" / "brain" / conv_id
    brain_dir.mkdir(parents=True)
    (brain_dir / "plan.md").write_text("# Plan", encoding="utf-8")
    monkeypatch.setattr(agy_profile, "workspace_app_data_dir", lambda: tmp_path / "app_data")
    AntiSessions._invalidate_artifact_cache(conv_id)

    iter_calls = 0
    real_iterdir = agy_profile.Path.iterdir

    def _counting_iterdir(self):
        nonlocal iter_calls
        if self == brain_dir:
            iter_calls += 1
        return real_iterdir(self)

    monkeypatch.setattr(agy_profile.Path, "iterdir", _counting_iterdir)
    first = AntiSessions._list_artifacts_for_conversation(conv_id)
    second = AntiSessions._list_artifacts_for_conversation(conv_id)
    assert [a["name"] for a in first] == ["plan.md"]
    assert [a["name"] for a in second] == ["plan.md"]
    assert iter_calls == 1

    # Adding a new file or explicitly invalidating refreshes immediately.
    (brain_dir / "walkthrough.md").write_text("# Done", encoding="utf-8")
    AntiSessions._invalidate_artifact_cache(conv_id)
    third = AntiSessions._list_artifacts_for_conversation(conv_id)
    assert {a["name"] for a in third} == {"plan.md", "walkthrough.md"}
    assert iter_calls == 2


def test_perf_phase25_readonly_settings_skip_workspace_sync_and_empty_subagent_fastpath(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from server.services import agy_protocol

    app_dir = tmp_path / "app_data"
    app_dir.mkdir()
    (app_dir / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["run(git status)"]}, "orchestrator": {"planner": "p1", "executor": "e1"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(agy_profile, "workspace_app_data_dir", lambda: app_dir)
    monkeypatch.setattr(
        agy_profile,
        "ensure_workspace_ready",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("ensure_workspace_ready must not run on read-only path")),
    )
    monkeypatch.setattr(
        agy_profile,
        "snapshot",
        lambda: ("default", [SimpleNamespace(id="default", name="Default")]),
    )

    allows = agy_profile.list_workspace_permission_allows()
    assert allows["rules"] == ["run(git status)"]

    orch = agy_profile.get_orchestrator_settings("default")
    assert orch == {"profile_id": "default", "planner": "p1", "executor": "e1"}

    # Missing subagents/ directory short-circuits before _resolve_managed_path
    conv_id = "22222222-3333-4444-5555-666666666666"
    monkeypatch.setattr(
        agy_protocol,
        "_resolve_managed_path",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_resolve_managed_path must be skipped when subagents/ is absent")),
    )
    assert agy_protocol._iter_live_subagent_records(app_dir, conv_id) == []


def test_managed_dir_scandir_inbox_cache_incremental_transcript_and_tracker_fingerprint(tmp_path, monkeypatch):
    import json
    from server.services import agy_protocol, agy_subagent_tracker

    app_dir = tmp_path / "app"
    root_cid = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
    child_cid = "cccccccc-4444-5555-6666-dddddddddddd"
    root_gen = app_dir / "brain" / root_cid / ".system_generated"
    sub_dir = root_gen / "subagents"
    msg_dir = root_gen / "messages"
    log_dir = root_gen / "logs"
    task_dir = root_gen / "tasks"
    child_log_dir = app_dir / "brain" / child_cid / ".system_generated" / "logs"
    for d in (sub_dir, msg_dir, log_dir, task_dir, child_log_dir):
        d.mkdir(parents=True, exist_ok=True)

    (sub_dir / f"{child_cid}.json").write_text(
        json.dumps(
            {
                "conversationId": child_cid,
                "state": "SUBAGENT_STATE_ALIVE",
                "spawnStepIndex": 1,
                "subagentDescriptor": {"role": "Worker"},
            }
        ),
        encoding="utf-8",
    )
    (child_log_dir / "transcript.jsonl").write_text(
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE"}) + "\n",
        encoding="utf-8",
    )
    for i in range(25):
        (msg_dir / f"m-{i:03d}.json").write_text(json.dumps({"sender": "other", "seq": i}), encoding="utf-8")
        (task_dir / f"t-{i:03d}.log").write_text(f"task {i}\n", encoding="utf-8")
    transcript = log_dir / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "hi"}) + "\n",
        encoding="utf-8",
    )

    # 1. DiskTaskActivityTracker.poll() and _read_inbox_messages() must validate directories once, not per-file.
    resolve_calls = 0
    real_resolve = agy_protocol._resolve_managed_path

    def counted_resolve(*args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(agy_protocol, "_resolve_managed_path", counted_resolve)
    monkeypatch.setattr(agy_subagent_tracker, "_resolve_managed_path", counted_resolve)

    dt = agy_protocol.DiskTaskActivityTracker(app_dir, root_cid)
    dt.prepare()
    resolve_calls = 0
    dt.poll()
    # With 50 files across tasks/ + messages/, per-file resolution would be >= 50 calls.
    assert resolve_calls < 10

    resolve_calls = 0
    msgs = agy_protocol._read_inbox_messages(app_dir, root_cid)
    assert msgs is not None and len(msgs) == 25
    assert resolve_calls == 1

    # 2. SubagentSessionTracker.snapshot(force=True) short-circuits on unchanged disk fingerprint.
    tracker = agy_subagent_tracker.SubagentSessionTracker(cache_ttl=0.0)
    scan_calls = 0
    real_scan = agy_subagent_tracker.summarize_descendant_subagents_on_disk

    def counted_scan(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(agy_subagent_tracker, "summarize_descendant_subagents_on_disk", counted_scan)

    s1 = tracker.snapshot(app_dir, root_cid, force=True)
    assert s1.state == "working" and len(s1.items) == 1
    assert scan_calls == 1

    s2 = tracker.snapshot(app_dir, root_cid, force=True)
    assert s2 == s1
    assert scan_calls == 1  # Fingerprint hit: zero full rescan even with force=True & cache_ttl=0

    # Appending child report to transcript triggers incremental scan and flips child to standby.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "SYSTEM_MESSAGE",
                    "content": f"[Message] sender={child_cid} done",
                }
            )
            + "\n"
        )
    s3 = tracker.snapshot(app_dir, root_cid, force=True)
    assert s3.state == "standby"
    assert scan_calls == 2

    # Hints change also bypasses fingerprint hit cleanly.
    s4 = tracker.snapshot(app_dir, root_cid, extra_awakened_subagents={child_cid}, force=True)
    assert s4.state == "working"
    assert scan_calls == 3


def test_auto_idle_pre_compact_threshold_guards_and_failure_fallback(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from server.services import anti_engine
    from server.services.anti_engine import AntiSessions

    monkeypatch.delenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", raising=False)
    config_file = tmp_path / "config.json"
    config_file.write_text('{"ga_root": "D:/ga"}', encoding="utf-8")
    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", config_file)
    agy_profile._paths.reset_config_cache()

    workspace = tmp_path / "ws"
    artifacts = tmp_path / "art"
    workspace.mkdir()
    artifacts.mkdir()
    monkeypatch.setattr(anti_engine, "project", lambda _name: (workspace, artifacts))

    class _FakeRuntime:
        def models(self, profile_id=None):  # noqa: ARG002
            return [
                {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)", "efforts": ["low", "medium", "high"]},
                {"id": "gemini-4-hydrogen-medium", "display_name": "Gemini 4 Hydrogen (Medium)", "efforts": ["low", "medium", "high"]},
                {"id": "gemini-3-flash-low", "display_name": "Gemini 3 Flash (Low)", "efforts": ["low", "medium"]},
            ]

        def has_cached_commands(self, profile_id=None):  # noqa: ARG002
            return False

        def workers(self):
            return []

        def session_pending_approvals(self, db_key, sid):  # noqa: ARG002
            return []

    launched: list[dict] = []

    def _capture_bg(self, **kwargs):  # noqa: ARG001
        launched.append(dict(kwargs))

    monkeypatch.setattr(AntiSessions, "_run_background", _capture_bg)
    svc = AntiSessions(db=tmp_path / "anti.sqlite3", runtime=_FakeRuntime())
    stale_iso = (datetime.now(timezone.utc) - timedelta(minutes=50)).isoformat()

    def _seed_session(sid: str, *, context_used: int, last_prompt: str = "earlier work", model: str = "gemini-4-neon-high"):
        with svc.connect() as db, db:
            db.execute(
                """INSERT INTO sessions (id, project, workspace, title, conversation, updated_at, model, effort, mode, permission_mode, context_used, context_size)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, "demo", str(workspace), "Title", f"conv-{sid}", stale_iso, model, "high", "accept-edits", "auto-accept-edits", context_used, 1_048_576),
            )
            db.execute(
                """INSERT INTO runs (id, session_id, operation, prompt, status, model, effort, started_at, finished_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (f"prev-{sid}", sid, f"op-prev-{sid}", last_prompt, "success", model, "high", stale_iso, stale_iso),
            )

    try:
        agy_profile.save_agy_acp_config(
            compact_idle_minutes=30,
            compact_cold_minutes=45,
            compact_idle_model="gemini-4-hydrogen",
            compact_idle_auto=True,
            compact_idle_min_tokens="150K",
        )

        # 0. Idle 35m (>= 30m cache timeout, < 45m cold timeout) -> skips cold auto pre-compact
        mid_iso = (datetime.now(timezone.utc) - timedelta(minutes=35)).isoformat()
        with svc.connect() as db, db:
            db.execute(
                """INSERT INTO sessions (id, project, workspace, title, conversation, updated_at, model, effort, mode, permission_mode, context_used, context_size)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("s-mid-idle", "demo", str(workspace), "Title", "conv-mid", mid_iso, "gemini-4-neon-high", "high", "accept-edits", "auto-accept-edits", 200_000, 1_048_576),
            )
            db.execute(
                """INSERT INTO runs (id, session_id, operation, prompt, status, model, effort, started_at, finished_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("prev-s-mid-idle", "s-mid-idle", "op-prev-mid", "work", "success", "gemini-4-neon-high", "high", mid_iso, mid_iso),
            )
        run_mid = svc.submit("s-mid-idle", "op-mid-1", "未满冷启动超时直接发", "gemini-4-neon-high", "high")
        assert run_mid["operation"] == "op-mid-1"
        assert run_mid["prompt"] == "未满冷启动超时直接发"

        # 1. Cold + heavy (>=150K) + strictly cheaper compact model -> auto pre-compact & atomic queue
        _seed_session("s-cold-heavy", context_used=200_000)
        run_ac = svc.submit("s-cold-heavy", "op-user-1", "继续修复构建问题", "gemini-4-neon-high", "high")
        assert run_ac["operation"] == "auto_compact_op-user-1"
        assert run_ac["prompt"] == "/compact"
        assert run_ac["model"] == "gemini-4-hydrogen-medium"
        assert run_ac["effort"] == "medium"

        # Idempotent retry with same operation returns the existing auto_compact run without double-queuing
        run_ac_retry = svc.submit("s-cold-heavy", "op-user-1", "继续修复构建问题", "gemini-4-neon-high", "high")
        assert run_ac_retry["id"] == run_ac["id"]
        q_state = svc.queue_state("s-cold-heavy")
        assert len(q_state["items"]) == 1
        assert q_state["items"][0]["id"].startswith("q_ac_")
        assert q_state["items"][0]["prompt"] == "继续修复构建问题"
        assert q_state["items"][0]["model"] == "gemini-4-neon-high"

        # 2. Failure fallback: if auto_compact fails with cli_error, queued user prompt auto-dispatches on main model!
        with svc.connect() as db, db:
            db.execute("UPDATE runs SET status='cli_error', error='boom', finished_at=? WHERE id=?", (stale_iso, run_ac["id"]))
        before_count = len(launched)
        svc._handle_queue_after_run(
            "s-cold-heavy",
            status="cli_error",
            error="boom",
            fallback_profile_id="default",
            is_auto_compact=True,
        )
        assert svc.queue_state("s-cold-heavy")["items"] == []
        assert len(launched) == before_count + 1
        assert launched[-1]["prompt_text"] == "继续修复构建问题"
        assert launched[-1]["model"] == "gemini-4-neon-high"

        # 3. Below configurable min_tokens threshold -> skips auto pre-compact and runs directly
        agy_profile.save_agy_acp_config(compact_idle_min_tokens="250K")
        _seed_session("s-below-min", context_used=200_000)
        run_direct = svc.submit("s-below-min", "op-direct", "直接跑", "gemini-4-neon-high", "high")
        assert run_direct["operation"] == "op-direct"
        assert run_direct["prompt"] == "直接跑"
        assert run_direct["model"] == "gemini-4-neon-high"
        assert svc.queue_state("s-below-min")["items"] == []

        # 4. Monotonic cheaper guard: already on cheaper model (gemini-3-flash < gemini-4-hydrogen) -> skips
        agy_profile.save_agy_acp_config(compact_idle_min_tokens="100K")
        _seed_session("s-already-cheap", context_used=200_000, model="gemini-3-flash-low")
        run_cheap = svc.submit("s-already-cheap", "op-cheap", "直接用 flash", "gemini-3-flash-low", "low")
        assert run_cheap["operation"] == "op-cheap"
        assert run_cheap["prompt"] == "直接用 flash"

        # 5. Anti-double-compact guard: last run was already /compact -> skips
        _seed_session("s-just-compacted", context_used=200_000, last_prompt="/compact")
        run_after_c = svc.submit("s-just-compacted", "op-after-c", "继续任务", "gemini-4-neon-high", "high")
        assert run_after_c["operation"] == "op-after-c"
        assert run_after_c["prompt"] == "继续任务"

        # 6. Cancelled auto pre-compact keeps original q_ac_* message paused in queue for manual resume
        _seed_session("s-cancel-ac", context_used=200_000)
        run_cancel_ac = svc.submit("s-cancel-ac", "op-cancel-1", "取消压缩后需保留原提问", "gemini-4-neon-high", "high")
        assert run_cancel_ac["operation"] == "auto_compact_op-cancel-1"
        with svc.connect() as db, db:
            db.execute(
                "UPDATE runs SET status='cancelled', finished_at=? WHERE id=?",
                (stale_iso, run_cancel_ac["id"]),
            )
        launched_before_cancel = len(launched)
        svc._handle_queue_after_run(
            "s-cancel-ac",
            status="cancelled",
            error=None,
            fallback_profile_id="default",
            is_auto_compact=True,
        )
        assert len(launched) == launched_before_cancel
        paused_queue = svc.queue_state("s-cancel-ac")
        assert paused_queue["paused"] is True
        assert paused_queue["pause_reason"]
        assert len(paused_queue["items"]) == 1
        assert paused_queue["items"][0]["id"].startswith("q_ac_")
        assert paused_queue["items"][0]["prompt"] == "取消压缩后需保留原提问"

        # Manual resume via dispatch_queued dispatches the preserved prompt on its original model
        resumed = svc.dispatch_queued("s-cancel-ac")
        assert resumed["queue"]["items"] == []
        assert len(launched) == launched_before_cancel + 1
        assert launched[-1]["prompt_text"] == "取消压缩后需保留原提问"
        assert launched[-1]["model"] == "gemini-4-neon-high"
        # 7. Cold auto pre-compact also works when compact_idle_model is None (uses current model)
        agy_profile.save_agy_acp_config(compact_idle_model="", compact_idle_auto=True, compact_idle_min_tokens="150K")
        _seed_session("s-cold-no-model", context_used=200_000)
        run_nomodel = svc.submit("s-cold-no-model", "op-nomodel", "用原模型冷启动压缩", "gemini-4-neon-high", "high")
        assert run_nomodel["operation"] == "auto_compact_op-nomodel"
        assert run_nomodel["prompt"] == "/compact"
        assert run_nomodel["model"] == "gemini-4-neon-high"
    finally:
        agy_profile._paths.reset_config_cache()


def test_auto_threshold_95pct_pre_turn_compact(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from server.services import anti_engine
    from server.services.anti_engine import AntiSessions

    monkeypatch.delenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", raising=False)
    config_file = tmp_path / "config.json"
    config_file.write_text('{"ga_root": "D:/ga"}', encoding="utf-8")
    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", config_file)
    agy_profile._paths.reset_config_cache()

    workspace = tmp_path / "ws"
    artifacts = tmp_path / "art"
    workspace.mkdir()
    artifacts.mkdir()
    monkeypatch.setattr(anti_engine, "project", lambda _name: (workspace, artifacts))

    class _FakeRuntime:
        def models(self, profile_id=None):  # noqa: ARG002
            return [
                {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)", "efforts": ["low", "medium", "high"]},
                {"id": "gemini-4-hydrogen-medium", "display_name": "Gemini 4 Hydrogen (Medium)", "efforts": ["low", "medium", "high"]},
                {"id": "gemini-3-flash-low", "display_name": "Gemini 3 Flash (Low)", "efforts": ["low", "medium"]},
            ]

        def has_cached_commands(self, profile_id=None):  # noqa: ARG002
            return False

        def workers(self):
            return []

        def session_pending_approvals(self, db_key, sid):  # noqa: ARG002
            return []

    launched: list[dict] = []

    def _capture_bg(self, **kwargs):  # noqa: ARG001
        launched.append(dict(kwargs))

    monkeypatch.setattr(AntiSessions, "_run_background", _capture_bg)
    svc = AntiSessions(db=tmp_path / "anti.sqlite3", runtime=_FakeRuntime())

    def _seed(sid: str, *, context_used: int, idle_min: int, last_prompt: str = "earlier work", model: str = "gemini-4-neon-high"):
        ts = (datetime.now(timezone.utc) - timedelta(minutes=idle_min)).isoformat()
        with svc.connect() as db, db:
            db.execute(
                """INSERT INTO sessions (id, project, workspace, title, conversation, updated_at, model, effort, mode, permission_mode, context_used, context_size)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, "demo", str(workspace), "Title", f"conv-{sid}", ts, model, "high", "accept-edits", "auto-accept-edits", context_used, 1_048_576),
            )
            db.execute(
                """INSERT INTO runs (id, session_id, operation, prompt, status, model, effort, started_at, finished_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (f"prev-{sid}", sid, f"op-prev-{sid}", last_prompt, "success", model, "high", ts, ts),
            )
        return ts

    try:
        # Unset threshold returns None
        assert agy_profile.resolve_auto_compact_trigger_tokens() is None

        # Configure 400K threshold -> 95% trigger is exactly 380_000; keep cold auto-compact OFF
        agy_profile.save_agy_acp_config(
            auto_compact_override="400K",
            compact_idle_minutes=30,
            compact_cold_minutes=45,
            compact_idle_model="gemini-4-hydrogen",
            compact_idle_auto=False,
        )
        assert agy_profile.resolve_auto_compact_trigger_tokens() == 380_000

        # 1. Just below 95% (379_999 < 380_000) -> runs directly without auto-compact
        _seed("s-below-95", context_used=379_999, idle_min=2)
        run_below = svc.submit("s-below-95", "op-below", "继续调整样式", "gemini-4-neon-high", "high")
        assert run_below["operation"] == "op-below"
        assert run_below["prompt"] == "继续调整样式"
        assert svc.queue_state("s-below-95")["items"] == []

        # 2. Exact 95% (380_000) while prompt cache is warm (idle 2m < 30m) -> compacts using CURRENT model
        _seed("s-hot-95", context_used=380_000, idle_min=2)
        run_hot = svc.submit("s-hot-95", "op-hot", "继续调整按钮", "gemini-4-neon-high", "high")
        assert run_hot["operation"] == "auto_compact_threshold_op-hot"
        assert run_hot["prompt"] == "/compact"
        assert run_hot["model"] == "gemini-4-neon-high"
        assert run_hot["effort"] == "high"
        # Idempotent retry returns the same threshold auto-compact run without double-queuing
        assert svc.submit("s-hot-95", "op-hot", "继续调整按钮", "gemini-4-neon-high", "high")["id"] == run_hot["id"]
        q_hot = svc.queue_state("s-hot-95")["items"]
        assert len(q_hot) == 1
        assert q_hot[0]["id"].startswith("q_ac_")
        assert q_hot[0]["prompt"] == "继续调整按钮"

        # 3. >=95% AND cache expired (idle 35m >= 30m) -> compacts using cheaper configured idle model
        _seed("s-expired-95", context_used=440_000, idle_min=35)
        run_exp = svc.submit("s-expired-95", "op-exp", "继续排查", "gemini-4-neon-high", "high")
        assert run_exp["operation"] == "auto_compact_threshold_op-exp"
        assert run_exp["prompt"] == "/compact"
        assert run_exp["model"] == "gemini-4-hydrogen-medium"
        assert run_exp["effort"] == "medium"

        # 4. >=95% AND cache expired, but current model is ALREADY cheaper than idle model -> still compacts on current model!
        _seed("s-cheap-95", context_used=440_000, idle_min=35, model="gemini-3-flash-low")
        run_cheap = svc.submit("s-cheap-95", "op-cheap-95", "继续处理", "gemini-3-flash-low", "low")
        assert run_cheap["operation"] == "auto_compact_threshold_op-cheap-95"
        assert run_cheap["prompt"] == "/compact"
        assert run_cheap["model"] == "gemini-3-flash-low"
        assert run_cheap["effort"] == "low"

        # 5. Anti-double-compact guard & slash command guard still hold above 95%
        _seed("s-after-compact", context_used=440_000, idle_min=1, last_prompt="/compact")
        run_after = svc.submit("s-after-compact", "op-after", "压缩后继续", "gemini-4-neon-high", "high")
        assert run_after["operation"] == "op-after"
        assert run_after["prompt"] == "压缩后继续"

        _seed("s-slash-95", context_used=440_000, idle_min=1)
        run_slash = svc.submit("s-slash-95", "op-slash", "/compact", "gemini-4-neon-high", "high")
        assert run_slash["operation"] == "op-slash"
        assert run_slash["prompt"] == "/compact"

        # 6. Queued prompt dispatch after a turn pushed context past 95% inserts q_ac_* strictly before later queued prompts
        ts_q = _seed("s-queued-95", context_used=415_000, idle_min=1)
        svc.enqueue("s-queued-95", "排队第一条", "gemini-4-neon-high", "high")
        svc.enqueue("s-queued-95", "排队第二条", "gemini-4-neon-high", "high")
        svc._handle_queue_after_run(
            "s-queued-95",
            status="success",
            error=None,
            fallback_profile_id="default",
            is_auto_compact=False,
        )
        assert launched[-1]["prompt_text"] == "/compact"
        assert launched[-1]["model"] == "gemini-4-neon-high"
        q_items = svc.queue_state("s-queued-95")["items"]
        assert [it["prompt"] for it in q_items] == ["排队第一条", "排队第二条"]
        assert q_items[0]["id"].startswith("q_ac_")

        # After auto_compact finishes, 排队第一条 dispatches first without re-compacting, keeping 排队第二条 queued
        with svc.connect() as db, db:
            db.execute("UPDATE runs SET status='success', finished_at=? WHERE session_id=? AND status='running'", (ts_q, "s-queued-95"))
        svc._handle_queue_after_run(
            "s-queued-95",
            status="success",
            error=None,
            fallback_profile_id="default",
            is_auto_compact=True,
        )
        assert launched[-1]["prompt_text"] == "排队第一条"
        assert [it["prompt"] for it in svc.queue_state("s-queued-95")["items"]] == ["排队第二条"]
    finally:
        agy_profile._paths.reset_config_cache()


def test_auto_threshold_95pct_post_turn_compact(tmp_path, monkeypatch):
    import time
    from contextlib import nullcontext
    from server.services import anti_engine
    from server.services.anti_engine import AntiSessions

    monkeypatch.delenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", raising=False)
    config_file = tmp_path / "config.json"
    config_file.write_text('{"ga_root": "D:/ga"}', encoding="utf-8")
    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", config_file)
    agy_profile._paths.reset_config_cache()

    workspace = tmp_path / "ws"
    artifacts = tmp_path / "art"
    workspace.mkdir()
    artifacts.mkdir()
    monkeypatch.setattr(anti_engine, "project", lambda _name: (workspace, artifacts))

    turn_calls: list[dict] = []
    scenario: dict[str, dict] = {}

    class _FakeWorker:
        def __init__(self, sid: str):
            self.session_id = sid

        def run_turn(self, *, run_id, prompt_text, model, effort, on_event, **kwargs):  # noqa: ARG002
            turn_calls.append({"sid": self.session_id, "run_id": run_id, "prompt": prompt_text, "model": model, "effort": effort})
            cfg = scenario[self.session_id]
            used = cfg.get("used_after_compact", cfg["used"]) if prompt_text == "/compact" else cfg["used"]
            on_event({"seq": 1, "type": "context.update", "used": used, "size": 1_048_576})
            return {
                "status": "success" if prompt_text == "/compact" else cfg.get("status", "success"),
                "conversation_id": f"conv-{self.session_id}",
                "answer": "compacted" if prompt_text == "/compact" else cfg.get("answer", "done"),
                "handoff_to_background": False if prompt_text == "/compact" else bool(cfg.get("handoff", False)),
                "usage": {},
            }

        def arm_watch_wakeup(self):
            return True

        def cancel_watch_mode(self):
            return None

    class _FakeRuntime:
        def get_worker(self, db_key, profile_id, sid, ws):  # noqa: ARG002
            return _FakeWorker(sid)

        def register_turn(self, db_path, run_id, worker):  # noqa: ARG002
            return None

        def unregister_turn(self, db_path, run_id):  # noqa: ARG002
            return None

        def submission(self):
            return nullcontext("default")

        def has_cached_commands(self, profile_id=None):  # noqa: ARG002
            return False

        def workers(self):
            return []

        def session_pending_approvals(self, db_key, sid):  # noqa: ARG002
            return []

    svc = AntiSessions(db=tmp_path / "anti_post.sqlite3", runtime=_FakeRuntime())

    def _seed_empty(sid: str):
        with svc.connect() as db, db:
            db.execute(
                """INSERT INTO sessions (id, project, workspace, title, conversation, updated_at, model, effort, mode, permission_mode, context_used, context_size)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, "demo", str(workspace), "Title", f"conv-{sid}", "2026-12-03T05:00:00+00:00", "gemini-4-neon-high", "high", "accept-edits", "auto-accept-edits", 100_000, 1_048_576),
            )

    def _wait_idle(sid: str, *, min_runs: int = 1, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with svc.connect() as db:
                rows = db.execute("SELECT operation, prompt, status, model, effort FROM runs WHERE session_id=? ORDER BY rowid ASC", (sid,)).fetchall()
            if len(rows) >= min_runs and all(r["status"] not in anti_engine.ACTIVE for r in rows):
                time.sleep(0.05)
                with svc.connect() as db:
                    rows2 = db.execute("SELECT operation, prompt, status, model, effort FROM runs WHERE session_id=? ORDER BY rowid ASC", (sid,)).fetchall()
                if len(rows2) == len(rows) and all(r["status"] not in anti_engine.ACTIVE for r in rows2):
                    return [dict(r) for r in rows2]
            time.sleep(0.02)
        raise AssertionError(f"Timed out waiting for session {sid} to settle")

    try:
        agy_profile.save_agy_acp_config(
            auto_compact_override="400K",
            compact_idle_model="gemini-4-hydrogen",
            compact_idle_auto=False,
        )

        # 1. Turn crosses 95% (385_000 >= 380_000) -> immediately fires post-turn /compact on SAME warm-cache model, then stops (even if still >= 380K)
        _seed_empty("s-post-hit")
        scenario["s-post-hit"] = {"used": 385_000, "used_after_compact": 390_000}
        svc.submit("s-post-hit", "op-post-1", "重型分析任务", "gemini-4-neon-high", "high")
        runs_hit = _wait_idle("s-post-hit", min_runs=2)
        assert len(runs_hit) == 2
        assert runs_hit[0]["operation"] == "op-post-1"
        assert runs_hit[1]["operation"].startswith("auto_compact_post_")
        assert runs_hit[1]["prompt"] == "/compact"
        assert runs_hit[1]["model"] == "gemini-4-neon-high"
        assert runs_hit[1]["effort"] == "high"
        assert runs_hit[1]["status"] == "success"

        # 2. Turn stays below 95% (379_999 < 380_000) -> no post-turn compact
        _seed_empty("s-post-below")
        scenario["s-post-below"] = {"used": 379_999}
        svc.submit("s-post-below", "op-post-2", "常规任务", "gemini-4-neon-high", "high")
        runs_below = _wait_idle("s-post-below", min_runs=1)
        assert len(runs_below) == 1

        # 3. Failed turn above 95% -> no post-turn compact
        _seed_empty("s-post-fail")
        scenario["s-post-fail"] = {"used": 420_000, "status": "cli_error"}
        svc.submit("s-post-fail", "op-post-3", "失败任务", "gemini-4-neon-high", "high")
        runs_fail = _wait_idle("s-post-fail", min_runs=1)
        assert len(runs_fail) == 1

        # 4. Background subagent handoff above 95% -> no post-turn compact
        _seed_empty("s-post-handoff")
        scenario["s-post-handoff"] = {"used": 420_000, "handoff": True}
        svc.submit("s-post-handoff", "op-post-4", "派生子代理", "gemini-4-neon-high", "high")
        runs_handoff = _wait_idle("s-post-handoff", min_runs=1)
        assert len(runs_handoff) == 1

        # 5. Manual /compact finishing still above 95% -> no recursive post-turn compact
        _seed_empty("s-post-manual-compact")
        scenario["s-post-manual-compact"] = {"used": 420_000, "used_after_compact": 420_000}
        svc.submit("s-post-manual-compact", "compact_manual_1", "/compact", "gemini-4-neon-high", "high")
        runs_manual = _wait_idle("s-post-manual-compact", min_runs=1)
        assert len(runs_manual) == 1

        # 6. Blank-answer success turn above 95% -> no post-turn compact (do not swallow interrupted turn)
        _seed_empty("s-post-blank")
        scenario["s-post-blank"] = {"used": 420_000, "answer": ""}
        svc.submit("s-post-blank", "op-post-6", "空回复任务", "gemini-4-neon-high", "high")
        runs_blank = _wait_idle("s-post-blank", min_runs=1)
        assert len(runs_blank) == 1

        # 7. Unread high-priority reply pending on disk above 95% -> no post-turn compact
        _seed_empty("s-post-pending-disk")
        scenario["s-post-pending-disk"] = {"used": 420_000, "answer": "partial"}
        monkeypatch.setattr(anti_engine.agy_protocol, "has_pending_reply_on_disk", lambda _app, cid: cid == "conv-s-post-pending-disk")
        svc.submit("s-post-pending-disk", "op-post-7", "有未读后台消息", "gemini-4-neon-high", "high")
        runs_pending = _wait_idle("s-post-pending-disk", min_runs=1)
        assert len(runs_pending) == 1
    finally:
        agy_profile._paths.reset_config_cache()
