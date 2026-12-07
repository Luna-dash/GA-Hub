"""Immersive and compressed Chinese translation for Agy English thought steps."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, AsyncIterator, Callable, Iterable, Literal

import httpx

from .. import _paths, constants

log = logging.getLogger(__name__)

ThoughtTranslateMode = Literal["summary", "bilingual", "ticker", "progress"]

DEFAULT_TRANSLATE_BASE_URL = "https://index-translate.bilibili.com/v1"
DEFAULT_TRANSLATE_MODEL = "index-mt-9b"
DEFAULT_TRANSLATE_API_KEY = "empty"
MAX_CACHE_ENTRIES = 256
MAX_PERSISTENT_ENTRIES = 10_000
_DB_PRUNE_INTERVAL = 200
MAX_SUMMARY_CHUNK_CHARS = 8000
MAX_PROGRESS_TRANSLATE_CHARS = 300

_PARAGRAPH_SPLIT_RE = re.compile(r"\n[ \t]*\n+")
_PROSE_WORD_RE = re.compile(r"^[A-Za-z]+(?:['’-][A-Za-z]+)*[.,!?;:)]*$")
_PROGRESS_WORD_RE = re.compile(r"^[A-Za-z]+(?:['’-][A-Za-z]+)*$")
_PROGRESS_TOKEN_TRIM = " \t\r\n`\"'()[]{}<>.,!?;:"
_LOWERCASE_ASCII_RE = re.compile(r"[a-z]")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_PROGRESS_QUOTE_PAIRS = (
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("《", "》"),
)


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


def needs_progress_translation(text: str) -> bool:
    """Return True when a short task progress step/focus is English prose worth translating."""
    stripped = text.strip()
    if not stripped:
        return False
    cjk_chars = len(_CJK_CHAR_RE.findall(stripped))
    prose_words: list[str] = []
    for raw_token in stripped.split():
        cleaned = raw_token.strip(_PROGRESS_TOKEN_TRIM)
        if len(cleaned) >= 2 and _PROGRESS_WORD_RE.match(cleaned):
            prose_words.append(cleaned)
    if cjk_chars >= 1 and len(prose_words) <= 1:
        return False
    if cjk_chars >= 2 and len(prose_words) <= 2:
        return False
    if cjk_chars > 0 and cjk_chars >= max(3, int(len(stripped) * 0.15)):
        return False
    if len(prose_words) >= 2:
        return True
    return any(_LOWERCASE_ASCII_RE.search(word) for word in prose_words)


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


def _build_progress_prompt(text: str) -> str:
    return (
        "把下面这条英文任务进度或步骤标题准确翻译成简短自然的简体中文"
        "（只输出译文，保留关键文件名、命令名、函数名和代码符号，不要添加解释或多余引号）：\n"
        f"{text}"
    )


def _normalize_progress_translation(raw: str, source: str) -> str:
    collapsed = " ".join(raw.split()).strip()
    if not collapsed:
        return ""
    src = source.strip()
    for left, right in _PROGRESS_QUOTE_PAIRS:
        if (
            len(collapsed) >= len(left) + len(right) + 1
            and collapsed.startswith(left)
            and collapsed.endswith(right)
            and not (src.startswith(left) and src.endswith(right))
        ):
            unwrapped = collapsed[len(left) : -len(right)].strip()
            if unwrapped:
                collapsed = unwrapped
            break
    if len(collapsed) > MAX_PROGRESS_TRANSLATE_CHARS:
        collapsed = collapsed[: MAX_PROGRESS_TRANSLATE_CHARS - 3].rstrip() + "..."
    return collapsed


def _build_bilingual_prompt(paragraph: str) -> str:
    return f"把下面这段话翻译成简体中文：\n{paragraph}"


def _build_text_prompt(mode: Literal["summary", "ticker", "progress"], text: str) -> str:
    if mode == "ticker":
        return _build_ticker_prompt(text)
    if mode == "progress":
        return _build_progress_prompt(text)
    return _build_summary_prompt(text)


def _finalize_text_translation(mode: Literal["summary", "ticker", "progress"], raw: str, source: str) -> str:
    trimmed = raw.strip()
    return _normalize_progress_translation(trimmed, source) if mode == "progress" else trimmed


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
    cache_db: Path | bool | None = False
    _cache: OrderedDict[tuple[ThoughtTranslateMode, str], str | list[str]] = field(
        default_factory=OrderedDict,
        init=False,
        repr=False,
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _db_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _db_writes: int = field(default=0, init=False, repr=False)
    _inflight: dict[tuple[ThoughtTranslateMode, str], threading.Event] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )

    def _resolve_db_path(self) -> Path | None:
        if self.cache_db is True:
            return _paths.ADMIN_DATA / "thought_translate_cache.sqlite3"
        if isinstance(self.cache_db, Path):
            return self.cache_db
        return None

    def _connect_db(self) -> sqlite3.Connection | None:
        db_file = self._resolve_db_path()
        if db_file is None:
            return None
        try:
            db_file.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_file), timeout=1.5)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS thought_translations (
                    mode TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (mode, text_hash)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_thought_translations_updated "
                "ON thought_translations(updated_at DESC)"
            )
            return conn
        except (OSError, sqlite3.Error) as exc:
            log.debug("thought_translate_cache unavailable: %s", exc)
            return None

    @staticmethod
    def _decode_payload(mode: ThoughtTranslateMode, raw: str) -> str | list[str] | None:
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if mode == "bilingual":
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                return value
            return None
        if isinstance(value, str) and value.strip():
            return value
        return None

    def _get_mem_cached(self, key: tuple[ThoughtTranslateMode, str]) -> str | list[str] | None:
        with self._lock:
            value = self._cache.get(key)
            if value is not None:
                self._cache.move_to_end(key)
            return value

    def _set_mem_cached(self, key: tuple[ThoughtTranslateMode, str], value: str | list[str]) -> None:
        with self._lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > MAX_CACHE_ENTRIES:
                self._cache.popitem(last=False)

    def _read_disk_cached(self, key: tuple[ThoughtTranslateMode, str]) -> str | list[str] | None:
        if self._resolve_db_path() is None:
            return None
        mode, digest = key
        with self._db_lock:
            conn = self._connect_db()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT payload_json FROM thought_translations WHERE mode=? AND text_hash=?",
                    (mode, digest),
                ).fetchone()
                if row is None:
                    return None
                return self._decode_payload(mode, str(row[0]))
            except sqlite3.Error as exc:
                log.debug("thought_translate_cache read failed: %s", exc)
                return None
            finally:
                conn.close()

    def _write_disk_cached(self, key: tuple[ThoughtTranslateMode, str], value: str | list[str]) -> None:
        if self._resolve_db_path() is None:
            return
        mode, digest = key
        encoded = json.dumps(value, ensure_ascii=False)
        now = time.time()
        with self._db_lock:
            conn = self._connect_db()
            if conn is None:
                return
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO thought_translations (mode, text_hash, payload_json, updated_at) "
                        "VALUES (?, ?, ?, ?)",
                        (mode, digest, encoded, now),
                    )
                    self._db_writes += 1
                    if self._db_writes >= _DB_PRUNE_INTERVAL:
                        self._db_writes = 0
                        conn.execute(
                            "DELETE FROM thought_translations WHERE (mode, text_hash) IN ("
                            "SELECT mode, text_hash FROM thought_translations "
                            "ORDER BY updated_at DESC LIMIT -1 OFFSET ?"
                            ")",
                            (MAX_PERSISTENT_ENTRIES,),
                        )
            except sqlite3.Error as exc:
                log.debug("thought_translate_cache write failed: %s", exc)
            finally:
                conn.close()

    def _get_cached(self, key: tuple[ThoughtTranslateMode, str]) -> str | list[str] | None:
        value = self._get_mem_cached(key)
        if value is not None:
            return value
        disk_val = self._read_disk_cached(key)
        if disk_val is not None:
            self._set_mem_cached(key, disk_val)
        return disk_val

    def _set_cached(self, key: tuple[ThoughtTranslateMode, str], value: str | list[str]) -> None:
        self._set_mem_cached(key, value)
        self._write_disk_cached(key, value)

    def get_cached_map(
        self,
        mode: ThoughtTranslateMode,
        texts: Iterable[str],
    ) -> dict[str, str | list[str]]:
        """Batch-fetch cached translations (memory + SQLite) keyed by stripped input text."""
        cleaned_to_hash: dict[str, str] = {}
        for raw in texts:
            if not isinstance(raw, str):
                continue
            cleaned = raw.strip()
            if cleaned and cleaned not in cleaned_to_hash:
                cleaned_to_hash[cleaned] = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        if not cleaned_to_hash:
            return {}

        results: dict[str, str | list[str]] = {}
        missing_hashes: dict[str, list[str]] = {}
        with self._lock:
            for cleaned, digest in cleaned_to_hash.items():
                key = (mode, digest)
                val = self._cache.get(key)
                if val is not None:
                    self._cache.move_to_end(key)
                    results[cleaned] = val
                else:
                    missing_hashes.setdefault(digest, []).append(cleaned)

        if not missing_hashes or self._resolve_db_path() is None:
            return results

        digest_list = list(missing_hashes)
        disk_hits: dict[str, str | list[str]] = {}
        with self._db_lock:
            conn = self._connect_db()
            if conn is None:
                return results
            try:
                for start in range(0, len(digest_list), 200):
                    chunk = digest_list[start : start + 200]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT text_hash, payload_json FROM thought_translations "
                        f"WHERE mode=? AND text_hash IN ({placeholders})",
                        (mode, *chunk),
                    ).fetchall()
                    for row_hash, payload_json in rows:
                        decoded = self._decode_payload(mode, str(payload_json))
                        if decoded is not None:
                            disk_hits[str(row_hash)] = decoded
            except sqlite3.Error as exc:
                log.debug("thought_translate_cache batch read failed: %s", exc)
            finally:
                conn.close()

        for digest, decoded in disk_hits.items():
            self._set_mem_cached((mode, digest), decoded)
            for cleaned in missing_hashes.get(digest, ()):
                results[cleaned] = decoded
        return results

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

    async def _collect_text_completion(
        self,
        client: httpx.AsyncClient,
        mode: Literal["summary", "ticker", "progress"],
        cleaned: str,
    ) -> str:
        chunks = [cleaned] if mode == "progress" else _chunk_text_by_paragraphs(cleaned)
        parts: list[str] = []
        for idx, chunk_text in enumerate(chunks):
            if idx > 0:
                parts.append("\n\n")
            async for piece in self._stream_completion(client, _build_text_prompt(mode, chunk_text)):
                parts.append(piece)
        return _finalize_text_translation(mode, "".join(parts), cleaned)

    async def translate_text(
        self,
        text: str,
        mode: Literal["summary", "ticker", "progress"],
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[str, bool]:
        """Translate a thought block or progress item, reusing memory/SQLite cache and inflight dedup."""
        import asyncio

        cleaned = text.strip()
        if not cleaned:
            raise ValueError("思考内容为空")
        if mode not in ("summary", "ticker", "progress"):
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
            disk_cached = self._read_disk_cached(key)
            if disk_cached is not None and isinstance(disk_cached, str):
                self._set_mem_cached(key, disk_cached)
                return disk_cached, True
            if client is not None:
                full_translation = await self._collect_text_completion(client, mode, cleaned)
            else:
                async with self._make_client() as own_client:
                    full_translation = await self._collect_text_completion(own_client, mode, cleaned)
            if not full_translation:
                raise RuntimeError("翻译服务未返回有效内容")
            self._set_cached(key, full_translation)
            return full_translation, False
        finally:
            with self._lock:
                if self._inflight.get(key) is wait_ev:
                    self._inflight.pop(key, None)
            wait_ev.set()

    async def translate_progress_batch(
        self,
        texts: Iterable[str],
        *,
        concurrency: int = 4,
    ) -> dict[str, str]:
        """Best-effort batch translation for task progress steps/focus; failed items fall back to original."""
        import asyncio

        unique_texts: list[str] = []
        seen: set[str] = set()
        for raw in texts:
            if not isinstance(raw, str):
                continue
            cleaned = raw.strip()
            if not cleaned or cleaned in seen or not needs_progress_translation(cleaned):
                continue
            seen.add(cleaned)
            unique_texts.append(cleaned)
        if not unique_texts:
            return {}

        cached_map = self.get_cached_map("progress", unique_texts)
        results: dict[str, str] = {
            text: val
            for text, val in cached_map.items()
            if isinstance(val, str) and val.strip()
        }
        missing = [text for text in unique_texts if text not in results]
        if not missing:
            return results

        sem = asyncio.Semaphore(max(1, concurrency))
        try:
            async with self._make_client() as client:
                async def _translate_one(item: str) -> tuple[str, str | None]:
                    async with sem:
                        try:
                            translated, _cached = await self.translate_text(item, "progress", client=client)
                            return item, translated
                        except Exception as exc:
                            log.debug("Progress translation failed for %r: %s", item, exc)
                            return item, None

                pairs = await asyncio.gather(*(_translate_one(item) for item in missing))
        except Exception as exc:
            log.debug("Progress batch client initialization failed: %s", exc)
            return results

        for item, translated in pairs:
            if isinstance(translated, str) and translated.strip():
                results[item] = translated.strip()
        return results

    async def stream_sse(self, text: str, mode: ThoughtTranslateMode) -> AsyncIterator[str]:
        """Yield SSE events translating a thought block in summary, ticker, progress, or bilingual mode."""
        cleaned = text.strip()
        if not cleaned:
            yield _format_sse({"type": "error", "message": "思考内容为空"})
            return

        key = _cache_key(mode, cleaned)
        cached = self._get_cached(key)
        if cached is not None:
            if mode in ("summary", "ticker", "progress") and isinstance(cached, str):
                yield _format_sse({"type": "done", "mode": mode, "translation": cached, "cached": True})
                return
            if mode == "bilingual" and isinstance(cached, list):
                yield _format_sse({"type": "done", "mode": "bilingual", "paragraphs": cached, "cached": True})
                return

        try:
            async with self._make_client() as client:
                if mode in ("summary", "ticker", "progress"):
                    chunks = [cleaned] if mode == "progress" else _chunk_text_by_paragraphs(cleaned)
                    parts: list[str] = []
                    for idx, chunk_text in enumerate(chunks):
                        if idx > 0:
                            parts.append("\n\n")
                            yield _format_sse({"type": "delta", "delta": "\n\n"})
                        async for piece in self._stream_completion(client, _build_text_prompt(mode, chunk_text)):
                            parts.append(piece)
                            yield _format_sse({"type": "delta", "delta": piece})
                    full_translation = _finalize_text_translation(mode, "".join(parts), cleaned)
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


_TRANSLATOR = ThoughtTranslator(cache_db=True)


def get_thought_translator() -> ThoughtTranslator:
    """Return the process-wide shared ThoughtTranslator instance."""
    return _TRANSLATOR
