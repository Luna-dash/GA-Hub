from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from server.routes import anti, preferences
from server.services import thought_translate
from server.services.ui_preferences_store import UiPreferencesStore


def _parse_sse_events(raw: str) -> list[dict]:
    events: list[dict] = []
    for block in raw.strip().split("\n\n"):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def test_needs_translation_filters_chinese_and_paths():
    assert thought_translate.needs_translation("第一段\n\n\n第二段") is False
    assert thought_translate.needs_translation("检查 server/routes/anti.py 中的 submit_run 函数") is False
    assert thought_translate.needs_translation(
        "Let me inspect AntiTaskProgress.tsx to see how thought blocks are formatted."
    ) is True


def test_thought_translator_summary_streaming_and_cache():
    recorded_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_prompts.append(body["messages"][0]["content"])
        assert body["model"] == "index-mt-9b"
        assert body["stream"] is True
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        sse = (
            'data: {"choices":[{"delta":{"content":"检查 "}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"AntiTaskProgress.tsx 格式。"}}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    translator = thought_translate.ThoughtTranslator(
        client_factory=lambda: httpx.AsyncClient(transport=transport),
    )

    app = FastAPI()
    app.include_router(anti.router)
    client = TestClient(app)

    orig = thought_translate._TRANSLATOR
    thought_translate._TRANSLATOR = translator
    try:
        text = "Let me carefully inspect AntiTaskProgress.tsx to see how thought steps render."
        resp1 = client.post("/api/anti/thoughts/translate/stream", json={"text": text, "mode": "summary"})
        assert resp1.status_code == 200
        events1 = _parse_sse_events(resp1.text)
        assert events1[-1] == {
            "type": "done",
            "mode": "summary",
            "translation": "检查 AntiTaskProgress.tsx 格式。",
            "cached": False,
        }
        assert len(recorded_prompts) == 1
        assert "精简凝练" in recorded_prompts[0]

        # Second identical request hits in-memory LRU cache with zero upstream call.
        resp2 = client.post("/api/anti/thoughts/translate/stream", json={"text": text, "mode": "summary"})
        assert resp2.status_code == 200
        events2 = _parse_sse_events(resp2.text)
        assert events2 == [
            {
                "type": "done",
                "mode": "summary",
                "translation": "检查 AntiTaskProgress.tsx 格式。",
                "cached": True,
            }
        ]
        assert len(recorded_prompts) == 1
    finally:
        thought_translate._TRANSLATOR = orig


def test_preferences_allows_agy_thought_translation_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_STORE", UiPreferencesStore(tmp_path / "ui_preferences.json"))
    app = FastAPI()
    app.include_router(preferences.router)
    client = TestClient(app)

    res = client.put("/api/preferences/ui", json={"settings": {"gahub.agyThoughtTranslationMode.v1": "original"}})
    assert res.status_code == 200
    assert res.json()["settings"]["gahub.agyThoughtTranslationMode.v1"] == "original"

    res2 = client.put("/api/preferences/ui", json={"settings": {"gahub.agyThoughtTranslationMode.v1": "summary"}})
    assert res2.status_code == 200
    assert res2.json()["settings"]["gahub.agyThoughtTranslationMode.v1"] == "summary"


