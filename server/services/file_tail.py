"""Bounded readers for append-only text and JSONL files."""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any


def read_tail_lines(
    path: str | Path,
    limit: int,
    *,
    max_limit: int = 5000,
    max_bytes: int = 4 * 1024 * 1024,
) -> list[str]:
    """Return final text lines in O(N) time with a hard byte ceiling."""
    limit = max(1, min(int(limit), max_limit))
    byte_cap = max(64 * 1024, int(max_bytes))
    try:
        with Path(path).open("rb") as handle:
            end = int(handle.seek(0, os.SEEK_END))
            if end <= 0:
                return []
            position = end
            chunks: list[bytes] = []
            newline_count = 0
            bytes_read = 0
            block_size = 64 * 1024
            while position > 0 and newline_count <= limit and bytes_read < byte_cap:
                to_read = min(block_size, position, byte_cap - bytes_read)
                start = position - to_read
                handle.seek(start)
                chunk = handle.read(to_read)
                if not chunk:
                    break
                chunks.append(chunk)
                newline_count += chunk.count(b"\n")
                bytes_read += len(chunk)
                position = start
    except (FileNotFoundError, IsADirectoryError):
        return []

    data = b"".join(reversed(chunks))
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return text.splitlines()[-limit:]


def read_jsonl_tail(path: str | Path, limit: int, *, max_limit: int = 5000) -> list[dict[str, Any]]:
    """Parse the final raw JSONL lines and return valid records newest first."""
    out: list[dict[str, Any]] = []
    for line in reversed(read_tail_lines(path, limit, max_limit=max_limit)):
        try:
            value = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def read_jsonl_matching_tail(
    path: str | Path, limit: int, matches: Callable[[dict[str, Any]], bool], *, max_limit: int = 5000,
) -> list[dict[str, Any]]:
    """Read newest matches, stopping once the requested number has been found."""
    limit = max(1, min(int(limit), max_limit))
    out: list[dict[str, Any]] = []
    try:
        with Path(path).open("rb") as handle:
            position = handle.seek(0, os.SEEK_END)
            remainder = b""
            while position:
                start = max(0, position - 64 * 1024)
                handle.seek(start)
                lines = (handle.read(position - start) + remainder).split(b"\n")
                remainder = lines.pop(0) if start else b""
                position = start
                for line in reversed(lines):
                    try:
                        row = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(row, dict) and matches(row):
                        out.append(row)
                        if len(out) == limit:
                            return out
    except (FileNotFoundError, IsADirectoryError):
        return []
    return out
