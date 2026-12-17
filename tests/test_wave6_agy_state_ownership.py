"""Wave 6.2 verification: `AppServices.agy_sessions` ownership, instance isolation, and bounded LRU cache."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from server import _paths
from server.routes import anti
from server.services import agy_profile, anti_engine
from server.services.agy_state import AgyRunRegistry, AgySessionCache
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


def test_anti_sessions_instances_isolate_run_registry_and_session_cache(tmp_path: Path) -> None:
    svc_a = AntiSessions(db=tmp_path / "a.sqlite3", runtime=_StubRuntime())
    svc_b = AntiSessions(db=tmp_path / "b.sqlite3", runtime=_StubRuntime())

    assert svc_a.run_registry is not svc_b.run_registry
    assert svc_a.session_cache is not svc_b.session_cache

    key_a = (svc_a._db_key, "run-1")
    sess_key_a = (svc_a._db_key, "sid-1")
    svc_a._local_runs.add(key_a)
    svc_a._live_run_sids[key_a] = "sid-1"
    svc_a._session_contexts[sess_key_a] = (12_000, 200_000)
    svc_a._session_checklists[sess_key_a] = ([{"title": "step 1", "status": "in_progress"}], "step 1")
    svc_a._terminal_states[sess_key_a] = {"completed_run_id": "run-0", "outcome": "completed", "error": None}

    assert key_a not in svc_b._local_runs
    assert sess_key_a not in svc_b._session_contexts
    assert sess_key_a not in svc_b._session_checklists
    assert sess_key_a not in svc_b._terminal_states


def test_session_cache_enforces_lru_cap_while_protecting_active_runs(tmp_path: Path) -> None:
    svc = AntiSessions(db=tmp_path / "lru.sqlite3", runtime=_StubRuntime())
    svc._SESSION_CACHE_MAX = 3
    db_key = svc._db_key

    # Mark s1 as owning a live active run in RunRegistry -> MUST NOT be LRU-evicted.
    svc._local_runs.add((db_key, "run-live"))
    svc._live_run_sids[(db_key, "run-live")] = "s1"

    svc._session_contexts[(db_key, "s1")] = (100, 1000)
    svc._session_contexts[(db_key, "s2")] = (200, 1000)
    svc._session_contexts[(db_key, "s3")] = (300, 1000)

    # Touch s2 via .get() so s3 becomes the oldest non-protected entry.
    assert svc._session_contexts.get((db_key, "s2")) == (200, 1000)

    # Inserting s4 exceeds cap=3: s1 is protected (active run), s2 was promoted, so s3 is evicted!
    svc._session_contexts[(db_key, "s4")] = (400, 1000)
    assert set(svc._session_contexts.keys()) == {
        (db_key, "s1"),
        (db_key, "s2"),
        (db_key, "s4"),
    }

    # Once run-live finishes deterministically, s1 is eligible for normal LRU eviction.
    svc._local_runs.discard((db_key, "run-live"))
    svc._live_run_sids.pop((db_key, "run-live"), None)
    svc._session_contexts[(db_key, "s5")] = (500, 1000)
    assert (db_key, "s1") not in svc._session_contexts
    assert set(svc._session_contexts.keys()) == {
        (db_key, "s2"),
        (db_key, "s4"),
        (db_key, "s5"),
    }


def test_artifact_cache_enforces_per_instance_lru_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agy_profile, "workspace_app_data_dir", lambda: tmp_path / "app_data")
    svc = AntiSessions(db=tmp_path / "art.sqlite3", runtime=_StubRuntime())
    svc._ARTIFACT_CACHE_MAX = 2

    for idx in range(3):
        conv_id = f"11111111-1111-1111-1111-11111111111{idx}"
        bdir = tmp_path / "app_data" / "brain" / conv_id
        bdir.mkdir(parents=True)
        (bdir / "plan.md").write_text(f"# plan {idx}", encoding="utf-8")
        rows = svc._list_artifacts_for_conversation(conv_id)
        assert len(rows) == 1 and rows[0]["name"] == "plan.md"

    assert len(svc.session_cache.artifact_list_cache) == 2
    oldest_key = str(tmp_path / "app_data" / "brain" / "11111111-1111-1111-1111-111111111110")
    assert oldest_key not in svc.session_cache.artifact_list_cache

    svc._invalidate_artifact_cache("11111111-1111-1111-1111-111111111112")
    assert len(svc.session_cache.artifact_list_cache) == 1


def test_routes_share_app_services_agy_sessions_and_isolate_two_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    monkeypatch.setattr(
        anti_engine,
        "project",
        lambda name: (ws1 if name == "p1" else ws2, tmp_path / f"art_{name}"),
    )
    monkeypatch.setattr(anti.daemon, "submission", lambda *_a, **_kw: nullcontext("default"))

    admin_a = tmp_path / "admin_a"
    admin_a.mkdir()
    monkeypatch.setattr(_paths, "ADMIN_DATA", admin_a)

    app_a = FastAPI()
    app_a.state.services = AppServices()
    owned_a = app_a.state.services.get_or_create_agy_sessions(
        lambda: AntiSessions(db=admin_a / "anti_sessions.sqlite3", runtime=_StubRuntime())
    )
    app_a.include_router(anti.router)

    app_b = FastAPI()
    admin_b = tmp_path / "admin_b"
    admin_b.mkdir()
    app_b.state.services = AppServices()
    owned_b = app_b.state.services.get_or_create_agy_sessions(
        lambda: AntiSessions(db=admin_b / "anti_sessions.sqlite3", runtime=_StubRuntime())
    )
    app_b.include_router(anti.router)

    with TestClient(app_a) as client_a:
        created_a = client_a.post("/api/anti/sessions", json={"project": "p1", "title": "App A"}).json()
        listed_a = client_a.get("/api/anti/sessions").json()
        assert [s["id"] for s in listed_a] == [created_a["id"]]

    monkeypatch.setattr(_paths, "ADMIN_DATA", admin_b)
    with TestClient(app_b) as client_b:
        assert client_b.get("/api/anti/sessions").json() == []
        created_b = client_b.post("/api/anti/sessions", json={"project": "p2", "title": "App B"}).json()
        assert [s["id"] for s in client_b.get("/api/anti/sessions").json()] == [created_b["id"]]

    assert owned_a is not owned_b
    assert [s["id"] for s in owned_a.list()] == [created_a["id"]]
    assert [s["id"] for s in owned_b.list()] == [created_b["id"]]
