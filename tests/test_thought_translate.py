from __future__ import annotations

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


def test_thought_translator_bilingual_paragraph_alignment():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"]
        calls.append(prompt)
        reply = "第一段中文译文。" if "First step" in prompt else "第二段中文译文。"
        sse = (
            f'data: {json.dumps({"choices": [{"delta": {"content": reply}}]}, ensure_ascii=False)}\n\n'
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
        text = "First step is reading the route file.\n\nSecond step is adding tests."
        resp = client.post("/api/anti/thoughts/translate/stream", json={"text": text, "mode": "bilingual"})
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        assert len(calls) == 2
        assert events[-1] == {
            "type": "done",
            "mode": "bilingual",
            "paragraphs": ["第一段中文译文。", "第二段中文译文。"],
            "cached": False,
        }
    finally:
        thought_translate._TRANSLATOR = orig


def test_preferences_allows_agy_thought_translation_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_STORE", UiPreferencesStore(tmp_path / "ui_preferences.json"))
    app = FastAPI()
    app.include_router(preferences.router)
    client = TestClient(app)

    res = client.put("/api/preferences/ui", json={"settings": {"gahub.agyThoughtTranslationMode.v1": "bilingual"}})
    assert res.status_code == 200
    assert res.json()["settings"]["gahub.agyThoughtTranslationMode.v1"] == "bilingual"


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
        bad_mode = client.post(
            "/api/anti/thoughts/translate",
            json={"text": "Some English prose to translate cleanly.", "mode": "bilingual"},
        )
        assert bad_mode.status_code == 422
    finally:
        thought_translate._TRANSLATOR = orig
