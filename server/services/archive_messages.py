"""Read-only projection of GA-native conversation archives.

Two layers share this module's GA-native boundary:

* The message projection index (per-file mmap group offsets, bounded paging).
* The archive *catalogue* — which GA sessions exist right now, their GA-order
  rows and their basename ids. Route code keeps HTTP shaping, title metadata,
  delete orchestration and exports; enumeration/signature/lookup mechanics
  live here so there is one catalogue implementation for list + point lookup.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import threading
from typing import Any, NamedTuple

from .archive_turn_segments import valid_turn_segments

from .. import _paths  # Bootstrap GA's import path for the native archive parser.
if _paths.GA_ROOT is not None:
    from frontends.gahub.bridge.session import restore_archive
else:
    def restore_archive(*_args: Any, **_kwargs: Any) -> Any:
        raise HistoryUnavailableError("GA_ROOT is not configured")


_NATIVE_HEADER_RE = re.compile(
    r"^=== (Prompt|Response) ===(?:\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}))?.*$",
    re.MULTILINE,
)
_NATIVE_HEADER_BYTES_RE = re.compile(
    rb"^=== (Prompt|Response) ===(?:\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}))?[^\r\n]*(?:\r?\n|\r)",
    re.MULTILINE,
)
_TOOL_RESULT_BYTES_RE = re.compile(rb'"type"\s*:\s*"tool_result"')

# GA's chat frontends prepend this instruction to every IM prompt before handing
# it to the agent, so it is archived as the head of the user's own text.  The
# archive file is never rewritten: projection strips the header on the way out.
_FILE_HINT = "If you need to show files to user, use [FILE:filepath] in your response."


def _strip_file_hint(text: str) -> str:
    """Drop a leading IM [FILE:...] instruction header, else return text as-is.

    Only the head is touched, so a ``[FILE:...]`` marker the user typed inside
    their own question survives.  The header is followed by ``\\n\\n`` in the
    archive but is whitespace-collapsed to a single space in GA previews, hence
    the argument-less ``lstrip()``.
    """
    if text.startswith(_FILE_HINT):
        return text[len(_FILE_HINT):].lstrip()
    return text


class HistoryUnavailableError(Exception):
    """A bound archive cannot be projected safely."""


@dataclass(frozen=True)
class _ArchiveGroup:
    start: int
    end: int
    item_start: int
    item_count: int


@dataclass(frozen=True)
class _ArchiveIndex:
    path: Path
    revision: str
    groups: tuple[_ArchiveGroup, ...]
    total: int
    dialogue_count: int = 0
    turn_count: int = 0


def _parse_header_time(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").isoformat()
    except ValueError:
        return None


def _archive_bridge():
    """Resolve GA's public archive boundary after ``_paths`` bootstraps it."""
    from frontends.gahub.bridge import archive

    return archive


_CONTROL_PROMPTS = frozenset((
    "[GA_CONTINUE] Continue from the interruption. Do not repeat completed work.",
    "[ERROR] Blank response, regenerate and tooluse",
    "[ERROR] Incomplete response. Regenerate and tooluse.",
    "[ERROR] max_tokens limit reached. Use multi small steps to do it.",
    "继续上一条回复，从中断处继续，不要重复已经完成的内容。",
))
_LEGACY_ERROR_RETRY_RE = re.compile(
    r"上一条回复因可恢复的传输/网络错误（[^（）\r\n]+）中断。"
    r"请自动重试并从中断处继续，不要重复已经完成的内容。"
)


def _is_control_prompt(content: str) -> bool:
    """Recognize complete emitted templates, not arbitrary user prefixes.

    Old archives do not encode provenance: an exact user quotation of an
    emitted template remains indistinguishable from the original injection.
    Similar prefixes or templates followed by a user question are preserved.
    GA archives the injection together with its runtime context (a leading
    ``cwd = ...`` line or the ``---\\n[PROJECT MODE ...]`` wrapper), so also
    accept the template as the first line when every following line is that
    machine context.
    """
    text = content.strip()
    if text in _CONTROL_PROMPTS or _LEGACY_ERROR_RETRY_RE.fullmatch(text) is not None:
        return True
    head, _, rest = text.partition("\n")
    head = head.strip()
    if head not in _CONTROL_PROMPTS and _LEGACY_ERROR_RETRY_RE.fullmatch(head) is None:
        return False
    return rest.lstrip().startswith(("cwd = ", "---"))


