"""Behavioral tests for unified Agy ACP sessions, approvals, resume, and attachments."""
import threading
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routes import anti, upload
from server.services import anti_engine as engine
from server.services import file_transfer as transfer


class FakeWorker:
    def __init__(self, manager, profile_id, sid, workspace):
        self.manager = manager
        self.profile_id = profile_id
        self.session_id = sid
        self.workspace = workspace
        self.active_turn = None
        self._closed = False
        self.perm_event = threading.Event()
        self.perm_choice = None

    def run_turn(
        self,
        *,
        run_id,
        prompt_text,
        model,
        effort,
        mode,
        permission_mode,
        resume_conversation,
        add_dirs,
        staged_paths,
        attachments,
        allowed_roots,
        on_event,
        fallback_handoff_context=None,
    ):
        self.manager.calls.append({
            "profile_id": self.profile_id,
            "workspace": self.workspace,
            "conversation": resume_conversation,
            "prompt": prompt_text,
            "model": model,
            "effort": effort,
            "mode": mode,
            "permission_mode": permission_mode,
            "add_dirs": list(add_dirs),
            "allowed_roots": [Path(p).resolve() for p in allowed_roots],
            "attachments": list(attachments),
        })
        on_event({"seq": 1, "type": "step.update", "step": {"index": 0, "kind": "thought", "state": "ACTIVE", "text_delta": "分析中"}})
        on_event({"seq": 2, "type": "step.update", "step": {"index": 1, "kind": "tool_call", "state": "ACTIVE", "tool": "view_file"}})
        on_event({"seq": 3, "type": "message.delta", "text": "好"})

        if self.manager.require_approval:
            approval_id = "a" * 32
            self.manager.pending[run_id] = {
                "id": approval_id,
                "title": "Edit note",
                "details": "note.txt",
                "prompt_type": "approval",
                "tool_kind": "edit",
                "allow_always": True,
            }
            on_event({"seq": 0, "type": "approval.requested", "approval": self.manager.pending[run_id]})
            self.perm_event.wait(3.0)
            self.manager.pending.pop(run_id, None)
            if self.perm_choice == "reject":
                return {"status": "success", "conversation_id": self.manager.next_conv(self.profile_id, run_id), "answer": "已拒绝修改", "usage": {}}

        if self.manager.hold_turn:
            self.perm_event.wait(3.0)
            if self.manager.cancelled_ids.get(run_id):
                return {"status": "cancelled", "conversation_id": resume_conversation, "answer": None, "usage": {}}

        return {
            "status": "success",
            "conversation_id": self.manager.next_conv(self.profile_id, run_id),
            "answer": "完整结果",
            **({"progress_messages": ["阶段一：检查文件", "阶段二：应用修改"]} if resume_conversation else {}),
            "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_tokens": 60},
        }

    def close(self):
        self._closed = True


class FakeRuntime:
    def __init__(self, *, require_approval=False, hold_turn=False):
        self.calls = []
        self.pending = {}
        self.workers = {}
        self.cancelled_ids = {}
        self.require_approval = require_approval
        self.hold_turn = hold_turn
        self.conv_map = {}

    def next_conv(self, profile_id, run_id):
        return self.conv_map.get(profile_id, f"conv-{profile_id}")

    def models(self):
        return [{"id": "alternate", "display_name": "Alternative"}]

    def commands(self):
        return [{"name": "plan", "description": "生成方案"}]

    def session_connected(self, db_key, sid):
        return any(k for k in self.workers if isinstance(k, tuple) and len(k) == 3 and k[0] == db_key and k[2] == sid)

    def get_worker(self, db_key, profile_id, sid, workspace):
        key = (db_key, profile_id, sid)
        if key not in self.workers:
            self.workers[key] = FakeWorker(self, profile_id, sid, workspace)
        return self.workers[key]

    def register_turn(self, db_path, run_id, worker):
        self.workers[("turn", run_id)] = worker

    def unregister_turn(self, db_path, run_id):
        self.workers.pop(("turn", run_id), None)

    def active_turn_approval(self, db_path, run_id):
        return self.pending.get(run_id)

    def approve_turn(self, db_path, run_id, approval_id, decision, option_id=None):
        p = self.pending.get(run_id)
        w = self.workers.get(("turn", run_id))
        if not p or p["id"] != approval_id or w is None:
            return False
        w.perm_choice = decision
        w.perm_event.set()
        return True

    def cancel_turn(self, db_path, run_id):
        self.cancelled_ids[run_id] = True
        w = self.workers.get(("turn", run_id))
        if w:
            w.perm_event.set()
        return True

    def close_session(self, db_key, sid):
        pass


