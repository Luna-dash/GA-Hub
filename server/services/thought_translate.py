"""Immersive and compressed Chinese translation for Agy English thought steps."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import threading
from typing import Any, AsyncIterator, Callable, Literal

import httpx

from .. import constants

ThoughtTranslateMode = Literal["summary", "bilingual", "ticker"]

DEFAULT_TRANSLATE_BASE_URL = "https://index-translate.bilibili.com/v1"
DEFAULT_TRANSLATE_MODEL = "index-mt-9b"
DEFAULT_TRANSLATE_API_KEY = "empty"
MAX_CACHE_ENTRIES = 256
MAX_SUMMARY_CHUNK_CHARS = 8000

_PARAGRAPH_SPLIT_RE = re.compile(r"\n[ \t]*\n+")
_PROSE_WORD_RE = re.compile(r"^[A-Za-z]+(?:['’-][A-Za-z]+)*[.,!?;:)]*$")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def split_thought_paragraphs(text: str) -> list[str]:
    """Split a thought block into non-empty trimmed paragraphs."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    return [part.strip() for part in _PARAGRAPH_SPLIT_RE.split(normalized) if part.strip()]


def needs_translation(text: str) -> bool:
    """Return True when text contains substantial English prose worth translating."""
    stripped = text.strip()
    if not stripped:
        return False
    cjk_chars = len(_CJK_CHAR_RE.findall(stripped))
    if cjk_chars > 0 and cjk_chars >= max(3, int(len(stripped) * 0.15)):
        return False
    prose_words = [token for token in stripped.split() if _PROSE_WORD_RE.match(token)]
    return len(prose_words) >= 3


def _build_summary_prompt(text: str) -> str:
    return (
        "把下面这段英文思考过程用精简凝练的简体中文翻译并总结"
        "（去除口语犹豫和重复过渡，保留关键文件名、函数名、符号和结论）：\n"
        f"{text}"
    )


def _build_ticker_prompt(text: str) -> str:
    return (
        "把下面这段英文思考压缩提炼成1句简短凝练的简体中文进度播报"
        "（保留关键文件名和符号，去掉客套和废话，不超过50字）：\n"
        f"{text}"
    )


def _build_bilingual_prompt(paragraph: str) -> str:
    return f"把下面这段话翻译成简体中文：\n{paragraph}"


def _chunk_text_by_paragraphs(text: str, limit: int = MAX_SUMMARY_CHUNK_CHARS) -> list[str]:
    """Split extra-long thoughts at paragraph boundaries so upstream context stays safe."""
    if len(text) <= limit:
        return [text]
    paragraphs = split_thought_paragraphs(text)
    if not paragraphs:
        return [text[:limit]]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for para in paragraphs:
        if len(para) > limit:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                current_len = 0
            for start in range(0, len(para), limit):
                chunks.append(para[start : start + limit])
            continue
        added = len(para) + (2 if current else 0)
        if current and current_len + added > limit:
            chunks.append("\n\n".join(current))
            current = [para]
            current_len = len(para)
        else:
            current.append(para)
            current_len += added
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _cache_key(mode: ThoughtTranslateMode, text: str) -> tuple[ThoughtTranslateMode, str]:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return (mode, digest)


