"""Session-scoped WebSocket contract tests."""
from __future__ import annotations

import asyncio

import logging
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.error_mapping import install_error_handlers

from server.services.event_bus import Event, EventBus
from server.services.session_coordinator import RuntimeState
from server.services.session_metadata import SessionMetadataStore


def test_coordinator_abort_timeout_publishes_identified_error_event(
    monkeypatch, caplog, tmp_path
):
    caplog.set_level(logging.INFO, logger="server.routes.sessions")
    from server import constants
    from server.services import session_lifecycle as lifecycle_module

    event_bus = EventBus()
    captured = {}

    class CapturingCoordinator:
        def __init__(self, runtime_factory, *, on_state_change, capacity, is_theme_task):
            captured["is_theme_task"] = is_theme_task
            captured["callback"] = on_state_change
            captured["capacity"] = capacity

    monkeypatch.setattr(lifecycle_module, "bus", event_bus)
    monkeypatch.setattr(lifecycle_module, "SessionCoordinator", CapturingCoordinator)
    monkeypatch.setattr(lifecycle_module, "SessionRuntimeFactory", lambda store: object())

    domain = lifecycle_module.SessionLifecycle(
        store=SessionMetadataStore(tmp_path / "sessions.json")
    )
    domain.coordinator()
    assert captured["capacity"] == constants.SESSION_RUN_CAPACITY_DEFAULT
    row = domain.store.create(title="Task")
    assert not captured["is_theme_task"](row["id"])
    domain.store.update(row["id"], {"theme_task": {"instruction": "test"}})
    assert captured["is_theme_task"](row["id"])
    captured["callback"](RuntimeState(
        "session-a", "error", "run-a", "stream-a", "abort_timeout"
    ))

    event = event_bus.history("chat:")[-1]
    assert event.topic == "chat:error"
    assert event.payload == {
        "session_id": "session-a",
        "run_id": "run-a",
        "stream_id": "stream-a",
        "code": "abort_timeout",
        "detail": "停止请求超时；底层任务尚未终止，如持续占用请重启服务。",
    }
    assert "session_runtime_error session_id=session-a" in caplog.text
    assert "run_id=run-a" in caplog.text
    assert "stream_id=stream-a" in caplog.text
    assert "runtime_before=aborting runtime_after=error" in caplog.text


def test_coordinator_completion_publishes_runtime_event(monkeypatch):
    from server.services import session_lifecycle as lifecycle_module

    event_bus = EventBus()
    monkeypatch.setattr(lifecycle_module, "bus", event_bus)

    lifecycle_module._publish_runtime_state(RuntimeState(
        "session-a", completed_run_id="run-a"
    ))

    event = event_bus.history("session:")[-1]
    assert event.topic == "session:runtime"
    assert event.payload == {
        "session_id": "session-a",
        "status": "idle",
        "run_id": None,
        "stream_id": None,
        "completed_run_id": "run-a",
        "outcome": None,
        "error": None,
    }


class FakeCoordinator:
    def runtime_state(self, session_id: str) -> RuntimeState:
        return RuntimeState(session_id, "running", "run-a", "stream-a")

    def session_snapshot(self, session_id: str):
        return self.runtime_state(session_id), None


def _app(tmp_path, monkeypatch) -> tuple[FastAPI, str]:
    from server.routes import sessions
    from server.services import session_lifecycle as lifecycle_module

    store = SessionMetadataStore(tmp_path / "sessions.json")
    sid = store.create(title="A")["id"]
    event_bus = EventBus()
    # One process-wide bus, two modules holding a reference to it: the route
    # serves the socket, the domain publishes. A test that swaps the bus has
    # to swap both references or the frames go to different buses.
    monkeypatch.setattr(sessions, "bus", event_bus)
    monkeypatch.setattr(lifecycle_module, "bus", event_bus)
    app = FastAPI()
    install_error_handlers(app)

    @app.on_event("startup")
    async def attach_event_loop() -> None:
        event_bus.attach_loop(asyncio.get_running_loop())

    app.state.test_bus = event_bus
    app.include_router(sessions.router)
    domain = lifecycle_module.SessionLifecycle(store=store)
    domain.attach_coordinator(FakeCoordinator())
    app.state.session_lifecycle = domain
    return app, sid