def _normalize_projected_messages(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Apply Hub-only presentation policy to GA's public projection."""
    normalized: list[dict[str, Any]] = []
    for source in messages:
        message = dict(source)
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            message["content"] = _strip_file_hint(message["content"])
        if str(message.get("content") or "").strip():
            normalized.append(message)
    return normalized


def _prepare_projection_text(content: str) -> str:
    """Filter control blocks before GA decides message boundaries.

    This is an in-memory view only: native archive bytes and offsets remain
    untouched. Keep tool results and all other non-text blocks intact.
    """
    headers = list(_NATIVE_HEADER_RE.finditer(content))
    edits: list[tuple[int, int, str]] = []
    for index, header in enumerate(headers):
        if header.group(1) != "Prompt":
            continue
        start = header.end()
        end = headers[index + 1].start() if index + 1 < len(headers) else len(content)
        body = content[start:end]
        try:
            payload = json.loads(body.strip())
        except (ValueError, TypeError):
            continue
        blocks = payload.get("content") if isinstance(payload, dict) else payload
        if not isinstance(blocks, list):
            continue
        kept = [block for block in blocks if not (
            isinstance(block, dict) and block.get("type") == "text"
            and (_is_control_prompt(str(block.get("text") or ""))
                 or (any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)
                     and (str(block.get("text") or "").strip().startswith("<global_memory>")
                          or (str(block.get("text") or "").strip().startswith("cwd =")
                              and "[Memory]" in str(block.get("text") or "")))))
        )]
        # GA's formatter selects only the first eligible text block. Ask its
        # public projection which blocks are eligible, then coalesce only
        # those blocks in this disposable view so no genuine body is lost.
        if (sum(isinstance(b, dict) and b.get("type") == "text" for b in kept) > 1
                and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in kept)):
            eligible: list[int] = []
            texts: list[str] = []
            for position, block in enumerate(kept):
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                probe = json.dumps({"role": "user", "content": [block]}, ensure_ascii=False)
                projected = _archive_bridge().project_archive_text(
                    "=== Prompt ===\n" + probe + "\n=== Response ===\n"
                )
                user = next((m for m in projected if m.get("role") == "user"), None)
                if user:
                    eligible.append(position)
                    texts.append(str(user["content"]))
            if len(eligible) > 1:
                first = eligible[0]
                kept = [({**b, "text": "\n\n".join(texts)} if i == first else b)
                        for i, b in enumerate(kept) if i == first or i not in eligible]
        if kept != blocks:
            if isinstance(payload, dict):
                payload = {**payload, "content": kept}
            else:
                payload = kept
            edits.append((start, end, "\n" + json.dumps(payload, ensure_ascii=False) + "\n"))
    for start, end, replacement in reversed(edits):
        content = content[:start] + replacement + content[end:]
    return content


def _extract_ui_messages_from_text(content: str, tool_tail: str = "") -> list[dict[str, Any]]:
    """Keep native rendering, repairing mixed tool-result/human round boundaries."""
    prepared = _prepare_projection_text(content)
    messages = _archive_bridge().project_archive_text(prepared + tool_tail)
    if tool_tail and messages and messages[-1].get("role") == "assistant":
        # The synthetic pair only supplies the preceding call's tool results.
        last = messages[-1]
        segments = last.get("turn_segs", [])[:-1]
        last["turn_segs"] = segments
        last["content"] = "".join(segments)
        if not last["content"].strip():
            messages.pop()
    if not _TOOL_RESULT_BYTES_RE.search(prepared.encode("utf-8")):
        return _normalize_projected_messages(messages)

    rounds = _completed_rounds(prepared)
    prompts = []
    for round_text, _, _ in rounds:
        headers = list(_NATIVE_HEADER_RE.finditer(round_text))
        prompts.append(round_text[headers[0].end():headers[1].start()].encode("utf-8"))
    users = [_prompt_user_items(prompt, 0, len(prompt)) for prompt in prompts]
    if not any(user and _TOOL_RESULT_BYTES_RE.search(prompt)
               for user, prompt in zip(users, prompts)):
        return _normalize_projected_messages(messages)

    # GA already rendered each response with the *next* prompt's tool results.
    # Reuse those segments verbatim; only human boundaries and turn numbers change.
    segments = [segment for message in messages if message.get("role") == "assistant"
                for segment in message.get("turn_segs", [])]
    if len(segments) != len(rounds):
        raise HistoryUnavailableError("Native archive turn segmentation mismatch")
    regrouped: list[dict[str, Any]] = []
    assistant = None
    for (_, stamp, _), user, segment in zip(rounds, users, segments):
        # Match GA's timestamp representation, which participates in message IDs.
        ts = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp() if stamp else None
        if user:
            regrouped.extend({**item, "ts": ts} for item in user)
            assistant = None
        if assistant is None:
            assistant = {"role": "assistant", "ts": ts, "content": "",
                         "turn_segs": []}
            regrouped.append(assistant)
        turn = len(assistant["turn_segs"]) + 1
        segment = re.sub(r"\A(\s*\*\*LLM Running \(Turn )\d+(\) \.\.\.\*\*)",
                         lambda match: f"{match[1]}{turn}{match[2]}", segment, count=1)
        assistant["turn_segs"].append(segment)
        assistant["content"] += segment
    return _normalize_projected_messages(regrouped)


def _completed_rounds(
    content: str,
) -> list[tuple[str, str | None, str | None]]:
    """Return completed native round slices plus their prompt/response times."""
    headers = list(_NATIVE_HEADER_RE.finditer(content))
    completed: list[tuple[str, str | None, str | None]] = []
    pending: tuple[int, str | None] | None = None
    for index, header in enumerate(headers):
        label, raw_time = header.groups()
        body_end = headers[index + 1].start() if index + 1 < len(headers) else len(content)
        if label == "Prompt":
            pending = (header.start(), raw_time)
        elif pending is not None:
            prompt_start, prompt_time = pending
            completed.append((content[prompt_start:body_end], prompt_time, raw_time))
            pending = None
    return completed


