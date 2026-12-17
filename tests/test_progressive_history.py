"""Contract tests for 3-layer progressive transcript loading across Chat, Conversations, and Agy."""
from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import _paths
from server.error_mapping import install_error_handlers
from server.routes import anti, conversations, sessions
from server.services import anti_engine, archive_messages, archive_summary_cache
from server.services.session_lifecycle import SessionLifecycle
from server.services.session_metadata import SessionMetadataStore
from server.services.ui_preferences_store import UiPreferencesStore


def _archive_turn(index: int, *, with_continuation: bool = True) -> str:
    sec = index % 50
    base = (
        f"=== Prompt === 2026-08-05 09:10:{sec:02d}\n"
        f'{{"role":"user","content":[{{"type":"text","text":"question {index}"}}]}}\n'
        f"=== Response === 2026-08-05 09:11:{sec:02d}\n"
    )
    if not with_continuation:
        return base + f"[{{'type': 'text', 'text': 'final answer {index}'}}]\n"
    return (
        base
        + f"[{{'type': 'text', 'text': '<thinking>step {index}</thinking>tool check {index}'}}]\n"
        + f"=== Prompt === 2026-08-05 09:12:{sec:02d}\n"
        + '{"role":"user","content":[]}\n'
        + f"=== Response === 2026-08-05 09:13:{sec:02d}\n"
        + f"[{{'type': 'text', 'text': 'final answer {index}'}}]\n"
    )


def _session_client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path / "admin_data")
    monkeypatch.setattr(sessions, "_project_names", UiPreferencesStore(tmp_path / "project_names.json"))
    archive_messages._build_archive_index.cache_clear()
    archive_messages._clear_summary_mem_cache() if hasattr(archive_messages, "_clear_summary_mem_cache") else None
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    app.include_router(conversations.router)
    app.state.session_lifecycle = SessionLifecycle(store=SessionMetadataStore(tmp_path / "sessions"))
    return TestClient(app)


@pytest.mark.requires_ga
def test_session_summary_outline_process_and_incremental_append(tmp_path: Path, monkeypatch) -> None:
    archive = tmp_path / "session_archive.txt"
    archive.write_text("".join(_archive_turn(i) for i in range(6)), encoding="utf-8")

    with _session_client(tmp_path, monkeypatch) as client:
        created = client.post("/api/sessions", json={"title": "Progressive"}).json()
        sid = created["id"]
        client.app.state.session_lifecycle.store.bind_archive(sid, archive)

        # Layer 1 + 2: summary tail window + full outline + ETag / 304
        resp = client.get(
            f"/api/sessions/{sid}/messages",
            params={"view": "summary", "turns": 2, "include_outline": "true"},
        )
        assert resp.status_code == 200
        etag = resp.headers.get("etag")
        assert etag and etag.startswith('W/"hub-history-')
        not_modified = client.get(
            f"/api/sessions/{sid}/messages",
            params={"view": "summary", "turns": 2, "include_outline": "true"},
            headers={"If-None-Match": etag},
        )
        assert not_modified.status_code == 304
        assert not_modified.headers.get("etag") == etag
        body = resp.json()
        assert body["total"] == 12
        assert body["has_more"] is True
        assert body["next_before"] == 8
        assert len(body["outline"]) == 6
        assert [item["ordinal"] for item in body["items"]] == [8, 9, 10, 11]

        assist = next(item for item in body["items"] if item["role"] == "assistant" and item["ordinal"] == 11)
        assert assist["summary_mode"] is True
        assert "final answer 5" in assist["content"]
        assert "tool check 5" not in assist["content"]
        assert assist["process_turn_count"] >= 1

        # Layer 3: fetch process turns on demand for an older turn
        proc_resp = client.get(f"/api/sessions/{sid}/messages/3/process")
        assert proc_resp.status_code == 200
        proc_body = proc_resp.json()
        assert proc_body["ordinal"] == 3
        assert len(proc_body["turns"]) >= 1
        assert any(
            "tool check 1" in (t.get("content") or "") or "tool check 1" in (t.get("rawContent") or "")
            for t in proc_body["turns"]
        )

        # Random jump using start ordinal
        jump_resp = client.get(
            f"/api/sessions/{sid}/messages",
            params={"view": "summary", "start": 2, "turns": 2},
        )
        assert jump_resp.status_code == 200
        jump_body = jump_resp.json()
        assert [item["ordinal"] for item in jump_body["items"]] == [2, 3, 4, 5]
        assert jump_body["has_more"] is True
        assert jump_body["next_before"] == 2
        assert jump_body["next_after"] == 6

        # Append one more turn -> tail increments while old outline prefix & cached groups persist, and ETag invalidates
        archive.write_text(archive.read_text(encoding="utf-8") + _archive_turn(6), encoding="utf-8")
        appended = client.get(
            f"/api/sessions/{sid}/messages",
            params={"view": "summary", "turns": 2, "include_outline": "true"},
            headers={"If-None-Match": etag},
        )
        assert appended.status_code == 200
        assert appended.headers.get("etag") != etag
        appended_body = appended.json()
        assert appended_body["total"] == 14
        assert len(appended_body["outline"]) == 7
        assert appended_body["outline"][-1]["label"].startswith("question 6")

        # Disk cache was populated under isolated ADMIN_DATA
        assert archive_summary_cache._db_path().is_file()

        # Non-existent ordinal returns clean 404 rather than 500 TypeError
        missing_proc = client.get(f"/api/sessions/{sid}/messages/9999/process")
        assert missing_proc.status_code == 404
        assert missing_proc.json()["detail"] == "未找到该消息的执行过程记录。"