def test_session_event_frame_is_strictly_isolated():
    from server.routes import sessions

    matching = Event("chat:next", {
        "session_id": "A", "run_id": "r1", "stream_id": "s1", "content": "hello",
    }, event_id=7)
    assert sessions._session_event_frame("A", matching) == {
        "type": "next", "session_id": "A", "run_id": "r1",
        "stream_id": "s1", "content": "hello",
        "event_id": 7, "epoch": sessions.bus.epoch,
    }
    assert sessions._session_event_frame("B", matching) is None
    assert sessions._session_event_frame("A", Event("chat:heartbeat", {"stream_id": "s1"})) is None
    assert sessions._session_event_frame("A", Event("agent:done", {"session_id": "A"})) is None

    rewound = Event("chat:rewound", {
        "session_id": "A", "removed_sids": ["s1"],
        "kept": 1, "history_lines": 2,
    }, event_id=8)
    assert sessions._session_event_frame("A", rewound) == {
        "type": "rewound", "session_id": "A",
        "removed_sids": ["s1"], "kept": 1, "history_lines": 2,
        "event_id": 8, "epoch": sessions.bus.epoch,
    }
    assert sessions._session_event_frame("B", rewound) is None


def test_session_websocket_starts_with_runtime_snapshot_and_supports_ping(tmp_path, monkeypatch):
    app, sid = _app(tmp_path, monkeypatch)
    event_bus = app.state.test_bus
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/sessions/{sid}") as ws:
            snapshot = ws.receive_json()
            assert snapshot == {
                "type": "snapshot", "session_id": sid, "status": "running",
                "run_id": "run-a", "stream_id": "stream-a",
                "completed_run_id": None,
                "outcome": None,
                "runtime": {
                    "session_id": sid, "status": "running", "run_id": "run-a",
                    "stream_id": "stream-a", "completed_run_id": None,
                    "outcome": None,
                },
                "streams": [],
                "active_message": None,
                "epoch": event_bus.epoch,
            }
            assert ws.receive_json() == {
                "type": "replay_done", "session_id": sid,
                "event_id": 0, "epoch": event_bus.epoch,
            }
            # The subscription must already exist when the snapshot is visible;
            # otherwise an event published in the snapshot/subscribe gap is lost.
            assert len(event_bus._subs) == 1
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong", "session_id": sid}


def test_unknown_session_websocket_is_rejected(tmp_path, monkeypatch):
    app, _ = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        try:
            with client.websocket_connect("/ws/sessions/missing"):
                raise AssertionError("unknown session websocket was accepted")
        except Exception as exc:
            # Starlette raises WebSocketDisconnect; avoid pinning its private repr.
            assert getattr(exc, "code", None) == 4404


def test_invalid_resume_cursor_emits_correlated_resync_log(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="server.routes.sessions")
    app, sid = _app(tmp_path, monkeypatch)

    with TestClient(app) as client:
        with client.websocket_connect(
            f"/ws/sessions/{sid}?after_event_id=not-an-integer"
        ) as ws:
            resync = ws.receive_json()
            assert resync["type"] == "resync_required"
            assert resync["reason"] == "invalid_cursor"
            assert ws.receive_json()["type"] == "snapshot"
            assert ws.receive_json()["type"] == "replay_done"

    resync_record = next(
        record for record in caplog.records
        if record.getMessage().startswith("session_ws_resync ")
    )
    connected_record = next(
        record for record in caplog.records
        if record.getMessage().startswith("session_ws_connected ")
    )
    assert resync_record.args[0] == sid
    assert resync_record.args[1] == connected_record.args[1]
    assert resync_record.args[3] == "invalid_cursor"


