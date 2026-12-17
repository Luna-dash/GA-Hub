"""Public contract tests for lightweight GA-Hub session metadata.

The sidecar deliberately contains no chat messages: GA's raw archives and live
GeneraticAgent runtimes remain the only conversation truth sources.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.error_mapping import install_error_handlers


def _client(tmp_path: Path, monkeypatch) -> TestClient:
    from server.routes import sessions
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    from server.services.ui_preferences_store import UiPreferencesStore
    monkeypatch.setattr(sessions, "_project_names", UiPreferencesStore(tmp_path / "project_names.json"))
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    # Binding the session domain to the app is the composition root's job; a
    # bare test app does the same thing with a throwaway store instead of
    # monkeypatching a route module global.
    app.state.session_lifecycle = SessionLifecycle(store=SessionMetadataStore(tmp_path))
    return TestClient(app)


def _store_of(client: TestClient):
    """The store owned by the session domain bound to this test app."""
    return client.app.state.session_lifecycle.store


def test_session_list_hides_system_channels_unless_asked(tmp_path: Path, monkeypatch) -> None:
    from server.routes import sessions
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    store = SessionMetadataStore(tmp_path)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    app.state.session_lifecycle = SessionLifecycle(store=store)
    with TestClient(app) as client:
        visible = client.post("/api/sessions", json={"title": "用户会话"}).json()
        assert visible["kind"] == "user"
        # The rows SystemChannels.ensure() materializes for background producers.
        store.ensure("system-scheduled_task", title="定时任务", kind="system")

        default_list = client.get("/api/sessions").json()
        assert [row["id"] for row in default_list["items"]] == [visible["id"]]
        assert default_list["total"] == 1

        everything = client.get("/api/sessions?include_system=true").json()
        assert {row["id"] for row in everything["items"]} == {
            visible["id"],
            "system-scheduled_task",
        }
        assert everything["total"] == 2
        system_rows = [
            row for row in everything["items"] if row["kind"] == "system"
        ]
        assert {row["title"] for row in system_rows} == {"定时任务"}


def test_session_metadata_crud_is_message_free(tmp_path: Path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/api/sessions",
            json={"title": "Research", "llm_key": "native_oai_config"},
        )
        assert created.status_code == 201
        item = created.json()
        assert item["title"] == "Research"
        assert item["llm_key"] == "native_oai_config"
        assert item["status"] == "idle"
        assert "messages" not in item

        messages = client.get(f"/api/sessions/{item['id']}/messages")
        assert messages.status_code == 200
        assert messages.json() == {
            "session_id": item["id"],
            "archive_bound": False,
            "revision": None,
            "items": [],
            "total": 0,
            "has_more": False,
            "next_before": None,
        }

        listed = client.get("/api/sessions").json()
        assert listed["total"] == 1
        assert listed["items"] == [item]

        changed = client.patch(
            f"/api/sessions/{item['id']}", json={"title": "Renamed"}
        )
        assert changed.status_code == 200
        assert changed.json()["title"] == "Renamed"
        assert changed.json()["updated_at"] >= item["updated_at"]

        model = client.put(
            f"/api/sessions/{item['id']}/model", json={"llm_key": "native_oai_backup_config"}
        )
        assert model.status_code == 200
        assert model.json()["llm_key"] == "native_oai_backup_config"
        assert client.get(f"/api/sessions/{item['id']}").json()["llm_key"] == "native_oai_backup_config"
        assert client.put(
            f"/api/sessions/{item['id']}/model", json={"llm_index": -1}
        ).status_code == 422

        assert client.delete(f"/api/sessions/{item['id']}").status_code == 204
        assert client.get(f"/api/sessions/{item['id']}").status_code == 404

    persisted = json.loads((tmp_path / "sessions.json").read_text("utf-8"))
    encoded = json.dumps(persisted)
    assert "messages" not in encoded
    assert persisted == {"schema_version": 2, "sessions": []}


def test_bound_missing_archive_is_structured_error_without_path_leak(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.WARNING, logger="server.routes.sessions")
    from server.routes import sessions

    missing = tmp_path / "private" / "missing-model-responses.txt"
    with _client(tmp_path, monkeypatch) as client:
        created = client.post("/api/sessions", json={"title": "Missing"}).json()
        _store_of(client).bind_archive(created["id"], missing)

        response = client.get(f"/api/sessions/{created['id']}/messages")
        assert response.status_code == 409
        body = response.json()
        assert body["detail"]["code"] == "history_unavailable"
        assert str(missing) not in response.text

    assert f"session_id={created['id']}" in caplog.text
    assert "code=history_unavailable" in caplog.text
    assert str(missing) not in caplog.text


@pytest.mark.requires_ga
@pytest.mark.parametrize("params,warm_index", [({}, False), ({"limit": 2}, False), ({"turns": 1}, False), ({"limit": 2}, True), ({"turns": 1}, True)])
@pytest.mark.parametrize("error_type", [ValueError, TypeError, OSError, UnicodeError])
def test_bound_archive_parser_failure_is_stable_error(
    tmp_path: Path, monkeypatch, caplog, params, warm_index, error_type
) -> None:
    from server.routes import sessions
    from server.services import archive_messages as archives

    archive = tmp_path / "bound.txt"
    archive.write_text(
        '=== Prompt === 2026-08-05 09:10:11\n'
        '{"content":[{"type":"text","text":"hello archive"}]}\n'
        '=== Response === 2026-08-05 09:10:12\n'
        "[{'type': 'text', 'text': 'hello from GA'}]\n",
        encoding="utf-8",
    )
    if warm_index:
        archives._archive_index(archive.resolve())
    parser = mock.Mock(side_effect=error_type("sensitive parser detail"))
    with _client(tmp_path, monkeypatch) as client:
        monkeypatch.setattr(archives._archive_bridge(), "project_archive_text", parser)
        created = client.post("/api/sessions", json={"title": "Broken"}).json()
        _store_of(client).bind_archive(created["id"], archive)
        response = client.get(f"/api/sessions/{created['id']}/messages", params=params)
        parser.assert_called_once()
        assert response.status_code == 409
        assert response.json() == {"detail": {
            "code": "history_unavailable",
            "detail": "历史消息暂时不可用，请稍后重试。",
        }}
        assert "sensitive parser detail" not in response.text + caplog.text
        assert str(archive) not in response.text + caplog.text


@pytest.mark.requires_ga
def test_bound_archive_projects_ga_messages_without_copying_body(
    tmp_path: Path, monkeypatch
) -> None:
    from server.routes import sessions

    archive = tmp_path / "model_responses_fixture.txt"
    archive_body = (
        '=== Prompt === 2026-08-05 09:10:11\n'
        '{"content":[{"type":"text","text":"hello archive"}]}\n'
        '=== Response === 2026-08-05 09:10:12\n'
        "[{'type': 'text', 'text': 'hello from GA'}]\n"
    )
    archive.write_text(archive_body, encoding="utf-8")

    with _client(tmp_path, monkeypatch) as client:
        created = client.post("/api/sessions", json={"title": "Bound"}).json()
        _store_of(client).bind_archive(created["id"], archive)

        response = client.get(f"/api/sessions/{created['id']}/messages")
        assert response.status_code == 200
        body = response.json()
        assert body["session_id"] == created["id"]
        assert body["archive_bound"] is True
        assert body["revision"] == hashlib.sha256(archive.read_bytes()).hexdigest()
        assert [(item["role"], item["ordinal"]) for item in body["items"]] == [
            ("user", 0),
            ("assistant", 1),
        ]
        assert body["items"][0]["content"] == "hello archive"
        assert "hello from GA" in body["items"][1]["content"]
        assert [item["timestamp"] for item in body["items"]] == [
            "2026-08-05T09:10:11",
            "2026-08-05T09:10:12",
        ]
        assert len({item["id"] for item in body["items"]}) == 2
        assert body["total"] == 2
        assert body["has_more"] is False
        assert body["next_before"] is None

    sidecar = (tmp_path / "sessions.json").read_text("utf-8")
    assert "hello archive" not in sidecar
    assert "hello from GA" not in sidecar


@pytest.mark.requires_ga
def test_legacy_archive_without_header_times_projects_null_timestamps(tmp_path: Path) -> None:
    from server.services.archive_messages import read_archive_messages

    archive = tmp_path / "legacy_archive.txt"
    archive.write_text(
        '=== Prompt ===\n'
        '{"content":[{"type":"text","text":"legacy question"}]}\n'
        '=== Response ===\n'
        "[{'type': 'text', 'text': 'legacy answer'}]\n",
        encoding="utf-8",
    )

    items = read_archive_messages(archive)["items"]
    assert [item["role"] for item in items] == ["user", "assistant"]
    assert [item["timestamp"] for item in items] == [None, None]


@pytest.mark.requires_ga
def test_archive_messages_support_bounded_backwards_paging(
    tmp_path: Path, monkeypatch
) -> None:
    from server.routes import sessions

    archive = tmp_path / "paged_archive.txt"
    archive.write_text(
        "".join(
            f'=== Prompt === 2026-08-05 09:10:1{index}\n'
            f'{{"content":[{{"type":"text","text":"question {index}"}}]}}\n'
            f'=== Response === 2026-08-05 09:10:2{index}\n'
            f"[{{'type': 'text', 'text': 'answer {index}'}}]\n"
            for index in range(3)
        ),
        encoding="utf-8",
    )

    with _client(tmp_path, monkeypatch) as client:
        created = client.post("/api/sessions", json={"title": "Paged"}).json()
        _store_of(client).bind_archive(created["id"], archive)

        newest = client.get(
            f"/api/sessions/{created['id']}/messages",
            params={"limit": 2, "max_chars": 10_000},
        ).json()
        assert newest["total"] == 6
        assert [item["ordinal"] for item in newest["items"]] == [4, 5]
        assert newest["has_more"] is True
        assert newest["next_before"] == 4

        older = client.get(
            f"/api/sessions/{created['id']}/messages",
            params={"before": newest["next_before"], "limit": 2, "max_chars": 10_000},
        ).json()
        assert [item["ordinal"] for item in older["items"]] == [2, 3]
        assert older["has_more"] is True
        assert older["next_before"] == 2

        desktop = client.get(
            f"/api/sessions/{created['id']}/messages",
            params={"view": "desktop", "before": newest["next_before"], "limit": 2},
        )
        assert desktop.status_code == 200
        assert desktop.json() == older


def test_cancel_scheduled_chat_maps_service_exceptions(tmp_path, monkeypatch) -> None:
    """The service signals by exception; the route must translate, not 500."""
    from server.routes import sessions
    from server.services.session_lifecycle import SessionLifecycle

    class _CancelRaising:
        def cancel(self, session_id, task_id):
            if task_id == "missing":
                raise KeyError(task_id)
            raise ValueError("only pending scheduled chats can be cancelled")

    monkeypatch.setattr(SessionLifecycle, "scheduled_chats", lambda _self: _CancelRaising())

    client = _client(tmp_path, monkeypatch)
    sid = _store_of(client).create(title="Has tasks", llm_key="native_oai_config")["id"]
    gone = client.delete(f"/api/sessions/{sid}/scheduled-chats/missing")
    assert gone.status_code == 404
    assert gone.json()["detail"]["code"] == "scheduled_chat_not_found"
    stuck = client.delete(f"/api/sessions/{sid}/scheduled-chats/sent")
    assert stuck.status_code == 409
    assert stuck.json()["detail"]["code"] == "not_cancellable"


def test_scheduled_dispatch_matches_coordinator_submit_contract(
    tmp_path: Path, monkeypatch
) -> None:
    from server.routes import sessions
    from server.services.scheduled_chat_service import ScheduledChat
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    store = SessionMetadataStore(tmp_path)
    row = store.create(title="Scheduled", llm_key="native_oai_config")
    calls = []

    class StrictCoordinator:
        def submit(self, text, *, session_id, source, images, llm_key):
            calls.append({
                "text": text,
                "session_id": session_id,
                "source": source,
                "images": images,
                "llm_key": llm_key,
            })

    domain = SessionLifecycle(store=store)
    domain.attach_coordinator(StrictCoordinator())
    domain._dispatch_scheduled_chat(ScheduledChat(
        id="task-1",
        session_id=row["id"],
        text="run later",
        images=["image.png"],
        scheduled_for=2.0,
        created_at=1.0,
    ))

    assert calls == [{
        "text": "run later",
        "session_id": row["id"],
        "source": "scheduled",
        "images": ["image.png"],
        "llm_key": "native_oai_config",
    }]


def test_project_registry_create_and_session_binding_api(tmp_path: Path, monkeypatch) -> None:
    from server.routes import sessions
    workspace_bridge = sessions.workspace_bridge
    from server.services import session_lifecycle as lifecycle_module
    from server.services.session_coordinator import SessionCoordinator
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    projects = [{
        "name": "alpha-1234",
        "path": "D:/work/alpha",
        "last_used": 42,
        "mem_lines": 3,
        "dangling": False,
    }]
    monkeypatch.setattr(workspace_bridge, "list_workspaces", lambda: projects)
    monkeypatch.setattr(
        workspace_bridge,
        "get_workspace",
        lambda name, path=None: next(
            (
                item for item in projects
                if item["name"] == name and (path is None or item["path"] == path)
            ),
            None,
        ),
    )
    monkeypatch.setattr(workspace_bridge, "prepare_workspace", lambda path: {
        "ok": True,
        "name": "beta-5678",
        "target": path,
        "link": "D:/study/GA/temp/beta-5678",
        "mem_text": "",
        "warning": "",
        "error": "",
    })

    class Agent:
        pass

    class Handle:
        stream_id = "stream-project"

        def __init__(self) -> None:
            self.completed = threading.Event()

        @property
        def finished(self) -> bool:
            return self.completed.is_set()

    class Runtime:
        def __init__(self) -> None:
            self.agent = Agent()
            self.handle = Handle()
            self.submissions = []

        def submit(self, text, **kwargs):
            self.submissions.append({
                "text": text,
                "project_name": getattr(self.agent, "_ga_project_mode_name", None),
                **kwargs,
            })
            return self.handle

    runtime = Runtime()
    completion_observed = threading.Event()
    store = SessionMetadataStore(tmp_path)
    row = store.create(title="Project session")
    coordinator = SessionCoordinator(
        lambda _session_id: runtime,
        poll_interval=0.001,
        on_state_change=lambda state: (
            completion_observed.set() if state.completed_run_id else None
        ),
    )
    coordinator.configure_if_idle(row["id"], lambda _runtime: None)
    coordinator._runtimes[row["id"]] = runtime
    monkeypatch.setattr(lifecycle_module.LlmPreferenceStore, "get_key", lambda _self: None)

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    domain = SessionLifecycle(store=store)
    domain.attach_coordinator(coordinator)
    app.state.session_lifecycle = domain
    with TestClient(app) as client:
        listed = client.get("/api/projects")
        assert listed.status_code == 200
        assert listed.json() == {"total": 1, "items": projects}

        removed = []
        monkeypatch.setattr(
            workspace_bridge,
            "remove_workspace",
            lambda name: (
                removed.append(name)
                or {
                    "ok": True,
                    "name": name,
                    "link_removed": True,
                    "source_preserved": True,
                }
            ),
        )
        store.update(row["id"], {
            "project_name": "alpha-1234",
            "project_path": "D:/work/alpha",
        })
        still_bound = client.delete("/api/projects/alpha-1234")
        assert still_bound.status_code == 409
        assert still_bound.json()["detail"]["code"] == "project_still_bound"
        assert still_bound.json()["detail"]["session_ids"] == [row["id"]]
        assert removed == []

        store.update(row["id"], {"project_name": None, "project_path": None})
        deleted = client.delete("/api/projects/alpha-1234")
        assert deleted.status_code == 204
        assert removed == ["alpha-1234"]
        missing = client.delete("/api/projects/missing")
        assert missing.status_code == 404
        assert removed == ["alpha-1234"]

        created = client.post("/api/projects", json={"path": "D:/work/beta"})
        assert created.status_code == 201
        assert created.json() == {
            "name": "beta-5678",
            "path": "D:/work/beta",
            "memory_path": "",
            "dangling": False,
        }

        bound = client.put(
            f"/api/sessions/{row['id']}/project",
            json={"name": "alpha-1234", "path": "D:/work/alpha"},
        )
        assert bound.status_code == 200
        assert bound.json()["project_name"] == "alpha-1234"
        assert bound.json()["project_path"] == "D:/work/alpha"
        assert runtime.agent._ga_project_mode_name == "alpha-1234"

        submitted = client.post(
            f"/api/sessions/{row['id']}/runs",
            json={"text": "hello project", "source": "webui", "images": []},
        )
        assert submitted.status_code == 202
        submitted_payload = submitted.json()
        assert submitted_payload["status"] == "running"
        assert len(runtime.submissions) == 1
        submission = runtime.submissions[0]
        assert submission == {
            "text": "hello project",
            "project_name": "alpha-1234",
            "source": "webui",
            "images": [],
            "llm_index": None,
            "llm_key": None,
            "session_id": row["id"],
            "run_id": submitted_payload["run_id"],
        }
        runtime.handle.completed.set()
        assert completion_observed.wait(1.0)

        unbound = client.delete(f"/api/sessions/{row['id']}/project")
        assert unbound.status_code == 200
        assert unbound.json()["project_name"] is None
        assert unbound.json()["project_path"] is None
        assert not hasattr(runtime.agent, "_ga_project_mode_name")


def test_project_binding_rejects_unknown_or_running_session(tmp_path: Path, monkeypatch) -> None:
    from server.routes import sessions
    workspace_bridge = sessions.workspace_bridge
    from server.services.session_coordinator import SessionCoordinator
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    project = {
        "name": "alpha-1234", "path": "D:/work/alpha", "last_used": 1,
        "mem_lines": 0, "dangling": False,
    }
    monkeypatch.setattr(
        workspace_bridge,
        "get_workspace",
        lambda name, path=None: project
        if name == project["name"] and (path is None or path == project["path"])
        else None,
    )
    store = SessionMetadataStore(tmp_path)
    row = store.create(title="Busy")
    coordinator = SessionCoordinator(lambda _session_id: None)
    coordinator._active_by_session[row["id"]] = type("Active", (), {
        "session_id": row["id"], "run_id": "run-1", "stream_id": "stream-1",
    })()
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    domain = SessionLifecycle(store=store)
    domain.attach_coordinator(coordinator)
    app.state.session_lifecycle = domain
    with TestClient(app) as client:
        unknown_project = client.put(
            f"/api/sessions/{row['id']}/project",
            json={"name": "missing", "path": "D:/missing"},
        )
        assert unknown_project.status_code == 404

        busy = client.put(
            f"/api/sessions/{row['id']}/project",
            json={"name": "alpha-1234", "path": "D:/work/alpha"},
        )
        assert busy.status_code == 409
        assert busy.json()["detail"]["code"] == "session_active"


def test_project_delete_reports_mapping_removal_failure(tmp_path: Path, monkeypatch) -> None:
    from server.routes import sessions
    workspace_bridge = sessions.workspace_bridge

    monkeypatch.setattr(workspace_bridge, "get_workspace", lambda name: {
        "name": name,
        "path": "D:/work/alpha",
        "dangling": False,
    })
    monkeypatch.setattr(workspace_bridge, "remove_workspace", lambda name: {
        "ok": False,
        "name": name,
        "link_removed": False,
        "source_preserved": True,
        "error": "无法移除项目目录映射",
    })

    with _client(tmp_path, monkeypatch) as client:
        response = client.delete("/api/projects/alpha-1234")

    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "project_remove_failed",
        "detail": "无法移除项目目录映射",
    }


def test_unknown_session_update_and_delete_return_404(tmp_path: Path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        assert client.patch("/api/sessions/missing", json={"title": "x"}).status_code == 404
        assert client.delete("/api/sessions/missing").status_code == 404


@pytest.mark.requires_ga
def test_sessions_router_is_wired_in_normal_mode(tmp_path: Path, monkeypatch) -> None:
    """Inspect the real app route table without starting GA background services."""
    from server import _paths
    from server.main import create_app

    monkeypatch.setattr(_paths, "GA_ROOT", tmp_path)
    paths = {route.path for route in create_app().routes}
    assert "/api/sessions" in paths
    assert "/api/sessions/{session_id}" in paths


def test_session_runtime_stop_releases_only_a_fully_stopped_coordinator(monkeypatch) -> None:
    from server.services.session_lifecycle import SessionLifecycle

    coordinator = mock.Mock()
    coordinator.shutdown.side_effect = [False, True]
    domain = SessionLifecycle(store=mock.Mock())
    domain.attach_coordinator(coordinator)

    assert domain.stop_runtimes(timeout=0.25) is False
    # A missed deadline keeps the coordinator and leaves admission closed, so
    # the gated accessors keep refusing until a later lifespan reopens them.
    assert domain.admission_open is False
    assert domain.stop_runtimes(timeout=0.5) is True
    assert domain.admission_open is True
    # The fully stopped coordinator is dropped: there is nothing left to stop,
    # so a later teardown answers True without touching it again.
    assert domain.stop_runtimes(timeout=0.75) is True
    assert coordinator.shutdown.call_args_list == [
        mock.call(timeout=0.25),
        mock.call(timeout=0.5),
    ]


@pytest.mark.parametrize('action', ['remove_theme', 'delete'])
def test_removing_task_cleans_latest_metrics(tmp_path, monkeypatch, action):
    from server.services import theme_task_runs as metrics
    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    with _client(tmp_path, monkeypatch) as client:
        row = client.post('/api/sessions', json={'title': 'Task'}).json()
        sid = row['id']
        _store_of(client).update(sid, {'theme_task': {'instruction': 'test'}})
        metrics.begin(sid, 'r', None)
        if action == 'remove_theme':
            response = client.patch(f'/api/sessions/{sid}', json={'theme_task': None})
        else:
            response = client.delete(f'/api/sessions/{sid}')
        assert response.status_code == (200 if action == 'remove_theme' else 204)
        assert metrics.get(sid) is None
        metrics.finish(sid, 'r', 'completed', 'late')
        assert metrics.get(sid) is None


def test_project_display_name_persists_without_changing_identity(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    from server.routes import sessions
    from server.services.ui_preferences_store import UiPreferencesStore
    monkeypatch.setattr(sessions.workspace_bridge, "prepare_workspace", lambda path: {
        "ok": True, "name": "demo-1234", "path": path,
    })
    monkeypatch.setattr(sessions.workspace_bridge, "list_workspaces", lambda: [
        {"name": "demo-1234", "path": "D:/demo"},
        {"name": "legacy-5678", "path": "D:/legacy"},
    ])
    response = client.post("/api/projects", json={"path": "D:/demo", "display_name": "  我的项目  "})
    assert response.status_code == 201
    assert {key: response.json()[key] for key in ("name", "path", "display_name")} == {
        "name": "demo-1234", "path": "D:/demo", "display_name": "我的项目",
    }
    # Reload the file using a new store: this must not depend on process memory.
    monkeypatch.setattr(sessions, "_project_names", UiPreferencesStore(sessions._project_names.path))
    items = client.get("/api/projects").json()["items"]
    assert items[0]["display_name"] == "我的项目"
    assert "display_name" not in items[1]
    response = client.post("/api/projects", json={"path": "D:/demo"})
    assert response.json()["display_name"] == "我的项目"


@pytest.mark.parametrize("label", ["", "   ", "a" * 101, "bad\nname", "bad\x00name"])
def test_invalid_project_display_name_does_not_create_workspace(tmp_path, monkeypatch, label):
    client = _client(tmp_path, monkeypatch)
    from server.routes import sessions
    def unexpected(path):
        pytest.fail("invalid name must be rejected before creating workspace")
    monkeypatch.setattr(sessions.workspace_bridge, "prepare_workspace", unexpected)
    assert client.post("/api/projects", json={"path": "D:/demo", "display_name": label}).status_code == 422


@pytest.mark.requires_ga
def test_compact_messages_uses_hub_presentation(tmp_path, monkeypatch):
    archive = tmp_path / "compact_archive.txt"
    archive.write_text(
        '=== Prompt === 2026-08-05 09:10:11\n'
        '{"content":[{"type":"text","text":"compact question"}]}\n'
        '=== Response === 2026-08-05 09:10:12\n'
        "[{'type': 'text', 'text': '<summary>Plan</summary>Public answer'}]\n",
        encoding="utf-8",
    )
    with _client(tmp_path, monkeypatch) as client:
        sid = client.post("/api/sessions", json={"title": "Compact"}).json()["id"]
        _store_of(client).bind_archive(sid, archive)
        try:
            full = client.get(f"/api/sessions/{sid}/messages").json()
            response = client.get(f"/api/sessions/{sid}/messages?view=compact")
            assert response.status_code == 200
            compact = response.json()
            assert compact["presentation_version"] == 1
            for key in ("session_id", "revision", "total", "has_more", "next_before"):
                assert compact[key] == full[key]
            assert [i["id"] for i in compact["items"]] == [i["id"] for i in full["items"]]
            assert compact["items"][0]["content"] == "compact question"
            answer = compact["items"][1]
            assert answer["progress"]["turns"][0]["summary"] == "Plan"
            assert "Public answer" in answer["content"]
        finally:
            client.portal.call(client.app.state.message_presentation.close)

@pytest.mark.requires_ga
def test_compact_history_validator_skips_projection_and_changes_on_append(tmp_path, monkeypatch):
    from server.routes import sessions

    turn = ('=== Prompt === 2026-08-05 09:10:11\n'
            '{"content":[{"type":"text","text":"question"}]}\n'
            '=== Response === 2026-08-05 09:10:12\n'
            "[{'type': 'text', 'text': 'answer'}]\n")
    archive = tmp_path / 'history.txt'
    archive.write_text(turn * 3, encoding='utf-8')
    with _client(tmp_path, monkeypatch) as client:
        sid = client.post('/api/sessions', json={'title': 'History'}).json()['id']
        _store_of(client).bind_archive(sid, archive)
        path = f'/api/sessions/{sid}/messages?view=compact&limit=4'
        try:
            first = client.get(path)
            assert first.status_code == 200
            page = first.json()
            assert len(page['items']) == 4 and page['has_more']
            validator = {'If-None-Match': first.headers['etag']}
            def must_not_project(*args, **kwargs):
                raise AssertionError('not-modified response read the archive')
            with monkeypatch.context() as bypass:
                bypass.setattr(sessions, 'read_archive_messages', must_not_project)
                unchanged = client.get(path, headers=validator)
            assert unchanged.status_code == 304 and not unchanged.content
            older = client.get(path + '&before=' + str(page['next_before']), headers=validator)
            assert older.status_code == 200
            assert [item['ordinal'] for item in older.json()['items'] + page['items']] == list(range(6))
            with archive.open('a', encoding='utf-8') as stream:
                stream.write(turn)
            changed = client.get(path, headers=validator)
            assert changed.status_code == 200 and changed.json()['total'] == 8
            assert changed.headers['etag'] != first.headers['etag']
        finally:
            client.portal.call(client.app.state.message_presentation.close)


def test_session_lifecycle_touches_updated_at_when_run_completes(tmp_path: Path, monkeypatch) -> None:
    from server.services.session_coordinator import RuntimeState
    from server.services.session_lifecycle import SessionLifecycle
    from server.services.session_metadata import SessionMetadataStore

    store = SessionMetadataStore(tmp_path)
    row = store.create(title="Completion touch")
    domain = SessionLifecycle(store=store)
    store.update(row["id"], {})
    before = store.get(row["id"])["updated_at"]

    published: list[RuntimeState] = []
    monkeypatch.setattr("server.services.session_lifecycle._publish_runtime_state", published.append)

    time.sleep(0.01)
    done_state = RuntimeState(row["id"], status="idle", completed_run_id="run-done-1", outcome="completed")
    domain._handle_runtime_state_change(done_state)

    after = store.get(row["id"])["updated_at"]
    assert after > before
    assert published == [done_state]

    # Missing/deleted session must not break runtime publishing.
    missing_state = RuntimeState("deleted-session", status="idle", completed_run_id="run-done-2", outcome="completed")
    domain._handle_runtime_state_change(missing_state)
    assert published[-1] == missing_state