def _message_timestamps(content: str) -> list[str | None]:
    """Match GA's visible-round folding and return one time per UI bubble."""
    result: list[str | None] = []
    assistant_time: str | None = None
    assistant_open = False
    for round_text, prompt_time, response_time in _completed_rounds(content):
        headers = list(_NATIVE_HEADER_RE.finditer(round_text))
        if len(headers) >= 2:
            prompt_bytes = round_text[headers[0].end():headers[1].start()].encode("utf-8")
            has_user = _prompt_is_user(prompt_bytes, 0, len(prompt_bytes))
        else:
            has_user = any(message.get("role") == "user" for message in _extract_ui_messages_from_text(round_text))
        if has_user:
            if assistant_open:
                result.append(_parse_header_time(assistant_time))
            result.append(_parse_header_time(prompt_time))
            assistant_time = response_time
            assistant_open = True
        elif not assistant_open and _extract_ui_messages_from_text(round_text):
            assistant_time = response_time
            assistant_open = True
    if assistant_open:
        result.append(_parse_header_time(assistant_time))
    return result


def read_ui_messages(archive_path: str | Path) -> list[dict[str, Any]]:
    """Read GA's UI-level messages without creating a second message source."""
    path = Path(archive_path).resolve()
    if not path.is_file():
        raise HistoryUnavailableError
    try:
        messages = _extract_ui_messages_from_text(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        raise HistoryUnavailableError from exc
    return _normalize_projected_messages(messages)


def _items_from_messages(
    messages: list[dict[str, Any]],
    timestamps: list[str | None],
    ordinal_start: int = 0,
) -> list[dict[str, Any]]:
    """Attach stable ids/ordinals/timestamps — the single item assembler.

    Both parse paths (GA-native full-file reads and hub-side slice folding)
    must produce identical item shapes; this is where that invariant lives.
    """
    return [
        {
            "id": f"{ordinal_start + index}:{hashlib.sha256(str(message).encode('utf-8')).hexdigest()[:16]}",
            "role": message.get("role", "assistant"),
            "content": message.get("content", ""),
            # Validate only the output; the legacy hash above includes the original GA dict.
            **({"turn_segs": turns} if (turns := valid_turn_segments(
                message.get("turn_segs"), message.get("content", ""), message.get("role", "assistant")
            )) else {}),
            "ordinal": ordinal_start + index,
            "timestamp": timestamps[index] if index < len(timestamps) else None,
        }
        for index, message in enumerate(messages)
    ]


def _items_from_text(content: str, ordinal_start: int = 0, tool_tail: str = "") -> list[dict[str, Any]]:
    messages = _extract_ui_messages_from_text(content, tool_tail)
    timestamps = _message_timestamps(content)
    return _items_from_messages(messages, timestamps, ordinal_start)


def _prompt_user_items(data: mmap.mmap, start: int, end: int) -> list[dict[str, Any]]:
    """Classify a prompt using GA's projection, never tool-result text."""
    prompt = data[start:end].decode("utf-8", errors="replace")
    if _TOOL_RESULT_BYTES_RE.search(data, start, end):
        try:
            payload = json.loads(prompt)
        except (ValueError, TypeError):
            return []
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), list):
            return []
        # Tool output is never human input. Runtime context can coexist with the
        # answer; drop only the known generated blocks, preserving quoted text.
        blocks = []
        for block in payload["content"]:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text") or "").strip()
            if ((text.startswith("<global_memory>") and "[Memory]" in text)
                    or (text.startswith("cwd = ") and "\n[Memory]" in text)):
                continue
            blocks.append(block)
        if not blocks:
            return []
        prompt = json.dumps({**payload, "content": blocks}, ensure_ascii=False)
    probe = f"=== Prompt ===\n{prompt}\n=== Response ===\n"
    return [message for message in _normalize_projected_messages(
        _archive_bridge().project_archive_text(_prepare_projection_text(probe)))
        if message.get("role") == "user"]


def _prompt_is_user(data: mmap.mmap, start: int, end: int) -> bool:
    """Classify one prompt through GA's public projection contract."""
    return bool(_prompt_user_items(data, start, end))


from collections import namedtuple as _namedtuple

_CacheInfo = _namedtuple("CacheInfo", ["hits", "misses", "maxsize", "currsize"])
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE_LIMIT = 128
_INDEX_CACHE: dict[str, tuple[tuple[int, int, int, int, int], _ArchiveIndex]] = {}
_INDEX_CACHE_HITS = 0
_INDEX_CACHE_MISSES = 0


def _build_archive_index(
    path_text: str,
    device: int,
    inode: int,
    mtime_ns: int,
    ctime_ns: int,
    size: int,
) -> _ArchiveIndex:
    """Build a compact group-offset index, overwriting stale versions in place per file."""
    global _INDEX_CACHE_HITS, _INDEX_CACHE_MISSES
    sig = (device, inode, mtime_ns, ctime_ns, size)
    cache_key = os.path.normcase(path_text)
    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            _INDEX_CACHE_HITS += 1
            _INDEX_CACHE.pop(cache_key)
            _INDEX_CACHE[cache_key] = cached
            return cached[1]
        _INDEX_CACHE_MISSES += 1
    idx = _compute_archive_index(path_text)
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE.pop(cache_key, None)
        while len(_INDEX_CACHE) >= _INDEX_CACHE_LIMIT:
            _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)))
        _INDEX_CACHE[cache_key] = (sig, idx)
    return idx


def _index_cache_clear() -> None:
    global _INDEX_CACHE_HITS, _INDEX_CACHE_MISSES
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE.clear()
        _INDEX_CACHE_HITS = 0
        _INDEX_CACHE_MISSES = 0