def test_session_websocket_forwards_only_owned_events_and_cleans_subscription(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="server.routes.sessions")
    app, sid = _app(tmp_path, monkeypatch)
    event_bus = app.state.test_bus

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/sessions/{sid}") as ws:
            assert ws.receive_json()["type"] == "snapshot"
            assert ws.receive_json() == {
                "type": "replay_done", "session_id": sid,
                "event_id": 0, "epoch": event_bus.epoch,
            }
            deadline = time.monotonic() + 1
            while not event_bus._subs and time.monotonic() < deadline:
                time.sleep(0.005)
            assert len(event_bus._subs) == 1

            event_bus.publish("chat:next", {
                "session_id": "other", "run_id": "run-b",
                "stream_id": "stream-b", "content": "wrong",
            })
            event_bus.publish("chat:next", {
                "session_id": sid, "run_id": "run-a",
                "stream_id": "stream-a", "content": "owned",
            })
            assert ws.receive_json() == {
                "type": "next", "session_id": sid, "run_id": "run-a",
                "stream_id": "stream-a", "content": "owned",
                "event_id": 2, "epoch": event_bus.epoch,
            }

        deadline = time.monotonic() + 1
        while event_bus._subs and time.monotonic() < deadline:
            time.sleep(0.005)
        assert event_bus._subs == []

    connected = next(
        record for record in caplog.records
        if record.getMessage().startswith("session_ws_connected ")
    )
    replay = next(
        record for record in caplog.records
        if record.getMessage().startswith("session_ws_replay ")
    )
    disconnected = next(
        record for record in caplog.records
        if record.getMessage().startswith("session_ws_disconnected ")
    )
    assert connected.args[0] == sid
    assert connected.args[1] == replay.args[1] == disconnected.args[1]
    assert connected.args[3] == replay.args[3] == 0
    assert replay.args[5] == "snapshot"
    log_text = caplog.text
    assert "owned" not in log_text
    assert "wrong" not in log_text


@pytest.mark.parametrize('outcome', ['completed', 'cancelled', 'failed'])
def test_recovery_snapshot_preserves_nested_terminal_identity(tmp_path, monkeypatch, outcome):
    app, sid = _app(tmp_path, monkeypatch)

    class CompletedCoordinator:
        def session_snapshot(self, session_id):
            return RuntimeState(session_id, completed_run_id='r', outcome=outcome), None

    app.state.session_lifecycle.attach_coordinator(CompletedCoordinator())
    with TestClient(app) as client:
        with client.websocket_connect(f'/ws/sessions/{sid}') as ws:
            snapshot = ws.receive_json()
            assert snapshot['completed_run_id'] == 'r'
            assert snapshot['outcome'] == outcome
            assert snapshot['runtime']['completed_run_id'] == 'r'
            assert snapshot['runtime']['outcome'] == outcome
            assert snapshot['streams'] == []


def test_recovery_snapshot_sends_all_segments_with_latest_active_message(tmp_path, monkeypatch):
    app, sid = _app(tmp_path, monkeypatch)
    parts = [
        dict(stream_id='a', content='FIRST', done=True),
        dict(stream_id='b', content='SECOND', done=False),
    ]

    class ContinuingCoordinator:
        def session_snapshot(self, session_id):
            return RuntimeState(session_id, 'running', 'r', 'a'), {
                **parts[-1], 'run_id': 'r', 'streams': parts,
            }

    app.state.session_lifecycle.attach_coordinator(ContinuingCoordinator())
    with TestClient(app) as client:
        with client.websocket_connect(f'/ws/sessions/{sid}') as ws:
            snapshot = ws.receive_json()
            assert snapshot['streams'] == parts
            assert snapshot['active_message']['stream_id'] == 'b'
            assert 'streams' not in snapshot['active_message']


def test_compact_websocket_uses_real_hub_presenter(tmp_path, monkeypatch):
    app, sid = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        try:
            with client.websocket_connect(f"/ws/sessions/{sid}?view=compact") as ws:
                frame = ws.receive_json()
                assert frame["type"] == "progress"
                assert frame["session_id"] == sid
                assert frame["presentation_version"] == 1
                assert frame["runtime"]["run_id"] == "run-a"
                assert "streams" not in frame
                assert ws.receive_json()["type"] == "replay_done"
                ws.send_json({"type": "ping"})
                assert ws.receive_json()["type"] == "pong"
        finally:
            client.portal.call(app.state.message_presentation.close)


