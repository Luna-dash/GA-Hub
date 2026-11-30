"""An incompatible GA must leave a usable shell without admitting runtime work."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server import _paths, main
from server.services import core_contract
from server.services.core_contract import ContractReport, CoreRuntimeUnavailable

pytestmark = pytest.mark.skipif(_paths.GA_ROOT is None, reason="requires configured GA_ROOT")


@pytest.mark.parametrize("failure", ["contract", "probe_crash", "route_import"])
def test_failed_core_keeps_diagnostics_and_rejects_work(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(main, "WEBUI_DIST", tmp_path / "no-dist")
    report = ContractReport(
        ga_root=str(_paths.GA_ROOT), core_commit="test", ok=failure == "route_import",
        errors=[] if failure == "route_import" else ["bridge runtime unavailable"],
    )
    probe = mock.Mock(return_value=report)
    if failure == "probe_crash":
        probe.side_effect = RuntimeError("probe crashed")
    if failure == "route_import":
        monkeypatch.setattr(main, "_normal_routers", mock.Mock(side_effect=ImportError("missing bridge")))
    monkeypatch.setattr(core_contract, "probe_core_contract", probe)
    monkeypatch.setattr("server.services.child_job.sweep_registry", lambda: [])
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path / "admin")

    with (
        mock.patch("server.services.agent_service.AgentService.instance") as agent,
        mock.patch("server.services.conductor_service.ConductorService.instance") as conductor,
        mock.patch("server.routes.tokens.initialize_usage_tracking") as usage,
    ):
        app = main.create_app()
        lifecycle = app.state.session_lifecycle
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert client.get("/").status_code == 200
            assert client.get("/api/setup/status").json()["configured"] is True
            assert client.get("/api/status").status_code == 200
            assert client.get("/api/tasks/schedules").json() == {"schedules": []}
            assert client.get("/api/health").json()["status"] == "unavailable"
            health = client.get("/api/health/core-contract").json()
            assert health["ok"] is False
            assert health["errors"]
            assert client.post("/api/setup/validate", json={"ga_root": str(tmp_path)}).status_code == 200

            with mock.patch.object(_paths, "set_ga_root", return_value=_paths.GA_ROOT) as save:
                assert client.post("/api/setup/save", json={"ga_root": str(_paths.GA_ROOT)}).status_code == 200
                save.assert_called_once()

            for path, payload in (
                ("/api/sessions", {"title": "must not be created"}),
                ("/api/sessions/test/runs", {"text": "must not run"}),
                ("/api/agent/new", {}),
                ("/api/conductor/start", {}),
            ):
                response = client.post(path, json=payload, headers={"Origin": "http://localhost:5173"})
                assert response.status_code == 503
                assert response.json()["detail"]["code"] == "core_contract_failed"
                assert response.headers["access-control-allow-origin"] == "http://localhost:5173"

            with client.websocket_connect("/ws/sessions/test") as socket:
                with pytest.raises(WebSocketDisconnect) as refused:
                    socket.receive_json()
                assert refused.value.code == 1013
            with pytest.raises(WebSocketDisconnect) as forbidden:
                with client.websocket_connect("/ws/sessions/test", headers={"Origin": "https://evil.example"}):
                    pass
            assert forbidden.value.code == 1008
            with client.websocket_connect("/ws/events?cursor=1") as socket:
                assert socket.receive_json()["type"] == "replay_done"

            # Background producers use the same gate before metadata writes.
            with mock.patch.object(lifecycle.store, "ensure") as ensure:
                with pytest.raises(CoreRuntimeUnavailable):
                    lifecycle.system_channels().channel("autonomous").submit("blocked", source="autonomous")
                ensure.assert_not_called()
            with pytest.raises(CoreRuntimeUnavailable):
                lifecycle.runtime_factory()
            assert lifecycle.peek_coordinator() is None
            assert lifecycle.runtime_states() == ()

        for factory in (agent, conductor, usage):
            factory.assert_not_called()


def _fresh_python(source: str, tmp_path: Path) -> None:
    env = {**os.environ, "GA_ROOT": str(_paths.GA_ROOT),
           "GA_ADMIN_DATA": str(tmp_path / "admin"), "PYTHONDONTWRITEBYTECODE": "1"}
    run = subprocess.run(
        [sys.executable, "-c", source], cwd=Path(__file__).resolve().parents[1],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_missing_bridge_still_boots_in_a_fresh_process(tmp_path):
    _fresh_python('''
import importlib.abc
import sys
class MissingRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "frontends.gahub.bridge.runtime":
            raise ModuleNotFoundError("runtime bridge deliberately unavailable")
sys.meta_path.insert(0, MissingRuntime())
from server.main import app
from fastapi.testclient import TestClient
assert app.state.route_load_error
with TestClient(app, base_url="http://127.0.0.1") as client:
    assert client.get("/api/setup/status").status_code == 200
    report = client.get("/api/health/core-contract").json()
    assert report["ok"] is False, report
    assert any("runtime" in error for error in report["errors"]), report
    assert client.post("/api/sessions", json={}).status_code == 503
    assert client.get("/api/tasks/schedules").json() == {"schedules": []}
    import json
    import time
    from server import _paths
    script = _paths.ADMIN_DATA / "check_action.py"
    script.write_text("import sys, time; time.sleep(1); print(sys.argv[1])", encoding="utf-8")
    (_paths.ADMIN_DATA / "task_actions.json").write_text(json.dumps({
        "check": {"label": "Check", "executable": sys.executable, "cwd": str(script.parent),
                  "argv": [str(script), "{value}"], "parameters": {"value": {"kind": "integer"}}}
    }), encoding="utf-8")
    actions = client.get("/api/tasks/actions").json()["actions"]
    assert actions[0]["id"] == "check" and "executable" not in actions[0]
    api = "/api/tasks/schedules"
    spec = {"kind": "action", "action_id": "check", "args": {"value": "42"}}
    payload = {"name": "check", "enabled": False, "execution": spec}
    bad = {**payload, "execution": {**spec, "args": {"value": "not an integer"}}}
    assert client.post(api, json=bad).status_code == 422
    assert client.post(api, json={"name": "blank", "prompt": "  "}).status_code == 422
    assert client.post(api, json={**payload, "type": "interval", "interval_minutes": 0}).status_code == 422
    schedule = client.post(api, json=payload)
    assert schedule.status_code == 200, schedule.text
    trigger = f"{api}/{schedule.json()['id']}/trigger"
    fired = client.post(trigger)
    assert fired.status_code == 200, fired.text
    assert fired.json()["stream_id"] is None
    run_id = fired.json()["run_id"]
    assert client.post(trigger).status_code == 409
    for _ in range(80):
        row = next(row for row in client.get("/api/tasks/runs").json()["runs"] if row["id"] == run_id)
        if row["status"] != "running":
            break
        time.sleep(0.1)
    assert (row["execution_kind"], row["status"], row["exit_code"]) == ("action", "done", 0), row
    assert client.get(f"/api/tasks/runs/{run_id}/result").json()["result_text"].strip() == "42"
    agent = client.post(api, json={"name": "agent", "prompt": "must not run", "enabled": False})
    assert agent.status_code == 200, agent.text
    assert client.post(f"{api}/{agent.json()['id']}/trigger").status_code == 503
    registry = _paths.ADMIN_DATA / "task_actions.json"
    registry.write_text("{}", encoding="utf-8")
    assert client.post(trigger).status_code == 409
    rows = client.get("/api/tasks/runs").json()["runs"]
    assert any(row["task_id"] == agent.json()["id"] and row["status"] == "error"
               and row["note"] == "core_unavailable" for row in rows), rows
    assert any(row["task_id"] == schedule.json()["id"] and row["status"] == "error"
               and row["note"] == "action is not registered" for row in rows), rows
    assert app.state.services.agent is None
    assert app.state.session_lifecycle.peek_coordinator() is None
''', tmp_path)


def test_importing_app_does_not_patch_tools_or_initialize_ledger(tmp_path):
    _fresh_python('''
from unittest import mock
from server import _paths
import ga
from frontends.gahub.bridge import usage
from server.services import ga_subprocess_patch
original_scan, original_execute = ga.web_scan, ga.web_execute_js
with mock.patch.object(ga_subprocess_patch, "_patch_ga_subprocess") as patch, \\
     mock.patch.object(usage, "initialize_usage_tracking") as initialize:
    from server.main import app
    assert app.state.route_load_error is None, app.state.route_load_error
    patch.assert_not_called()
    initialize.assert_not_called()
    assert ga.web_scan is original_scan
    assert ga.web_execute_js is original_execute
''', tmp_path)
