"""Tests for the generated backend API contract."""
from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

import pytest

from server.main import app


ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = ROOT / "docs" / "api" / "openapi.json"


class GeneratedApiContractTests(unittest.TestCase):
    @pytest.mark.requires_ga
    def test_checked_in_openapi_matches_running_app(self) -> None:
        """Fail when routes or schemas change without regenerating the artifact."""
        from server import _paths

        if _paths.GA_ROOT is None:
            self.skipTest("normal-mode OpenAPI contract requires configured GA_ROOT")
        with OPENAPI_PATH.open(encoding="utf-8") as handle:
            checked_in = json.load(handle)

        self.assertEqual(app.openapi(), checked_in)

    def test_model_fingerprint_endpoints_are_removed(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        self.assertFalse(any("model-fingerprint" in path for path in app.openapi()["paths"]))
        self.assertFalse(any("model-fingerprint" in route.path for route in app.routes))
        # Keep FastAPI's request context, without production middleware/lifespan.
        routing_app = FastAPI()
        routing_app.router.routes = list(app.router.routes)
        client = TestClient(routing_app)
        try:
            response = client.post(
                "/api/sessions/removed-feature/model-fingerprint",
                json={"confirm_paid_sampling": True},
            )
            # Without the optional GET-only SPA route, an unmatched POST is 404.
            # With it, Starlette treats the path as a method mismatch (405).
            has_spa_fallback = any(route.path == "/{path:path}" for route in routing_app.routes)
            self.assertEqual(response.status_code, 405 if has_spa_fallback else 404)
            response = client.get("/api/sessions/removed-feature/model-fingerprint/old-job")
            self.assertEqual(response.status_code, 404)
        finally:
            client.close()

    def test_conductor_and_goalhive_endpoints_are_removed(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        self.assertFalse(any("/conductor" in path for path in app.openapi()["paths"]))
        self.assertFalse(any("/conductor" in route.path for route in app.routes))
        self.assertFalse(any("goalhive" in route.path for route in app.routes))
        routing_app = FastAPI()
        routing_app.router.routes = list(app.router.routes)
        client = TestClient(routing_app)
        try:
            has_spa_fallback = any(route.path == "/{path:path}" for route in routing_app.routes)
            response = client.post("/api/conductor/start", json={})
            self.assertEqual(response.status_code, 405 if has_spa_fallback else 404)
            response = client.get("/api/conductor/status")
            self.assertEqual(response.status_code, 404)
        finally:
            client.close()

    def test_batch1_removed_legacy_endpoints_are_absent(self) -> None:
        paths = set(app.openapi()["paths"])
        route_paths = {getattr(route, "path", "") for route in app.routes}
        removed_paths = (
            "/api/im/status",
            "/api/logs/backend",
            "/api/logs/agent",
            "/api/agent/status",
            "/api/agent/title",
            "/api/agent/abort",
            "/api/agent/new",
            "/api/agent/btw",
            "/api/agent/history",
            "/api/agent/sessions",
            "/api/agent/sessions/{idx}/restore",
            "/api/archive/zips",
            "/api/archive/zips/{name}/entries",
            "/api/archive/zips/{name}/read",
            "/api/memory/skills/search",
            "/api/events/recent",
            "/api/updates/proxy",
            "/api/updates/release/prepare",
            "/api/system/processes",
            "/nova",
            "/nova/pair/start",
            "/nova/pair/finish",
            "/nova/unpair",
        )
        for path in removed_paths:
            self.assertNotIn(path, paths, path)
            self.assertNotIn(path, route_paths, path)

    def test_batch2_removed_autonomous_endpoints_are_absent(self) -> None:
        paths = set(app.openapi()["paths"])
        route_paths = {getattr(route, "path", "") for route in app.routes}
        removed_paths = (
            "/api/autonomous/schedules",
            "/api/autonomous/schedules/{sid}",
            "/api/autonomous/schedules/{sid}/trigger",
            "/api/autonomous/runs",
            "/api/autonomous/reports",
            "/api/autonomous/reports/{name}",
        )
        for path in removed_paths:
            self.assertNotIn(path, paths, path)
            self.assertNotIn(path, route_paths, path)

    def test_generated_typescript_contract_is_fresh(self) -> None:
        """schema.d.ts must match docs/api/openapi.json (webui checker)."""
        webui = ROOT / "webui"
        npm = shutil.which("npm")
        if npm is None or not (webui / "node_modules" / "openapi-typescript").exists():
            self.skipTest("webui toolchain not installed")
        run = subprocess.run(
            [npm, "run", "api:check"],
            cwd=webui,
            capture_output=True,
            text=True,
            shell=os.name == "nt",
            encoding="utf-8",
            errors="replace",
        )
        detail = "api contract stale:" + chr(10) + run.stdout + run.stderr
        self.assertEqual(run.returncode, 0, detail)

    def test_exporter_refuses_setup_mode_document(self) -> None:
        script = runpy.run_path(str(ROOT / "scripts" / "export_openapi.py"))
        script["main"].__globals__["app"] = SimpleNamespace(
            openapi=lambda: {"info": {"title": "GA Hub API (setup mode)"}}
        )

        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "openapi.json"
            argv = ["export_openapi.py", "--output", str(output)]
            with mock.patch.object(sys, "argv", argv):
                with self.assertRaises(SystemExit) as refusal:
                    script["main"]()

        self.assertIn("Refusing to export setup-mode OpenAPI", str(refusal.exception))

    def test_exporter_preserves_artifact_when_runtime_routes_failed(self) -> None:
        script = runpy.run_path(str(ROOT / "scripts" / "export_openapi.py"))
        script["main"].__globals__["app"] = SimpleNamespace(
            openapi=lambda: {"info": {"title": "GA Hub API"}},
            state=SimpleNamespace(route_load_error="missing runtime bridge"),
        )
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "openapi.json"
            output.write_text("existing complete contract", encoding="utf-8")
            with mock.patch.object(sys, "argv", ["export_openapi.py", "--output", str(output)]):
                with self.assertRaisesRegex(SystemExit, "Refusing to export incomplete OpenAPI"):
                    script["main"]()
            self.assertEqual(output.read_text(encoding="utf-8"), "existing complete contract")


if __name__ == "__main__":
    unittest.main()