def test_thought_translator_ticker_mode():
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompts.append(body["messages"][0]["content"])
        sse = (
            'data: {"choices":[{"delta":{"content":"正在检查 AntiChat.tsx 状态流。"}}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    translator = thought_translate.ThoughtTranslator(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = FastAPI()
    app.include_router(anti.router)
    client = TestClient(app)

    orig = thought_translate._TRANSLATOR
    thought_translate._TRANSLATOR = translator
    try:
        resp = client.post(
            "/api/anti/thoughts/translate/stream",
            json={"text": "Let me inspect AntiChat.tsx live stream events carefully.", "mode": "ticker"},
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        assert "1句简短凝练" in prompts[0]
        assert events[-1] == {
            "type": "done",
            "mode": "ticker",
            "translation": "正在检查 AntiChat.tsx 状态流。",
            "cached": False,
        }

        # Synchronous JSON endpoint shares the same LRU cache and deduplication path.
        json_resp = client.post(
            "/api/anti/thoughts/translate",
            json={"text": "Let me inspect AntiChat.tsx live stream events carefully.", "mode": "ticker"},
        )
        assert json_resp.status_code == 200
        assert json_resp.json() == {
            "mode": "ticker",
            "translation": "正在检查 AntiChat.tsx 状态流。",
            "cached": True,
        }

        # Retired bilingual mode is rejected on both endpoints.
        for path in ("/api/anti/thoughts/translate", "/api/anti/thoughts/translate/stream"):
            bad_mode = client.post(
                path,
                json={"text": "Some English prose to translate cleanly.", "mode": "bilingual"},
            )
            assert bad_mode.status_code == 422
    finally:
        thought_translate._TRANSLATOR = orig


def test_thought_translator_persists_across_restarts_in_sqlite(tmp_path):
    cache_db = tmp_path / "thought_cache.sqlite3"
    upstream_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"]
        upstream_calls.append(prompt)
        reply = "正在验证缓存落盘。" if "1句简短凝练" in prompt else "持久化思考摘要译文。"
        sse = (
            f'data: {json.dumps({"choices": [{"delta": {"content": reply}}]}, ensure_ascii=False)}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    t1 = thought_translate.ThoughtTranslator(
        cache_db=cache_db,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = FastAPI()
    app.include_router(anti.router)
    client = TestClient(app)

    orig = thought_translate._TRANSLATOR
    thought_translate._TRANSLATOR = t1
    try:
        text = "First inspect the thought translator implementation carefully.\n\nThen verify SQLite cache persistence across restarts."
        r1 = client.post("/api/anti/thoughts/translate", json={"text": text, "mode": "summary"})
        assert r1.status_code == 200
        assert r1.json() == {"mode": "summary", "translation": "持久化思考摘要译文。", "cached": False}

        r_tick = client.post("/api/anti/thoughts/translate/stream", json={"text": text, "mode": "ticker"})
        assert r_tick.status_code == 200
        assert _parse_sse_events(r_tick.text)[-1] == {
            "type": "done",
            "mode": "ticker",
            "translation": "正在验证缓存落盘。",
            "cached": False,
        }
        assert len(upstream_calls) == 2
        assert cache_db in t1._initialized_dbs

        # Simulate process restart with a brand new ThoughtTranslator pointing at the same SQLite file.
        def fail_handler(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("Expected persistent SQLite cache hit with zero HTTP calls")

        t2 = thought_translate.ThoughtTranslator(
            cache_db=cache_db,
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)),
        )
        thought_translate._TRANSLATOR = t2

        r2 = client.post("/api/anti/thoughts/translate", json={"text": text, "mode": "summary"})
        assert r2.status_code == 200
        assert r2.json() == {"mode": "summary", "translation": "持久化思考摘要译文。", "cached": True}

        r2_tick = client.post("/api/anti/thoughts/translate/stream", json={"text": text, "mode": "ticker"})
        assert r2_tick.status_code == 200
        assert _parse_sse_events(r2_tick.text) == [
            {
                "type": "done",
                "mode": "ticker",
                "translation": "正在验证缓存落盘。",
                "cached": True,
            }
        ]
        assert cache_db in t2._initialized_dbs
        assert t2.get_cached_map("summary", [text]) == {text: "持久化思考摘要译文。"}
    finally:
        thought_translate._TRANSLATOR = orig


def test_thought_translator_deduplicates_concurrent_inflight_across_json_and_sse():
    upstream_calls = 0

    class SlowAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal upstream_calls
            upstream_calls += 1
            await asyncio.sleep(0.05)
            sse = (
                'data: {"choices":[{"delta":{"content":"并发去重后的译文。"}}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    translator = thought_translate.ThoughtTranslator(
        client_factory=lambda: httpx.AsyncClient(transport=SlowAsyncTransport()),
    )

    async def consume_sse(text: str) -> list[dict]:
        raw_chunks = [chunk async for chunk in translator.stream_sse(text, "ticker")]
        return _parse_sse_events("".join(raw_chunks))

    async def run_concurrent():
        text = "Inspecting concurrent requests to ensure upstream is only called once."
        return await asyncio.gather(
            translator.translate_text(text, "ticker"),
            consume_sse(text),
        )

    json_res, sse_events = asyncio.run(run_concurrent())
    assert upstream_calls == 1
    assert json_res[0] == "并发去重后的译文。"
    assert sse_events[-1]["translation"] == "并发去重后的译文。"
    assert {json_res[1], sse_events[-1]["cached"]} == {False, True}


def test_needs_progress_translation_handles_short_english_and_mixed_chinese():
    assert thought_translate.needs_progress_translation("Run tests") is True
    assert thought_translate.needs_progress_translation("Inspect codebase") is True
    assert thought_translate.needs_progress_translation("Check server/routes/anti.py") is True
    assert thought_translate.needs_progress_translation("Update `AntiTaskChecklistDock.tsx`") is True
    assert thought_translate.needs_progress_translation("Refactoring") is True
    assert thought_translate.needs_progress_translation("分析协议格式") is False
    assert thought_translate.needs_progress_translation("完成") is False
    assert thought_translate.needs_progress_translation("修复 bug") is False
    assert thought_translate.needs_progress_translation("检查 AntiChat.tsx") is False
    assert thought_translate.needs_progress_translation("跑通 pytest 测试") is False
    assert thought_translate.needs_progress_translation("server/routes/anti.py") is False
    assert thought_translate.needs_progress_translation("API") is False
    assert thought_translate.needs_progress_translation("12345") is False
    assert thought_translate.needs_progress_translation("") is False


def test_thought_translator_progress_mode_and_batch_fallback(tmp_path):
    cache_db = tmp_path / "progress_cache.sqlite3"
    upstream_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"]
        upstream_calls.append(prompt)
        if "Failing step title" in prompt:
            return httpx.Response(502, text="upstream down")
        if "Inspect codebase" in prompt:
            reply = '“检查代码库”\n'
        elif "Run pytest" in prompt:
            reply = "运行 pytest"
        elif "Building checklist UI" in prompt:
            reply = "构建清单界面"
        else:
            reply = "已翻译步骤"
        sse = (
            f'data: {json.dumps({"choices": [{"delta": {"content": reply}}]}, ensure_ascii=False)}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    t1 = thought_translate.ThoughtTranslator(
        cache_db=cache_db,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = FastAPI()
    app.include_router(anti.router)
    client = TestClient(app)

    orig = thought_translate._TRANSLATOR
    thought_translate._TRANSLATOR = t1
    try:
        # Single endpoint supports progress mode with quote unwrapping + whitespace normalization.
        single = client.post("/api/anti/thoughts/translate", json={"text": "Inspect codebase", "mode": "progress"})
        assert single.status_code == 200
        assert single.json() == {"mode": "progress", "translation": "检查代码库", "cached": False}

        # Batch endpoint skips Chinese / bare paths, hits cache for Inspect codebase,
        # translates new English items, and safely omits failing items so callers fall back to original.
        batch = client.post(
            "/api/anti/progress/translate",
            json={
                "texts": [
                    "Inspect codebase",
                    "Inspect codebase",
                    "Run pytest",
                    "Building checklist UI",
                    "Failing step title",
                    "修复 bug",
                    "server/routes/anti.py",
                ]
            },
        )
        assert batch.status_code == 200
        assert batch.json() == {
            "translations": {
                "Inspect codebase": "检查代码库",
                "Run pytest": "运行 pytest",
                "Building checklist UI": "构建清单界面",
            }
        }
        assert len(upstream_calls) == 4  # 1 Inspect + 1 Run pytest + 1 Building + 1 Failing

        # After restart, cached progress items return from SQLite with zero upstream calls.
        def fail_handler(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("Expected SQLite cache hit with zero HTTP calls")

        t2 = thought_translate.ThoughtTranslator(
            cache_db=cache_db,
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)),
        )
        thought_translate._TRANSLATOR = t2
        cached_batch = client.post(
            "/api/anti/progress/translate",
            json={"texts": ["Inspect codebase", "Run pytest", "Building checklist UI"]},
        )
        assert cached_batch.status_code == 200
        assert cached_batch.json() == {
            "translations": {
                "Inspect codebase": "检查代码库",
                "Run pytest": "运行 pytest",
                "Building checklist UI": "构建清单界面",
            }
        }
    finally:
        thought_translate._TRANSLATOR = orig