def _wait_terminal(client, path, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(path).json()
        if data["status"] in engine.TERMINAL:
            return data
        time.sleep(0.02)
    raise AssertionError(f"run did not finish: {path}")


def test_unified_acp_round_trip_mode_switch_and_resume(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    artifacts = tmp_path / "project_artifacts" / "project" / "anti"
    runtime = FakeRuntime()
    db = tmp_path / "anti.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, artifacts))
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        assert client.get("/api/anti/models").json() == {"items": [{"id": "alternate", "display_name": "Alternative"}]}
        assert client.get("/api/anti/commands").json() == {"items": [{"name": "plan", "description": "生成方案", "hint": None}]}
        sessions = "/api/anti/sessions"
        session = client.post(sessions, json={"project": "project"}).json()
        assert session["engine"] == "anti"
        assert session["workspace"] == str(workspace)

        runs = f"{sessions}/{session['id']}/runs"
        body = {"operation": "message1", "prompt": "check structure"}
        run = client.post(runs, json=body).json()
        assert run["started_at"]
        if run["status"] in engine.ACTIVE:
            assert run["finished_at"] is None
        path = f"{runs}/{run['id']}"
        assert client.post(runs, json=body).json()["id"] == run["id"]
        assert client.post(runs, json=body | {"prompt": "changed"}).status_code == 409
        assert client.post(runs, json=body | {"effort": "invalid"}).status_code == 422

        completed = _wait_terminal(client, path)
        assert completed["status"] == "success"
        assert completed["started_at"] == run["started_at"]
        assert completed["finished_at"]
        assert completed["answer"] == "完整结果"
        assert completed["progress_messages"] == []
        assert runtime.calls[0]["mode"] == "accept-edits"
        assert runtime.calls[0]["permission_mode"] == "full-access"
        assert runtime.calls[0]["conversation"] is None

        ev = client.get(path + "/events").json()
        assert [e["seq"] for e in ev] == [1, 2, 3]
        assert ev[0]["step"]["kind"] == "thought"
        assert ev[1]["step"]["tool"] == "view_file"
        assert ev[2]["type"] == "message.delta" and ev[2]["text"] == "好"
        assert client.get(path + "/events?after=2").json() == [ev[2]]

        # Switching mode/policy in the SAME session resumes the exact same conversation_id!
        second = client.post(runs, json={
            "operation": "message2",
            "prompt": "apply patch",
            "mode": "accept-edits",
            "permission_mode": "auto-accept-edits",
            "model": "alternate",
            "effort": "low",
        }).json()
        done2 = _wait_terminal(client, f"{runs}/{second['id']}")
        assert done2["status"] == "success"
        assert done2["progress_messages"] == ["阶段一：检查文件", "阶段二：应用修改"]
        assert client.get(runs).json()[-1]["progress_messages"] == ["阶段一：检查文件", "阶段二：应用修改"]
        usage2 = done2["usage"]
        assert usage2["input_tokens"] == 120
        assert usage2["output_tokens"] == 30
        assert usage2["cache_read_tokens"] == 60
        assert usage2["cache_write_tokens"] == 0
        assert usage2["thinking_tokens"] == 0
        assert usage2["model_calls"] is None
        assert usage2["generation_ms"] is None
        assert usage2["estimated_cost_usd"] > 0
        assert isinstance(usage2["model_breakdown"], list)
        assert len(usage2["model_breakdown"]) == 1
        assert runtime.calls[-1]["mode"] == "accept-edits"
        assert runtime.calls[-1]["permission_mode"] == "auto-accept-edits"
        assert runtime.calls[-1]["conversation"] == "conv-default"

        reset_resp = client.post(f"{sessions}/{session['id']}/reset")
        assert reset_resp.status_code == 200
        assert reset_resp.json()["has_conversation"] is True


def test_interactive_approval_over_unified_acp(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = FakeRuntime(require_approval=True)
    db = tmp_path / "anti.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        run = client.post(f"/api/anti/sessions/{sid}/runs", json={
            "operation": "edit1",
            "prompt": "edit note",
            "mode": "accept-edits",
            "permission_mode": "approval-required",
        }).json()
        rid = run["id"]
        deadline = time.monotonic() + 2.0
        pending = None
        while time.monotonic() < deadline:
            cur = client.get(f"/api/anti/sessions/{sid}/runs/{rid}").json()
            if cur.get("approval"):
                pending = cur["approval"]
                break
            time.sleep(0.02)
        assert pending is not None and pending["allow_always"] is True

        resp = client.post(
            f"/api/anti/sessions/{sid}/runs/{rid}/approval",
            json={"approval_id": pending["id"], "decision": "reject"},
            headers={"X-GA-Hub-Action": "approve-agy"},
        )
        assert resp.status_code == 200
        done = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{rid}")
        assert done["answer"] == "已拒绝修改"


def test_anti_file_resolution_uses_session_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    citation = workspace / "anti-citation.md"
    citation.touch()
    monkeypatch.setattr(engine._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    session = engine.AntiSessions().create("project")
    app = FastAPI()
    app.include_router(upload.router)
    with TestClient(app) as client:
        body = {"engine": "anti", "session_id": session["id"], "path": citation.name}
        resolved = client.post("/api/files/resolve", json=body)
        assert resolved.status_code == 200
        assert resolved.json()["resolved"] == str(citation.resolve())
        missing = client.post("/api/files/resolve", json=body | {"session_id": "missing"})
        assert missing.status_code == 404


def test_legacy_anti_sessions_get_first_prompt_title(tmp_path):
    import sqlite3

    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE sessions (id TEXT PRIMARY KEY, project TEXT, workspace TEXT, title TEXT, conversation_id TEXT);
            CREATE TABLE runs (id TEXT PRIMARY KEY, session_id TEXT, prompt TEXT, model TEXT, effort TEXT, status TEXT);
            INSERT INTO sessions VALUES ('one', 'p', '/p', 'Anti', NULL),
                                        ('two', 'p', '/p', 'Anti', NULL),
                                        ('three', 'p', '/p', 'Custom', NULL);
            INSERT INTO runs VALUES ('r', 'one', 'Read the   workspace', 'm', 'high', 'completed');
        """)
    sessions = engine.AntiSessions(db)
    assert {row["id"]: row["title"] for row in sessions.list()} == {
        "one": "Read the workspace", "two": "", "three": "Custom",
    }
    historical, = sessions.history("one")
    assert (historical["status"], historical["model"], historical["effort"]) == ("completed", "m", "high")


def test_selected_references_and_attachments_stage_properly(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    artifacts = tmp_path / "artifacts"
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    local = workspace / "inside.txt"
    local.write_text("inside", encoding="utf-8")
    external = tmp_path / "external.txt"
    external.write_text("outside", encoding="utf-8")
    uploaded = uploads / "shot.png"
    uploaded.write_bytes(b"\x89PNG\r\n\x1a\n")

    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(transfer._paths, "admin_uploads_dir", lambda: uploads)
    monkeypatch.setattr(engine, "project", lambda name: (workspace.resolve(), artifacts.resolve()))
    indexed = transfer.FileTransfer()
    for file in (local, external):
        indexed.add(str(file), "chat", "s", None)

    runtime = FakeRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(tmp_path / "anti.sqlite", runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        url = f"/api/anti/sessions/{sid}/runs"
        assert client.post(url, json={"operation": "empty", "prompt": "   "}).status_code == 422
        body = {
            "operation": "att-ref",
            "prompt": "inspect",
            "references": [{"id": 1, "path": str(local)}, {"id": 2, "path": str(external)}],
            "attachments": [{"path": str(uploaded), "name": "shot.png", "source": "managed_upload", "size": 8}],
        }
        run = client.post(url, json=body).json()
        done = _wait_terminal(client, f"{url}/{run['id']}")
        assert done["status"] == "success"
        assert len(runtime.calls[0]["add_dirs"]) == 1
        assert uploads.resolve() not in runtime.calls[0]["allowed_roots"]
        assert Path(runtime.calls[0]["attachments"][0]["path"]).resolve().is_relative_to(artifacts.resolve())
        assert local.as_posix() in runtime.calls[0]["prompt"]


def test_conversation_resume_is_shared_across_agy_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "project", lambda name: (tmp_path, tmp_path / "artifacts"))
    runtime = FakeRuntime()
    sessions = engine.AntiSessions(tmp_path / "anti.sqlite", runtime)
    sid = sessions.create("project")["id"]
    shared_conv = None
    for index, profile in enumerate(("default", "alpha", "beta", "alpha", "default", "beta")):
        runtime.conv_map[profile] = shared_conv or f"conv-{profile}"
        run = sessions.submit(sid, f"op{index}", "hello", profile_id=profile, mode="accept-edits" if index % 2 else "plan")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if sessions.refresh(sid, run["id"])["status"] == "success":
                break
            time.sleep(0.02)
        assert runtime.calls[-1]["conversation"] == shared_conv
        shared_conv = shared_conv or f"conv-{profile}"
        assert sessions.session(sid)["conversation"] == shared_conv


def test_events_stream_sse_emits_live_events(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "project", lambda name: (tmp_path, tmp_path / "artifacts"))
    runtime = FakeRuntime()
    sessions = engine.AntiSessions(tmp_path / "anti.sqlite", runtime)
    sid = sessions.create("project")["id"]
    run = sessions.submit(sid, "sse-op", "stream me")
    monkeypatch.setattr(anti, "AntiSessions", lambda: sessions)
    app = FastAPI()
    app.include_router(anti.router)
    client = TestClient(app)

    resp = client.get(f"/api/anti/sessions/{sid}/runs/{run['id']}/events/stream")
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert "step.update" in resp.text and "好" in resp.text


def test_cancel_timeout_does_not_release_a_live_turn(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    entered = threading.Event()
    release = threading.Event()
    runtime = FakeRuntime()

    def slow_turn(self, **kwargs):
        entered.set()
        release.wait(5)
        return {"status": "cancelled", "usage": {}}

    def request_cancel(db_path, run_id):
        return True

    class Clock:
        @staticmethod
        def monotonic():
            return next(ticks)

    monkeypatch.setattr(FakeWorker, "run_turn", slow_turn)
    monkeypatch.setattr(runtime, "cancel_turn", request_cancel)
    sessions = engine.AntiSessions(tmp_path / "anti.sqlite", runtime)
    sid = sessions.create("project")["id"]
    run = sessions.submit(sid, "slow-cancel", "wait")
    rid = run["id"]
    try:
        assert entered.wait(2)
        ticks = iter([0.0, 3.1])
        with monkeypatch.context() as clock:
            clock.setattr(engine, "time", Clock)
            assert sessions.cancel(sid, rid)["status"] in engine.ACTIVE
        assert sessions.run(sid, rid)["status"] in engine.ACTIVE
    finally:
        release.set()
    deadline = time.monotonic() + 2
    while sessions.run(sid, rid)["status"] not in engine.TERMINAL and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sessions.run(sid, rid)["status"] == "cancelled"


def test_account_cooldown_blocks_submit_until_reset_or_switch(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    runtime = FakeRuntime()
    db = tmp_path / "anti.sqlite"
    sessions = engine.AntiSessions(db, runtime)
    sessions.ledger.record_run("r_limit", engine.DEFAULT_MODEL, "rate_limited", profile_id="default", cooldown_seconds=120)

    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        blocked = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={"operation": "op_blocked", "prompt": "try run"},
        )
        assert blocked.status_code == 429
        blocked_detail = blocked.json()["detail"]
        assert blocked_detail["code"] == "agy_rate_limited"
        assert blocked_detail["retryable"] is True
        assert isinstance(blocked_detail["retry_after"], int) and blocked_detail["retry_after"] > 0
        assert "风控冷却" in blocked_detail["detail"]

        # Switching to another profile does not inherit default's cooldown.
        sid_other = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        other_run = sessions.submit(sid_other, "op_other", "try other", profile_id="a" * 32)
        assert other_run["status"] in {"running", "success"}  # the fake worker can finish before submit returns

        # Resetting breaker unblocks default profile too.
        assert client.post(
            "/api/anti/breaker/reset",
            json={"model_group": "gemini-4"},
            headers={"X-GA-Hub-Action": "manage-anti-gateway"},
        ).status_code == 204
        unblocked = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={"operation": "op_ok", "prompt": "retry after reset"},
        )
        assert unblocked.status_code == 200


def test_connect_initializes_schema_once_with_wal_and_ephemeral_is_non_destructive(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "project", lambda name: (tmp_path, tmp_path / "artifacts"))
    db = tmp_path / "wal_once.sqlite"
    sessions = engine.AntiSessions(db, FakeRuntime())
    init_calls = 0
    real_init = engine.AntiSessions._initialize_schema

    def counted_init(self, conn):
        nonlocal init_calls
        init_calls += 1
        return real_init(self, conn)

    monkeypatch.setattr(engine.AntiSessions, "_initialize_schema", counted_init)
    with sessions.connect() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    with sessions.connect() as _conn2:
        pass
    with engine.AntiSessions(db, FakeRuntime()).connect() as _conn3:
        pass
    assert init_calls == 1
    assert mode.lower() == "wal"

    # Ephemeral approval events must remain observable to multiple SSE consumers until finished.
    key = (db.resolve(), "run-eph")
    engine._EVENT_BUS.notify(key, ephemeral={"seq": 0, "type": "approval.requested"})
    cur_a, seen_a = engine._EVENT_BUS.ephemeral_after(key, 0)
    cur_b, seen_b = engine._EVENT_BUS.ephemeral_after(key, 0)
    assert cur_a == 1 and len(seen_a) == 1
    assert cur_b == 1 and len(seen_b) == 1
    assert engine._EVENT_BUS.ephemeral_after(key, cur_a) == (1, [])
    engine._EVENT_BUS.notify(key, finished=True)
    assert engine._EVENT_BUS.ephemeral_after(key, 0) == (0, [])


def test_force_cancel_and_force_reset_converge_stuck_run_and_keep_conversation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_force.sqlite"

    class ForceAwareRuntime(FakeRuntime):
        def __init__(self):
            super().__init__(hold_turn=False)
            self.force_calls: list[tuple[str, bool]] = []

        def cancel_turn(self, db_path, run_id, *, force=False):
            self.force_calls.append((run_id, force))
            if not force:
                # Simulate an unresponsive upstream ignoring soft cancel.
                return True
            return super().cancel_turn(db_path, run_id)

    runtime = ForceAwareRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        runs = f"/api/anti/sessions/{sid}/runs"

        # 1. Establish a saved conversation id via a normal completed run.
        first = client.post(runs, json={"operation": "op0", "prompt": "init"}).json()
        assert _wait_terminal(client, f"{runs}/{first['id']}")["status"] == "success"

        # 2. Switch to wedged turns where soft cancel hangs and normal reset raises 409.
        entered = threading.Event()
        orig_run_turn = FakeWorker.run_turn

        def hooked_run_turn(self, **kwargs):
            if self.manager.hold_turn:
                self.perm_event.clear()
                entered.set()
            return orig_run_turn(self, **kwargs)

        monkeypatch.setattr(FakeWorker, "run_turn", hooked_run_turn)
        runtime.hold_turn = True
        wedged1 = client.post(runs, json={"operation": "op1", "prompt": "stuck 1"}).json()
        assert entered.wait(2.0)

        ticks = iter([0.0, 0.0, 3.5])

        class FastClock:
            @staticmethod
            def monotonic():
                return next(ticks)

            @staticmethod
            def sleep(_seconds):
                pass

        with monkeypatch.context() as clock:
            clock.setattr(engine, "time", FastClock)
            soft_resp = client.post(f"{runs}/{wedged1['id']}/cancel")
        assert soft_resp.status_code == 200
        assert soft_resp.json()["status"] in engine.ACTIVE
        assert client.post(f"/api/anti/sessions/{sid}/reset").status_code == 409

        force_resp = client.post(f"{runs}/{wedged1['id']}/cancel?force=true")
        assert force_resp.status_code == 200
        assert force_resp.json()["status"] == "cancelled"
        assert (wedged1["id"], True) in runtime.force_calls

        # 3. A second wedged run can be force-reset while preserving conversation resume capability.
        entered.clear()
        wedged2 = client.post(runs, json={"operation": "op2", "prompt": "stuck 2"}).json()
        assert entered.wait(2.0)
        reset_resp = client.post(f"/api/anti/sessions/{sid}/reset?force=true")
        assert reset_resp.status_code == 200
        assert reset_resp.json()["has_conversation"] is True
        assert reset_resp.json()["active_run_id"] is None
        assert client.get(f"{runs}/{wedged2['id']}").json()["status"] == "cancelled"


def test_workers_listing_and_mid_turn_steer_endpoint(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_steer.sqlite"

    class SteerRuntime(FakeRuntime):
        def __init__(self):
            super().__init__(hold_turn=True)
            self.steers: list[dict] = []

        def list_workers(self, db_key=None):
            return [
                {
                    "profile_id": "default",
                    "session_id": sid,
                    "workspace": str(workspace),
                    "pid": 9101,
                    "alive": True,
                    "busy": bool(self.workers.get(("turn", active_id))),
                    "state": "running",
                    "active_run_id": active_id,
                    "idle_seconds": 0,
                    "idle_ttl": 1800,
                    "dirty": False,
                    "retired": False,
                    "exit_pending": False,
                }
            ]

        def steer_turn(self, db_path, run_id, *, prompt_text, staged_paths, attachments, allowed_roots):
            self.steers.append({
                "run_id": run_id,
                "prompt_text": prompt_text,
                "allowed_roots": list(allowed_roots),
            })
            return {"steered": True, "prompt_seq": 2}

    runtime = SteerRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))
    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "Steer 会话"}).json()["id"]
        runs = f"/api/anti/sessions/{sid}/runs"
        entered = threading.Event()
        orig_run_turn = FakeWorker.run_turn

        def hooked_run_turn(self, **kwargs):
            self.perm_event.clear()
            entered.set()
            return orig_run_turn(self, **kwargs)

        monkeypatch.setattr(FakeWorker, "run_turn", hooked_run_turn)
        run = client.post(runs, json={"operation": "op-steer", "prompt": "start task"}).json()
        active_id = run["id"]
        assert entered.wait(2.0)

        workers_resp = client.get("/api/anti/workers")
        assert workers_resp.status_code == 200
        items = workers_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["project"] == "project"
        assert items[0]["session_title"] == "Steer 会话"
        assert items[0]["pid"] == 9101
        assert items[0]["active_run_id"] == active_id

        steer_resp = client.post(f"{runs}/{active_id}/steer", json={"prompt": "优先补单测"})
        assert steer_resp.status_code == 200
        assert runtime.steers[-1]["run_id"] == active_id
        assert "优先补单测" in runtime.steers[-1]["prompt_text"]

        runtime.workers[(str(db.resolve()), "default", sid)].perm_event.set()
        assert _wait_terminal(client, f"{runs}/{active_id}")["status"] == "success"

        done_steer = client.post(f"{runs}/{active_id}/steer", json={"prompt": "late"})
        assert done_steer.status_code == 409


def test_session_grants_compact_and_shared_context_across_account_switches(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import sqlite3
    from server.services import agy_profile

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    data_dir = tmp_path / "data"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", data_dir)
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", data_dir)
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    alt = agy_profile.add("备用账号")

    class Phase3Runtime(FakeRuntime):
        def __init__(self):
            super().__init__(require_approval=True)
            self._has_cached = True
            self._commands = [{"name": "plan", "description": "规划", "hint": None}]
            self._grants: dict[str, set[str]] = {}
            self.model_profile_queries: list[str | None] = []
            self.command_profile_queries: list[str | None] = []

        def models(self, profile_id=None):
            self.model_profile_queries.append(profile_id)
            return [{"id": f"model-{profile_id or 'default'}", "display_name": f"Model {profile_id or 'default'}"}]

        def commands(self, profile_id=None):
            self.command_profile_queries.append(profile_id)
            return list(self._commands)

        def has_cached_commands(self, profile_id=None):
            return self._has_cached

        def session_grants(self, db_path, session_id):
            return sorted(self._grants.get(session_id, set()))

        def clear_session_grants(self, db_path, session_id, kind=None):
            current = self._grants.setdefault(session_id, set())
            if kind:
                current.discard(kind)
            else:
                current.clear()
            return sorted(current)

    runtime = Phase3Runtime()
    db = tmp_path / "anti.sqlite"
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    active_holder = {"pid": "default"}
    monkeypatch.setattr(anti.daemon, "submission", lambda: nullcontext(active_holder["pid"]))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        assert client.get(f"/api/anti/models?profile_id={alt.id}").json()["items"][0]["id"] == f"model-{alt.id}"
        assert client.get(f"/api/anti/commands?profile_id={alt.id}").json()["items"][0]["name"] == "plan"
        assert runtime.model_profile_queries[-1] == alt.id
        assert runtime.command_profile_queries[-1] == alt.id

        session = client.post("/api/anti/sessions", json={"project": "project"}).json()
        sid = session["id"]
        assert session["profile_id"] is None
        assert session["grants"] == []

        # Per-session account binding endpoint is removed; compact without conversation -> 409
        assert client.patch(f"/api/anti/sessions/{sid}/profile", json={"profile_id": alt.id}).status_code in {404, 405}
        assert client.post(f"/api/anti/sessions/{sid}/compact", json={}).status_code == 409

        # Turn 1 runs on active account 'default'
        run = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={"operation": "op-bind", "prompt": "check", "mode": "accept-edits", "permission_mode": "approval-required"},
        ).json()
        rid = run["id"]
        deadline = time.monotonic() + 2.0
        while (str(db.resolve()), "default", sid) not in runtime.workers and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (str(db.resolve()), "default", sid) in runtime.workers

        runtime._grants[sid] = {"edit", "execute"}
        runtime.workers[(str(db.resolve()), "default", sid)].perm_event.set()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{rid}")["status"] == "success"

        # Session lists accumulated grants and supports per-kind / full revoke
        listed = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert listed["profile_id"] is None
        assert listed["grants"] == ["edit", "execute"]
        assert listed["has_conversation"] is True

        revoked_one = client.delete(f"/api/anti/sessions/{sid}/grants?kind=edit")
        assert revoked_one.status_code == 200 and revoked_one.json()["grants"] == ["execute"]
        revoked_all = client.delete(f"/api/anti/sessions/{sid}/grants")
        assert revoked_all.status_code == 200 and revoked_all.json()["grants"] == []

        # Switch active account -> next run (/compact) resumes the exact same conversation ID!
        active_holder["pid"] = alt.id
        runtime.conv_map[alt.id] = "conv-default"
        assert client.post(f"/api/anti/sessions/{sid}/compact", json={}).status_code == 409
        runtime._commands.append({"name": "compact", "description": "压缩上下文", "hint": None})
        compact_resp = client.post(f"/api/anti/sessions/{sid}/compact", json={})
        assert compact_resp.status_code == 200
        compact_run = compact_resp.json()
        assert compact_run["prompt"] == "/compact"
        deadline = time.monotonic() + 2.0
        while (str(db.resolve()), alt.id, sid) not in runtime.workers and time.monotonic() < deadline:
            time.sleep(0.01)
        runtime.workers[(str(db.resolve()), alt.id, sid)].perm_event.set()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{compact_run['id']}")["status"] == "success"
        assert runtime.calls[-1]["profile_id"] == alt.id
        assert runtime.calls[-1]["conversation"] == "conv-default"

        # Deleting legacy profile_conversations must NEVER delete sessions.conversation
        engine.AntiSessions(db, runtime).delete_profile_conversations(alt.id)
        assert engine.AntiSessions(db, runtime).session(sid)["conversation"] == "conv-default"

    # Legacy SQLite DB with NULL sessions.conversation + profile_conversations row backfills automatically
    leg_db = tmp_path / "legacy_backfill.sqlite"
    engine.AntiSessions(leg_db, runtime).list()
    with sqlite3.connect(leg_db) as conn, conn:
        conn.execute(
            "INSERT INTO sessions (id, project, workspace, title, conversation, updated_at, profile_id) VALUES (?,?,?,?,?,?,?)",
            ("s-backfill", "project", str(workspace), "Legacy", None, "2026-11-25T00:00:00Z", alt.id),
        )
        conn.execute(
            "INSERT INTO profile_conversations (session_id, profile_id, conversation) VALUES (?,?,?)",
            ("s-backfill", alt.id, "conv-from-alt"),
        )
    engine.AntiSessions._initialized_dbs.clear()
    backfilled = engine.AntiSessions(leg_db, runtime).session("s-backfill")
    assert backfilled["conversation"] == "conv-from-alt"


def test_models_config_sync_and_run_effective_model_persistence(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from server.services import agy_models, agy_profile

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    data_dir = tmp_path / "data"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", data_dir)
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", data_dir)
    agy_models.reset_cache()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    class ModelSyncRuntime(FakeRuntime):
        def models_catalog_info(self, profile_id=None, *, force_refresh=False, include_cloudcode=False):
            return {
                "items": [{"id": "gemini-4-hydrogen-high", "display_name": "Gemini 4 Hydrogen (High)"}],
                "synced_at": "2026-11-25T06:00:00+08:00",
                "next_sync_at": "2026-11-25T12:00:00+08:00",
                "stale": False,
                "default_model": "gemini-4-hydrogen-high",
                "default_effort": "high",
            }

        def sync_models(self, profile_id=None):
            return {
                "items": [
                    {"id": "gemini-4-hydrogen-high", "display_name": "Gemini 4 Hydrogen (High)"},
                    {"id": "gemini-pro-orchestrator-neon", "display_name": "Orchestrator (Neon)", "is_orchestrator": True},
                ],
                "synced_at": "2026-11-25T09:00:00+08:00",
                "next_sync_at": "2026-11-25T12:00:00+08:00",
                "stale": False,
                "default_model": "gemini-4-hydrogen-high",
                "default_effort": "high",
            }

    runtime = ModelSyncRuntime()

    def fallback_turn(**kwargs):
        return {
            "status": "success",
            "conversation_id": "conv-fb",
            "answer": "ok",
            "progress_messages": [],
            "effective_model": "gemini-4-hydrogen-high",
            "fallback_notice": "当前账号不支持模型「old-hybrid」，已自动回退至「gemini-4-hydrogen-high」执行",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    runtime.run_turn_hook = fallback_turn
    monkeypatch.setattr(FakeWorker, "run_turn", lambda self, **kw: runtime.run_turn_hook(**kw))

    db = tmp_path / "anti.sqlite"
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        assert client.post("/api/anti/models/sync").json()["items"][1]["is_orchestrator"] is True
        cfg = client.get("/api/anti/models/config").json()
        assert cfg["schedule_hours"] == [0, 6, 12, 18]
        assert cfg["allow_auto_fallback"] is True

        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        run = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={"operation": "op-fb", "prompt": "hi", "model": "old-hybrid", "effort": "high"},
        ).json()
        done = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{run['id']}")
        assert done["effective_model"] == "gemini-4-hydrogen-high"
        assert "old-hybrid" in (done.get("fallback_notice") or "")


def test_decode_run_repairs_legacy_exclusive_usage_json(tmp_path):
    import json
    import sqlite3

    db = tmp_path / "legacy_usage.sqlite"
    sessions = engine.AntiSessions(db)
    with sessions.connect() as db_conn, db_conn:
        db_conn.execute(
            "INSERT INTO sessions (id, project, workspace, title, updated_at) VALUES (?,?,?,?,?)",
            ("s-leg", "p", str(tmp_path), "Legacy", "2026-11-25T00:00:00Z"),
        )
        db_conn.execute(
            "INSERT INTO runs (id, session_id, operation, prompt, status, usage_json) VALUES (?,?,?,?,?,?)",
            (
                "r-leg",
                "s-leg",
                "op-leg",
                "hi",
                "success",
                json.dumps({
                    "input_tokens": 778_033,
                    "output_tokens": 90_537,
                    "cache_read_tokens": 4_683_759,
                    "thinking_tokens": 29_726,
                }),
            ),
        )
    row, = sessions.history("s-leg")
    assert row["usage"]["input_tokens"] == 5_461_792
    assert row["usage"]["cache_read_tokens"] == 4_683_759


def test_broken_thread_clears_conversation_and_injects_handoff(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_broken.sqlite"

    calls: list[dict] = []

    class BrokenThenFreshWorker:
        def __init__(self, runtime_ref):
            self.runtime_ref = runtime_ref

        def run_turn(self, **kwargs):
            calls.append(kwargs)
            idx = len(calls)
            if idx == 1:
                return {"status": "success", "conversation_id": "conv-old", "answer": "part 1", "usage": {}}
            if idx == 2:
                return {
                    "status": "cli_error",
                    "conversation_id": "conv-old",
                    "error": "signature broken",
                    "thread_broken": True,
                    "usage": {},
                }
            return {"status": "success", "conversation_id": "conv-new", "answer": "part 3", "usage": {}}

    class DummyRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, session_id, workspace_path):
            return BrokenThenFreshWorker(self)

    runtime = DummyRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: __import__("contextlib").nullcontext(profile_id or "default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op1", "prompt": "step 1"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")["status"] == "success"
        s_row1 = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert s_row1["has_conversation"] is True

        # Turn 2 fails with thread_broken=True -> conversation mapping is cleared automatically.
        r2 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op2", "prompt": "step 2"}).json()
        done2 = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")
        assert done2["status"] == "cli_error"
        s_row2 = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert s_row2["has_conversation"] is False

        # Turn 3 starts fresh without broken conversation ID, carrying handoff summary from step 1.
        r3 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op3", "prompt": "step 3"}).json()
        done3 = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r3['id']}")
        assert done3["status"] == "success"
        assert calls[2]["resume_conversation"] is None
        assert calls[2]["fallback_handoff_context"] and "step 1" in calls[2]["fallback_handoff_context"]


def test_submit_run_aligns_orchestrator_roles_before_get_worker(tmp_path, monkeypatch):
    from contextlib import nullcontext

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_orch_align.sqlite"

    order: list[tuple[str, object]] = []

    class AlignRuntime(FakeRuntime):
        def ensure_orchestrator_roles(self, db_key, profile_id, session_id, *, planner, executor):
            order.append(("ensure", (profile_id, session_id, planner, executor)))

        def get_worker(self, db_key, profile_id, session_id, workspace_path):
            order.append(("get_worker", session_id))
            return super().get_worker(db_key, profile_id, session_id, workspace_path)

    runtime = AlignRuntime()
    monkeypatch.setattr(FakeWorker, "run_turn", lambda self, **kw: {
        "status": "success",
        "conversation_id": "conv-orch",
        "answer": "ok",
        "progress_messages": [],
        "effective_model": kw["model"],
        "usage": {},
    })
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        run = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={
                "operation": "op-orch-align",
                "prompt": "Plan and implement",
                "model": "gemini-pro-orchestrator-neon",
                "effort": "high",
                "orchestrator_planner": "gemini-4-neon-xhigh",
                "orchestrator_executor": "claude-sonnet-5-5-high",
            },
        ).json()
        done = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{run['id']}")
        assert done["status"] == "success"
        assert order == [
            ("ensure", ("default", sid, "gemini-4-neon-xhigh", "claude-sonnet-5-5-high")),
            ("get_worker", sid),
        ]


def test_anti_sessions_track_terminal_state_updated_at_and_publish_events(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from server.event_topics import ANTI_RUNTIME
    from server.services.event_bus import bus

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_terminal_notify.sqlite"
    runtime = FakeRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    published: list[tuple[str, dict]] = []
    orig_publish = bus.publish
    monkeypatch.setattr(bus, "publish", lambda topic, payload: (published.append((topic, payload)), orig_publish(topic, payload))[1])

    outcome_holder = {"status": "success", "error": None}
    monkeypatch.setattr(
        FakeWorker,
        "run_turn",
        lambda self, **kw: {
            "status": outcome_holder["status"],
            "conversation_id": "conv-1",
            "answer": "ok" if outcome_holder["status"] == "success" else None,
            "error": outcome_holder["error"],
            "usage": {},
        },
    )

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "通知测试"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-ok", "prompt": "run ok"}).json()
        done1 = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")
        assert done1["status"] == "success"

        row1 = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert row1["completed_run_id"] == r1["id"]
        assert row1["last_outcome"] == "completed"
        assert row1["last_error"] is None
        assert row1["updated_at"] >= done1["finished_at"]

        anti_events = [payload for topic, payload in published if topic == ANTI_RUNTIME and payload["session_id"] == sid]
        assert any(evt["status"] == "running" and evt["run_id"] == r1["id"] for evt in anti_events)
        assert any(evt["status"] == "idle" and evt["completed_run_id"] == r1["id"] and evt["outcome"] == "completed" for evt in anti_events)

        outcome_holder["status"] = "cli_error"
        outcome_holder["error"] = "upstream exploded"
        r2 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-fail", "prompt": "run fail"}).json()
        done2 = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")
        assert done2["status"] == "cli_error"
        row2 = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert row2["completed_run_id"] == r2["id"]
        assert row2["last_outcome"] == "failed"
        assert row2["last_error"] == "upstream exploded"

        outcome_holder["status"] = "cancelled"
        outcome_holder["error"] = None
        r3 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-cancel", "prompt": "run cancel"}).json()
        done3 = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r3['id']}")
        assert done3["status"] == "cancelled"
        row3 = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert row3["completed_run_id"] == r3["id"]
        assert row3["last_outcome"] == "cancelled"

        engine.AntiSessions._terminal_states.pop((db.resolve(), sid), None)
        row_after_restart = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert row_after_restart["completed_run_id"] == r3["id"]
        assert row_after_restart["last_outcome"] == "cancelled"

        assert client.delete(f"/api/anti/sessions/{sid}").status_code == 204
        assert (db.resolve(), sid) not in engine.AntiSessions._terminal_states


def test_session_queued_prompts_auto_dispatch_reorder_steer_pause_and_cleanup(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import sqlite3

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_queue.sqlite"

    class QueueRuntime(FakeRuntime):
        def __init__(self):
            super().__init__()
            self.steers: list[dict] = []
            self.fail_steer = False
            self.turn_gates: dict[str, threading.Event] = {}
            self.turn_entered: dict[str, threading.Event] = {}
            self.prompt_outcomes: dict[str, str] = {}

        def steer_turn(self, db_path, run_id, *, prompt_text, staged_paths, attachments, allowed_roots):
            if self.fail_steer:
                raise engine.AntiError(409, "当前任务暂无法实时插话")
            self.steers.append({"run_id": run_id, "prompt_text": prompt_text})
            return {"steered": True, "prompt_seq": 2}

    runtime = QueueRuntime()

    def controlled_run_turn(self, **kw):
        rid = kw["run_id"]
        prompt = kw["prompt_text"]
        entered = runtime.turn_entered.setdefault(rid, threading.Event())
        gate = runtime.turn_gates.setdefault(rid, threading.Event())
        runtime.calls.append({"run_id": rid, "prompt": prompt})
        entered.set()
        gate.wait(3.0)
        if runtime.cancelled_ids.get(rid):
            return {"status": "cancelled", "conversation_id": kw["resume_conversation"], "answer": None, "usage": {}}
        outcome = runtime.prompt_outcomes.get(prompt, "success")
        return {
            "status": outcome,
            "conversation_id": "conv-q",
            "answer": f"ans:{prompt}" if outcome == "success" else None,
            "error": "boom" if outcome != "success" else None,
            "usage": {},
        }

    monkeypatch.setattr(FakeWorker, "run_turn", controlled_run_turn)
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "队列测试"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-q1", "prompt": "step 1"}).json()
        assert runtime.turn_entered.setdefault(r1["id"], threading.Event()).wait(2.0)

        # Enqueue two items while r1 is running
        q_res1 = client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "step 2"}).json()
        q1_id = q_res1["items"][0]["id"]
        q_res2 = client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "step 3", "mode": "accept-edits", "permission_mode": "auto-accept-edits"}).json()
        assert q_res2["paused"] is False
        assert [item["prompt"] for item in q_res2["items"]] == ["step 2", "step 3"]
        q2_id = q_res2["items"][1]["id"]

        sess_row = next(item for item in client.get("/api/anti/sessions").json() if item["id"] == sid)
        assert sess_row["queued_count"] == 2

        # Reorder q2 up -> [step 3, step 2]
        moved = client.post(f"/api/anti/sessions/{sid}/queue/{q2_id}/move", json={"direction": "up"}).json()
        assert [item["prompt"] for item in moved["items"]] == ["step 3", "step 2"]

        # Finish r1 -> background auto-dispatches q2 ("step 3")
        runtime.turn_gates[r1["id"]].set()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")["status"] == "success"

        deadline = time.monotonic() + 3.0
        runs_after_1 = []
        while time.monotonic() < deadline:
            runs_after_1 = client.get(f"/api/anti/sessions/{sid}/runs").json()
            if len(runs_after_1) >= 2:
                break
            time.sleep(0.02)
        assert len(runs_after_1) == 2
        r2 = runs_after_1[1]
        assert r2["prompt"] == "step 3"
        assert r2["mode"] == "accept-edits"
        assert r2["permission_mode"] == "auto-accept-edits"

        # Finish r2 -> background auto-dispatches q1 ("step 2")
        runtime.turn_entered.setdefault(r2["id"], threading.Event()).wait(2.0)
        runtime.turn_gates.setdefault(r2["id"], threading.Event()).set()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")["status"] == "success"

        deadline = time.monotonic() + 3.0
        runs_after_2 = []
        while time.monotonic() < deadline:
            runs_after_2 = client.get(f"/api/anti/sessions/{sid}/runs").json()
            if len(runs_after_2) >= 3:
                break
            time.sleep(0.02)
        assert len(runs_after_2) == 3
        r3 = runs_after_2[2]
        assert r3["prompt"] == "step 2"
        runtime.turn_entered.setdefault(r3["id"], threading.Event()).wait(2.0)
        runtime.turn_gates.setdefault(r3["id"], threading.Event()).set()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r3['id']}")["status"] == "success"
        assert client.get(f"/api/anti/sessions/{sid}/queue").json()["items"] == []

        # Non-success completion pauses queue instead of auto-dispatching
        r4 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-q-cancel", "prompt": "long run"}).json()
        assert runtime.turn_entered.setdefault(r4["id"], threading.Event()).wait(2.0)
        client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "after pause"})
        client.post(f"/api/anti/sessions/{sid}/runs/{r4['id']}/cancel")
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r4['id']}")["status"] == "cancelled"

        paused_state = client.get(f"/api/anti/sessions/{sid}/queue").json()
        assert paused_state["paused"] is True
        assert "已中止" in (paused_state["pause_reason"] or "")
        assert [item["prompt"] for item in paused_state["items"]] == ["after pause"]

        # Manual dispatch resumes paused queue; test steer failure preserves item, steer success consumes it
        dispatched = client.post(f"/api/anti/sessions/{sid}/queue/dispatch", json={}).json()
        r5 = dispatched["run"]
        assert r5["prompt"] == "after pause"
        assert dispatched["queue"]["items"] == []
        assert runtime.turn_entered.setdefault(r5["id"], threading.Event()).wait(2.0)

        q_steer_id = client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "turn into steer"}).json()["items"][0]["id"]
        runtime.fail_steer = True
        assert client.post(f"/api/anti/sessions/{sid}/queue/{q_steer_id}/steer").status_code == 409
        assert len(client.get(f"/api/anti/sessions/{sid}/queue").json()["items"]) == 1

        runtime.fail_steer = False
        steered = client.post(f"/api/anti/sessions/{sid}/queue/{q_steer_id}/steer").json()
        assert steered["run"]["id"] == r5["id"]
        assert steered["queue"]["items"] == []
        assert runtime.steers[-1]["prompt_text"] == "turn into steer"

        runtime.turn_gates.setdefault(r5["id"], threading.Event()).set()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r5['id']}")["status"] == "success"

        # Single removal, clear all, and session deletion cleanup
        q_del = client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "remove me"}).json()["items"][0]["id"]
        after_del = client.delete(f"/api/anti/sessions/{sid}/queue/{q_del}").json()
        assert after_del["items"] == []

        client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "clear 1"})
        client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "clear 2"})
        assert len(client.delete(f"/api/anti/sessions/{sid}/queue").json()["items"]) == 0

        client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "orphan"})
        assert client.delete(f"/api/anti/sessions/{sid}").status_code == 204
        with sqlite3.connect(db) as conn:
            remaining = conn.execute("SELECT COUNT(*) FROM queued_prompts WHERE session_id=?", (sid,)).fetchone()[0]
        assert remaining == 0


def test_anti_runtime_emits_queued_count_and_run_usage_exposes_tokens_per_sec(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from server.event_topics import ANTI_RUNTIME
    from server.services.event_bus import bus

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    db = tmp_path / "anti_queue_events.sqlite"

    class SteerRuntime(FakeRuntime):
        def steer_turn(self, *_args, **_kwargs):
            return True

    runtime = SteerRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    published: list[tuple[str, dict]] = []
    orig_publish = bus.publish
    monkeypatch.setattr(bus, "publish", lambda topic, payload: (published.append((topic, payload)), orig_publish(topic, payload))[1])

    gate = threading.Event()
    entered = threading.Event()

    def speed_run_turn(self, **kwargs):
        entered.set()
        gate.wait(timeout=2.0)
        return {
            "status": "success",
            "conversation_id": "conv-speed",
            "answer": "done",
            "usage": {"input_tokens": 1200, "output_tokens": 450, "generation_ms": 5000},
        }

    monkeypatch.setattr(FakeWorker, "run_turn", speed_run_turn)

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "队列通知"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-s1", "prompt": "first"}).json()
        assert entered.wait(timeout=2.0)

        q1 = client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "q steer"}).json()["items"][0]["id"]
        client.post(f"/api/anti/sessions/{sid}/queue/{q1}/steer")
        q2 = client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "q remove"}).json()["items"][0]["id"]
        client.delete(f"/api/anti/sessions/{sid}/queue/{q2}")
        client.post(f"/api/anti/sessions/{sid}/queue", json={"prompt": "q clear"})
        client.delete(f"/api/anti/sessions/{sid}/queue")

        gate.set()
        done = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")
        assert done["usage"]["tokens_per_sec"] == 90.0

        queue_counts = [
            payload["queued_count"]
            for topic, payload in published
            if topic == ANTI_RUNTIME and payload.get("session_id") == sid and "queued_count" in payload
        ]
        assert queue_counts == [0, 1, 0, 1, 0, 1, 0]


def test_pre_cancel_before_register_turn_aborts_without_running_worker(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    get_worker_entered = threading.Event()
    release_get_worker = threading.Event()
    turn_invoked = threading.Event()

    class SlowStartRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, ws):
            get_worker_entered.set()
            release_get_worker.wait(5.0)
            return super().get_worker(db_key, profile_id, sid, ws)

    def fail_if_called(self, **kwargs):
        turn_invoked.set()
        return {"status": "success", "answer": "should not run", "usage": {}}

    runtime = SlowStartRuntime()
    monkeypatch.setattr(FakeWorker, "run_turn", fail_if_called)
    sessions = engine.AntiSessions(tmp_path / "anti_precancel.sqlite", runtime)
    sid = sessions.create("project")["id"]
    run = sessions.submit(sid, "op-precancel", "cancel right after send")
    rid = run["id"]

    assert get_worker_entered.wait(2.0)

    def _release_shortly():
        time.sleep(0.05)
        release_get_worker.set()

    threading.Thread(target=_release_shortly, daemon=True).start()
    cancelled = sessions.cancel(sid, rid)
    assert cancelled["status"] == "cancelled"
    assert not turn_invoked.is_set()
    assert (sessions._db_key, rid) not in sessions._cancel_requested


def test_managed_upload_staging_sanitizes_windows_names_and_truncates_long_paths(tmp_path, monkeypatch):
    from server.services.anti_references import prepare_inputs

    workspace = tmp_path / "project"
    workspace.mkdir()
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    uploaded = uploads / "deadbeef0123456789abcdef01234567.md"
    uploaded.write_text("# sample\n", encoding="utf-8")

    monkeypatch.setattr(engine._paths, "admin_uploads_dir", lambda: uploads)
    deep_staging = tmp_path / "references" / ("run_20261129_080000_" + "a" * 20)
    long_name = ("谷_反重力?" + "a" * 220) + ".html"
    attachments = [
        {"path": str(uploaded), "name": 'bad?name*with"quotes<and>|chars:1.md', "source": "managed_upload", "size": 9},
        {"path": str(uploaded), "name": "CON.md", "source": "managed_upload", "size": 9},
        {"path": str(uploaded), "name": long_name, "source": "managed_upload", "size": 9},
    ]

    staged, dirs, staged_attachments = prepare_inputs([], attachments, workspace, deep_staging)
    assert len(dirs) == 1
    assert len(staged) == 1  # Same underlying uploaded file deduplicates by source path.
    staged_file = staged[0]
    assert staged_file.exists()
    assert len(str(staged_file)) <= 240
    assert staged_file.suffix == ".md"
    assert all(ch not in staged_file.name for ch in '<>:"/\\|?*')
    assert staged_attachments[0]["name"] == 'bad?name*with"quotes<and>|chars:1.md'

    # Test distinct uploaded files for reserved name and ultra-long name truncation.
    uploaded_con = uploads / "con_file.md"
    uploaded_con.write_text("con", encoding="utf-8")
    uploaded_long = uploads / "long_file.html"
    uploaded_long.write_text("<html></html>", encoding="utf-8")
    staged2, _, staged_att2 = prepare_inputs(
        [],
        [
            {"path": str(uploaded_con), "name": "CON.md", "source": "managed_upload", "size": 3},
            {"path": str(uploaded_long), "name": long_name, "source": "managed_upload", "size": 13},
        ],
        workspace,
        deep_staging.parent / ("run_20261129_080001_" + "b" * 20),
    )
    assert len(staged2) == 2
    assert staged2[0].name.startswith("att-01-_CON") and staged2[0].suffix == ".md"
    assert len(str(staged2[1])) <= 240
    assert staged2[1].suffix == ".html"
    assert staged_att2[1]["name"] == long_name


def test_session_preferences_persistence_inheritance_and_legacy_backfill(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import nullcontext

    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    db = tmp_path / "anti_prefs.sqlite"
    # Pre-create a legacy database without session preference columns and with a prior run row.
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                workspace TEXT NOT NULL,
                title TEXT NOT NULL,
                conversation TEXT,
                updated_at TEXT,
                profile_id TEXT
            );
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                operation TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                answer TEXT,
                artifact TEXT,
                sha256 TEXT,
                error TEXT,
                model TEXT,
                effort TEXT,
                references_json TEXT NOT NULL DEFAULT '[]',
                error_detail TEXT,
                profile_id TEXT,
                attachments_json TEXT NOT NULL DEFAULT '[]',
                mode TEXT NOT NULL DEFAULT 'accept-edits',
                permission_mode TEXT NOT NULL DEFAULT 'auto',
                started_at TEXT NOT NULL,
                finished_at TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
            ("legacy-1", "project", str(workspace), "Legacy", None, "2026-11-28T00:00:00Z", None),
        )
        conn.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,model,effort,mode,permission_mode,started_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("r-legacy", "legacy-1", "op-leg", "hi", "success", "claude-sonnet-5-5-medium", "medium", "plan", "approval-required", "2026-11-28T00:01:00Z"),
        )

    class PrefFakeRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, ws):
            worker = super().get_worker(db_key, profile_id, sid, ws)

            def _run_turn(**kw):
                self.calls.append({
                    "session_id": sid,
                    "run_id": kw["run_id"],
                    "model": kw["model"],
                    "effort": kw["effort"],
                    "mode": kw["mode"],
                    "permission_mode": kw["permission_mode"],
                    "orchestrator_planner": kw.get("orchestrator_planner"),
                    "orchestrator_executor": kw.get("orchestrator_executor"),
                })
                return {"status": "success", "conversation_id": f"conv-{sid}", "answer": "ok", "usage": {}}

            worker.run_turn = _run_turn
            return worker

    runtime = PrefFakeRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        rows = {row["id"]: row for row in client.get("/api/anti/sessions").json()}
        assert rows["legacy-1"]["model"] == "claude-sonnet-5-5-medium"
        assert rows["legacy-1"]["effort"] == "medium"
        assert rows["legacy-1"]["mode"] == "plan"
        assert rows["legacy-1"]["permission_mode"] == "approval-required"

        s1 = client.post(
            "/api/anti/sessions",
            json={
                "project": "project",
                "title": "会话一",
                "model": "claude-opus-5-5-xhigh",
                "effort": "xhigh",
                "mode": "plan",
                "permission_mode": "approval-required",
            },
        )
        assert s1.status_code == 200
        s1_data = s1.json()
        assert s1_data["model"] == "claude-opus-5-5-xhigh"
        assert s1_data["effort"] == "xhigh"
        assert s1_data["mode"] == "plan"
        assert s1_data["permission_mode"] == "approval-required"

        s2 = client.post("/api/anti/sessions", json={"project": "project", "title": "会话二"})
        assert s2.status_code == 200
        s2_data = s2.json()
        assert s2_data["mode"] == "accept-edits"
        assert s2_data["permission_mode"] == "full-access"

        # Patch s2 to an orchestrator preset + approval-required without affecting s1.
        patched = client.patch(
            f"/api/anti/sessions/{s2_data['id']}/preferences",
            json={
                "model": "orch-preset:preset-1",
                "effort": "high",
                "mode": "accept-edits",
                "permission_mode": "approval-required",
            },
        )
        assert patched.status_code == 200
        patched_data = patched.json()
        assert patched_data["model"] == "orch-preset:preset-1"
        assert patched_data["permission_mode"] == "approval-required"

        all_after = {row["id"]: row for row in client.get("/api/anti/sessions").json()}
        assert all_after[s1_data["id"]]["model"] == "claude-opus-5-5-xhigh"
        assert all_after[s1_data["id"]]["mode"] == "plan"
        assert all_after[s2_data["id"]]["model"] == "orch-preset:preset-1"
        assert all_after[s2_data["id"]]["permission_mode"] == "approval-required"

    # Engine submit() with omitted model/mode resolves directly from each session's persisted defaults.
    svc = engine.AntiSessions(db, runtime)
    r_s1 = svc.submit(s1_data["id"], "op-s1-default", "use s1 defaults")
    assert r_s1["model"] == "claude-opus-5-5-xhigh"
    assert r_s1["effort"] == "xhigh"
    assert r_s1["mode"] == "plan"
    assert r_s1["permission_mode"] == "approval-required"

    r_s2 = svc.submit(s2_data["id"], "op-s2-default", "use s2 orch defaults")
    assert r_s2["model"].startswith("gemini-pro-orchestrator")
    assert r_s2["mode"] == "accept-edits"
    assert r_s2["permission_mode"] == "approval-required"

    # Explicit orch-preset:* model passed by any caller (e.g. cloud) must also resolve via desktop presets.
    eff_model, eff_effort, eff_planner, eff_executor = svc._resolve_session_run_defaults(
        svc.session(s2_data["id"]),
        "orch-preset:preset-2",
        None,
    )
    assert eff_model == "gemini-pro-orchestrator"
    assert eff_effort == "high"
    assert eff_planner == "gemini-4-carbon-high"
    assert eff_executor == "gemini-4-hydrogen-high"


def test_force_cancel_race_still_backfills_run_usage_json(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    turn_started = threading.Event()
    release_turn = threading.Event()
    cancelled_usage = {
        "input_tokens": 12_000,
        "output_tokens": 450,
        "cache_read_tokens": 8_000,
        "model_calls": 2,
        "avg_ttft_ms": 620,
        "ttft_samples": 2,
    }

    class RaceRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, ws):
            worker = super().get_worker(db_key, profile_id, sid, ws)

            def _run_turn(**kw):
                turn_started.set()
                release_turn.wait(3.0)
                return {
                    "status": "cancelled",
                    "conversation_id": "conv-race-usage",
                    "answer": "partial reply",
                    "progress_messages": ["step one done"],
                    "effective_model": "gemini-4-hydrogen-high",
                    "usage": dict(cancelled_usage),
                }

            worker.run_turn = _run_turn
            return worker

        def cancel_turn(self, db_path, run_id, *, force=False):
            # Simulate _force_finalize_cancelled beating _run_background's terminal DB update.
            return False

    db = tmp_path / "anti_force_cancel_usage.sqlite"
    svc = engine.AntiSessions(db, RaceRuntime())
    sid = svc.create("project")["id"]
    run = svc.submit(sid, "op-force-usage", "run then force cancel")
    rid = run["id"]
    assert turn_started.wait(2.0)

    svc._force_finalize_cancelled(rid)
    assert svc.run(sid, rid)["status"] == "cancelled"
    assert svc.run(sid, rid).get("usage") is None

    # Now worker unwinds and writes cancelled usage despite _force_finalize_cancelled winning the status race.
    release_turn.set()
    deadline = time.monotonic() + 3.0
    final_run = None
    while time.monotonic() < deadline:
        final_run = svc.run(sid, rid)
        if final_run.get("usage") is not None:
            break
        time.sleep(0.02)

    assert final_run is not None
    assert final_run["status"] == "cancelled"
    assert final_run["answer"] == "partial reply"
    assert final_run["progress_messages"] == ["step one done"]
    assert final_run["usage"]["input_tokens"] == 12_000
    assert final_run["usage"]["output_tokens"] == 450
    assert final_run["usage"]["model_calls"] == 2
    assert final_run["usage"]["avg_ttft_ms"] == 620


def test_restart_orphan_recovery_backfills_usage_ledger_and_tokens_stats(tmp_path, monkeypatch):
    import json
    import sqlite3
    from server.routes import tokens as tokens_route
    from server.services import agy_profile

    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    def _seed_conv(cid: str, prior_bytes: str, new_steps: list[dict], db_step_indices: list[int]) -> dict:
        log_file = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(prior_bytes, encoding="utf-8")
        offset = log_file.stat().st_size
        with log_file.open("a", encoding="utf-8") as fh:
            for st in new_steps:
                fh.write(json.dumps(st) + "\n")

        (app_dir / "conversations").mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(app_dir / "conversations" / f"{cid}.db")
        c.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
        c.execute("INSERT INTO steps VALUES (0, 15, ?)", (b"prior",))
        for idx in db_step_indices:
            c.execute("INSERT INTO steps VALUES (?, 15, ?)", (idx, b"turn"))
        c.commit()
        c.close()
        return {
            "conversation_id": cid,
            "turn_start_index": 0,
            "transcript_offset": offset,
            "descendant_offsets": {},
            "effective_model": "gemini-4-neon-high",
        }

    cursor1 = _seed_conv(
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "model": "gemini-4-neon", "input_tokens": 5000, "output_tokens": 500}) + "\n",
        [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-neon", "input_tokens": 8_000, "cache_read_tokens": 20_000, "output_tokens": 350, "thinking_tokens": 50},
            {"type": "PLANNER_RESPONSE", "step_index": 2, "model": "gemini-4-neon", "input_tokens": 4_000, "cache_read_tokens": 10_000, "output_tokens": 150, "thinking_tokens": 0},
        ],
        [1, 2],
    )
    cursor2 = _seed_conv(
        "bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
        "",
        [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-hydrogen", "input_tokens": 1_000, "cache_read_tokens": 2_000, "output_tokens": 100, "thinking_tokens": 0},
        ],
        [1],
    )

    db = tmp_path / "anti_restart_recovery.sqlite"
    svc1 = engine.AntiSessions(db, FakeRuntime())
    s1 = svc1.create("project", title="重启孤儿一")["id"]
    s2 = svc1.create("project", title="重启孤儿二")["id"]

    # Insert orphaned active runs left behind by a crashed/restarted process (skipping live thread).
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,model,effort,mode,permission_mode,profile_id,started_at,recovery_cursor_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run-orphan-1", s1, "op-o1", "first task", "running", "gemini-4-neon-high", "high", "accept-edits", "auto", "default", "2026-11-30T01:00:00Z", json.dumps(cursor1)),
        )
        conn.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,model,effort,mode,permission_mode,profile_id,started_at,recovery_cursor_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run-orphan-2", s2, "op-o2", "second task", "running", "gemini-4-hydrogen-high", "high", "accept-edits", "default", "default", "2026-11-30T01:05:00Z", json.dumps(cursor2)),
        )

    # Simulate process restart: brand new AntiSessions instance with empty _local_runs.
    svc2 = engine.AntiSessions(db, FakeRuntime())

    # Internal cursor must never leak into run API payloads.
    raw_before = svc2.run(s1, "run-orphan-1")
    assert "recovery_cursor_json" not in raw_before

    # Direct refresh(s2, r2) also recovers usage + writes ledger.
    refreshed_r2 = svc2.refresh(s2, "run-orphan-2")
    assert refreshed_r2["status"] == "cli_error"
    assert refreshed_r2["usage"]["input_tokens"] == 3_000
    assert refreshed_r2["usage"]["output_tokens"] == 100
    assert refreshed_r2["usage"]["cache_read_tokens"] == 2_000
    assert refreshed_r2["usage"]["model_calls"] == 1

    # Startup sweep recovers remaining active orphan r1 and does not double-count r2.
    assert svc2.recover_orphaned_runs() == 1
    recovered_r1 = svc2.run(s1, "run-orphan-1")
    assert recovered_r1["status"] == "cli_error"
    assert recovered_r1["usage"]["input_tokens"] == 42_000
    assert recovered_r1["usage"]["cache_read_tokens"] == 30_000
    assert recovered_r1["usage"]["output_tokens"] == 500
    assert recovered_r1["usage"]["thinking_tokens"] == 50
    assert recovered_r1["usage"]["model_calls"] == 2
    assert recovered_r1["usage"]["estimated_cost_usd"] > 0

    # Verify Agy stats, quota pools, and unified token stats all include recovered runs.
    stats = svc2.ledger.stats(window_hours=24, profile_id="default")
    assert stats["total_runs"] == 2
    assert stats["model_calls"] == 3
    assert stats["total_tokens"] == 45_600
    assert stats["estimated_cost_usd"] > 0

    pools = {p["model_group"]: p for p in svc2.ledger.quota_pools(profile_id="default")}
    assert pools["gemini-4"]["window_5h_pct"] > 0
    assert pools["gemini-4"]["estimated_cost_7d_usd"] > 0

    token_summary = tokens_route._aggregate_agy_ledger(db)
    assert token_summary["available"] is True
    assert token_summary["all_time"]["input"] == 13_000
    assert token_summary["all_time"]["cache_read"] == 32_000
    assert token_summary["all_time"]["output"] == 600
    assert token_summary["all_time"]["requests"] == 3

    # Running startup recovery or refresh again is strictly idempotent.
    assert svc2.recover_orphaned_runs() == 0
    assert svc2.refresh(s1, "run-orphan-1")["usage"]["input_tokens"] == 42_000
    assert svc2.ledger.stats(window_hours=24, profile_id="default")["total_tokens"] == 45_600


def test_mid_run_usage_snapshots_persist_and_survive_exception_cancel_race_and_orphan(tmp_path, monkeypatch):
    import json
    import sqlite3
    from server.routes import tokens as tokens_route
    from server.services import agy_profile

    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    app_dir = agy_profile.workspace_app_data_dir()

    snap1_started = threading.Event()
    proceed_to_error = threading.Event()
    snap_slices = [{
        "bucket_at": "2026-11-30T02:00:00+00:00",
        "created_at": "2026-11-30T02:05:00+00:00",
        "model": "gemini-4-hydrogen",
        "display_name": "Gemini 4 Hydrogen",
        "role": "model",
        "calls": 2,
        "input_tokens": 5_000,
        "output_tokens": 250,
        "cache_read_tokens": 2_000,
        "cache_write_tokens": 0,
        "thinking_tokens": 0,
        "estimated_cost_usd": 0.02,
        "pricing_source": "catalog",
    }]

    class SnapshotErrorRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, ws):
            worker = super().get_worker(db_key, profile_id, sid, ws)

            def _run_turn(*, on_turn_prepared=None, on_usage_snapshot=None, **kw):
                on_turn_prepared({
                    "conversation_id": "conv-snap-err",
                    "turn_start_index": 0,
                    "transcript_offset": 0,
                    "descendant_offsets": {},
                    "effective_model": "gemini-4-hydrogen-high",
                })
                on_usage_snapshot({
                    "input_tokens": 5_000,
                    "output_tokens": 250,
                    "cache_read_tokens": 2_000,
                    "model_calls": 2,
                    "estimated_cost_usd": 0.02,
                    "model_breakdown": [{
                        "model": "gemini-4-hydrogen",
                        "display_name": "Gemini 4 Hydrogen",
                        "role": "model",
                        "calls": 2,
                        "input_tokens": 5_000,
                        "output_tokens": 250,
                        "cache_read_tokens": 2_000,
                        "cache_write_tokens": 0,
                        "thinking_tokens": 0,
                        "estimated_cost_usd": 0.02,
                        "pricing_source": "catalog",
                    }],
                    "_usage_slices": list(snap_slices),
                })
                snap1_started.set()
                proceed_to_error.wait(3.0)
                raise engine.AntiError(500, "mid-run boom")

            worker.run_turn = _run_turn
            return worker

    db = tmp_path / "anti_mid_run_snapshot.sqlite"
    svc = engine.AntiSessions(db, SnapshotErrorRuntime())
    sid = svc.create("project", title="长任务实时统计")["id"]
    run = svc.submit(sid, "op-snap-err", "run long task")
    rid = run["id"]
    assert snap1_started.wait(2.0)

    # Mid-run while still running: run.usage, ledger.stats, and tokens._aggregate_agy_ledger reflect snapshot;
    # internal `_usage_slices` is stripped from runs.usage_json.
    mid = svc.run(sid, rid)
    assert mid["status"] == "running"
    assert mid["usage"]["input_tokens"] == 5_000
    assert mid["usage"]["model_calls"] == 2
    assert "_usage_slices" not in mid["usage"]
    mid_stats = svc.ledger.stats(window_hours=0, profile_id="default")
    assert mid_stats["active_runs"] == 1
    assert mid_stats["failed_runs"] == 0
    assert mid_stats["total_tokens"] == 5_250
    tok = tokens_route._aggregate_agy_ledger(db)
    assert tok["all_time"]["total"] == 5_250

    # Release -> AntiError thrown -> snapshot is preserved (not zeroed!) and ledger transitions to cli_error.
    proceed_to_error.set()
    deadline = time.monotonic() + 3.0
    after_err = None
    err_stats = None
    while time.monotonic() < deadline:
        after_err = svc.run(sid, rid)
        if after_err["status"] == "cli_error":
            # The terminal run row commits before the usage ledger is finalized.
            err_stats = svc.ledger.stats(window_hours=0, profile_id="default")
            if err_stats["failed_runs"] == 1:
                break
        time.sleep(0.02)
    assert after_err is not None and after_err["status"] == "cli_error"
    assert after_err["usage"]["input_tokens"] == 5_000
    assert after_err["usage"]["model_calls"] == 2
    assert err_stats is not None
    assert err_stats["active_runs"] == 0
    assert err_stats["failed_runs"] == 1
    assert err_stats["total_tokens"] == 5_250

    # Force-cancel race test: _on_usage_snapshot arriving after _force_finalize_cancelled must not revert ledger to running.
    race_prepared = threading.Event()
    race_release = threading.Event()
    captured_cb: dict = {}

    class CancelRaceRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, s_id, ws):
            worker = super().get_worker(db_key, profile_id, s_id, ws)

            def _run_turn(*, on_usage_snapshot=None, **kw):
                captured_cb["snap"] = on_usage_snapshot
                on_usage_snapshot({"input_tokens": 1_000, "output_tokens": 50, "model_calls": 1})
                race_prepared.set()
                race_release.wait(3.0)
                return {"status": "cli_error", "error": "killed", "usage": {}}

            worker.run_turn = _run_turn
            return worker

    svc_race = engine.AntiSessions(db, CancelRaceRuntime())
    r2 = svc_race.submit(sid, "op-cancel-race", "cancel race")
    assert race_prepared.wait(2.0)
    svc_race._force_finalize_cancelled(r2["id"])
    # Now fire stale in-flight snapshot callback after cancelled!
    captured_cb["snap"]({"input_tokens": 2_000, "output_tokens": 100, "model_calls": 2})
    race_release.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        with sqlite3.connect(db) as c:
            row = c.execute("SELECT status, input_tokens FROM usage_ledger WHERE run_id=?", (r2["id"],)).fetchone()
            r_row = c.execute("SELECT status, usage_json FROM runs WHERE id=?", (r2["id"],)).fetchone()
        if r_row and r_row[0] == "cancelled" and not svc_race._local_runs:
            break
        time.sleep(0.02)
    with sqlite3.connect(db) as c:
        row = c.execute("SELECT status, input_tokens FROM usage_ledger WHERE run_id=?", (r2["id"],)).fetchone()
        r_row = c.execute("SELECT status, usage_json FROM runs WHERE id=?", (r2["id"],)).fetchone()
    assert r_row[0] == "cancelled"
    assert json.loads(r_row[1])["input_tokens"] == 1_000
    assert row[0] == "cancelled"
    assert row[1] == 1_000

    # Orphan recovery with existing mid-run snapshot picks up newer tail steps; and when disk is gone, transitions ledger to cli_error.
    cid_o = "cccccccc-dddd-eeee-ffff-000000000000"
    log_o = app_dir / "brain" / cid_o / ".system_generated" / "logs" / "transcript.jsonl"
    log_o.parent.mkdir(parents=True, exist_ok=True)
    log_o.write_text(json.dumps({
        "type": "PLANNER_RESPONSE",
        "step_index": 1,
        "model": "gemini-4-neon",
        "input_tokens": 3_000,
        "output_tokens": 200,
        "created_at": "2026-11-30T03:00:00Z",
    }) + "\n", encoding="utf-8")
    (app_dir / "conversations").mkdir(parents=True, exist_ok=True)
    c_o = sqlite3.connect(app_dir / "conversations" / f"{cid_o}.db")
    c_o.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    c_o.execute("INSERT INTO steps VALUES (1, 15, ?)", (b"s1",))
    c_o.commit()
    c_o.close()
    cursor_o = {
        "conversation_id": cid_o,
        "turn_start_index": 0,
        "transcript_offset": 0,
        "descendant_offsets": {},
        "effective_model": "gemini-4-neon-high",
    }
    snap_only = json.dumps({"input_tokens": 1_000, "output_tokens": 50, "model_calls": 1})
    with sqlite3.connect(db) as c:
        c.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,model,effort,mode,permission_mode,profile_id,usage_json,started_at,recovery_cursor_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run-orphan-with-snap", sid, "op-osnap", "orphan", "running", "gemini-4-neon-high", "high", "accept-edits", "auto", "default", snap_only, "2026-11-30T03:00:00Z", json.dumps(cursor_o)),
        )
        c.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,model,effort,mode,permission_mode,profile_id,started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("run-orphan-no-disk", sid, "op-onodisk", "nodisk", "running", "gemini-4-neon-high", "high", "accept-edits", "auto", "default", "2026-11-30T03:00:00Z"),
        )
    svc.ledger.record_run("run-orphan-no-disk", "gemini-4-neon-high", "running", input_tokens=900, output_tokens=40, model_calls=1)

    svc2 = engine.AntiSessions(db, FakeRuntime())
    assert svc2.recover_orphaned_runs() == 2
    rec_snap = svc2.run(sid, "run-orphan-with-snap")
    assert rec_snap["status"] == "cli_error"
    assert rec_snap["usage"]["input_tokens"] == 3_000
    with sqlite3.connect(db) as c:
        no_disk_row = c.execute("SELECT status, input_tokens FROM usage_ledger WHERE run_id='run-orphan-no-disk'").fetchone()
    assert no_disk_row == ("cli_error", 900)











def test_legacy_auto_db_migration_and_session_level_approvals_api(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "anti.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    # Pre-seed legacy DB with impure `permission_mode = 'auto'` rows across all 3 tables
    eng_seed = engine.AntiSessions(db, FakeRuntime())
    with eng_seed.connect() as conn, conn:
        conn.execute(
            "INSERT INTO sessions (id,project,workspace,title,updated_at,model,effort,mode,permission_mode) VALUES (?,?,?,?,?,?,?,?,?)",
            ("s-old-edit", "project", str(workspace), "Legacy Edit", "2026-11-28T00:00:00Z", "gemini-4-hydrogen-high", "high", "accept-edits", "auto"),
        )
        conn.execute(
            "INSERT INTO sessions (id,project,workspace,title,updated_at,model,effort,mode,permission_mode) VALUES (?,?,?,?,?,?,?,?,?)",
            ("s-old-plan", "project", str(workspace), "Legacy Plan", "2026-11-28T00:00:00Z", "gemini-4-hydrogen-high", "high", "plan", "auto"),
        )
        conn.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,mode,permission_mode,started_at) VALUES (?,?,?,?,?,?,?,?)",
            ("r-old", "s-old-edit", "op1", "hi", "success", "accept-edits", "auto", "2026-11-28T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO queued_prompts (id,session_id,position,prompt,mode,permission_mode,created_at) VALUES (?,?,?,?,?,?,?)",
            ("q-old", "s-old-edit", 0, "later", "accept-edits", "auto", "2026-11-28T00:00:00Z"),
        )
    # Force schema re-check as on fresh restart
    engine.AntiSessions._initialized_dbs.clear()

    class SessionApprovalRuntime(FakeRuntime):
        def __init__(self):
            super().__init__()
            self.pending_map = {
                "s-old-edit": [
                    {
                        "id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "title": "cargo test",
                        "details": "cargo test",
                        "prompt_type": "approval",
                        "tool_kind": "execute",
                        "allow_always": True,
                        "source_subagent_id": "535ad909-1f69-46ab-8c96-0eaf54280a0d",
                        "source_subagent_label": "PermTester",
                        "persistable_rule": "command(cargo test)",
                    }
                ]
            }
            self.decisions = []

        def session_pending_approvals(self, db_key, session_id):
            return list(self.pending_map.get(session_id, []))

        def approve_session(self, db_key, session_id, approval_id, decision, option_id=None, *, persist=False):
            items = self.pending_map.get(session_id, [])
            for idx, item in enumerate(items):
                if item["id"] == approval_id:
                    items.pop(idx)
                    self.decisions.append((session_id, approval_id, decision, persist))
                    return True
            return False

    runtime = SessionApprovalRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda profile_id=None: nullcontext(profile_id or "default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        rows = {r["id"]: r for r in client.get("/api/anti/sessions").json()}
        assert rows["s-old-edit"]["permission_mode"] == "auto-accept-edits"
        assert rows["s-old-plan"]["permission_mode"] == "approval-required"
        assert len(rows["s-old-edit"]["pending_approvals"]) == 1
        assert rows["s-old-edit"]["pending_approvals"][0]["source_subagent_label"] == "PermTester"

        # Verify runs & queue migrated in place too
        assert client.get("/api/anti/sessions/s-old-edit/runs").json()[0]["permission_mode"] == "auto-accept-edits"
        assert client.get("/api/anti/sessions/s-old-edit/queue").json()["items"][0]["permission_mode"] == "auto-accept-edits"

        # Session-level approval list + decision with persist=True
        listed = client.get("/api/anti/sessions/s-old-edit/approvals")
        assert listed.status_code == 200
        assert len(listed.json()) == 1
        decided = client.post(
            "/api/anti/sessions/s-old-edit/approvals/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            json={"decision": "allow_always", "persist": True},
            headers={"Origin": "http://localhost:5173", "X-GA-Hub-Action": "approve-agy"},
        )
        assert decided.status_code == 200
        assert decided.json() == []
        assert runtime.decisions == [("s-old-edit", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "allow_always", True)]

        # Rejects removed impure `auto` on new session creation with 422
        bad = client.post(
            "/api/anti/sessions",
            json={"project": "project", "title": "Bad", "permission_mode": "auto"},
        )
        assert bad.status_code == 422


def test_task_steps_event_persists_on_session_and_clears_completed_on_next_submit(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "anti_steps.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    runtime = FakeRuntime()
    turn_counter = {"n": 0}

    def steps_run_turn(self, *, on_event, **kwargs):
        turn_counter["n"] += 1
        if turn_counter["n"] == 1:
            on_event({
                "seq": 1,
                "type": "steps.update",
                "steps": [
                    {"title": "Step A", "status": "done"},
                    {"title": "Step B", "status": "done"},
                ],
                "focus": "Finishing phase",
            })
        return {
            "status": "success",
            "conversation_id": "conv-steps",
            "answer": f"ok-{turn_counter['n']}",
            "usage": {},
        }

    monkeypatch.setattr(FakeWorker, "run_turn", steps_run_turn)
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "Steps"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-s1", "prompt": "do steps"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")["status"] == "success"

        # Event persisted in run_events and latest checklist persisted on session
        evts = client.get(f"/api/anti/sessions/{sid}/runs/{r1['id']}/events").json()
        assert any(e["type"] == "steps.update" and len(e["steps"]) == 2 for e in evts)
        sess = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess["task_steps"] == [
            {"title": "Step A", "status": "done"},
            {"title": "Step B", "status": "done"},
        ]
        assert sess["task_focus"] == "Finishing phase"

        # Submitting a fresh turn after a fully completed checklist clears the stale completed checklist
        r2 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-s2", "prompt": "new task"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")["status"] == "success"
        sess_after = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess_after["task_steps"] == []
        assert sess_after["task_focus"] is None


def test_p0_context_window_artifacts_file_line_fragment_and_mcp_bridge(tmp_path, monkeypatch):
    from server.services import agy_profile, file_resolution

    # 1. file_resolution strips #L10-L20 on bare paths too
    assert file_resolution.normalize("server/routes/anti.py#L10-L20") == "server/routes/anti.py"
    assert file_resolution.normalize("file:///D:/study/GA-Hub/foo.py#L42") == "D:/study/GA-Hub/foo.py"

    # 2. Host MCP config and plugins are bridged into isolated workspace
    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    fake_home = tmp_path / "host_home"
    (fake_home / ".gemini" / "config" / "plugins" / "demo-plugin").mkdir(parents=True)
    (fake_home / ".gemini" / "config" / "mcp_config.json").write_text('{"mcpServers":{"demo":{}}}', encoding="utf-8")
    monkeypatch.setattr(agy_profile.Path, "home", staticmethod(lambda: fake_home))
    dest_gemini = tmp_path / "isolated_gemini"
    agy_profile.sync_user_customizations_to(dest_gemini)
    assert (dest_gemini / "config" / "mcp_config.json").read_text(encoding="utf-8") == '{"mcpServers":{"demo":{}}}'
    assert (dest_gemini / "config" / "plugins" / "demo-plugin").is_dir()

    # 3. Context window persistence + Artifacts listing & safe preview endpoint
    monkeypatch.delenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", raising=False)
    monkeypatch.setattr(agy_profile._paths, "CONFIG_FILE", tmp_path / "admin" / "config.json")
    agy_profile._paths.reset_config_cache()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "anti_p0.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "admin")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    conv_uuid = "55555555-5555-5555-5555-555555555555"
    brain_dir = agy_profile.workspace_app_data_dir() / "brain" / conv_uuid
    brain_dir.mkdir(parents=True, exist_ok=True)
    (brain_dir / "design_plan.md").write_text("# Plan\n\n- Step 1\n", encoding="utf-8")

    runtime = FakeRuntime()

    def ctx_run_turn(self, *, on_event, **kwargs):
        on_event({"seq": 1, "type": "context.update", "used": 800000, "size": 1000000})
        return {"status": "success", "conversation_id": conv_uuid, "answer": "done", "usage": {}}

    monkeypatch.setattr(FakeWorker, "run_turn", ctx_run_turn)
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "P0"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-p0", "prompt": "check"}).json()
        r1_term = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")
        assert r1_term["status"] == "success"
        assert [a["name"] for a in r1_term["artifacts"]] == ["design_plan.md"]

        sess = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess["context_used"] == 800000
        assert sess["context_size"] == 1000000
        assert [a["name"] for a in sess["artifacts"]] == ["design_plan.md"]

        # Subsequent run touching no artifacts records empty per-run artifacts; third run writing a new file records only that file.
        turn_phase = {"n": 1}

        def multi_turn(self, *, on_event, **kwargs):
            turn_phase["n"] += 1
            if turn_phase["n"] == 3:
                (brain_dir / "walkthrough.md").write_text("# Walkthrough\n", encoding="utf-8")
            return {"status": "success", "conversation_id": conv_uuid, "answer": f"done-{turn_phase['n']}", "usage": {}}

        monkeypatch.setattr(FakeWorker, "run_turn", multi_turn)
        r2 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-p0-2", "prompt": "chat"}).json()
        r2_term = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")
        assert r2_term["artifacts"] == []

        r3 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-p0-3", "prompt": "report"}).json()
        r3_term = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r3['id']}")
        assert [a["name"] for a in r3_term["artifacts"]] == ["walkthrough.md"]

        # Simulate legacy run row (artifacts_json IS NULL) -> returns [].
        svc = engine.AntiSessions(db, runtime)
        with svc.connect() as conn, conn:
            conn.execute("UPDATE runs SET artifacts_json=NULL WHERE id=?", (r1["id"],))
        history_rows = client.get(f"/api/anti/sessions/{sid}/runs").json()
        assert next(row for row in history_rows if row["id"] == r1["id"])["artifacts"] == []

        art = client.get(f"/api/anti/sessions/{sid}/artifacts/design_plan.md")
        assert art.status_code == 200
        assert "# Plan" in art.json()["content"]

        # Reject path traversal / non-markdown artifact names
        assert client.get(f"/api/anti/sessions/{sid}/artifacts/secret.txt").status_code == 400


def test_p1_semantic_auto_title_and_question_cancel_decision(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "anti_p1.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "admin")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    turn_num = {"n": 0}
    recorded_approvals: list[tuple[str, str, str | None]] = []
    release_turn = threading.Event()
    turn_waiting = threading.Event()
    approval_id = "11223344556677889900aabbccddeeff"

    class TitleAndCancelRuntime(FakeRuntime):
        def approve_turn(self, db_key, rid, aid, decision, option_id=None, persist=False):
            recorded_approvals.append((aid, decision, option_id))
            release_turn.set()
            return True

        def approve_session(self, db_key, sid, aid, decision, option_id=None, persist=False):
            recorded_approvals.append((aid, decision, option_id))
            return True

    runtime = TitleAndCancelRuntime()

    def p1_run_turn(self, *, on_event, **kwargs):
        turn_num["n"] += 1
        if turn_num["n"] == 1:
            on_event({"seq": 0, "type": "session.title", "title": "Semantic Auth Review"})
            return {"status": "success", "conversation_id": "conv-p1", "answer": "ok1", "usage": {}}
        if turn_num["n"] == 2:
            on_event({"seq": 0, "type": "session.title", "title": "Should Not Overwrite Manual"})
            return {"status": "success", "conversation_id": "conv-p1", "answer": "ok2", "usage": {}}
        turn_waiting.set()
        release_turn.wait(timeout=3.0)
        return {"status": "success", "conversation_id": "conv-p1", "answer": "ok3", "usage": {}}

    monkeypatch.setattr(FakeWorker, "run_turn", p1_run_turn)
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        # 1. Auto-titled session (empty initial title) upgrades to semantic title from session_info_update
        sid = client.post("/api/anti/sessions", json={"project": "project"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-t1", "prompt": "帮我查一下登录问题"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")["status"] == "success"
        sess1 = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess1["title"] == "Semantic Auth Review"

        # 2. Manual rename locks title_manual=1 so subsequent session.title events do NOT overwrite it
        renamed = client.patch(f"/api/anti/sessions/{sid}", json={"title": "我的固定标题"})
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "我的固定标题"
        r2 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-t2", "prompt": "继续"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")["status"] == "success"
        sess2 = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess2["title"] == "我的固定标题"

        # 3. Run-level and session-level approval endpoints both accept decision="cancel"
        r3 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-t3", "prompt": "ask"}).json()
        assert turn_waiting.wait(timeout=2.0)
        headers = {"Origin": "http://127.0.0.1:8000", "Host": "127.0.0.1:8000", "X-GA-Hub-Action": "approve-agy"}
        resp_run = client.post(
            f"/api/anti/sessions/{sid}/runs/{r3['id']}/approval",
            json={"approval_id": approval_id, "decision": "cancel"},
            headers=headers,
        )
        assert resp_run.status_code == 200
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r3['id']}")["status"] == "success"

        resp_sess = client.post(
            f"/api/anti/sessions/{sid}/approvals/{approval_id}",
            json={"decision": "cancel"},
            headers=headers,
        )
        assert resp_sess.status_code == 200
        assert recorded_approvals == [(approval_id, "cancel", None), (approval_id, "cancel", None)]


def test_p1_current_mode_update_syncs_session_mode_and_preserves_permission(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "anti_p1_mode.sqlite"
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "admin")
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    published: list[dict] = []
    monkeypatch.setattr(engine.AntiSessions, "_publish_anti_runtime", staticmethod(lambda payload: published.append(dict(payload))))

    turn_num = {"n": 0}
    runtime = FakeRuntime()

    def mode_run_turn(self, *, on_event, **kwargs):
        turn_num["n"] += 1
        if turn_num["n"] == 1:
            on_event({"seq": 0, "type": "session.mode", "mode": "plan", "raw_mode_id": "plan"})
            return {"status": "success", "conversation_id": "conv-mode", "answer": "planned", "usage": {}}
        on_event({"seq": 0, "type": "session.mode", "mode": "accept-edits", "raw_mode_id": "accept-edits"})
        return {"status": "success", "conversation_id": "conv-mode", "answer": "edited", "usage": {}}

    monkeypatch.setattr(FakeWorker, "run_turn", mode_run_turn)
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post(
            "/api/anti/sessions",
            json={"project": "project", "mode": "accept-edits", "permission_mode": "full-access"},
        ).json()["id"]

        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-m1", "prompt": "/plan design"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")["status"] == "success"
        sess1 = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess1["mode"] == "plan"
        assert sess1["permission_mode"] == "full-access"
        assert any(p.get("session_id") == sid and p.get("mode") == "plan" for p in published)

        r2 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-m2", "prompt": "proceed"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r2['id']}")["status"] == "success"
        sess2 = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess2["mode"] == "accept-edits"
        assert sess2["permission_mode"] == "full-access"
        assert any(p.get("session_id") == sid and p.get("mode") == "accept-edits" for p in published)


def test_p1_workspace_permission_allowlist_list_remove_and_clear(tmp_path, monkeypatch):
    from server.services import agy_profile

    monkeypatch.setattr(agy_profile._paths, "ADMIN_DATA", tmp_path / "admin")
    agy_profile.ensure_workspace_ready()
    assert agy_profile.append_workspace_permission_allow("run(git status)") is True
    assert agy_profile.append_workspace_permission_allow("run(npm test)") is True

    app = FastAPI()
    app.include_router(anti.router)
    headers = {"Origin": "http://127.0.0.1:8000", "Host": "127.0.0.1:8000", "X-GA-Hub-Action": "approve-agy"}
    with TestClient(app) as client:
        listed = client.get("/api/anti/permissions/allowlist")
        assert listed.status_code == 200
        assert listed.json()["rules"] == ["run(git status)", "run(npm test)"]

        # Missing action header must be rejected (CSRF/action guard)
        assert client.delete("/api/anti/permissions/allowlist?rule=run(git status)").status_code == 403

        # Remove single rule
        removed_one = client.delete(
            "/api/anti/permissions/allowlist",
            params={"rule": "run(git status)"},
            headers=headers,
        )
        assert removed_one.status_code == 200
        assert removed_one.json()["rules"] == ["run(npm test)"]

        # Clear remaining rules
        cleared = client.delete("/api/anti/permissions/allowlist", headers=headers)
        assert cleared.status_code == 200
        assert cleared.json()["rules"] == []
        assert client.get("/api/anti/permissions/allowlist").json()["rules"] == []


def test_audit_p0_delete_protects_db_when_worker_protected_and_thread_broken_clears_all_profiles(tmp_path, monkeypatch):
    import pytest

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "anti_audit_p0.sqlite"
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    class ProtectedDeleteRuntime(FakeRuntime):
        def __init__(self):
            super().__init__()
            self.block_close = True

        def close_session(self, db_key, sid, force=False):
            if self.block_close and not force:
                raise engine.AntiError(409, "后台子代理仍在运行")
            super().close_session(db_key, sid)

    runtime = ProtectedDeleteRuntime()
    svc = engine.AntiSessions(db, runtime)
    s = svc.create("project", "受保护会话")
    sid = s["id"]

    # P0-5: When worker refuses close with 409, DB row MUST remain intact.
    with pytest.raises(engine.AntiError) as exc_info:
        svc.delete(sid)
    assert exc_info.value.status == 409
    assert svc.session(sid)["id"] == sid

    # P0-6: thread_broken clears ALL profile_conversations mappings for the session, not just current profile.
    with svc.connect() as conn, conn:
        conn.execute("UPDATE sessions SET conversation=? WHERE id=?", ("bad-conv-1", sid))
        conn.execute(
            "INSERT OR REPLACE INTO profile_conversations (session_id, profile_id, conversation) VALUES (?,?,?)",
            (sid, "profile-a", "bad-conv-1"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO profile_conversations (session_id, profile_id, conversation) VALUES (?,?,?)",
            (sid, "profile-b", "bad-conv-1"),
        )

    def broken_turn(self, **kwargs):
        return {
            "status": "cli_error",
            "conversation_id": "bad-conv-1",
            "error": "thinking signature invalid",
            "thread_broken": True,
            "usage": {},
        }

    monkeypatch.setattr(FakeWorker, "run_turn", broken_turn)
    run = svc.submit(sid, "op-broken", "trigger broken", profile_id="profile-b")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        cur = svc.run(sid, run["id"])
        if cur["status"] in engine.TERMINAL:
            break
        time.sleep(0.02)

    with svc.connect() as conn:
        assert conn.execute("SELECT conversation FROM sessions WHERE id=?", (sid,)).fetchone()[0] is None
        remaining_maps = conn.execute(
            "SELECT profile_id, conversation FROM profile_conversations WHERE session_id=?",
            (sid,),
        ).fetchall()
        assert remaining_maps == []

    # P1-4: events() enforces sid ownership even on live buffer.
    other = svc.create("project", "另一会话")
    key = (svc._db_key, "live-run-x")
    with svc._local_lock:
        svc._live_events[key] = [{"seq": 1, "type": "message.delta", "text": "secret"}]
        svc._live_run_sids[key] = sid
    try:
        assert svc.events(sid, "live-run-x")[0]["text"] == "secret"
        with pytest.raises(engine.AntiError) as owner_err:
            svc.events(other["id"], "live-run-x")
        assert owner_err.value.status == 404
    finally:
        with svc._local_lock:
            svc._live_events.pop(key, None)
            svc._live_run_sids.pop(key, None)

    # Once protection clears, delete succeeds cleanly.
    runtime.block_close = False
    svc.delete(sid)
    with pytest.raises(engine.AntiError) as gone_err:
        svc.session(sid)
    assert gone_err.value.status == 404


def test_update_preferences_hot_upgrades_live_worker_policy(tmp_path, monkeypatch):
    from server.services import anti_engine as engine

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (root, tmp_path / "artifacts"))

    policy_sync_calls: list[tuple[str, str, str | None, str | None]] = []

    class PolicyAwareRuntime:
        def __init__(self):
            self._pending = [{"id": "ap1", "title": "cargo test", "details": "cargo test", "prompt_type": "approval", "tool_kind": "execute", "allow_always": True}]

        def session_pending_approvals(self, db_key, session_id):
            return list(self._pending)

        def update_session_policy(self, db_key, session_id, *, mode=None, permission_mode=None):
            policy_sync_calls.append((db_key, session_id, mode, permission_mode))
            if permission_mode == "full-access":
                self._pending.clear()
                return {"applied": True, "requires_restart": False, "auto_approved": 1}
            return {"applied": True, "requires_restart": False, "auto_approved": 0}

    runtime = PolicyAwareRuntime()
    svc = engine.AntiSessions(tmp_path / "anti.db", runtime=runtime)
    sess = svc.create("proj", "热升级测试", mode="accept-edits", permission_mode="auto-accept-edits")
    assert len(sess["pending_approvals"]) == 1

    updated = svc.update_preferences(sess["id"], permission_mode="full-access")
    assert updated["permission_mode"] == "full-access"
    assert updated["pending_approvals"] == []
    assert policy_sync_calls == [(str(svc._db_key), sess["id"], "accept-edits", "full-access")]


def test_auto_title_respects_existing_and_is_one_shot_on_initial_turn(tmp_path, monkeypatch):
    import sqlite3
    from server.services import anti_engine as engine

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (root, tmp_path / "artifacts"))

    # 1. Simulate a pre-fix DB (post-f460f76) that already had title_manual=0 on existing titled sessions
    #    and had no title_source column yet.
    db_path = tmp_path / "legacy_anti.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, workspace TEXT NOT NULL,
                title TEXT NOT NULL, conversation TEXT, updated_at TEXT, profile_id TEXT,
                queue_pause_reason TEXT, model TEXT, effort TEXT, mode TEXT, permission_mode TEXT,
                task_steps_json TEXT, task_focus TEXT, context_used INTEGER, context_size INTEGER,
                title_manual INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE runs (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, operation TEXT NOT NULL,
                prompt TEXT NOT NULL, status TEXT NOT NULL, UNIQUE(session_id, operation)
            );
            INSERT INTO sessions (id, project, workspace, title, title_manual)
            VALUES ('legacy-named', 'proj', '/w', '我的老会话标题', 0);
            INSERT INTO sessions (id, project, workspace, title, title_manual)
            VALUES ('legacy-empty', 'proj', '/w', '', 0);
            """
        )

    svc = engine.AntiSessions(db_path, runtime=FakeRuntime())
    # Pre-existing titled session must be locked and never overwritten by auto-title.
    assert svc._apply_auto_title("legacy-named", "Hijacked English Title", status="running", run_id="r1") is False
    assert svc.session("legacy-named")["title"] == "我的老会话标题"
    # Pre-existing untitled session can still accept a one-shot auto-title, then locks.
    assert svc._apply_auto_title("legacy-empty", "First Auto Title", status="running", run_id="r2") is True
    assert svc.session("legacy-empty")["title"] == "First Auto Title"
    assert svc._apply_auto_title("legacy-empty", "Second Auto Title", status="running", run_id="r3") is False
    assert svc.session("legacy-empty")["title"] == "First Auto Title"

    # 2. Brand-new session created with explicit title is locked immediately.
    named = svc.create("proj", "明确命名会话")
    assert svc._apply_auto_title(named["id"], "Should Not Replace", status="running", run_id="r4") is False
    assert svc.session(named["id"])["title"] == "明确命名会话"

    # 3. Brand-new unnamed session: Turn 1 prompt placeholder upgrades ONCE to semantic auto-title,
    #    even if a subagent_wakeup continuation run exists, and never changes again afterward.
    s_auto = svc.create("proj")
    with svc.connect() as db, db:
        db.execute("UPDATE sessions SET title=?, title_source='prompt' WHERE id=?", ("初始提问占位", s_auto["id"]))
        db.execute(
            "INSERT INTO runs (id, session_id, operation, prompt, status) VALUES (?,?,?,?,?)",
            ("run-1", s_auto["id"], "op-1", "初始提问占位", "running"),
        )
        db.execute(
            "INSERT INTO runs (id, session_id, operation, prompt, status) VALUES (?,?,?,?,?)",
            ("run-wake", s_auto["id"], "subagent_wakeup:abc123", "", "running"),
        )
    assert svc._apply_auto_title(s_auto["id"], "Semantic First Title", status="running", run_id="run-1") is True
    assert svc.session(s_auto["id"])["title"] == "Semantic First Title"
    # Subsequent title updates (later in turn, idle, or next turn) must NOT overwrite.
    assert svc._apply_auto_title(s_auto["id"], "Later Topic Shift Title", status="idle", run_id=None) is False
    assert svc.session(s_auto["id"])["title"] == "Semantic First Title"

    # 4. Unnamed session whose Turn 1 kept prompt title without semantic update must NOT
    #    suddenly get renamed on Turn 2+.
    s_multi = svc.create("proj")
    with svc.connect() as db, db:
        db.execute("UPDATE sessions SET title=?, title_source='prompt' WHERE id=?", ("第一轮问题", s_multi["id"]))
        db.execute(
            "INSERT INTO runs (id, session_id, operation, prompt, status) VALUES (?,?,?,?,?)",
            ("m-run-1", s_multi["id"], "op-m1", "第一轮问题", "success"),
        )
        db.execute(
            "INSERT INTO runs (id, session_id, operation, prompt, status) VALUES (?,?,?,?,?)",
            ("m-run-2", s_multi["id"], "op-m2", "第二轮追问", "running"),
        )
    assert svc._apply_auto_title(s_multi["id"], "Late Turn 2 Title", status="running", run_id="m-run-2") is False
    assert svc.session(s_multi["id"])["title"] == "第一轮问题"

    # 5. Manual rename locks title_source='manual' and strips surrounding whitespace.
    renamed = svc.rename(s_multi["id"], "  手动固定标题  ")
    assert renamed["title"] == "手动固定标题"
    assert svc._apply_auto_title(s_multi["id"], "Never Overwrite Manual", status="running", run_id="m-run-2") is False
    assert svc.session(s_multi["id"])["title"] == "手动固定标题"


def test_run_event_bus_wait_async_wakes_cross_thread_and_cleans_up(tmp_path):
    import asyncio

    bus = engine._RunEventBus()
    key = (tmp_path / "async_bus.sqlite", "run-async")

    async def exercise():
        ver0 = bus.version(key)
        # 1. Timeout returns False and removes waiter cleanly.
        woke_timeout = await bus.wait_async(key, timeout=0.04, after_eph_seq=0, after_version=ver0)
        assert woke_timeout is False
        assert key not in bus._async_waiters

        # 2. Cross-thread notify wakes wait_async promptly without blocking an executor thread.
        def notify_soon():
            time.sleep(0.03)
            bus.notify(key, ephemeral={"seq": 0, "type": "approval.requested"})

        t = threading.Thread(target=notify_soon, daemon=True)
        t.start()
        t0 = time.monotonic()
        woke_signal = await bus.wait_async(key, timeout=2.0, after_eph_seq=0, after_version=ver0)
        elapsed = time.monotonic() - t0
        t.join(timeout=1.0)
        assert woke_signal is True
        assert elapsed < 0.5
        assert key not in bus._async_waiters

        # 3. Already-advanced version returns True immediately without sleeping.
        t1 = time.monotonic()
        woke_immediate = await bus.wait_async(key, timeout=2.0, after_eph_seq=0, after_version=ver0)
        assert woke_immediate is True
        assert (time.monotonic() - t1) < 0.2

    asyncio.run(exercise())


def test_events_stream_uses_async_wait_and_emits_keepalive(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))
    monkeypatch.setattr(anti, "_SSE_WAIT_SLICE", 0.02)
    monkeypatch.setattr(anti, "_SSE_KEEPALIVE_INTERVAL", 0.05)

    hold_release = threading.Event()
    entered = threading.Event()

    def slow_turn(self, **kwargs):
        entered.set()
        assert hold_release.wait(10.0), "test did not release the worker"
        kwargs["on_event"]({"seq": 1, "type": "step.update", "step": {"index": 0, "kind": "reply", "state": "DONE", "detail": "done-after-wait"}})
        return {"status": "success", "answer": "done-after-wait", "usage": {}}

    monkeypatch.setattr(FakeWorker, "run_turn", slow_turn)

    to_thread_targets: list[object] = []
    real_to_thread = asyncio.to_thread

    async def tracked_to_thread(func, /, *args, **kwargs):
        to_thread_targets.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(anti.asyncio, "to_thread", tracked_to_thread)

    sessions = engine.AntiSessions(tmp_path / "anti_sse_keepalive.sqlite", FakeRuntime())
    sid = sessions.create("project")["id"]
    run = sessions.submit(sid, "sse-keepalive-op", "hold for keepalive")
    assert entered.wait(2.0)

    monkeypatch.setattr(anti, "AntiSessions", lambda: sessions)

    async def consume_sse():
        request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
        response = await anti.events_stream(sid, run["id"], request, after=0)
        assert response.status_code == 200
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
            if chunk == ": keepalive\n\n":
                hold_release.set()
        return "".join(chunks)

    try:
        stream = asyncio.run(asyncio.wait_for(consume_sse(), timeout=5.0))
    finally:
        hold_release.set()

    assert ": keepalive\n\n" in stream
    assert "done-after-wait" in stream
    # Idle SSE wait must use _EVENT_BUS.wait_async, never blocking asyncio.to_thread on _EVENT_BUS.wait.
    assert engine._EVENT_BUS.wait not in to_thread_targets