def _index_cache_info() -> _CacheInfo:
    with _INDEX_CACHE_LOCK:
        return _CacheInfo(_INDEX_CACHE_HITS, _INDEX_CACHE_MISSES, _INDEX_CACHE_LIMIT, len(_INDEX_CACHE))


_build_archive_index.cache_clear = _index_cache_clear  # type: ignore[attr-defined]
_build_archive_index.cache_info = _index_cache_info  # type: ignore[attr-defined]


def _compute_archive_index(path_text: str) -> _ArchiveIndex:
    path = Path(path_text)
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            if stat.st_size == 0:
                return _ArchiveIndex(path, hashlib.sha256(b"").hexdigest(), (), 0)
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                revision = hashlib.sha256(data).hexdigest()
                headers = list(_NATIVE_HEADER_BYTES_RE.finditer(data))
                pairs: list[tuple[int, int, int, bool]] = []
                pending: tuple[int, int, bool] | None = None
                dialogue_count = 0
                for index, header in enumerate(headers):
                    body_end = headers[index + 1].start() if index + 1 < len(headers) else len(data)
                    label = header.group(1)
                    if label == b"Prompt":
                        users = _prompt_user_items(data, header.end(), body_end)
                        dialogue_count += sum(_is_real_user_item(item) for item in users)
                        pending = (header.start(), header.end(), bool(users))
                    elif pending is not None:
                        prompt_start, prompt_body_start, is_user = pending
                        pairs.append((
                            prompt_start,
                            body_end,
                            prompt_body_start,
                            is_user,
                        ))
                        pending = None

                raw_groups: list[tuple[int, int, int]] = []
                current_start: int | None = None
                current_count = 0
                current_end = 0
                for pair_start, pair_end, _prompt_body_start, is_user in pairs:
                    if is_user and current_start is not None:
                        raw_groups.append((current_start, pair_start, current_count))
                        current_start = None
                    if current_start is None:
                        current_start = pair_start
                        current_count = 2 if is_user else 1
                    current_end = pair_end
                if current_start is not None:
                    raw_groups.append((current_start, current_end, current_count))

                groups: list[_ArchiveGroup] = []
                item_start = 0
                for start, end, item_count in raw_groups:
                    groups.append(_ArchiveGroup(start, end, item_start, item_count))
                    item_start += item_count
                record_archive_counts(path, dialogue_count, len(pairs))
                return _ArchiveIndex(path, revision, tuple(groups), item_start, dialogue_count, len(pairs))
    except (OSError, ValueError) as exc:
        raise HistoryUnavailableError from exc


_COUNTS_CACHE_LOCK = threading.Lock()
_COUNTS_CACHE_LIMIT = 1024
_COUNTS_CACHE: dict[tuple[str, int, int], tuple[int, int]] = {}


def record_archive_counts(
    archive_path: str | Path,
    dialogue_count: int,
    turn_count: int,
) -> None:
    """Remember dialogue/turn counts keyed by resolved path and file stat signature."""
    path = os.path.abspath(str(archive_path))
    signature = _stat_signature(path)
    if signature is None:
        return
    key = (os.path.normcase(path), signature[0], signature[1])
    counts = (int(dialogue_count), int(turn_count))
    with _COUNTS_CACHE_LOCK:
        if key in _COUNTS_CACHE:
            _COUNTS_CACHE.pop(key)
        elif len(_COUNTS_CACHE) >= _COUNTS_CACHE_LIMIT:
            _COUNTS_CACHE.pop(next(iter(_COUNTS_CACHE)))
        _COUNTS_CACHE[key] = counts


def peek_archive_counts(archive_path: str | Path) -> tuple[int, int] | None:
    """Return cached (dialogue_count, turn_count) without reading or parsing the archive."""
    path = os.path.abspath(str(archive_path))
    signature = _stat_signature(path)
    if signature is None:
        return None
    key = (os.path.normcase(path), signature[0], signature[1])
    with _COUNTS_CACHE_LOCK:
        return _COUNTS_CACHE.get(key)


def _archive_index(path: Path) -> _ArchiveIndex:
    try:
        stat = path.stat()
    except OSError as exc:
        raise HistoryUnavailableError from exc
    return _build_archive_index(
        str(path),
        int(getattr(stat, "st_dev", 0)),
        int(getattr(stat, "st_ino", 0)),
        int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
        int(stat.st_ctime_ns),
        int(stat.st_size),
    )


def read_archive_counts(archive_path: str | Path) -> tuple[int, int]:
    """Human inputs and completed Prompt/Response turns, cached by revision.

    Tools and automatic retries count as model turns, not human dialogues.
    A pending human input counts as a dialogue, not a completed model turn.
    """
    resolved = Path(archive_path).resolve()
    index = _archive_index(resolved)
    counts = (index.dialogue_count, index.turn_count)
    record_archive_counts(resolved, counts[0], counts[1])
    return counts


def read_archive_total(archive_path: str | Path | None) -> int:
    """The next visible-message ordinal, without rendering response bodies."""
    return _archive_index(Path(archive_path).resolve()).total if archive_path else 0


