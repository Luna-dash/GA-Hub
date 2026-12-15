"""ACP error classifiers, turn-outcome evaluation, and protobuf/SQLite/transcript usage decoders."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .agy_acp_tools import _bound_text

_ERROR_STEP_TYPE = 17
_PLANNER_RESPONSE_STEP_TYPE = 15
_MAX_ERROR_PAYLOAD_BYTES = 16_384
_API_ERROR_RE = re.compile(r"Error (\d{3}), Message: (.+?), Status: ([A-Z_]+)", re.S)
_STATUS_ERROR_RE = re.compile(r"(?<![A-Z_])([A-Z_]+) \(code (\d{3})\): ([^\x00-\x1f\x7f-\x9f]+)")
_QUOTA_EXHAUSTED_RE = re.compile(r"\breason:QUOTA_EXHAUSTED\b")
_INVALID_THINKING_SIGNATURE_RE = re.compile(
    r"\bmessages\.\d+\.content\.\d+(?:\.thinking\.signature: Field required|: Invalid `signature` in `thinking` block)"
)
_UNSUPPORTED_FUNCTION_MIME_RE = re.compile(
    r"Unsupported mime type:\s*([^\s.,;]+)\s+in contents\.function_response\.inline_data\b",
    re.IGNORECASE,
)
_RESET_TIMESTAMP_RE = re.compile(r"\bquotaResetTimeStamp:([^\s\]]+)")
_RESET_DELAY_RE = re.compile(r"\bquotaResetDelay:((?:\d+(?:\.\d+)?(?:ns|us|µs|μs|ms|h|m|s))+)(?=[\s\]])")
_RETRY_DELAY_RE = re.compile(r"\bretryDelay:((?:\d+(?:\.\d+)?(?:ns|us|µs|μs|ms|h|m|s))+)(?=[\s\]])")
_GO_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|μs|ms|h|m|s)")
_GO_DURATION_UNITS = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}
_PROTO_TS_MIN_SEC = 1_000_000_000
_PROTO_TS_MAX_SEC = 4_102_444_800
_MAX_PLANNER_STEP_DURATION_SEC = 3600.0
_LAST_MODEL_TAIL_BYTES = 64 * 1024

def _parse_reset_seconds(text: str, now_ts: float | None = None) -> int | None:
    now_val = time.time() if now_ts is None else now_ts
    ts_match = _RESET_TIMESTAMP_RE.search(text)
    if ts_match:
        raw_ts = ts_match.group(1).strip()
        try:
            iso_norm = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            dt = datetime.fromisoformat(iso_norm)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = dt.timestamp() - now_val
            if delta > 0:
                return max(1, int(math.ceil(delta)))
        except ValueError:
            pass
    delay_match = _RESET_DELAY_RE.search(text) or _RETRY_DELAY_RE.search(text)
    if not delay_match:
        return None
    total_sec = 0.0
    for amount, unit in _GO_DURATION_PART_RE.findall(delay_match.group(1)):
        total_sec += float(amount) * _GO_DURATION_UNITS.get(unit, 0.0)
    return max(1, int(math.ceil(total_sec))) if total_sec > 0 else None


def classify_poisoned_thread_error(text: str | None) -> dict[str, Any] | None:
    """Classify unrecoverable thread-history errors requiring conversation reset."""
    if not text:
        return None
    if _INVALID_THINKING_SIGNATURE_RE.search(text):
        return {
            "status": "cli_error",
            "code": "INVALID_THINKING_SIGNATURE",
            "error": "Antigravity 保存的会话 thinking 签名已失效，已自动重置会话映射，下一条消息将附带前文摘要开启新会话。",
            "retryable": True,
            "thread_broken": True,
            "reset_seconds": None,
        }
    mime_match = _UNSUPPORTED_FUNCTION_MIME_RE.search(text)
    if mime_match:
        mime = mime_match.group(1)
        return {
            "status": "cli_error",
            "code": "UNSUPPORTED_FUNCTION_MIME",
            "error": (
                f"Antigravity 工具返回了上游模型不支持的文件格式（{mime}），"
                "已自动重置当前会话映射；下一条消息将附带前文摘要开启新会话（请避免直接读取 .ico 等图标文件）。"
            ),
            "retryable": True,
            "thread_broken": True,
            "reset_seconds": None,
        }
    return None


_RATE_LIMIT_ERROR_RE = re.compile(
    r"(?:\brate[\s_-]?limit(?:ed|ing|s)?\b|\btoo\s+many\s+requests\b|\bquota\b|\bresource_exhausted\b|\b429\b)",
    re.I,
)
_AUTH_ERROR_RE = re.compile(
    r"(?:\bauthentication\b|\bunauthenticated\b|\bunauthorized\b|\bnot\s+logged\s+in\b|\blogin\s+required\b"
    r"|\bsign[\s_-]?in\b|\blog[\s_-]?in\b|\bauth[\s_-]?required\b|\bauth[\s_-]?error\b|\bauth[\s_-]?failed\b"
    r"|\binvalid_grant\b|\binvalid\s+credentials?\b|\btoken\s+expired\b|\bcredentials?\s+expired\b|未登录|需要登录|登录已过期)",
    re.I,
)


def is_rate_limit_error_text(text: str | None) -> bool:
    """Return True only for genuine rate-limit / quota / 429 error messages (word-boundary safe)."""
    return bool(text and _RATE_LIMIT_ERROR_RE.search(text))


def is_auth_error_text(text: str | None) -> bool:
    """Return True only for genuine authentication/login error messages (avoids 'author'/'authority')."""
    return bool(text and _AUTH_ERROR_RE.search(text))


def parse_reset_seconds(text: str | None, now_ts: float | None = None) -> int | None:
    if not text:
        return None
    return _parse_reset_seconds(text, now_ts=now_ts)


def evaluate_turn_outcome(
    stop_reason: str | None,
    step_type: int | None,
    payload: bytes | str | None,
    reached_model: bool,
    *,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Classify hidden upstream API failures reported via `stopReason` / session log `steps`."""
    if step_type == _ERROR_STEP_TYPE:
        if isinstance(payload, (bytes, bytearray)):
            error_text: str | None = bytes(payload).decode("utf-8", errors="replace")
        elif isinstance(payload, str):
            error_text = payload
        else:
            error_text = ""
    else:
        error_text = None

    if error_text is None and stop_reason != "refusal":
        return None

    text = error_text or ""
    api_match = _API_ERROR_RE.search(text) or _STATUS_ERROR_RE.search(text)
    # _API_ERROR_RE yields (http, message, status); _STATUS_ERROR_RE yields (status, http, message).
    if api_match:
        if api_match.re is _API_ERROR_RE:
            http_status, message, status_name = api_match.group(1), api_match.group(2), api_match.group(3)
        else:
            status_name, http_status, message = api_match.group(1), api_match.group(2), api_match.group(3)
    else:
        http_status, message, status_name = None, None, None

    if _QUOTA_EXHAUSTED_RE.search(text):
        reset_sec = _parse_reset_seconds(text, now_ts=now_ts)
        return {
            "status": "rate_limited",
            "code": status_name or "QUOTA_EXHAUSTED",
            "error": "当前账号本周期 Antigravity 配额已耗尽，请稍后重试或切换账号。",
            "retryable": True,
            "thread_broken": False,
            "reset_seconds": reset_sec,
        }

    poisoned = classify_poisoned_thread_error(text)
    if poisoned is not None:
        return poisoned

    if api_match is not None and http_status and message:
        rate_limited = http_status == "429" or status_name == "RESOURCE_EXHAUSTED"
        transient_not_found = http_status == "404" and reached_model
        reset_sec = _parse_reset_seconds(text, now_ts=now_ts)
        if rate_limited:
            return {
                "status": "rate_limited",
                "code": status_name or "RESOURCE_EXHAUSTED",
                "error": _bound_text(message.strip(), 512),
                "retryable": True,
                "thread_broken": False,
                "reset_seconds": reset_sec,
            }
        return {
            "status": "cli_error",
            "code": status_name,
            "error": _bound_text(message.strip(), 512),
            "retryable": transient_not_found or int(http_status) >= 500,
            "thread_broken": False,
            "transient_not_found": transient_not_found,
            "resume_with": "continue" if transient_not_found else None,
            "reset_seconds": reset_sec,
        }

    if stop_reason == "refusal":
        if not reached_model:
            # Antigravity emits `stopReason: "refusal"` without reaching the model when quota is exhausted.
            reset_sec = _parse_reset_seconds(text, now_ts=now_ts)
            return {
                "status": "rate_limited",
                "code": status_name or "QUOTA_EXHAUSTED",
                "error": "当前账号本周期 Antigravity 配额已耗尽，请稍后重试或切换账号。",
                "retryable": True,
                "thread_broken": False,
                "reset_seconds": reset_sec,
            }
        return {
            "status": "cli_error",
            "code": "REFUSAL",
            "error": "模型拒绝了该请求（安全或策略限制），未消耗配额熔断。",
            "retryable": False,
            "thread_broken": False,
            "reset_seconds": None,
        }

    return {
        "status": "cli_error",
        "code": "PROVIDER_ERROR",
        "error": "Antigravity 因内部错误中止了本轮响应。",
        "retryable": False,
        "thread_broken": False,
        "reset_seconds": None,
    }