def test_archive_summary_cache_lru_eviction_and_split_counters(tmp_path: Path, monkeypatch) -> None:
    import time
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path / "admin_lru")
    monkeypatch.setattr(archive_summary_cache, "_MAX_GROUP_ROWS", 2)
    monkeypatch.setattr(archive_summary_cache, "_PRUNE_INTERVAL", 3)
    monkeypatch.setattr(archive_summary_cache, "_GROUP_WRITE_COUNT", 0)
    monkeypatch.setattr(archive_summary_cache, "_INDEX_WRITE_COUNT", 0)

    archive_summary_cache.save_cached_group_summaries([
        ("h1", [{"role": "user", "content": "one"}]),
    ])
    time.sleep(0.01)
    archive_summary_cache.save_cached_group_summaries([
        ("h2", [{"role": "user", "content": "two"}]),
    ])
    time.sleep(0.01)

    # Reading h1 refreshes its last_used_at so h2 becomes oldest LRU
    hits = archive_summary_cache.load_cached_group_summaries(["h1"])
    assert "h1" in hits
    time.sleep(0.01)

    # Saving index entry increments only _INDEX_WRITE_COUNT, not _GROUP_WRITE_COUNT
    archive_summary_cache.save_cached_index("p", (1, 1, 1, 1, 10), {"k": 1})
    assert archive_summary_cache._INDEX_WRITE_COUNT == 1
    assert archive_summary_cache._GROUP_WRITE_COUNT == 2

    # 3rd group write triggers prune (_PRUNE_INTERVAL=3, _MAX_GROUP_ROWS=2) -> evicts cold h2, keeps hot h1 & h3
    archive_summary_cache.save_cached_group_summaries([
        ("h3", [{"role": "user", "content": "three"}]),
    ])
    remaining = archive_summary_cache.load_cached_group_summaries(["h1", "h2", "h3"])
    assert set(remaining.keys()) == {"h1", "h3"}