def _read_indexed_window(
    index: _ArchiveIndex,
    *,
    before: int | None,
    limit: int | None,
    max_chars: int | None,
    turns: int | None = None,
) -> tuple[list[dict[str, Any]], bool, int | None] | None:
    end = index.total if before is None else max(0, min(before, index.total))
    if end == 0:
        return [], False, None

    # One extra ordinal is enough for _window_items' assistant/user pairing fix;
    # turn mode loads a generous item span so the real-turn walker sees enough
    # user turns even when retry/auto-continue injections inflate the ratio.
    if turns is not None:
        candidate_start = max(0, end - (turns + _TURN_SNAP_EXTEND) * 4 - 4)
    else:
        assert limit is not None
        candidate_start = max(0, end - limit - 1)
    groups = [
        group
        for group in index.groups
        if group.item_start < end and group.item_start + group.item_count > candidate_start
    ]
    if not groups:
        return None
    first, last = groups[0], groups[-1]
    # Bound retained transcript content (at most 2 MiB of source per cache key).
    # Large windows still render, but aren't held in memory across requests.
    project = (_project_indexed_groups if last.end - first.start <= 2 * 1024 * 1024
               else _project_indexed_groups.__wrapped__)
    items = project(index.path, index.revision, first, last)
    if items is None:
        return None
    candidates = [
        item for item in items if candidate_start <= int(item["ordinal"]) < end
    ]
    window, _local_has_more, _local_before = _window_items(
        candidates,
        before=None,
        limit=limit,
        max_chars=max_chars,
        turns=turns,
    )
    has_more = bool(window and int(window[0]["ordinal"]) > 0)
    return deepcopy(window), has_more, int(window[0]["ordinal"]) if has_more else None


# This raw-byte cap is a work guard, not a prediction of rendered size:
# archived tool output can be much bigger than its visible projection.
_DESKTOP_PAGE_SOURCE_BYTES = 4 * 1024 * 1024
_DESKTOP_PAGE_MAX_CHARS = 1_600_000


def _read_desktop_window(
    index: _ArchiveIndex,
    *,
    before: int | None,
    limit: int | None,
    max_chars: int,
    turns: int | None,
) -> tuple[list[dict[str, Any]], bool, int | None] | None:
    """Walk the indexed tail one display group at a time, with soft budgets.

    An individual group may exceed either budget. Return it intact if it is
    the first one so the exclusive ordinal cursor can always move backward.
    """
    end = index.total if before is None else min(before, index.total)
    if end <= 0:
        return [], False, None
    chunks: list[list[dict[str, Any]]] = []
    source_bytes = selected_chars = selected_items = real_turns = 0
    for group in reversed(index.groups):
        if group.item_start >= end:
            continue
        visible_count = min(group.item_count, end - group.item_start)
        group_bytes = group.end - group.start
        if chunks and (
            source_bytes + group_bytes > _DESKTOP_PAGE_SOURCE_BYTES
            or (turns is not None and real_turns >= turns)
            or (turns is None and limit is not None and selected_items + visible_count > limit)
        ):
            break
        project = (_project_indexed_groups if group_bytes <= _DESKTOP_PAGE_SOURCE_BYTES
                   else _project_indexed_groups.__wrapped__)
        items = project(index.path, index.revision, group, group)
        if items is None:
            return None  # Fall back to the canonical projection on unindexable input.
        items = items[:visible_count]
        chars = sum(len(str(item.get("content", ""))) for item in items)
        if chunks and selected_chars + chars > max_chars:
            break
        chunks.append(items)
        source_bytes += group_bytes
        selected_chars += chars
        selected_items += visible_count
        real_turns += sum(_is_real_user_item(item) for item in items)
        if selected_chars >= max_chars:
            break
    if not chunks:
        return None
    window = [item for chunk in reversed(chunks) for item in chunk]
    cursor = int(window[0]["ordinal"])
    return deepcopy(window), cursor > 0, cursor or None


@lru_cache(maxsize=128)
def _project_indexed_groups(path: Path, revision: str, first: _ArchiveGroup,
                            last: _ArchiveGroup) -> list[dict[str, Any]] | None:
    del revision  # Included in the cache key.
    try:
        with path.open("rb") as handle:
            handle.seek(first.start)
            raw = handle.read(last.end - first.start)
            tool_tail = ""
            # Results for the final call live in the next Prompt. Read only that
            # prompt through mmap; never load the next group's response body.
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                headers = _NATIVE_HEADER_BYTES_RE.finditer(data, last.end)
                prompt_header = next(headers, None)
                response_header = next(headers, None)
                if (prompt_header and response_header
                        and prompt_header.group(1) == b"Prompt"
                        and response_header.group(1) == b"Response"):
                    try:
                        payload = json.loads(data[prompt_header.end():response_header.start()])
                        blocks = payload.get("content", []) if isinstance(payload, dict) else []
                        results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
                        if results:
                            tool_tail = ("\n=== Prompt ===\n" + json.dumps({"content": results})
                                         + "\n=== Response ===\n[]\n")
                    except (ValueError, TypeError):
                        pass
                del headers, prompt_header, response_header
    except OSError as exc:
        raise HistoryUnavailableError from exc

    items = _items_from_text(raw.decode("utf-8", errors="replace"), first.item_start, tool_tail)
    expected_count = last.item_start + last.item_count - first.item_start
    return items if len(items) == expected_count else None