def test_resolve_post_compact_context_and_compact_session_updates_context_used(tmp_path, monkeypatch):
    # Unit cases for post-compaction estimation vs real upstream shrunk context.update.
    assert engine._resolve_post_compact_context(
        prev_used=360_000,
        prev_size=1_000_000,
        latest_context=None,
        fallback_context=(360_000, 1_000_000),
        usage={"input_tokens": 360_000, "output_tokens": 5_000},
        answer="compressed summary",
    ) == (5_000 + engine._POST_COMPACT_BASE_OVERHEAD_TOKENS, 1_000_000)

    # Pre-compaction context.update emitted during compact must NOT keep stale 360k.
    assert engine._resolve_post_compact_context(
        prev_used=360_000,
        prev_size=1_000_000,
        latest_context=(358_000, 1_000_000),
        fallback_context=None,
        usage={"input_tokens": 358_000, "output_tokens": 4_200},
        answer="compressed summary",
    ) == (4_200 + engine._POST_COMPACT_BASE_OVERHEAD_TOKENS, 1_000_000)

    # Genuinely shrunk post-compaction context.update from ACP is preserved verbatim.
    assert engine._resolve_post_compact_context(
        prev_used=360_000,
        prev_size=1_000_000,
        latest_context=(22_000, 1_000_000),
        fallback_context=None,
        usage={"input_tokens": 360_000, "output_tokens": 5_000},
        answer="compressed summary",
    ) == (22_000, 1_000_000)

    # End-to-end /compact endpoint lowers session.context_used immediately and stays unchanged on failure.
    workspace = tmp_path / "project"
    workspace.mkdir(parents=True)
    db = tmp_path / "anti_compact_ctx.db"
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    phase = {"step": "normal"}

    def compact_run_turn(self, *, on_event, **kwargs):
        if phase["step"] == "normal":
            on_event({"seq": 1, "type": "context.update", "used": 250_000, "size": 1_000_000})
            return {"status": "success", "conversation_id": "conv-cmp", "answer": "done", "usage": {}}
        if phase["step"] == "compact_ok":
            return {
                "status": "success",
                "conversation_id": "conv-cmp",
                "answer": "保留的关键上下文",
                "usage": {"input_tokens": 250_000, "output_tokens": 4_500},
            }
        return {
            "status": "cli_error",
            "conversation_id": "conv-cmp",
            "error": "compact failed",
            "usage": {},
        }

    monkeypatch.setattr(FakeWorker, "run_turn", compact_run_turn)
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, FakeRuntime()))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sid = client.post("/api/anti/sessions", json={"project": "project", "title": "Compact Ctx"}).json()["id"]
        r1 = client.post(f"/api/anti/sessions/{sid}/runs", json={"operation": "op-1", "prompt": "hello"}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{r1['id']}")["status"] == "success"
        sess_before = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess_before["context_used"] == 250_000

        # Failing compact preserves existing context_used
        phase["step"] = "compact_fail"
        c_fail = client.post(f"/api/anti/sessions/{sid}/compact", json={}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{c_fail['id']}")["status"] == "cli_error"
        sess_after_fail = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess_after_fail["context_used"] == 250_000

        # Succeeding compact updates context_used to estimated post-compaction footprint
        phase["step"] = "compact_ok"
        c_ok = client.post(f"/api/anti/sessions/{sid}/compact", json={}).json()
        assert _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{c_ok['id']}")["status"] == "success"
        sess_after_ok = next(s for s in client.get("/api/anti/sessions").json() if s["id"] == sid)
        assert sess_after_ok["context_used"] == 4_500 + engine._POST_COMPACT_BASE_OVERHEAD_TOKENS
        assert sess_after_ok["context_size"] == 1_000_000


def test_anti_run_emits_translated_thought_ticker_and_summary(tmp_path, monkeypatch):
    import json
    import httpx
    from server.services import thought_translate

    workspace = tmp_path / "project"
    workspace.mkdir(parents=True)
    db = tmp_path / "anti_thought_sync.db"
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"]
        if "1句简短凝练" in prompt:
            text = "正在检查构建脚本。" if "First step" in prompt else "准备验证单测通过。"
        else:
            text = "检查构建脚本后验证了单测通过。"
        sse = (
            f'data: {json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=False)}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    translator = thought_translate.ThoughtTranslator(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    def run_with_thoughts(self, *, on_event, **kwargs):
        on_event({"seq": 1, "type": "step.update", "step": {"index": 0, "kind": "thought", "state": "ACTIVE", "text_delta": "First step checks build scripts carefully.\n\n"}})
        time.sleep(0.05)
        on_event({"seq": 2, "type": "step.update", "step": {"index": 0, "kind": "thought", "state": "ACTIVE", "text_delta": "Second step verifies pytest suite."}})
        on_event({"seq": 3, "type": "step.update", "step": {"index": 0, "kind": "thought", "state": "DONE"}})
        time.sleep(0.05)
        on_event({"seq": 4, "type": "message.delta", "text": "完成"})
        return {"status": "success", "conversation_id": "conv-t", "answer": "完成", "usage": {}}

    monkeypatch.setattr(FakeWorker, "run_turn", run_with_thoughts)
    svc = engine.AntiSessions(db, FakeRuntime(), thought_translator=translator)
    sess = svc.create("project", "Thought Sync")
    run = svc.submit(sess["id"], "op-t", "Check build and tests")
    for _ in range(100):
        cur = svc.run(sess["id"], run["id"])
        if cur["status"] in engine.TERMINAL:
            break
        time.sleep(0.02)
    assert cur["status"] == "success"

    evts = svc.events(sess["id"], run["id"])
    seqs = [e["seq"] for e in evts]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
    tickers = [e["step"]["thought_ticker"] for e in evts if isinstance(e.get("step"), dict) and e["step"].get("thought_ticker")]
    summaries = [e["step"]["thought_summary"] for e in evts if isinstance(e.get("step"), dict) and e["step"].get("thought_summary")]
    assert tickers and tickers[-1] == ["正在检查构建脚本。", "准备验证单测通过。"]
    assert summaries == ["检查构建脚本后验证了单测通过。"]


def test_anti_events_hydrates_legacy_thoughts_from_persistent_cache(tmp_path, monkeypatch):
    import asyncio
    import json
    import httpx
    from server.services import thought_translate

    workspace = tmp_path / "project"
    workspace.mkdir(parents=True)
    db = tmp_path / "anti_hydrate.db"
    cache_db = tmp_path / "thought_cache.sqlite3"
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    thought_text = "Inspecting legacy archive records and verifying persistent cache hydration."

    def run_without_summary(self, *, on_event, **kwargs):
        on_event({"seq": 1, "type": "step.update", "step": {"index": 0, "kind": "thought", "state": "ACTIVE", "text_delta": thought_text}})
        on_event({"seq": 2, "type": "step.update", "step": {"index": 0, "kind": "thought", "state": "DONE"}})
        on_event({"seq": 3, "type": "message.delta", "text": "done"})
        return {"status": "success", "conversation_id": "conv-h", "answer": "done", "usage": {}}

    monkeypatch.setattr(FakeWorker, "run_turn", run_without_summary)
    svc1 = engine.AntiSessions(db, FakeRuntime(), thought_translator=None)
    sess = svc1.create("project", "Legacy Hydrate")
    run = svc1.submit(sess["id"], "op-h", "Check legacy record")
    for _ in range(100):
        cur = svc1.run(sess["id"], run["id"])
        if cur["status"] in engine.TERMINAL:
            break
        time.sleep(0.02)
    assert cur["status"] == "success"
    raw_evts = svc1.events(sess["id"], run["id"])
    assert not any(isinstance(e.get("step"), dict) and e["step"].get("thought_summary") for e in raw_evts)

    # First on-demand translation populates persistent SQLite cache.
    def handler(_request: httpx.Request) -> httpx.Response:
        sse = (
            f'data: {json.dumps({"choices": [{"delta": {"content": "检查历史归档与持久化注入。"}}]}, ensure_ascii=False)}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    t1 = thought_translate.ThoughtTranslator(
        cache_db=cache_db,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    translated, cached = asyncio.run(t1.translate_text(thought_text, "summary"))
    assert translated == "检查历史归档与持久化注入。" and cached is False

    # After restart, opening the old run immediately returns hydrated thought_summary with zero LLM calls.
    def fail_handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("Should not invoke upstream LLM when persistent cache matches")

    t2 = thought_translate.ThoughtTranslator(
        cache_db=cache_db,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)),
    )
    svc2 = engine.AntiSessions(db, FakeRuntime(), thought_translator=t2)
    hydrated_evts = svc2.events(sess["id"], run["id"])
    summaries = [e["step"]["thought_summary"] for e in hydrated_evts if isinstance(e.get("step"), dict) and e["step"].get("thought_summary")]
    assert summaries == ["检查历史归档与持久化注入。"]


def test_run_history_exposes_persisted_references_and_attachments(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    doc = workspace / "audit-report.md"
    doc.write_text("# Audit\n", encoding="utf-8")
    monkeypatch.setattr(transfer._paths, "ADMIN_DATA", tmp_path / "data")
    monkeypatch.setattr(engine, "project", lambda name: (workspace.resolve(), (tmp_path / "artifacts").resolve()))

    transfer.FileTransfer().add(str(doc.resolve()), "chat", "s", None)
    expected_ref = {"id": 1, "path": str(doc.resolve())}
    db = tmp_path / "anti_refs.sqlite"
    runtime = FakeRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sess = client.post("/api/anti/sessions", json={"project": "project"}).json()
        sid = sess["id"]
        submitted = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={
                "operation": "op-ref-1",
                "prompt": "请审查附件",
                "references": [expected_ref],
            },
        )
        assert submitted.status_code == 200
        run_data = submitted.json()
        assert run_data["references"] == [expected_ref]

        completed = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{run_data['id']}")
        assert completed["references"] == [expected_ref]

        listed = client.get(f"/api/anti/sessions/{sid}/runs").json()
        assert listed[0]["references"] == [expected_ref]

        windowed = client.get(f"/api/anti/sessions/{sid}/runs/window").json()
        assert windowed["runs"][0]["references"] == [expected_ref]


def test_compact_run_persists_before_after_context_and_emits_phase_events(tmp_path, monkeypatch):
    from server.services import agy_runtime

    assert agy_runtime.RESUME_TIMEOUT >= 120.0

    # 1. AgySessionWorker.run_turn emits compact_phase lifecycle events for /compact without sticking post-settle
    worker = agy_runtime.AgySessionWorker(
        profile_id="default",
        session_id="s-compact-phase",
        workspace=tmp_path,
        executable="agy",
        version="1.5.20",
    )
    worker.acp_session_id = "acp-compact-1"
    worker.init_result = {"agentInfo": {"version": "1.5.20"}, "agentCapabilities": {}}
    worker.setup_result = {"sessionId": "acp-compact-1", "models": {"availableModels": []}}
    monkeypatch.setattr(worker, "ensure_started", lambda **kw: "acp-compact-1")
    monkeypatch.setattr(worker, "_apply_model_and_effort", lambda *a, **kw: ("gemini-4-neon", None))
    monkeypatch.setattr(worker, "_rpc", lambda *a, **kw: {})

    def _fake_send(frame):
        rid = frame.get("id")
        if rid is not None:
            with worker._rpc_lock:
                entry = worker._pending_rpcs.pop(rid, None)
            if entry is not None:
                entry[1]["result"] = {"stopReason": "end_turn"}
                entry[0].set()

    monkeypatch.setattr(worker, "_send_frame", _fake_send)
    phase_events: list[dict] = []
    res = worker.run_turn(
        run_id="run-compact-phase-1",
        prompt_text="/compact",
        model="gemini-4-neon",
        effort="high",
        mode="accept-edits",
        permission_mode="full-access",
        resume_conversation="acp-compact-1",
        add_dirs=(),
        staged_paths=[],
        attachments=[],
        allowed_roots=[tmp_path],
        on_event=phase_events.append,
    )
    assert res["status"] == "success"
    phase_kinds = [
        e["step"].get("wait_kind")
        for e in phase_events
        if e.get("type") == "step.update" and isinstance(e.get("step"), dict) and e["step"].get("tool") == "compact_phase"
    ]
    assert "resuming" in phase_kinds
    assert "preparing" in phase_kinds
    assert "compacting" in phase_kinds
    assert "done" in phase_kinds

    # 2. Successful /compact run records context_before_tokens and context_after_tokens in usage
    workspace = tmp_path / "project_compact"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace.resolve(), (tmp_path / "artifacts").resolve()))
    monkeypatch.setattr(engine.agy_profile, "resolve_auto_compact_trigger_tokens", lambda: None)

    class CompactUsageRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, ws, **kwargs):
            base_worker = super().get_worker(db_key, profile_id, sid, ws, **kwargs)
            orig_run_turn = base_worker.run_turn

            def _run_turn(**turn_kwargs):
                prompt = str(turn_kwargs.get("prompt_text") or "")
                on_event = turn_kwargs.get("on_event")
                if prompt.strip().lower().startswith("/compact"):
                    if callable(on_event):
                        on_event({
                            "seq": 1,
                            "type": "step.update",
                            "step": {
                                "index": -1,
                                "kind": "tool_call",
                                "state": "ACTIVE",
                                "tool": "compact_phase",
                                "wait_kind": "compacting",
                                "detail": "已发送压缩请求，正在整理上下文摘要…",
                            },
                        })
                        on_event({"seq": 2, "type": "context.update", "used": 320_000, "size": 1_048_576})
                    return {
                        "status": "success",
                        "conversation_id": "conv-compact-delta",
                        "answer": "",
                        "progress_messages": [],
                        "effective_model": "gemini-4-neon",
                        "fallback_notice": None,
                        "usage": {
                            "input_tokens": 314_000,
                            "output_tokens": 5_500,
                            "cache_read_tokens": 310_000,
                            "cache_write_tokens": 0,
                            "thinking_tokens": 0,
                            "model_calls": 1,
                        },
                    }
                if callable(on_event):
                    on_event({"seq": 1, "type": "context.update", "used": 320_000, "size": 1_048_576})
                return orig_run_turn(**turn_kwargs)

            base_worker.run_turn = _run_turn  # type: ignore[method-assign]
            return base_worker

    db = tmp_path / "anti_compact_delta.sqlite"
    runtime = CompactUsageRuntime()
    monkeypatch.setattr(anti, "AntiSessions", lambda: engine.AntiSessions(db, runtime))
    monkeypatch.setattr(anti.daemon, "submission", lambda: __import__("contextlib").nullcontext("default"))

    app = FastAPI()
    app.include_router(anti.router)
    with TestClient(app) as client:
        sess = client.post("/api/anti/sessions", json={"project": "project_compact"}).json()
        sid = sess["id"]
        first = client.post(
            f"/api/anti/sessions/{sid}/runs",
            json={"operation": "op-first", "prompt": "第一轮大上下文"},
        ).json()
        _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{first['id']}")

        comp = client.post(f"/api/anti/sessions/{sid}/compact", json={})
        assert comp.status_code == 200
        comp_done = _wait_terminal(client, f"/api/anti/sessions/{sid}/runs/{comp.json()['id']}")
        assert comp_done["status"] == "success"
        usage = comp_done["usage"]
        assert usage["context_before_tokens"] == 320_000
        assert usage["context_after_tokens"] == 18_000
        assert usage["context_after_tokens"] < usage["context_before_tokens"]