def test_hub_presentation_rejects_cross_session_snapshot():
    from server.services.message_presentation import MessagePresentation

    async def check():
        presenter = MessagePresentation()
        try:
            frame = {"type": "snapshot", "session_id": "A", "runtime": {
                "session_id": "A", "status": "running", "run_id": "r", "stream_id": "s",
            }, "streams": []}
            for key in ("runtime", "active_message"):
                bad = {**frame, key: {"session_id": "B"}}
                with pytest.raises(RuntimeError, match="Invalid message presentation response"):
                    await presenter.progress(bad, "A")
            with pytest.raises(RuntimeError, match="Invalid message presentation response"):
                await presenter.progress({**frame, "streams": [{"session_id": "B"}]}, "A")
            with pytest.raises(ValueError, match="Snapshot session mismatch"):
                await presenter.progress(frame, "B")
        finally:
            await presenter.close()

    asyncio.run(check())


def test_compact_websocket_coalesces_chat_next_during_in_flight_projection(
    tmp_path, monkeypatch
):
    import threading
    from server.services.message_presentation import MessagePresentation

    app, sid = _app(tmp_path, monkeypatch)
    event_bus = app.state.test_bus

    current = {
        "status": "running",
        "content": "initial",
        "done": False,
        "completed_run_id": None,
        "outcome": None,
    }

    class DynamicCoordinator:
        def session_snapshot(self, session_id: str):
            if current["status"] == "idle":
                return RuntimeState(
                    session_id,
                    completed_run_id=current["completed_run_id"],
                    outcome=current["outcome"],
                ), None
            part = {
                "stream_id": "stream-a",
                "run_id": "run-a",
                "content": current["content"],
                "done": current["done"],
            }
            return RuntimeState(session_id, "running", "run-a", "stream-a"), {
                **part,
                "streams": [part],
            }

    app.state.session_lifecycle.attach_coordinator(DynamicCoordinator())

    first_live_entered = threading.Event()
    release_first_live = threading.Event()
    call_count = 0

    class GatedPresentation(MessagePresentation):
        async def progress(self, frame, session_id):
            nonlocal call_count
            call_count += 1
            # Call #1 is the initial baseline snapshot on connect;
            # Call #2 is the first debounced chat:next projection.
            if call_count == 2:
                first_live_entered.set()
                await asyncio.to_thread(release_first_live.wait, 2.0)
            return await super().progress(frame, session_id)

    presenter = GatedPresentation()
    app.state.message_presentation = presenter

    with TestClient(app) as client:
        try:
            with client.websocket_connect(f"/ws/sessions/{sid}?view=compact") as ws:
                baseline = ws.receive_json()
                assert baseline["type"] == "progress"
                assert ws.receive_json()["type"] == "replay_done"

                current["content"] = "chunk-1"
                event_bus.publish("chat:next", {
                    "session_id": sid, "run_id": "run-a",
                    "stream_id": "stream-a", "content": "chunk-1",
                })
                assert first_live_entered.wait(timeout=2.0)

                # Publish a second chat:next while call #2 is still in flight;
                # dirty-flag coalescing must schedule one follow-up snapshot.
                current["content"] = "chunk-2"
                event_bus.publish("chat:next", {
                    "session_id": sid, "run_id": "run-a",
                    "stream_id": "stream-a", "content": "chunk-2",
                })
                # Give the event loop a moment to process the live event before releasing.
                time.sleep(0.03)
                release_first_live.set()

                frame_1 = ws.receive_json()
                assert frame_1["type"] == "progress"
                assert frame_1["items"][0]["content"] == "chunk-1"

                frame_2 = ws.receive_json()
                assert frame_2["type"] == "progress"
                assert frame_2["items"][0]["content"] == "chunk-2"

                # Terminal non-chat:next event cancels any pending debounce and delivers immediately.
                current["status"] = "idle"
                current["completed_run_id"] = "run-a"
                current["outcome"] = "completed"
                event_bus.publish("chat:done", {
                    "session_id": sid, "run_id": "run-a", "stream_id": "stream-a",
                })
                terminal = ws.receive_json()
                assert terminal["type"] == "progress"
                assert terminal["runtime"]["status"] == "idle"
                assert terminal["runtime"]["completed_run_id"] == "run-a"
                assert terminal["runtime"]["outcome"] == "completed"
        finally:
            release_first_live.set()
            client.portal.call(presenter.close)