@pytest.mark.requires_ga
def test_conversation_summary_round_flat_and_process(tmp_path: Path, monkeypatch) -> None:
    archive = tmp_path / "conv_001.txt"
    archive.write_text("".join(_archive_turn(i) for i in range(5)), encoding="utf-8")

    with _session_client(tmp_path, monkeypatch) as client:
        monkeypatch.setattr(
            conversations,
            "archive_session_by_id",
            lambda cid: (str(archive), 0.0, "", 5) if cid == "conv_001.txt" else None,
        )

        round_resp = client.get(
            "/api/conversations/conv_001.txt/summary",
            params={"mode": "round", "turns": 2, "include_outline": "true"},
        )
        assert round_resp.status_code == 200
        conv_etag = round_resp.headers.get("etag")
        assert conv_etag and conv_etag.startswith('W/"hub-conv-summary-')
        conv_304 = client.get(
            "/api/conversations/conv_001.txt/summary",
            params={"mode": "round", "turns": 2, "include_outline": "true"},
            headers={"If-None-Match": conv_etag},
        )
        assert conv_304.status_code == 304
        assert conv_304.headers.get("etag") == conv_etag
        round_body = round_resp.json()
        assert round_body["id"] == "conv_001.txt"
        assert round_body["total"] == 10
        assert len(round_body["outline"]) == 5
        assert [item["ordinal"] for item in round_body["items"]] == [6, 7, 8, 9]
        assert round_body["has_more"] is True
        assert round_body["next_before"] == 6

        # Jump forward via start
        jump_resp = client.get(
            "/api/conversations/conv_001.txt/summary",
            params={"mode": "round", "start": 0, "turns": 2},
        )
        assert jump_resp.status_code == 200
        jump_body = jump_resp.json()
        assert [item["ordinal"] for item in jump_body["items"]] == [0, 1, 2, 3]
        assert jump_body["next_after"] == 4

        # Flat mode preserves full/desktop assistant raw content
        flat_resp = client.get(
            "/api/conversations/conv_001.txt/summary",
            params={"mode": "flat", "turns": 1},
        )
        assert flat_resp.status_code == 200
        flat_body = flat_resp.json()
        assert [item["ordinal"] for item in flat_body["items"]] == [8, 9]
        assert "final answer 4" in flat_body["items"][1]["content"]

        # Process endpoint
        proc_resp = client.get(
            "/api/conversations/conv_001.txt/process",
            params={"ordinal": 5},
        )
        assert proc_resp.status_code == 200
        proc_body = proc_resp.json()
        assert proc_body["ordinal"] == 5
        assert len(proc_body["turns"]) >= 1


def test_anti_runs_window_and_outline(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    artifacts = tmp_path / "artifacts"
    db = tmp_path / "anti.sqlite"

    class _StubRuntime:
        def active_turn_approval(self, _db_key, _run_id):
            return None

        def recover(self):
            return None

    monkeypatch.setattr(anti_engine, "project", lambda _name: (workspace, artifacts))
    sess_mgr = anti_engine.AntiSessions(db, _StubRuntime())
    monkeypatch.setattr(anti, "AntiSessions", lambda: sess_mgr)
    monkeypatch.setattr(anti.daemon, "submission", lambda: contextlib.nullcontext("default"))

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(anti.router)

    with TestClient(app) as client:
        session = client.post("/api/anti/sessions", json={"project": "proj"}).json()
        sid = session["id"]
        with sess_mgr.connect() as conn:
            for idx in range(7):
                conn.execute(
                    "INSERT INTO runs (id, session_id, operation, prompt, status, answer, started_at, finished_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"run-{idx}",
                        sid,
                        f"op-{idx}",
                        f"prompt line {idx}\nsecond line",
                        "success",
                        f"answer body {idx}",
                        f"2026-08-05T09:0{idx}:00Z",
                        f"2026-08-05T09:0{idx}:05Z",
                    ),
                )
            conn.commit()

        # Latest window of 3 with full outline
        tail = client.get(f"/api/anti/sessions/{sid}/runs/window", params={"limit": 3, "include_outline": "true"})
        assert tail.status_code == 200
        body = tail.json()
        assert body["total"] == 7
        assert body["start"] == 4
        assert body["end"] == 7
        assert body["has_more_before"] is True
        assert body["has_more_after"] is False
        assert [r["id"] for r in body["runs"]] == ["run-4", "run-5", "run-6"]
        assert len(body["outline"]) == 7
        assert body["outline"][0] == {
            "index": 0,
            "id": "run-0",
            "prompt_snippet": "prompt line 0 second line",
            "status": "success",
            "started_at": "2026-08-05T09:00:00Z",
        }

        # Jump via start=1, limit=2 without repeating outline
        mid = client.get(
            f"/api/anti/sessions/{sid}/runs/window",
            params={"start": 1, "limit": 2, "include_outline": "false"},
        )
        assert mid.status_code == 200
        mid_body = mid.json()
        assert mid_body["start"] == 1
        assert mid_body["end"] == 3
        assert mid_body["has_more_before"] is True
        assert mid_body["has_more_after"] is True
        assert mid_body["outline"] is None
        assert [r["id"] for r in mid_body["runs"]] == ["run-1", "run-2"]

        # Page backwards using before=4, limit=2
        prev = client.get(
            f"/api/anti/sessions/{sid}/runs/window",
            params={"before": 4, "limit": 2, "include_outline": "false"},
        )
        assert prev.status_code == 200
        assert [r["id"] for r in prev.json()["runs"]] == ["run-2", "run-3"]

        # Missing session still returns 404 under single-connection history_window
        missing = client.get("/api/anti/sessions/does-not-exist/runs/window")
        assert missing.status_code == 404