def test_force_cancel_and_orphan_recover_process_outputs_from_run_events(tmp_path, monkeypatch):
    import json
    import sqlite3

    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    published: list[dict] = []
    turn_started = threading.Event()
    release_turn = threading.Event()

    class RaceRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, workspace):
            worker = super().get_worker(db_key, profile_id, sid, workspace)

            def _run_turn(*, on_event=None, **kw):
                assert callable(on_event)
                on_event({
                    "seq": 1,
                    "type": "message.delta",
                    "text": "阶段一：已定位问题",
                    "step": {"index": 0, "kind": "agent_response", "state": "ACTIVE"},
                })
                on_event({
                    "seq": 2,
                    "type": "step.update",
                    "step": {"index": 1, "kind": "tool_call", "tool": "view_file", "state": "DONE"},
                })
                on_event({
                    "seq": 3,
                    "type": "message.delta",
                    "text": "阶段二：正在准备补丁",
                    "step": {"index": 2, "kind": "agent_response", "state": "ACTIVE"},
                })
                # agy_wait heartbeat must not falsely flush segment 2 into progress_messages.
                on_event({
                    "seq": 4,
                    "type": "step.update",
                    "step": {"index": 3, "kind": "tool_call", "tool": "agy_wait", "state": "ACTIVE"},
                })
                # Trigger immediate SQLite flush (mirrors periodic flush in live streaming).
                on_event({
                    "seq": 5,
                    "type": "context.update",
                    "used": 1000,
                    "size": 100000,
                })
                turn_started.set()
                release_turn.wait(3.0)
                return {
                    "status": "cancelled",
                    "conversation_id": "conv-recover-events",
                    "answer": "阶段二：正在准备补丁（补全尾字）",
                    "progress_messages": ["阶段一：已定位问题", "阶段二：中间补充"],
                    "effective_model": "gemini-4-hydrogen-high",
                    "usage": {},
                }

            worker.run_turn = _run_turn
            return worker

    db = tmp_path / "anti_recover_events.sqlite"
    svc = engine.AntiSessions(db, RaceRuntime())
    svc._publish_anti_runtime = published.append  # type: ignore[method-assign]
    sid = svc.create("project")["id"]
    rid = svc.submit(sid, "op-force-events", "run then force cancel")["id"]
    assert turn_started.wait(2.0)

    # Flush live event batch to SQLite (normalizer flushes on interval/batch; simulate persisted tail).
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with sqlite3.connect(db) as c:
            count = c.execute("SELECT COUNT(*) FROM run_events WHERE run_id=?", (rid,)).fetchone()[0]
        if count >= 4:
            break
        time.sleep(0.02)

    svc._force_finalize_cancelled(rid)
    cancelled_row = svc.run(sid, rid)
    assert cancelled_row["status"] == "cancelled"
    assert cancelled_row["progress_messages"] == ["阶段一：已定位问题"]
    assert cancelled_row["answer"] == "阶段二：正在准备补丁"

    # Let worker unwind: richer output upgrades DB and emits `run_updated` (not a second terminal transition).
    published.clear()
    release_turn.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if any(evt.get("event_kind") == "run_updated" for evt in published):
            break
        time.sleep(0.02)

    upgraded = svc.run(sid, rid)
    assert upgraded["progress_messages"] == ["阶段一：已定位问题", "阶段二：中间补充"]
    assert upgraded["answer"] == "阶段二：正在准备补丁（补全尾字）"
    assert [evt.get("event_kind") for evt in published] == ["run_updated"]

    # Orphan recovery also restores progress_messages and partial answer from run_events.
    orphan_rid = "run-orphan-ev"
    with sqlite3.connect(db) as c, c:
        c.execute(
            "INSERT INTO runs (id,session_id,operation,prompt,status,model,effort,references_json,profile_id,attachments_json,mode,permission_mode,started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (orphan_rid, sid, "op-orphan", "orphan", "running", "gemini-4-hydrogen-high", "high", "[]", "default", "[]", "accept-edits", "full-access", "2026-12-20T00:00:00+00:00"),
        )
        c.executemany(
            "INSERT INTO run_events (run_id, seq, payload_json) VALUES (?,?,?)",
            [
                (orphan_rid, 1, json.dumps({"seq": 1, "type": "message.delta", "text": "孤儿阶段输出", "step": {"index": 0, "kind": "agent_response", "state": "ACTIVE"}}, ensure_ascii=False)),
                (orphan_rid, 2, json.dumps({"seq": 2, "type": "step.update", "step": {"index": 1, "kind": "thought", "state": "DONE", "text_delta": "thinking"}}, ensure_ascii=False)),
                (orphan_rid, 3, json.dumps({"seq": 3, "type": "message.delta", "text": "孤儿半截尾文", "step": {"index": 2, "kind": "agent_response", "state": "ACTIVE"}}, ensure_ascii=False)),
            ],
        )
    assert svc._finalize_orphaned_run(sid, orphan_rid) is True
    orphan_row = svc.run(sid, orphan_rid)
    assert orphan_row["status"] == "cli_error"
    assert orphan_row["progress_messages"] == ["孤儿阶段输出"]
    assert orphan_row["answer"] == "孤儿半截尾文"