def _read_varint(data: bytes, pos: int) -> tuple[int, int] | None:
    """Decode an unsigned base-128 protobuf varint within a 10-byte guard."""
    val = 0
    shift = 0
    n = len(data)
    while pos < n and shift < 70:
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    return None


def _iter_proto_fields(data: bytes) -> Iterator[tuple[int, int, Any]]:
    """Yield `(field_number, wire_type, value)` pairs, stopping cleanly on truncation."""
    pos = 0
    n = len(data)
    while pos < n:
        tag_res = _read_varint(data, pos)
        if tag_res is None:
            return
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            return
        if wire_type == 0:
            val_res = _read_varint(data, pos)
            if val_res is None:
                return
            val, pos = val_res
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > n:
                return
            yield field_num, wire_type, data[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            len_res = _read_varint(data, pos)
            if len_res is None:
                return
            length, pos = len_res
            if length < 0 or pos + length > n:
                return
            yield field_num, wire_type, data[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                return
            yield field_num, wire_type, data[pos : pos + 4]
            pos += 4
        else:
            return


def _decode_proto_timestamp(data: bytes) -> float | None:
    """Decode a protobuf `google.protobuf.Timestamp` strictly into epoch seconds."""
    if not data or len(data) > 32:
        return None
    pos = 0
    n = len(data)
    seconds: int | None = None
    nanos = 0
    while pos < n:
        tag_res = _read_varint(data, pos)
        if tag_res is None:
            return None
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type != 0 or field_num not in (1, 2):
            return None
        val_res = _read_varint(data, pos)
        if val_res is None:
            return None
        val, pos = val_res
        if field_num == 1:
            seconds = val
        else:
            nanos = val
    if seconds is None or seconds < _PROTO_TS_MIN_SEC or seconds > _PROTO_TS_MAX_SEC:
        return None
    if nanos < 0 or nanos >= 1_000_000_000:
        return None
    return seconds + nanos / 1_000_000_000.0


def _extract_planner_step_duration_ms(payload: bytes) -> int | None:
    """Extract `completed_at - created_at` (ms) from `PLANNER_RESPONSE` metadata field 5."""
    if not payload:
        return None
    for field_num, wire_type, value in _iter_proto_fields(payload):
        if field_num != 5 or wire_type != 2:
            continue
        created_at: float | None = None
        completed_8: float | None = None
        completed_7: float | None = None
        completed_32: float | None = None
        for meta_num, meta_wire, meta_val in _iter_proto_fields(value):
            if meta_wire != 2:
                continue
            if meta_num == 1:
                created_at = _decode_proto_timestamp(meta_val)
            elif meta_num == 8:
                completed_8 = _decode_proto_timestamp(meta_val)
            elif meta_num == 7:
                completed_7 = _decode_proto_timestamp(meta_val)
            elif meta_num == 32:
                completed_32 = _decode_proto_timestamp(meta_val)
        completed_at = (
            completed_8
            if completed_8 is not None
            else (completed_7 if completed_7 is not None else completed_32)
        )
        if created_at is None or completed_at is None:
            return None
        delta_sec = completed_at - created_at
        if delta_sec <= 0.0 or delta_sec > _MAX_PLANNER_STEP_DURATION_SEC:
            return None
        ms = int(round(delta_sec * 1000.0))
        return ms if ms > 0 else None
    return None


def _extract_step_meta_model_refs(metadata: bytes) -> tuple[int | None, int]:
    """Extract `(model_id, gen_metadata_idx)` from a `steps.metadata` protobuf blob."""
    model_id: int | None = None
    fallback_model_id: int | None = None
    gen_idx = 0
    for field_num, wire_type, value in _iter_proto_fields(metadata):
        if field_num == 11 and wire_type == 0:
            model_id = int(value)
        elif field_num == 9 and wire_type == 2 and fallback_model_id is None:
            for sub_num, sub_wire, sub_val in _iter_proto_fields(value):
                if sub_num == 1 and sub_wire == 0:
                    fallback_model_id = int(sub_val)
                    break
        elif field_num == 20 and wire_type == 2:
            for sub_num, sub_wire, sub_val in _iter_proto_fields(value):
                if sub_num == 3 and sub_wire == 0:
                    gen_idx = int(sub_val)
                    break
    return (model_id if model_id is not None else fallback_model_id), gen_idx


def _extract_gen_metadata_entry(blob: bytes) -> dict[str, Any]:
    """Extract `{model_id, gen_model, model_enum, gen_display_name}` from `gen_metadata.data`."""
    info: dict[str, Any] = {}
    for field_num, wire_type, value in _iter_proto_fields(blob):
        if field_num != 1 or wire_type != 2:
            continue
        for sub_num, sub_wire, sub_val in _iter_proto_fields(value):
            if sub_num == 3 and sub_wire == 0:
                info["model_id"] = int(sub_val)
            elif sub_num == 19 and sub_wire == 2:
                text = sub_val.decode("utf-8", errors="replace").strip()
                if text:
                    info["gen_model"] = text
            elif sub_num == 21 and sub_wire == 2:
                text = sub_val.decode("utf-8", errors="replace").strip()
                if text:
                    info["gen_display_name"] = text
            elif sub_num == 20 and sub_wire == 2:
                kv_key = ""
                kv_val = ""
                for kv_num, kv_wire, kv_raw in _iter_proto_fields(sub_val):
                    if kv_num == 1 and kv_wire == 2:
                        kv_key = kv_raw.decode("utf-8", errors="replace")
                    elif kv_num == 2 and kv_wire == 2:
                        kv_val = kv_raw.decode("utf-8", errors="replace")
                if kv_key == "model_enum" and kv_val.strip():
                    info["model_enum"] = kv_val.strip()
        break
    return info


def _read_db_step_model_map(db_path: Path, step_indices: list[int]) -> dict[int, dict[str, Any]]:
    """Read per-step model ID, `model_enum`, and `gen_model` from `steps` + `gen_metadata`."""
    clean_indices = sorted({int(i) for i in step_indices if isinstance(i, int) and not isinstance(i, bool) and i >= 0})
    if not clean_indices:
        return {}

    def _query(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
        has_gen = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'gen_metadata'").fetchone()
            is not None
        )
        step_refs: dict[int, tuple[int | None, int]] = {}
        gen_indices: set[int] = set()
        for start in range(0, len(clean_indices), 200):
            chunk = clean_indices[start : start + 200]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT idx, substr(metadata, 1, ?) FROM steps WHERE idx IN ({placeholders})",
                (_MAX_ERROR_PAYLOAD_BYTES, *chunk),
            ).fetchall()
            for idx, raw_meta in rows:
                if not isinstance(idx, int) or raw_meta is None:
                    continue
                blob = (
                    bytes(raw_meta)
                    if isinstance(raw_meta, (bytes, bytearray, memoryview))
                    else (raw_meta.encode("utf-8", errors="replace") if isinstance(raw_meta, str) else b"")
                )
                if not blob:
                    continue
                model_id, gen_idx = _extract_step_meta_model_refs(blob)
                step_refs[idx] = (model_id, gen_idx)
                if has_gen:
                    gen_indices.add(gen_idx)

        gen_by_idx: dict[int, dict[str, Any]] = {}
        if has_gen and gen_indices:
            sorted_gen = sorted(gen_indices)
            for start in range(0, len(sorted_gen), 200):
                chunk = sorted_gen[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT idx, data FROM gen_metadata WHERE idx IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for gidx, raw_data in rows:
                    if not isinstance(gidx, int) or raw_data is None:
                        continue
                    blob = (
                        bytes(raw_data)
                        if isinstance(raw_data, (bytes, bytearray, memoryview))
                        else (raw_data.encode("utf-8", errors="replace") if isinstance(raw_data, str) else b"")
                    )
                    if blob:
                        parsed = _extract_gen_metadata_entry(blob)
                        if parsed:
                            gen_by_idx[gidx] = parsed

        out: dict[int, dict[str, Any]] = {}
        for sidx, (model_id, gen_idx) in step_refs.items():
            g_info = gen_by_idx.get(gen_idx)
            entry: dict[str, Any] = {}
            if model_id is not None:
                entry["model_id"] = model_id
            if isinstance(g_info, dict):
                g_mid = g_info.get("model_id")
                if model_id is None or g_mid is None or g_mid == model_id:
                    for k in ("model_enum", "gen_model", "gen_display_name"):
                        if g_info.get(k):
                            entry[k] = g_info[k]
                    if "model_id" not in entry and g_mid is not None:
                        entry["model_id"] = g_mid
            if entry:
                out[sidx] = entry
        return out

    res = _read_steps_readonly(db_path, _query)
    return res if isinstance(res, dict) else {}


def _read_steps_readonly(db_path: Path, fn: Any) -> Any:
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    except (OSError, sqlite3.Error):
        return None
    try:
        conn.execute("PRAGMA busy_timeout = 100")
        has_steps = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'steps'"
        ).fetchone()
        return fn(conn) if has_steps is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        num = int(val)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _normalize_utc_iso(raw: Any) -> str:
    """Parse an aware ISO-8601 timestamp and normalize to UTC `+00:00` string, or `""`."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return ""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return ""
    return dt.astimezone(timezone.utc).isoformat()


def _parse_transcript_usage_line(raw_line: bytes) -> dict[str, Any] | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    kind = str(obj.get("type") or "").strip().upper()
    if kind not in {"PLANNER_RESPONSE", "CHECKPOINT"}:
        return None
    in_tok = _nonneg_int(obj.get("input_tokens"))
    cr_tok = _nonneg_int(obj.get("cache_read_tokens"))
    cw_tok = _nonneg_int(obj.get("cache_write_tokens"))
    out_tok = _nonneg_int(obj.get("output_tokens"))
    think_tok = _nonneg_int(obj.get("thinking_tokens"))
    if in_tok + cr_tok + cw_tok + out_tok + think_tok <= 0:
        return None
    step_idx = obj.get("step_index")
    return {
        "kind": kind,
        "step_index": step_idx if isinstance(step_idx, int) and not isinstance(step_idx, bool) else None,
        "model": str(obj.get("model") or "").strip(),
        "input_tokens": in_tok,
        "cache_read_tokens": cr_tok,
        "cache_write_tokens": cw_tok,
        "output_tokens": out_tok,
        "thinking_tokens": think_tok,
        "created_at": _normalize_utc_iso(obj.get("created_at")),
    }


def _read_transcript_step_usages(path: Path, st: os.stat_result, start_offset: int) -> list[dict[str, Any]]:
    clamped_start = start_offset if 0 <= start_offset <= st.st_size else 0
    if clamped_start >= st.st_size:
        return []
    try:
        with path.open("rb") as fh:
            if clamped_start > 0:
                fh.seek(clamped_start)
            raw_bytes = fh.read()
    except OSError:
        return []

    entries: dict[int, dict[str, Any]] = {}
    anonymous: list[dict[str, Any]] = []
    for raw_line in raw_bytes.splitlines():
        item = _parse_transcript_usage_line(raw_line)
        if item is None:
            continue
        if item["step_index"] is not None:
            entries[item["step_index"]] = item
        else:
            anonymous.append(item)

    ordered = [entries[idx] for idx in sorted(entries)]
    ordered.extend(anonymous)
    return ordered


def _read_transcript_step_usages_incremental(
    path: Path,
    st: os.stat_result,
    start_offset: int,
    cache_entry: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Incrementally parse completed JSONL lines up to the last `\\n`, overlaying any complete tail line."""
    clamped_start = start_offset if 0 <= start_offset <= st.st_size else 0
    dev_ino = (st.st_dev, st.st_ino)
    if (
        isinstance(cache_entry, dict)
        and cache_entry.get("dev_ino") == dev_ino
        and cache_entry.get("start_offset") == clamped_start
        and isinstance(cache_entry.get("parsed_offset"), int)
        and clamped_start <= cache_entry["parsed_offset"] <= st.st_size
    ):
        entry = cache_entry
    else:
        entry = {
            "dev_ino": dev_ino,
            "start_offset": clamped_start,
            "parsed_offset": clamped_start,
            "entries": {},
            "anonymous": [],
        }

    parsed_offset = int(entry["parsed_offset"])
    tail = b""
    if parsed_offset < st.st_size:
        try:
            with path.open("rb") as fh:
                if parsed_offset > 0:
                    fh.seek(parsed_offset)
                raw_bytes = fh.read()
        except OSError:
            raw_bytes = b""
        if raw_bytes:
            last_nl = raw_bytes.rfind(b"\n")
            if last_nl >= 0:
                complete_part = raw_bytes[: last_nl + 1]
                tail = raw_bytes[last_nl + 1 :]
                for raw_line in complete_part.splitlines():
                    item = _parse_transcript_usage_line(raw_line)
                    if item is None:
                        continue
                    if item["step_index"] is not None:
                        entry["entries"][item["step_index"]] = item
                    else:
                        entry["anonymous"].append(item)
                entry["parsed_offset"] = parsed_offset + len(complete_part)
            else:
                tail = raw_bytes

    tail_item = _parse_transcript_usage_line(tail) if tail.strip() else None
    consumed_offset = int(entry["parsed_offset"])
    if tail_item is not None and tail_item["step_index"] is not None:
        merged_entries = dict(entry["entries"])
        merged_entries[tail_item["step_index"]] = tail_item
        ordered = [dict(merged_entries[idx]) for idx in sorted(merged_entries)]
        ordered.extend(dict(item) for item in entry["anonymous"])
        consumed_offset += len(tail)
    else:
        ordered = [dict(entry["entries"][idx]) for idx in sorted(entry["entries"])]
        ordered.extend(dict(item) for item in entry["anonymous"])
        if tail_item is not None:
            ordered.append(dict(tail_item))
            consumed_offset += len(tail)
    entry["consumed_offset"] = consumed_offset
    return ordered, entry


def _read_transcript_last_model(path: Path, st: os.stat_result, end_offset: int) -> str:
    clamped_end = min(max(0, int(end_offset)), st.st_size)
    if clamped_end <= 0:
        return ""
    seek_pos = max(0, clamped_end - _LAST_MODEL_TAIL_BYTES)
    try:
        with path.open("rb") as fh:
            if seek_pos > 0:
                fh.seek(seek_pos)
            raw_bytes = fh.read(clamped_end - seek_pos)
    except OSError:
        return ""

    for raw_line in reversed(raw_bytes.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        model = str(obj.get("model") or "").strip()
        if model:
            return model
    return ""