def test_run_event_bus_pruning_preserves_active_waiters_and_monotonic_versions() -> None:
    import asyncio

    bus = anti_engine._RunEventBus()
    db_path = Path("fake.sqlite")
    active_key = (db_path, "run-active")

    for _ in range(5):
        bus.notify(active_key)
    seen_version = bus.version(active_key)
    assert seen_version == 5

    # Finish >1024 unrelated runs to trigger pruning
    for idx in range(1100):
        cold_key = (db_path, f"run-cold-{idx}")
        bus.notify(cold_key, finished=True)

    # Cold finished entries were pruned, but the active run kept its monotonic version
    assert len(bus._versions) <= 600
    assert bus.version(active_key) == 5

    # Next update on active run must advance past seen_version and wake async waiters immediately
    bus.notify(active_key)
    assert bus.version(active_key) == 6
    assert asyncio.run(bus.wait_async(active_key, timeout=0.05, after_version=seen_version)) is True


@pytest.mark.requires_ga
def test_project_groups_summary_cache_hit_avoids_redecoding(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(_paths, "ADMIN_DATA", tmp_path / "admin_zero_copy")
    archive_messages._build_archive_index.cache_clear()
    with archive_messages._SUMMARY_MEM_LOCK:
        archive_messages._SUMMARY_MEM_CACHE.clear()

    archive = tmp_path / "zero_copy.txt"
    archive.write_text("".join(_archive_turn(i) for i in range(4)), encoding="utf-8")

    # Cold read populates both memory and SQLite summary caches
    first = archive_messages.read_archive_messages(archive, summary=True, turns=2, include_outline=True)
    assert len(first["items"]) == 4

    # Spy on _items_from_text: neither memory hit nor SQLite hit should decode raw group bytes again
    decode_calls = 0
    orig_items_from_text = archive_messages._items_from_text

    def _counted_decode(*args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        return orig_items_from_text(*args, **kwargs)

    monkeypatch.setattr(archive_messages, "_items_from_text", _counted_decode)

    # 1. Warm memory cache hit
    mem_hit = archive_messages.read_archive_messages(archive, summary=True, turns=2)
    assert decode_calls == 0
    assert mem_hit["items"] == first["items"]

    # 2. Disk SQLite cache hit (simulate restart by clearing in-memory summary cache)
    with archive_messages._SUMMARY_MEM_LOCK:
        archive_messages._SUMMARY_MEM_CACHE.clear()
    disk_hit = archive_messages.read_archive_messages(archive, summary=True, turns=2)
    assert decode_calls == 0
    assert disk_hit["items"] == first["items"]