def test_force_cancel_backfill_drops_lower_worker_slices_when_existing_usage_wins(tmp_path, monkeypatch):
    import json
    import sqlite3

    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(engine, "project", lambda name: (workspace, tmp_path / "artifacts"))

    turn_started = threading.Event()
    release_turn = threading.Event()
    lower_usage = {
        "input_tokens": 100_000,
        "output_tokens": 1_000,
        "cache_read_tokens": 0,
        "model_calls": 1,
        "_usage_slices": [
            {
                "bucket_at": "2026-12-20T12:00:00+00:00",
                "created_at": "2026-12-20T12:01:00+00:00",
                "model": "gemini-helium",
                "display_name": "Gemini Helium",
                "role": "model",
                "calls": 1,
                "input_tokens": 100_000,
                "output_tokens": 1_000,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.1575,
                "pricing_source": "catalog",
            }
        ],
    }
    higher_usage = {
        "input_tokens": 500_000,
        "output_tokens": 5_000,
        "cache_read_tokens": 0,
        "model_calls": 3,
        "estimated_cost_usd": 0.7875,
        "model_breakdown": [
            {
                "model": "gemini-helium",
                "display_name": "Gemini Helium",
                "role": "model",
                "calls": 3,
                "input_tokens": 500_000,
                "output_tokens": 5_000,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "thinking_tokens": 0,
                "estimated_cost_usd": 0.7875,
                "pricing_source": "catalog",
            }
        ],
    }

    class StaleSliceRuntime(FakeRuntime):
        def get_worker(self, db_key, profile_id, sid, ws):
            worker = super().get_worker(db_key, profile_id, sid, ws)

            def _run_turn(**kw):
                turn_started.set()
                release_turn.wait(3.0)
                return {
                    "status": "cancelled",
                    "conversation_id": "conv-stale-slice",
                    "answer": "partial",
                    "effective_model": "gemini-helium-high",
                    "usage": dict(lower_usage),
                }

            worker.run_turn = _run_turn
            return worker

        def cancel_turn(self, db_path, run_id, *, force=False):
            return False

    db = tmp_path / "anti_stale_slice.sqlite"
    svc = engine.AntiSessions(db, StaleSliceRuntime())
    sid = svc.create("project")["id"]
    rid = svc.submit(sid, "op-stale-slice", "race stale slice")["id"]
    assert turn_started.wait(2.0)

    # Simulate _force_finalize_cancelled beating _run_background with higher recovered usage (without _usage_slices).
    with sqlite3.connect(db) as c, c:
        c.execute(
            "UPDATE runs SET status='cancelled', usage_json=?, finished_at=? WHERE id=?",
            (json.dumps(higher_usage, ensure_ascii=False), "2026-12-20T12:05:00+00:00", rid),
        )
    svc.ledger.record_run(
        rid,
        model="gemini-helium-high",
        status="cancelled",
        profile_id="default",
        input_tokens=higher_usage["input_tokens"],
        output_tokens=higher_usage["output_tokens"],
        model_calls=higher_usage["model_calls"],
        estimated_cost_usd=higher_usage["estimated_cost_usd"],
        model_breakdown=higher_usage["model_breakdown"],
    )

    worker_recorded = threading.Event()
    orig_record_run = svc.ledger.record_run

    def _spy_record_run(*args, **kwargs):
        res = orig_record_run(*args, **kwargs)
        worker_recorded.set()
        return res

    svc.ledger.record_run = _spy_record_run

    release_turn.set()
    assert worker_recorded.wait(3.0)

    with sqlite3.connect(db) as c:
        l_row = c.execute(
            "SELECT input_tokens, output_tokens, model_calls, estimated_cost_usd FROM usage_ledger WHERE run_id=?",
            (rid,),
        ).fetchone()
        m_row = c.execute(
            "SELECT SUM(input_tokens), SUM(output_tokens), SUM(calls), ROUND(SUM(estimated_cost_usd), 6) "
            "FROM usage_ledger_models WHERE run_id=?",
            (rid,),
        ).fetchone()

    assert l_row == (500_000, 5_000, 3, 0.7875)
    assert m_row == (500_000, 5_000, 3, 0.7875)