# ── Real-turn paging (hub history v2) ─────────────────────────────
# GA-side retry/auto-continue injections read as ordinary user prompts in the
# archive, but they are not human turns.  Keep this prefix list in sync with
# GA's injection templates (engine "[ERROR] Incomplete response." family plus
# the hub "继续上一条回复…" / "上一条回复因可恢复…" notices).
_RETRY_INJECTED_PREFIXES = (
    "[ERROR] Incomplete response.",
    "继续上一条回复",
    "上一条回复因可恢复",
)
_TURN_SNAP_SHRINK = 3  # keep a local-day edge when it is ≤3 turns away
_TURN_SNAP_EXTEND = 8  # reach a local-day edge by adding at most 8 turns
_TURN_DEFAULT_MAX_CHARS = 8_000_000  # hard safety net for one turn page


def _is_real_user_item(item: dict[str, Any]) -> bool:
    """True for human user turns; retry/auto-continue injections are not turns."""
    if item.get("role") != "user":
        return False
    content = str(item.get("content", "")).lstrip()
    return not content.startswith(_RETRY_INJECTED_PREFIXES)


def _turn_window_start(
    items: list[dict[str, Any]],
    end: int,
    turns: int,
    max_chars: int | None,
) -> int:
    """Pick the page start ordinal for a real-turn-counted window.

    Walks back from ``end`` until ``turns`` real user turns are covered, then
    prefers a start that also lands on a local-day boundary (timestamps are the
    archive's naive local stamps) within a bounded shrink/extend window.
    ``max_chars`` is a soft budget: an oversized single turn is still returned
    intact rather than dropped, mirroring the limit-mode contract.
    """
    budget = max_chars if max_chars is not None else _TURN_DEFAULT_MAX_CHARS
    prefix = [0] * (len(items) + 1)
    for index, item in enumerate(items):
        prefix[index + 1] = prefix[index] + len(str(item.get("content", "")))

    turn_starts: list[int] = []  # real user ordinals, newest first
    for index in range(end - 1, -1, -1):
        if _is_real_user_item(items[index]):
            turn_starts.append(index)
            if len(turn_starts) >= turns + _TURN_SNAP_EXTEND:
                break

    def char_len(start: int) -> int:
        return prefix[end] - prefix[start]

    def day_edge(start: int) -> bool:
        if start <= 0 or start >= end:
            return False
        before_ts = items[start - 1].get("timestamp")
        after_ts = items[start].get("timestamp")
        if not before_ts or not after_ts:
            return False
        return str(before_ts)[:10] != str(after_ts)[:10]

    exact_k = min(turns, len(turn_starts))
    if exact_k <= 0:
        return 0

    # Candidates ordered by distance from the exact cut, extend side first.
    candidates: list[int] = [exact_k]
    for delta in range(1, _TURN_SNAP_EXTEND + 1):
        if exact_k + delta <= len(turn_starts):
            candidates.append(exact_k + delta)
        if delta <= _TURN_SNAP_SHRINK and exact_k - delta >= 1:
            candidates.append(exact_k - delta)

    fallback = turn_starts[exact_k - 1]
    for k in candidates:
        start = turn_starts[k - 1]
        if char_len(start) <= budget and day_edge(start):
            return start
    if char_len(fallback) <= budget:
        return fallback
    # Budget exceeded even at the exact cut: drop oldest turns until it fits,
    # keeping at least one turn so the client can always make progress.
    for k in range(exact_k - 1, 0, -1):
        if char_len(turn_starts[k - 1]) <= budget:
            return turn_starts[k - 1]
    return turn_starts[0]


def _window_items(
    items: list[dict[str, Any]],
    *,
    before: int | None,
    limit: int | None,
    max_chars: int | None,
    turns: int | None = None,
) -> tuple[list[dict[str, Any]], bool, int | None]:
    """Return a newest-first bounded slice while preserving display order.

    ``before`` is an exclusive message ordinal.  A missing ``limit`` keeps the
    legacy full-history behaviour for non-GA-Hub clients.  When bounded, the
    character budget prevents a handful of very large Markdown responses from
    rebuilding a multi-megabyte DOM on first paint.
    """
    end = len(items) if before is None else max(0, min(before, len(items)))
    if turns is not None:
        start = _turn_window_start(items, end, turns, max_chars)
    elif limit is None:
        return items[:end], False, None
    else:
        start = end
        selected_chars = 0
        while start > 0 and end - start < limit:
            item_chars = len(str(items[start - 1].get("content", "")))
            if max_chars is not None and start < end and selected_chars + item_chars > max_chars:
                break
            start -= 1
            selected_chars += item_chars

    # Avoid opening a page with an orphaned assistant answer when the paired
    # user prompt is immediately before it.  This may exceed the soft budget by
    # one message, which is preferable to losing the turn boundary.
    if start > 0 and items[start].get("role") == "assistant" and items[start - 1].get("role") == "user":
        start -= 1

    has_more = start > 0
    return items[start:end], has_more, start if has_more else None


def _read_archive_messages(
    archive_path: str | Path | None,
    *,
    before: int | None = None,
    limit: int | None = None,
    max_chars: int | None = None,
    turns: int | None = None,
    desktop: bool = False,
) -> dict[str, Any]:
    """Apply the same failure contract to full and indexed archive reads."""
    try:
        return _read_archive_messages_impl(
            archive_path, before=before, limit=limit,
            max_chars=max_chars, turns=turns, desktop=desktop,
        )
    except HistoryUnavailableError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        # UnicodeError is a ValueError. Never replace failed reads with empty history.
        raise HistoryUnavailableError from exc


