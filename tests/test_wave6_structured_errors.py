"""Wave 6.3 verification: progressive structured machine error codes for Agy (`AntiError` / `AgyProfileError`)."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from server.error_mapping import install_error_handlers
from server.routes import anti
from server.services import agy_profile, anti_engine
from server.services.agy_profile import (
    AGY_ERR_PROBE_TIMEOUT,
    AGY_ERR_PROFILE_UNAVAILABLE,
    AGY_ERR_QUOTA_EXHAUSTED,
    AGY_ERR_RATE_LIMITED,
    AGY_ERR_RUNTIME_NOT_READY,
    AGY_ERR_RUN_ACTIVE,
    AGY_ERR_SERVICE_BUSY,
    AGY_ERR_SESSION_NOT_FOUND,
    AgyProfileError,
)
from server.services.agy_slow_lane import AgySlowLaneBusyError
from server.services.anti_engine import AntiSessions
from server.services.app_services import AppServices


class _StubRuntime:
    def active_turn_approval(self, _db_key: str, _run_id: str):
        return None

    def recover(self) -> None:
        return None

    def session_connected(self, _db_key: str, _sid: str) -> bool:
        return False

    def session_pending_approvals(self, _db_key: str, _sid: str) -> list:
        return []

    def close_session(self, _db_key: str, _sid: str, **_kw) -> None:
        return None


def test_canonical_agy_error_codes_and_progressive_http_detail_compatibility() -> None:
    expected_codes = {
        "agy_quota_exhausted",
        "agy_rate_limited",
        "agy_profile_unavailable",
        "agy_runtime_not_ready",
        "agy_run_active",
        "agy_session_not_found",
        "agy_probe_timeout",
        "agy_service_busy",
    }
    actual_codes = {
        AGY_ERR_QUOTA_EXHAUSTED,
        AGY_ERR_RATE_LIMITED,
        AGY_ERR_PROFILE_UNAVAILABLE,
        AGY_ERR_RUNTIME_NOT_READY,
        AGY_ERR_RUN_ACTIVE,
        AGY_ERR_SESSION_NOT_FOUND,
        AGY_ERR_PROBE_TIMEOUT,
        AGY_ERR_SERVICE_BUSY,
    }
    assert actual_codes == expected_codes

    # Legacy un-coded AntiError keeps string `to_http_detail()` for progressive compatibility.
    legacy = AgyProfileError(422, "不支持的思考档位")
    assert legacy.code is None
    assert legacy.to_http_detail() == "不支持的思考档位"

    # Coded AntiError emits structured dict with optional retryable / retry_after / context.
    coded = AgyProfileError(
        429,
        "处于冷却期",
        code=AGY_ERR_RATE_LIMITED,
        retryable=True,
        retry_after=90,
        model_group="gemini-4",
    )
    assert coded.to_http_detail() == {
        "code": "agy_rate_limited",
        "detail": "处于冷却期",
        "retryable": True,
        "retry_after": 90,
        "model_group": "gemini-4",
    }

    # Subclass with class-level `code` preserves its machine code cleanly.
    busy = AgySlowLaneBusyError(active_workers=3, max_workers=3, queued_waiters=3, max_queue=3)
    assert busy.code == AGY_ERR_SERVICE_BUSY
    assert busy.to_http_detail()["code"] == "agy_service_busy"


def test_error_mapping_safety_net_renders_structured_and_legacy_agy_errors() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/coded")
    def _coded():
        raise AgyProfileError(
            503,
            "Agy ACP initialize 探测超时",
            code=AGY_ERR_PROBE_TIMEOUT,
            retryable=True,
        )

    @app.get("/not-ready")
    def _not_ready():
        raise AgyProfileError(
            503,
            "找不到官方 agy CLI，请先安装",
            code=AGY_ERR_RUNTIME_NOT_READY,
            retryable=False,
        )

    @app.get("/legacy")
    def _legacy():
        raise AgyProfileError(400, "纯文本兼容错误")

    with TestClient(app) as client:
        r_coded = client.get("/coded")
        assert r_coded.status_code == 503
        assert r_coded.json() == {
            "detail": {
                "code": "agy_probe_timeout",
                "detail": "Agy ACP initialize 探测超时",
                "retryable": True,
            }
        }

        r_nr = client.get("/not-ready")
        assert r_nr.status_code == 503
        assert r_nr.json()["detail"]["code"] == "agy_runtime_not_ready"
        assert r_nr.json()["detail"]["retryable"] is False

        r_leg = client.get("/legacy")
        assert r_leg.status_code == 400
        assert r_leg.json() == {"detail": "纯文本兼容错误"}


def test_anti_routes_emit_structured_codes_for_session_active_profile_and_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(anti_engine, "project", lambda _name: (ws, tmp_path / "artifacts"))
    monkeypatch.setattr(anti.daemon, "submission", lambda *_a, **_kw: nullcontext("default"))

    svc = AntiSessions(db=tmp_path / "anti.sqlite3", runtime=_StubRuntime())
    app = FastAPI()
    install_error_handlers(app)
    app.state.services = AppServices(agy_sessions=svc)
    app.include_router(anti.router)

    with TestClient(app) as client:
        # 1. Missing session -> 404 agy_session_not_found
        missing = client.get("/api/anti/sessions/no-such-session/runs")
        assert missing.status_code == 404
        assert missing.json()["detail"] == {
            "code": "agy_session_not_found",
            "detail": "Anti session not found",
        }

        # 2. Missing profile -> 404 agy_profile_unavailable
        bad_prof = client.get("/api/anti/models?profile_id=" + ("f" * 32))
        assert bad_prof.status_code == 404
        assert bad_prof.json()["detail"]["code"] == "agy_profile_unavailable"

        # 3. Active run conflict -> 409 agy_run_active
        created = client.post("/api/anti/sessions", json={"project": "proj", "title": "ErrTest"}).json()
        sid = created["id"]
        with svc.connect() as conn, conn:
            conn.execute(
                "INSERT INTO runs (id, session_id, operation, prompt, status, started_at) VALUES (?,?,?,?,?,?)",
                ("run-active-1", sid, "op-1", "hi", "running", "2026-12-16T00:00:00Z"),
            )
        del_conflict = client.delete(f"/api/anti/sessions/{sid}")
        assert del_conflict.status_code == 409
        assert del_conflict.json()["detail"]["code"] == "agy_run_active"

        with svc.connect() as conn, conn:
            conn.execute("UPDATE runs SET status='success' WHERE id='run-active-1'")

        # 4. Quota exhausted vs rate limited -> 429 agy_quota_exhausted / agy_rate_limited
        svc.ledger.record_run(
            "r-quota",
            anti_engine.DEFAULT_MODEL,
            "quota_exhausted",
            profile_id="default",
            cooldown_seconds=300,
        )
        q_blocked = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={"operation": "op-q", "prompt": "blocked by quota"},
        )
        assert q_blocked.status_code == 429
        qd = q_blocked.json()["detail"]
        assert qd["code"] == "agy_quota_exhausted"
        assert qd["retryable"] is True
        assert isinstance(qd["retry_after"], int) and qd["retry_after"] > 0
        assert "配额已耗尽" in qd["detail"]