def _format_sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@dataclass
class ThoughtTranslator:
    """Streams compressed or paragraph-aligned Chinese translations with LRU caching."""

    base_url: str = field(
        default_factory=lambda: (
            os.environ.get(constants.ENV_THOUGHT_TRANSLATE_URL) or DEFAULT_TRANSLATE_BASE_URL
        ).rstrip("/")
    )
    model: str = field(
        default_factory=lambda: os.environ.get(constants.ENV_THOUGHT_TRANSLATE_MODEL) or DEFAULT_TRANSLATE_MODEL
    )
    api_key: str = field(
        default_factory=lambda: os.environ.get(constants.ENV_THOUGHT_TRANSLATE_API_KEY) or DEFAULT_TRANSLATE_API_KEY
    )
    client_factory: Callable[[], httpx.AsyncClient] | None = None
    _cache: OrderedDict[tuple[ThoughtTranslateMode, str], str | list[str]] = field(
        default_factory=OrderedDict,
        init=False,
        repr=False,
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _inflight: dict[tuple[ThoughtTranslateMode, str], threading.Event] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )

    def _get_cached(self, key: tuple[ThoughtTranslateMode, str]) -> str | list[str] | None:
        with self._lock:
            value = self._cache.get(key)
            if value is not None:
                self._cache.move_to_end(key)
            return value

    def _set_cached(self, key: tuple[ThoughtTranslateMode, str], value: str | list[str]) -> None:
        with self._lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > MAX_CACHE_ENTRIES:
                self._cache.popitem(last=False)

    def _make_client(self) -> httpx.AsyncClient:
        if self.client_factory is not None:
            return self.client_factory()
        return httpx.AsyncClient(
            trust_env=False,
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=15.0, pool=10.0),
            headers={
                "User-Agent": "Mozilla/5.0",
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )

    async def _stream_completion(self, client: httpx.AsyncClient, prompt: str) -> AsyncIterator[str]:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "stream": True,
            "messages": [{"role": "user", "content": prompt}],
            "chat_template_kwargs": {"enable_thinking": False},
        }
        async with client.stream("POST", url, json=payload) as response:
            if response.status_code >= 400:
                detail = (await response.aread()).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"翻译服务返回 HTTP {response.status_code}: {detail[:200] or '未知错误'}")
            async for raw_line in response.aiter_lines():
                line = raw_line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield content

    async def translate_text(
        self,
        text: str,
        mode: Literal["summary", "ticker"],
    ) -> tuple[str, bool]:
        """Translate a thought block in summary or ticker mode, reusing cache across loops."""
        import asyncio

        cleaned = text.strip()
        if not cleaned:
            raise ValueError("思考内容为空")
        if mode not in ("summary", "ticker"):
            raise ValueError(f"Unsupported mode for text translation: {mode}")

        key = _cache_key(mode, cleaned)
        while True:
            with self._lock:
                cached = self._cache.get(key)
                if cached is not None and isinstance(cached, str):
                    self._cache.move_to_end(key)
                    return cached, True
                wait_ev = self._inflight.get(key)
                if wait_ev is None:
                    wait_ev = threading.Event()
                    self._inflight[key] = wait_ev
                    leader = True
                else:
                    leader = False
            if leader:
                break
            await asyncio.to_thread(wait_ev.wait, 65.0)

        try:
            prompt_fn = _build_ticker_prompt if mode == "ticker" else _build_summary_prompt
            chunks = _chunk_text_by_paragraphs(cleaned)
            parts: list[str] = []
            async with self._make_client() as client:
                for idx, chunk_text in enumerate(chunks):
                    if idx > 0:
                        parts.append("\n\n")
                    async for piece in self._stream_completion(client, prompt_fn(chunk_text)):
                        parts.append(piece)
            full_translation = "".join(parts).strip()
            if not full_translation:
                raise RuntimeError("翻译服务未返回有效内容")
            self._set_cached(key, full_translation)
            return full_translation, False
        finally:
            with self._lock:
                if self._inflight.get(key) is wait_ev:
                    self._inflight.pop(key, None)
            wait_ev.set()

    async def stream_sse(self, text: str, mode: ThoughtTranslateMode) -> AsyncIterator[str]:
        """Yield SSE events translating a thought block in summary or bilingual mode."""
        cleaned = text.strip()
        if not cleaned:
            yield _format_sse({"type": "error", "message": "思考内容为空"})
            return

        key = _cache_key(mode, cleaned)
        cached = self._get_cached(key)
        if cached is not None:
            if mode in ("summary", "ticker") and isinstance(cached, str):
                yield _format_sse({"type": "done", "mode": mode, "translation": cached, "cached": True})
                return
            if mode == "bilingual" and isinstance(cached, list):
                yield _format_sse({"type": "done", "mode": "bilingual", "paragraphs": cached, "cached": True})
                return

        try:
            async with self._make_client() as client:
                if mode in ("summary", "ticker"):
                    prompt_fn = _build_ticker_prompt if mode == "ticker" else _build_summary_prompt
                    chunks = _chunk_text_by_paragraphs(cleaned)
                    parts: list[str] = []
                    for idx, chunk_text in enumerate(chunks):
                        if idx > 0:
                            parts.append("\n\n")
                            yield _format_sse({"type": "delta", "delta": "\n\n"})
                        async for piece in self._stream_completion(client, prompt_fn(chunk_text)):
                            parts.append(piece)
                            yield _format_sse({"type": "delta", "delta": piece})
                    full_translation = "".join(parts).strip()
                    if not full_translation:
                        raise RuntimeError("翻译服务未返回有效内容")
                    self._set_cached(key, full_translation)
                    yield _format_sse({
                        "type": "done",
                        "mode": mode,
                        "translation": full_translation,
                        "cached": False,
                    })
                    return

                paragraphs = split_thought_paragraphs(cleaned)
                translated_paragraphs: list[str] = []
                for idx, paragraph in enumerate(paragraphs):
                    if not needs_translation(paragraph):
                        translated_paragraphs.append("")
                        yield _format_sse({"type": "paragraph_done", "index": idx, "translation": ""})
                        continue
                    para_parts: list[str] = []
                    async for piece in self._stream_completion(client, _build_bilingual_prompt(paragraph)):
                        para_parts.append(piece)
                        yield _format_sse({"type": "paragraph_delta", "index": idx, "delta": piece})
                    para_translation = "".join(para_parts).strip()
                    translated_paragraphs.append(para_translation)
                    yield _format_sse({"type": "paragraph_done", "index": idx, "translation": para_translation})
                self._set_cached(key, translated_paragraphs)
                yield _format_sse({
                    "type": "done",
                    "mode": "bilingual",
                    "paragraphs": translated_paragraphs,
                    "cached": False,
                })
        except Exception as exc:
            yield _format_sse({"type": "error", "message": str(exc) or "思考翻译请求失败"})


_TRANSLATOR = ThoughtTranslator()


def get_thought_translator() -> ThoughtTranslator:
    """Return the process-wide shared ThoughtTranslator instance."""
    return _TRANSLATOR