def _read_archive_messages_impl(
    archive_path: str | Path | None,
    *,
    before: int | None = None,
    limit: int | None = None,
    max_chars: int | None = None,
    turns: int | None = None,
    desktop: bool = False,
) -> dict[str, Any]:
    """Return UI messages from one bound GA archive, never persisting content."""
    if not archive_path:
        return {
            "archive_bound": False,
            "revision": None,
            "items": [],
            "total": 0,
            "has_more": False,
            "next_before": None,
        }
    path = Path(archive_path).resolve()
    if desktop:
        max_chars = max_chars if max_chars is not None else _DESKTOP_PAGE_MAX_CHARS
        if limit is None and turns is None:
            limit = 40
    if limit is not None or turns is not None:
        index = _archive_index(path)
        if desktop:
            assert max_chars is not None
            indexed = _read_desktop_window(
                index, before=before, limit=limit, max_chars=max_chars, turns=turns,
            )
        else:
            indexed = _read_indexed_window(
                index, before=before, limit=limit, max_chars=max_chars, turns=turns,
            )
        if indexed is not None:
            window, has_more, next_before = indexed
            return {
                "archive_bound": True,
                "revision": index.revision,
                "items": window,
                "total": index.total,
                "has_more": has_more,
                "next_before": next_before,
            }

    try:
        data = path.read_bytes()
        messages = read_ui_messages(path)
    except (OSError, HistoryUnavailableError) as exc:
        raise HistoryUnavailableError from exc
    timestamps = _message_timestamps(data.decode("utf-8", errors="replace"))
    items = _items_from_messages(messages, timestamps)
    window, has_more, next_before = _window_items(
        items,
        before=before,
        limit=limit,
        max_chars=max_chars,
        turns=turns,
    )
    return {
        "archive_bound": True,
        "revision": hashlib.sha256(data).hexdigest(),
        "items": window,
        "total": len(items),
        "has_more": has_more,
        "next_before": next_before,
    }


# ── GA archive catalogue ──────────────────────────────────────────
# Which GA-native sessions exist right now. list_sessions() (without a
# rewind_root) enumerates exactly temp/model_responses/model_responses_*.txt,
# so the directory signature below fully covers its scan universe: if no
# archive path changed mtime/size/name, the GA enumeration result cannot have
# changed either.

_CATALOGUE_LOCK = threading.Lock()
_CATALOGUE_STATE: tuple | None = None
_CATALOGUE_INDEX: dict[str, tuple] = {}


def _fast_archive_entries() -> list[tuple[str, float, str, int]] | None:
    """List GA archives by directory stat without parsing every archive body."""
    root = _paths.GA_ROOT
    if root is None:
        return None
    archive_dir = _paths.ga_archives_dir()
    rows: list[tuple[float, str, str, int]] = []
    try:
        with os.scandir(archive_dir) as entries:
            for entry in entries:
                if not (entry.name.startswith("model_responses_") and entry.name.endswith(".txt")):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                rows.append((stat.st_mtime, entry.path, "", 0))
    except OSError:
        return []
    rows.sort(key=lambda item: item[0], reverse=True)
    return [(path, mtime, preview, rounds) for mtime, path, preview, rounds in rows]


def _ga_sessions() -> list[tuple]:
    """Return GA-native archive rows quickly via scandir, else GA's native bridge."""
    fast = _fast_archive_entries()
    if fast is not None:
        return fast
    return _archive_bridge().list_native_sessions()