def test_session_websocket_delta_mode_streams_incremental_next_frames(tmp_path, monkeypatch):
    app, sid = _app(tmp_path, monkeypatch)
    event_bus = app.state.test_bus

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/sessions/{sid}?delta=1") as ws:
            assert ws.receive_json()["type"] == "snapshot"
            assert ws.receive_json()["type"] == "replay_done"
            deadline = time.monotonic() + 1
            while not event_bus._subs and time.monotonic() < deadline:
                time.sleep(0.005)

            event_bus.publish("chat:next", {
                "session_id": sid, "run_id": "run-a",
                "stream_id": "stream-a", "content": "Hello", "turn_segs": ["Hello"],
            })
            first = ws.receive_json()
            assert first["type"] == "next"
            assert first["content"] == "Hello"
            assert first["turn_segs"] == ["Hello"]
            assert "delta" not in first

            event_bus.publish("chat:next", {
                "session_id": sid, "run_id": "run-a",
                "stream_id": "stream-a", "content": "Hello world", "turn_segs": ["Hello"],
            })
            second = ws.receive_json()
            assert second["type"] == "next"
            assert second["delta"] == " world"
            assert second["base_len"] == 5
            assert "content" not in second
            assert "turn_segs" not in second

            event_bus.publish("chat:next", {
                "session_id": sid, "run_id": "run-a",
                "stream_id": "stream-a", "content": "Hello world!", "turn_segs": ["Hello", "!"],
            })
            third = ws.receive_json()
            assert third["type"] == "next"
            assert third["delta"] == "!"
            assert third["base_len"] == 11
            assert third["turn_segs"] == ["Hello", "!"]

            event_bus.publish("chat:done", {
                "session_id": sid, "run_id": "run-a",
                "stream_id": "stream-a", "content": "Hello world!",
            })
            done = ws.receive_json()
            assert done["type"] == "done"
            assert done["content"] == "Hello world!"


def test_session_websocket_delta_base_len_uses_utf16_code_units_for_astral_emoji(tmp_path, monkeypatch):
    app, sid = _app(tmp_path, monkeypatch)
    event_bus = app.state.test_bus

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/sessions/{sid}?delta=1") as ws:
            assert ws.receive_json()["type"] == "snapshot"
            assert ws.receive_json()["type"] == "replay_done"
            deadline = time.monotonic() + 1
            while not event_bus._subs and time.monotonic() < deadline:
                time.sleep(0.005)

            prefix = "🛠️ Tool: `code_run`\n"
            # U+1F6E0 is a UTF-16 surrogate pair: JS string.length is len(prefix) + 1.
            expected_utf16_len = len(prefix.encode("utf-16-le")) // 2
            assert expected_utf16_len == len(prefix) + 1

            event_bus.publish("chat:next", {
                "session_id": sid, "run_id": "run-emoji",
                "stream_id": "stream-emoji", "content": prefix,
            })
            first = ws.receive_json()
            assert first["content"] == prefix

            event_bus.publish("chat:next", {
                "session_id": sid, "run_id": "run-emoji",
                "stream_id": "stream-emoji", "content": prefix + "🟢 done",
            })
            second = ws.receive_json()
            assert second["delta"] == "🟢 done"
            assert second["base_len"] == expected_utf16_len
            assert "content" not in second