def _catalogue_signature() -> tuple:
    root = _paths.GA_ROOT
    if root is None:
        return ()
    archive_dir = _paths.ga_archives_dir()
    entries = []
    try:
        paths = archive_dir.glob("model_responses_*.txt")
        for path in paths:
            try:
                stat = path.stat()
                entries.append((path.name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                continue
    except OSError:
        return ()
    return tuple(sorted(entries))


def invalidate_archive_catalogue() -> None:
    """Drop the cached GA session catalogue (after archive deletion)."""
    global _CATALOGUE_STATE, _CATALOGUE_INDEX
    with _CATALOGUE_LOCK:
        _CATALOGUE_STATE = None
        _CATALOGUE_INDEX = {}


def refresh_archive_catalogue() -> dict[str, tuple]:
    """Return the basename→GA-row map, re-scanning GA only when files changed."""
    global _CATALOGUE_STATE, _CATALOGUE_INDEX
    signature = _catalogue_signature()
    with _CATALOGUE_LOCK:
        if signature != _CATALOGUE_STATE:
            index: dict[str, tuple] = {}
            for row in _ga_sessions():
                index.setdefault(os.path.basename(row[0]), row)
            _CATALOGUE_INDEX = index
            _CATALOGUE_STATE = signature
        return _CATALOGUE_INDEX


def archive_session_by_id(cid: str) -> tuple | None:
    """Find a GA session tuple by its basename id (newest row wins)."""
    return refresh_archive_catalogue().get(cid)


def list_archive_sessions() -> list[tuple]:
    """GA-order session rows (mtime desc) — the one enumeration for listings.

    GA's preview carries the IM [FILE:...] header, so it is stripped here where
    both the listing and its title/content search consume these rows.
    """
    return [
        (path, mtime, _strip_file_hint(preview), *rest)
        for path, mtime, preview, *rest in _ga_sessions()
    ]


def _stat_signature(path_text: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path_text)
    except OSError:
        return None
    return (
        int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
        int(stat.st_size),
    )


# Listing only needs the first real user question — as a display preview and as
# the origin probe (did an IM frontend inject this turn?).  Reading a bounded
# head answers both, and is enough for native GA archives (the prompt header and
# JSON normally occur in the first few KB), while keeping a pathological
# multi-GB archive from turning one list request into a full-history parse.
# Content search reads bounded chunks so "search all archives" cannot read
# whole multi-GB files.
FIRST_USER_PREVIEW_READ_BYTES = 64 * 1024
SEARCH_READ_CHUNK_BYTES = 256 * 1024
_PROMPT_BLOCK_RE = re.compile(
    r"^=== Prompt ===[^\r\n]*\r?\n(.*?)(?=^=== (?:Prompt|Response) ===|\Z)",
    re.DOTALL | re.MULTILINE,
)


class _FirstUserHead(NamedTuple):
    """Both facts the listing reads out of one bounded archive head."""

    preview: str
    from_im: bool


@lru_cache(maxsize=1024)
def _first_user_head(path: str, mtime_ns: int, size: int) -> _FirstUserHead:
    """Read one archive head once; report its display preview and its origin.

    ``mtime_ns`` and ``size`` are part of the cache key; callers never need a
    global invalidation when a session is appended or replaced.  Each prompt is
    wrapped with an empty response and classified by GA's public projector, so
    response-less tail prompts keep their existing preview semantics without
    importing GA's private parser helpers.

    ``from_im`` reads the *unstripped* head: GA's chat frontends prepend
    ``_FILE_HINT`` to every prompt before it reaches the agent, so a first user
    question starting with it was injected by an IM frontend.  A local/CLI
    session never carries it, and no archive records *which* IM frontend wrote
    it — so this is the only origin signal the files hold.
    """
    del mtime_ns, size  # identity-only cache inputs
    try:
        with open(path, "rb") as fh:
            head = fh.read(FIRST_USER_PREVIEW_READ_BYTES)
        archive = _archive_bridge()
    except (OSError, ImportError):
        return _FirstUserHead("", False)
    text = head.decode("utf-8", errors="replace")
    for body in _PROMPT_BLOCK_RE.findall(text):
        probe = f"=== Prompt ===\n{body}\n=== Response ===\n"
        try:
            projected = archive.project_archive_text(probe)
        except (ValueError, TypeError, UnicodeError):
            continue
        raw = next(
            (
                str(message.get("content") or "").strip()
                for message in projected
                if message.get("role") == "user"
            ),
            "",
        )
        content = _strip_file_hint(raw)
        # A header-only IM prompt folds as a continuation (GA's projector
        # agrees), so it must not end the scan — nor claim the archive as IM.
        if content:
            return _FirstUserHead(
                " ".join(content.split())[:200],
                raw.startswith(_FILE_HINT),
            )
    return _FirstUserHead("", False)


@lru_cache(maxsize=1024)
def _first_user_preview_head(path: str, mtime_ns: int, size: int) -> str:
    """Extract the first user question from a bounded archive head."""
    return _first_user_head(path, mtime_ns, size).preview


def first_user_preview(archive_path: str | Path) -> str:
    """Return the original user question used as the default display title."""
    path = os.path.abspath(str(archive_path))
    signature = _stat_signature(path)
    if signature is None:
        return ""
    return _first_user_preview_head(path, signature[0], signature[1])


def first_user_has_file_hint(archive_path: str | Path) -> bool:
    """True when an IM frontend injected this archive's first user question.

    Same bounded head read and cache as ``first_user_preview`` — the one
    difference is that this reports the header instead of stripping it.
    """
    path = os.path.abspath(str(archive_path))
    signature = _stat_signature(path)
    if signature is None:
        return False
    return _first_user_head(path, signature[0], signature[1]).from_im


@lru_cache(maxsize=2048)
def _archive_contains_query(
    path: str,
    mtime_ns: int,
    size: int,
    query: str,
) -> bool:
    """Search an archive in bounded chunks, caching by file revision."""
    del mtime_ns, size
    needle = query.encode("utf-8", errors="ignore").lower()
    if not needle:
        return True
    overlap = max(0, len(needle) - 1)
    carry = b""
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(SEARCH_READ_CHUNK_BYTES)
                if not chunk:
                    return False
                haystack = carry + chunk.lower()
                if needle in haystack:
                    return True
                carry = haystack[-overlap:] if overlap else b""
    except OSError:
        return False


def restore_ga_archive(agent, path: str):
    """Run GA's blocking archive restore — the single GA-frontend seam.

    Both restore routes (agent sessions/{idx} and conversations/{cid}) go
    through here so "which GA helper mutates the working history" has one
    home next to the archive read/enumerate helpers.
    """
    return restore_archive(agent, path)


def archive_contains(archive_path: str | Path, query: str) -> bool:
    """Bounded chunked raw-text search with a per-revision cache."""
    path = os.path.abspath(str(archive_path))
    signature = _stat_signature(path)
    if signature is None:
        return False
    return _archive_contains_query(path, signature[0], signature[1], query)


def read_archive_messages(archive_path: str | Path | None, **kwargs: Any) -> dict[str, Any]:
    result = _read_archive_messages(archive_path, **kwargs)
    from .archive_identity import project_identity
    return project_identity(archive_path, result)
