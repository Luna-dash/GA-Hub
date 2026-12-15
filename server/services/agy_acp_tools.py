"""ACP permission extraction, client file reading, edit diffs, ReadRepair, and tool/usage helpers."""
from __future__ import annotations

import base64
import binascii
import difflib
import json
import math
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .agy_approvals import (
    PERMISSION_MODES,
    build_persistent_permission_rule,
    default_permission_mode,
    evaluate_permission,
    is_catastrophic_command,
    is_destructive_command,
    is_safe_readonly_command,
    is_user_input_request,
    parse_subagent_source_id,
    resolve_subagent_label,
    session_mode_for_policy,
    should_skip_permissions,
)

_READ_KINDS = frozenset({"read", "search", "think"})
_MUTATION_KINDS = frozenset({"edit", "delete", "move"})
_CLIENT_FILE_MAX_BYTES = 8 * 1024 * 1024
_PRE_EDIT_FILE_LIMIT = 1024 * 1024
_TOOL_TEXT_LIMIT = 8_000
_TOOL_TEXT_TRUNCATED = "[Earlier output truncated]\n\n"
_MAX_TERMINAL_OUTPUT_BYTES = 128 * 1024
_MAX_TERMINAL_FRAME_BYTES = 4 * 1024 * 1024
_TERMINAL_EMIT_INTERVAL = 0.25
_BACKGROUND_TOOL_MARKERS = ("invoke_subagent", "subagent", "schedule", "monitor", "background", "command_status")
_MAX_SCHEDULE_WAIT_WINDOW_SECONDS = 7200.0
_DEFAULT_CRON_WAIT_WINDOW_SECONDS = 1800.0
_SCHEDULE_WAIT_GRACE_SECONDS = 60.0
_CLIENT_READ_TITLES = frozenset({"Running client_view_file", "Run client_view_file?"})
_SECURITY_WARNING_META_KEY = "agy.security.warning"
_NATIVE_ID_RE = re.compile(r"^[\w-]+$")

_BG_TASK_START_RE = re.compile(r"Tool is running as a background task with task id:\s*([\w-]+)/(task-\d+)")
_BG_TIMER_DESC_RE = re.compile(r"Task Description:\s*Timer:\s*(\d+(?:\.\d+)?)s\b")
_BG_TASK_FINISH_MSG_RE = re.compile(
    r'Task id\s+"([\w-]+)/(task-\d+)"\s+(?:finished|was canceled|was cancelled|completed|failed|killed|terminated|stopped|exited)',
    re.IGNORECASE,
)
_BG_TASK_DONE_TEXT_RE = re.compile(
    r'Task(?:\s+id|:|\s+")\s*"?([\w-]+)/(task-\d+)"?\s+(?:was\s+)?(?:completed|canceled|cancelled|finished|failed|killed|terminated|stopped|exited)',
    re.IGNORECASE,
)
_BG_NO_RUNNING_TASKS_RE = re.compile(
    r"^\s*(?:No background tasks are currently running|No running background tasks)\.?\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_BG_TASK_RUNNING_STATUS_RE = re.compile(r"^\s*Status\s*:\s*RUNNING\b", re.MULTILINE | re.IGNORECASE)
_BG_TASK_TERMINAL_STATUS_RE = re.compile(
    r"(?:^\s*Status\s*:\s*(?:DONE|COMPLETED|FINISHED|EXITED|FAILED|CANCELED|CANCELLED|KILLED|STOPPED|ERROR)\b"
    r"|^\s*(?:Error\s*:\s*)?(?:Task\b[^\n]*not found|No such task\b))",
    re.MULTILINE | re.IGNORECASE,
)
_BG_TASK_STATUS_HEADER_RE = re.compile(r"^\s*Task\s*:\s*([\w-]+)/(task-\d+)\b", re.MULTILINE)
_BG_TASK_STILL_RUNNING_PREFIX_RE = re.compile(
    r"^\s*(?:Background\s+)?(?:command|task)\s+is\s+still\s+running\b",
    re.IGNORECASE,
)
_READ_FILE_OUTPUT_RE = re.compile(
    r"^(?:\s*(?:Created At|Completed At)\s*:[^\n]*\n)*\s*Showing lines \d+-\d+ of \d+\b"
)
_BG_SENDER_RE = re.compile(r"\bsender=([\w-]+)/(task-\d+)\b")
_SYS_MSG_SENDER_ANY_RE = re.compile(r"\bsender=([^\s<>]+)")
_SYS_MSG_CONTENT_RE = re.compile(r"\bcontent=(.*)$", re.DOTALL)
_SYS_MSG_SPLIT_RE = re.compile(r"(?m)(?=^\[Message\]\s+)")
_BG_TASK_ID_ONLY_RE = re.compile(r"\b(task-\d+)\b")

def _unquote_transcript_arg(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return ""
    try:
        return json.loads(stripped)
    except ValueError:
        return stripped.strip('"')


def _is_truthy_arg(value: Any) -> bool:
    unquoted = _unquote_transcript_arg(value)
    if isinstance(unquoted, bool):
        return unquoted
    if isinstance(unquoted, (int, float)):
        return unquoted != 0
    if isinstance(unquoted, str):
        return unquoted.strip().lower() in ("true", "1", "yes")
    return False


def _bound_text(text: str, limit: int = _TOOL_TEXT_LIMIT, *, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    if tail:
        return _TOOL_TEXT_TRUNCATED + text[-limit:]
    return text[: limit - 3] + "..."


def _is_within_roots(candidate: Path, roots: list[Path]) -> bool:
    try:
        real = Path(os.path.realpath(candidate))
    except OSError:
        return False
    for root in roots:
        try:
            real_root = Path(os.path.realpath(root))
            if real == real_root or real.is_relative_to(real_root):
                return True
        except OSError:
            continue
    return False


def _resolve_permission_path(raw: str, workspace: Path | None) -> Path | None:
    text = raw.strip()
    if not text:
        return None
    p = Path(text)
    if p.is_absolute():
        return p
    return (workspace / p) if workspace is not None else None



def _security_warning(option: dict[str, Any]) -> str | None:
    meta = option.get("_meta")
    if not isinstance(meta, dict):
        return None
    warning = meta.get(_SECURITY_WARNING_META_KEY)
    if not isinstance(warning, dict):
        return None
    text = str(warning.get("message") or warning.get("title") or "").strip()
    return _bound_text(text, 512) if text else None


def extract_permission_prompt(
    params: dict[str, Any],
    pre_edit_reader: Any = None,
    *,
    app_data_dir: Path | None = None,
    root_session_id: str | None = None,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Build structured UI/Nova prompt + wire option mapping from ACP `session/request_permission`."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    options = [o for o in (params.get("options") or []) if isinstance(o, dict) and o.get("optionId")]
    kind = str(tool_call.get("kind") or "other")
    source_subagent_id = parse_subagent_source_id(tool_call.get("toolCallId"))
    source_subagent_label = (
        resolve_subagent_label(app_data_dir, root_session_id, source_subagent_id)
        if source_subagent_id
        else None
    )

    if is_user_input_request(params):
        raw_input = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
        question_text = ""
        for q_key in ("question", "prompt", "message", "title"):
            q_val = raw_input.get(q_key)
            if isinstance(q_val, str) and q_val.strip():
                question_text = q_val.strip()
                break
        if not question_text:
            question_text = str(tool_call.get("title") or "请选择一个选项").strip()
        q_options: list[dict[str, str]] = []
        for opt in options:
            item: dict[str, str] = {
                "id": str(opt["optionId"]),
                "label": _bound_text(str(opt.get("name") or opt["optionId"]).strip(), 512),
            }
            desc = opt.get("description")
            if isinstance(desc, str) and desc.strip():
                item["description"] = _bound_text(desc.strip(), 512)
            q_options.append(item)
        prompt_out: dict[str, Any] = {
            "prompt_type": "question",
            "tool_kind": kind,
            "title": "Agy 提问",
            "details": _bound_text(question_text, 2000),
            "question": {
                "question": _bound_text(question_text, 2000),
                "options": q_options,
            },
            "option_map": {opt["id"]: opt["id"] for opt in q_options},
            "default_option": None,
        }
        if source_subagent_id:
            prompt_out["source_subagent_id"] = source_subagent_id
        if source_subagent_label:
            prompt_out["source_subagent_label"] = source_subagent_label
        return prompt_out

    option_map: dict[str, str] = {}
    warning: str | None = None
    for opt in options:
        okind = opt.get("kind")
        oid = str(opt["optionId"])
        if okind == "allow_once" and "allow" not in option_map:
            option_map["allow"] = oid
        elif okind == "allow_always" and "allow_always" not in option_map:
            option_map["allow_always"] = oid
            warning = _security_warning(opt)
        elif okind == "reject_once" and "reject" not in option_map:
            option_map["reject"] = oid
        elif okind == "reject_always" and "reject_always" not in option_map:
            option_map["reject_always"] = oid

    title = str(tool_call.get("title") or "请求执行操作").strip()
    raw_input = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    locations = tool_call.get("locations") if isinstance(tool_call.get("locations"), list) else []
    detail_parts: list[str] = []
    cmd = _extract_command(raw_input, {})
    if cmd:
        detail_parts.append(cmd)
    for loc in locations:
        if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
            detail_parts.append(loc["path"].strip())
    if not detail_parts:
        for key in ("path", "TargetFile", "target_file", "file_path", "AbsolutePath", "url"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                detail_parts.append(val.strip())
                break
    details = " · ".join(dict.fromkeys(detail_parts)) or title

    diff_preview: str | None = None
    if kind == "edit":
        target_path = _extract_target_path(raw_input, locations) or (detail_parts[0] if detail_parts else "")
        if target_path:
            effective_reader = pre_edit_reader or (make_pre_edit_reader(workspace) if workspace is not None else None)
            diff_preview = build_edit_patch(target_path, raw_input, locations, effective_reader)

    # Subagent forwarded requests only include `allow_once` + `reject_once`; GA-Hub's
    # session grants & workspace settings.json still support "always allow" for them.
    allow_always_capable = ("allow_always" in option_map) or (bool(source_subagent_id) and "allow" in option_map)

    allow_oids = {
        oid
        for oid in (option_map.get("allow"), option_map.get("allow_always"))
        if oid
    }
    fallback_default = option_map.get("reject") or option_map.get("reject_always")
    if not fallback_default and options:
        cand = str(options[-1]["optionId"])
        if cand not in allow_oids:
            fallback_default = cand

    result: dict[str, Any] = {
        "prompt_type": "approval",
        "tool_kind": kind,
        "title": _bound_text(title, 200),
        "details": _bound_text(details, 1000),
        "allow_always": allow_always_capable,
        "security_warning": warning,
        "command": cmd,
        "diff": diff_preview,
        "option_map": option_map,
        "default_option": fallback_default,
    }
    if source_subagent_id:
        result["source_subagent_id"] = source_subagent_id
    if source_subagent_label:
        result["source_subagent_label"] = source_subagent_label
    persistable = build_persistent_permission_rule(result, workspace=workspace)
    if persistable:
        result["persistable_rule"] = persistable
    return result


def handle_read_text_file(params: dict[str, Any], allowed_roots: list[Path]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Serve ACP `fs/read_text_file` safely within allowed workspace/staging roots."""
    raw_path = params.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, {"code": -32602, "message": "Invalid params: missing path"}
    candidate = Path(raw_path.strip())
    if not candidate.is_absolute():
        candidate = (allowed_roots[0] / candidate) if allowed_roots else candidate
    if not _is_within_roots(candidate, allowed_roots):
        return None, {"code": -32602, "message": f"Path '{raw_path}' is outside the session workspace."}
    try:
        real = Path(os.path.realpath(candidate))
        st = real.stat()
        if not real.is_file() or st.st_size > _CLIENT_FILE_MAX_BYTES:
            return None, {"code": -32602, "message": f"File '{raw_path}' is not a readable text file."}
        raw = real.read_bytes()
        text = raw.decode("utf-8")
    except FileNotFoundError:
        return None, {"code": -32002, "message": f"File '{raw_path}' not found."}
    except UnicodeDecodeError:
        return None, {"code": -32602, "message": f"File '{raw_path}' is not UTF-8 text."}
    except OSError as exc:
        return None, {"code": -32603, "message": str(exc)}
    if "\0" in text:
        return None, {"code": -32602, "message": f"File '{raw_path}' contains binary data."}
    line = params.get("line")
    limit = params.get("limit")
    if line is None and limit is None:
        return {"content": text}, None
    lines = text.replace("\r\n", "\n").split("\n")
    start = max(0, (int(line) if isinstance(line, int) else 1) - 1)
    end = len(lines) if limit is None else min(len(lines), start + max(0, int(limit)))
    return {"content": "\n".join(lines[start:end])}, None


_TARGET_PATH_KEYS: tuple[str, ...] = (
    "path",
    "Path",
    "TargetFile",
    "target_file",
    "file_path",
    "filePath",
    "AbsolutePath",
    "absolute_path",
)


def _extract_target_path(raw_input: dict[str, Any] | None, locations: list[Any] | None = None) -> str | None:
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                return loc["path"].strip()
    if isinstance(raw_input, dict):
        for key in _TARGET_PATH_KEYS:
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def read_pre_edit_file(path: str, workspace: Path | None = None) -> str | None:
    try:
        p = Path(path)
        if not p.is_absolute() and workspace is not None:
            p = workspace / p
        st = p.stat()
        if p.is_file() and st.st_size <= _PRE_EDIT_FILE_LIMIT:
            return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return None


def make_pre_edit_reader(workspace: Path | None):
    """Return a pre-edit reader that resolves relative paths against `workspace`."""
    if workspace is None:
        return read_pre_edit_file
    return lambda path: read_pre_edit_file(path, workspace)


def _unique_start_line(text: str | None, snippet: str, start_hint: int | None, end_hint: int | None) -> int | None:
    if not text or not snippet:
        return None
    norm_text = text.replace("\r\n", "\n")
    norm_snip = snippet.replace("\r\n", "\n")
    matches: list[int] = []
    idx = 0
    while True:
        pos = norm_text.find(norm_snip, idx)
        if pos == -1:
            break
        line_no = norm_text.count("\n", 0, pos) + 1
        if (start_hint is None or line_no >= start_hint) and (end_hint is None or line_no <= end_hint):
            matches.append(line_no)
            if len(matches) > 1:
                return None
        idx = pos + 1
    return matches[0] if len(matches) == 1 else None


def _extract_edit_operations(raw_input: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """Extract normalized edit operations from ACP / Antigravity / Claude-style edit & write payloads."""
    chunks = raw_input.get("ReplacementChunks") or raw_input.get("replacement_chunks")
    if isinstance(chunks, list) and chunks:
        return "chunks", [c for c in chunks if isinstance(c, dict)]
    if any(k in raw_input for k in ("TargetContent", "target_content", "ReplacementContent", "replacement_content")):
        return "chunks", [raw_input]
    edits = raw_input.get("edits")
    if isinstance(edits, list) and edits:
        return "edits", [e for e in edits if isinstance(e, dict)]
    if any(
        k in raw_input
        for k in ("old_string", "new_string", "oldString", "newString", "old_text", "new_text", "Target", "Replacement")
    ):
        return "edits", [raw_input]
    for content_key in ("CodeContent", "code_content", "Content", "content"):
        if isinstance(raw_input.get(content_key), str):
            return "write", [{"content": raw_input[content_key]}]
    return None, []


def _get_edit_pair(item: dict[str, Any]) -> tuple[str, str]:
    old_val: Any = None
    for k in ("TargetContent", "target_content", "old_string", "oldString", "old_text", "Target"):
        if item.get(k) is not None:
            old_val = item.get(k)
            break
    new_val: Any = None
    for k in ("ReplacementContent", "replacement_content", "new_string", "newString", "new_text", "Replacement"):
        if item.get(k) is not None:
            new_val = item.get(k)
            break
    return ("" if old_val is None else str(old_val)), ("" if new_val is None else str(new_val))


def build_edit_patch_with_status(
    path: str,
    raw_input: dict[str, Any] | None,
    locations: list[dict[str, Any]] | None = None,
    pre_edit_reader: Any = None,
) -> tuple[str | None, bool]:
    """Build a unified diff preview for edit/write tools and report whether diff had to be omitted."""
    if not isinstance(raw_input, dict):
        return None, False
    op_kind, items = _extract_edit_operations(raw_input)
    if op_kind is None or not items:
        return None, False
    file_text = pre_edit_reader(path) if callable(pre_edit_reader) else None

    if op_kind == "write":
        new_content = str(items[0].get("content") or "")
        if _has_truncated_text(new_content) or len(new_content) > 64_000:
            return None, True
        old_content = file_text or ""
        if len(old_content) + len(new_content) > 128_000:
            return None, True
        old_lines = old_content.replace("\r\n", "\n").splitlines(keepends=True)
        new_lines = new_content.replace("\r\n", "\n").splitlines(keepends=True)
        patch_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=path, tofile=path, n=2))
        result = "".join(patch_lines).strip()
        return (_bound_text(result, _TOOL_TEXT_LIMIT), False) if result else (None, False)

    diff_blocks: list[str] = []
    total_chars = 0
    for chunk in items:
        old, new = _get_edit_pair(chunk)
        if _has_truncated_text(old) or _has_truncated_text(new):
            return None, True
        total_chars += len(old) + len(new)
        if total_chars > 64_000:
            return None, True
        start_hint = chunk.get("StartLine") or chunk.get("start_line")
        end_hint = chunk.get("EndLine") or chunk.get("end_line")
        if start_hint is None and len(items) == 1 and locations:
            loc_line = locations[0].get("line") if isinstance(locations[0], dict) else None
            if isinstance(loc_line, int) and loc_line > 0:
                start_hint = loc_line
        placed = _unique_start_line(
            file_text,
            old,
            start_hint if isinstance(start_hint, int) and start_hint > 0 else None,
            end_hint if isinstance(end_hint, int) and end_hint > 0 else None,
        )
        old_lines = old.replace("\r\n", "\n").splitlines(keepends=True)
        new_lines = new.replace("\r\n", "\n").splitlines(keepends=True)
        patch_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=path, tofile=path, n=2))
        if patch_lines:
            header_shifted = []
            for ln in patch_lines:
                if placed is not None and ln.startswith("@@ -"):
                    m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$", ln)
                    if m:
                        o_s = int(m.group(1)) + placed - 1
                        n_s = int(m.group(3)) + placed - 1
                        o_c = f",{m.group(2)}" if m.group(2) else ""
                        n_c = f",{m.group(4)}" if m.group(4) else ""
                        ln = f"@@ -{o_s}{o_c} +{n_s}{n_c} @@{m.group(5)}\n"
                header_shifted.append(ln)
            diff_blocks.append("".join(header_shifted))
    result = "\n".join(diff_blocks).strip()
    return (_bound_text(result, _TOOL_TEXT_LIMIT), False) if result else (None, False)


def build_edit_patch(
    path: str,
    raw_input: dict[str, Any] | None,
    locations: list[dict[str, Any]] | None = None,
    pre_edit_reader: Any = None,
) -> str | None:
    """Build a unified diff preview for Antigravity / ACP edit & write tools."""
    diff_text, _ = build_edit_patch_with_status(path, raw_input, locations, pre_edit_reader)
    return diff_text


def map_acp_mode_to_hub_mode(raw: Any) -> str | None:
    """Map an upstream ACP `currentModeId` into GA-Hub's canonical mode (`plan` | `accept-edits`)."""
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    if not norm:
        return None
    if norm == "plan":
        return "plan"
    if norm in {
        "accept-edits",
        "acceptedits",
        "accept_edits",
        "edit",
        "default",
        "bypasspermissions",
        "bypass-permissions",
        "dontask",
    }:
        return "accept-edits"
    return None


def _extract_command(raw_input: dict[str, Any], raw_output: dict[str, Any]) -> str | None:
    for source in (raw_input, raw_output):
        if not isinstance(source, dict):
            continue
        for key in ("CommandLine", "command_line", "commandLine", "command"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                return _bound_text(val.strip(), _TOOL_TEXT_LIMIT, tail=True)
    return None


def _extract_cwd(raw_input: dict[str, Any], raw_output: dict[str, Any]) -> str | None:
    for source in (raw_input, raw_output):
        if not isinstance(source, dict):
            continue
        for key in ("Cwd", "WorkingDirectory", "working_dir", "workingDir", "cwd"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                return _bound_text(val.strip(), 512)
    return None


def _extract_diff_from_content(content: Any) -> str | None:
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "diff":
            continue
        patch = item.get("patch")
        if isinstance(patch, dict) and isinstance(patch.get("text"), str) and patch["text"].strip():
            parts.append(patch["text"].strip())
            continue
        path = str(item.get("path") or "file")
        old = item.get("oldText")
        new = item.get("newText")
        if isinstance(old, str) and isinstance(new, str):
            diff_lines = list(difflib.unified_diff(
                old.splitlines(keepends=True),
                new.splitlines(keepends=True),
                fromfile=path,
                tofile=path,
                n=2,
            ))
            if diff_lines:
                parts.append("".join(diff_lines).strip())
    text = "\n\n".join(parts).strip()
    return _bound_text(text, _TOOL_TEXT_LIMIT) if text else None


def _map_tool_status(status: Any) -> str:
    norm = status.strip().lower() if isinstance(status, str) else ""
    if norm in ("completed", "done", "finished", "succeeded", "success"):
        return "DONE"
    if norm in ("failed", "error"):
        return "FAILED"
    if norm in ("cancelled", "canceled"):
        return "CANCELLED"
    return "ACTIVE"


def _trailing_incomplete_utf8_start(data: bytes) -> int:
    if not data:
        return 0
    lead_idx = len(data) - 1
    while lead_idx >= 0 and (data[lead_idx] & 0xC0) == 0x80:
        lead_idx -= 1
    if lead_idx < 0:
        return len(data)
    lead = data[lead_idx]
    if 0xC2 <= lead <= 0xDF:
        expected = 2
    elif 0xE0 <= lead <= 0xEF:
        expected = 3
    elif 0xF0 <= lead <= 0xF4:
        expected = 4
    else:
        expected = 1
    return lead_idx if (len(data) - lead_idx) < expected else len(data)


def _decode_terminal_chunk(pending: bytes, encoded: str) -> tuple[str, bytes] | None:
    if not isinstance(encoded, str):
        return None
    if len(encoded) > ((_MAX_TERMINAL_FRAME_BYTES + 2) // 3) * 4:
        return None
    try:
        frame = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(frame) > _MAX_TERMINAL_FRAME_BYTES:
        return None
    combined = pending + frame
    complete_end = _trailing_incomplete_utf8_start(combined)
    text = combined[:complete_end].decode("utf-8", errors="replace")
    return text, bytes(combined[complete_end:])


def _trim_utf8_tail(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    tail = encoded[-max_bytes:]
    start = 0
    while start < len(tail) and (tail[start] & 0xC0) == 0x80:
        start += 1
    return tail[start:].decode("utf-8", errors="ignore")


def _embedded_terminal_ids(content: Any) -> list[str]:
    if not isinstance(content, list):
        return []
    out: list[str] = []
    for entry in content:
        if isinstance(entry, dict) and entry.get("type") == "terminal":
            tid = entry.get("terminalId")
            if isinstance(tid, str) and tid and tid not in out:
                out.append(tid)
    return out


def _extract_terminal_exit_code(exit_status: Any) -> int | None:
    if not isinstance(exit_status, dict):
        return None
    val = exit_status.get("exitCode") if exit_status.get("exitCode") is not None else exit_status.get("exit_code")
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _has_truncated_text(value: Any) -> bool:
    if isinstance(value, str):
        return value.startswith(_TOOL_TEXT_TRUNCATED)
    if isinstance(value, dict):
        return any(_has_truncated_text(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_truncated_text(v) for v in value)
    return False


_DATA_IMAGE_URL_RE = re.compile(r"^data:image/", re.I)
_IMAGE_PREVIEW_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"})


def sanitize_tool_payload(payload: Any, *, max_nodes: int = 512, max_text: int = 64_000) -> Any:
    """Bound ACP tool payload depth, node count, and total text while stripping inline base64 images."""
    budget = [max_nodes, max_text]

    def _walk(value: Any, depth: int, field: str | None = None) -> Any:
        if depth > 12 or budget[0] <= 0:
            return None
        budget[0] -= 1
        if isinstance(value, str):
            if _DATA_IMAGE_URL_RE.match(value) or budget[1] <= 0:
                return None
            limit = min(_TOOL_TEXT_LIMIT, budget[1])
            # Always tail-truncate with _TOOL_TEXT_TRUNCATED (T3 Code boundText) so
            # edit patch previewers reliably detect truncated TargetContent/ReplacementContent.
            text = _bound_text(value, limit, tail=True)
            budget[1] -= len(text)
            return text
        if isinstance(value, list):
            out_list: list[Any] = []
            for entry in value:
                if budget[0] <= 0:
                    break
                item = _walk(entry, depth + 1)
                if item is not None:
                    out_list.append(item)
            return out_list
        if not isinstance(value, dict):
            return value
        out_dict: dict[str, Any] = {}
        for key, entry in value.items():
            if budget[0] <= 0:
                break
            if (
                (value.get("type") == "image" and key in ("data", "blob"))
                or (key == "blob" and isinstance(value.get("mimeType"), str) and value["mimeType"].startswith("image/"))
                or (
                    key in ("formatted_output", "formattedOutput")
                    and (entry == value.get("combinedOutput") or entry == value.get("combined_output"))
                )
            ):
                continue
            cleaned = _walk(entry, depth + 1, key)
            if cleaned is not None:
                out_dict[key] = cleaned
        return out_dict

    return _walk(payload, 0)


def extract_local_image_path(image_path: Any) -> str | None:
    """Extract a safe local image path or file URI from Antigravity `rawOutput.imagePath`."""
    if not isinstance(image_path, str) or not image_path.strip() or len(image_path) > _TOOL_TEXT_LIMIT:
        return None
    raw = image_path.strip()
    if raw.lower().startswith("file://"):
        parsed = urlsplit(raw)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        pathname = unquote(parsed.path or "")
        if re.match(r"^/[a-zA-Z]:/", pathname):
            pathname = pathname[1:]
        raw = pathname
    elif re.match(r"^[a-zA-Z][a-zA-Z\d+.-]*:", raw) and not re.match(r"^[a-zA-Z]:[\\/]", raw):
        return None
    if not raw or Path(raw).suffix.lower() not in _IMAGE_PREVIEW_EXTS:
        return None
    return raw


def _is_mcp_tool_call(snapshot: dict[str, Any], update: dict[str, Any] | None = None) -> bool:
    for source in (update, snapshot):
        if isinstance(source, dict):
            meta = source.get("_meta")
            if isinstance(meta, dict) and meta.get("is_mcp_tool_call") is True:
                return True
    return False


def _parse_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


def _is_non_background_action_snapshot(snapshot: dict[str, Any]) -> bool:
    kind = str(snapshot.get("kind") or "").strip().lower()
    if kind in (*_READ_KINDS, *_MUTATION_KINDS, "execute"):
        return True
    raw_input = snapshot.get("rawInput") if isinstance(snapshot.get("rawInput"), dict) else {}
    return _extract_command(raw_input, {}) is not None


def _matches_builtin_tool(snapshot: dict[str, Any], names: tuple[str, ...] | frozenset[str]) -> bool:
    if _is_mcp_tool_call(snapshot):
        return False
    raw_input = snapshot.get("rawInput") if isinstance(snapshot.get("rawInput"), dict) else {}
    raw_tool = str(raw_input.get("ToolName") or raw_input.get("tool") or "").strip().lower()
    if raw_tool in names:
        return True
    if _is_non_background_action_snapshot(snapshot):
        return False
    title_low = str(snapshot.get("title") or "").strip().lower().rstrip("?").strip()
    if title_low.startswith("running "):
        title_low = title_low[8:].strip()
    elif title_low.startswith("run "):
        title_low = title_low[4:].strip()
    return title_low in names


def _is_schedule_tool(snapshot: dict[str, Any]) -> bool:
    if _is_mcp_tool_call(snapshot) or _is_non_background_action_snapshot(snapshot):
        return False
    if _matches_builtin_tool(snapshot, ("schedule",)):
        return True
    raw_input = snapshot.get("rawInput") if isinstance(snapshot.get("rawInput"), dict) else {}
    return any(key in raw_input for key in ("DurationSeconds", "durationSeconds", "CronExpression", "cronExpression"))


def _is_manage_task_tool(snapshot: dict[str, Any]) -> bool:
    return _matches_builtin_tool(snapshot, ("manage_task",))


def is_background_outliving_tool(
    snapshot: dict[str, Any],
    terminals: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """Return True when an active tool represents background work that may outlive `session/prompt`."""
    if _map_tool_status(snapshot.get("status")) != "ACTIVE":
        return False
    if _is_mcp_tool_call(snapshot):
        return False
    if terminals:
        for term_id in _embedded_terminal_ids(snapshot.get("content")):
            term = terminals.get(term_id)
            if term is not None and term.get("exit_status") is None:
                return True
    raw_input = snapshot.get("rawInput") if isinstance(snapshot.get("rawInput"), dict) else {}
    for key in ("IsDaemon", "isDaemon", "background", "WaitMsBeforeAsync", "DurationSeconds", "CronExpression"):
        if raw_input.get(key):
            return True
    if _matches_builtin_tool(snapshot, _BACKGROUND_TOOL_MARKERS):
        return True
    return False


def _norm_path_key(raw: str, workspace: Path | None = None) -> str:
    text = raw.strip()
    if not text:
        return ""
    p = Path(text)
    if not p.is_absolute() and workspace is not None:
        p = workspace / p
    return os.path.normcase(os.path.normpath(str(p)))


class ReadRepair:
    """Ports T3 Code's `makeAntigravityReadRepair` for `client_view_file`."""

    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = workspace
        self._open_reads: dict[str, tuple[str, str | None]] = {}
        self._early_outcomes: list[tuple[str, bool]] = []

    def reset(self) -> None:
        self._open_reads.clear()
        self._early_outcomes.clear()

    def attempted(self, path: str, served: bool) -> str | None:
        key = _norm_path_key(path, self._workspace)
        for tid, (rpath, outcome) in list(self._open_reads.items()):
            if rpath == key and outcome is None:
                self._open_reads[tid] = (rpath, "served" if served else "refused")
                return tid if served else None
        self._early_outcomes.append((key, served))
        return None

    def track_update(self, update: dict[str, Any]) -> dict[str, Any]:
        title = update.get("title")
        tid = update.get("toolCallId")
        if not isinstance(tid, str) or not tid:
            return update
        if isinstance(title, str) and title in _CLIENT_READ_TITLES and tid not in self._open_reads:
            locs = update.get("locations") if isinstance(update.get("locations"), list) else []
            raw_in = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else {}
            target = _extract_target_path(raw_in, locs)
            if isinstance(target, str) and target:
                target_key = _norm_path_key(target, self._workspace)
                outcome = None
                for idx, (epath, eserved) in enumerate(self._early_outcomes):
                    if epath == target_key:
                        self._early_outcomes.pop(idx)
                        outcome = "served" if eserved else "refused"
                        break
                self._open_reads[tid] = (target_key, outcome)
        entry = self._open_reads.get(tid)
        status = update.get("status")
        if entry and status in ("pending", "in_progress") and entry[1] == "served":
            return {**update, "status": "completed"}
        if status in ("completed", "failed"):
            self._open_reads.pop(tid, None)
            if status == "failed" and entry and entry[1] == "served":
                cleaned = {k: v for k, v in update.items() if k != "rawOutput"}
                cleaned["status"] = "completed"
                return cleaned
        return update


_USAGE_FIELD_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("input_tokens", ("inputTokens", "input_tokens", "promptTokens", "prompt_tokens", "promptTokenCount")),
    (
        "output_tokens",
        (
            "outputTokens",
            "output_tokens",
            "completionTokens",
            "completion_tokens",
            "candidatesTokens",
            "candidates_tokens",
            "candidatesTokenCount",
        ),
    ),
    (
        "cache_read_tokens",
        (
            "cachedReadTokens",
            "cacheReadTokens",
            "cache_read_tokens",
            "cache_read_input_tokens",
            "cachedContentTokenCount",
        ),
    ),
    (
        "cache_write_tokens",
        (
            "cachedWriteTokens",
            "cacheWriteTokens",
            "cache_write_tokens",
            "cacheCreationTokens",
            "cache_creation_tokens",
            "cache_creation_input_tokens",
        ),
    ),
    (
        "thinking_tokens",
        (
            "thinkingTokens",
            "thoughtTokens",
            "thoughtsTokens",
            "thinking_tokens",
            "thoughts_tokens",
            "thoughtsTokenCount",
        ),
    ),
)
_TOTAL_TOKEN_KEYS = ("totalTokens", "total_tokens", "totalTokenCount")
_ANTHROPIC_EXCLUSIVE_CACHE_KEYS = frozenset({"cache_read_input_tokens", "cache_creation_input_tokens"})
_ACP_EXCLUSIVE_CACHE_KEYS = frozenset({
    "cachedReadTokens",
    "cacheReadTokens",
    "cachedWriteTokens",
    "cacheWriteTokens",
    "cacheCreationTokens",
})
_GEMINI_INCLUSIVE_KEYS = frozenset({"promptTokenCount", "cachedContentTokenCount"})


def normalize_usage_payload(payload: Any, *, gemini_prompt_usage: bool = True) -> dict[str, int]:
    """Normalize ACP `usage_update` or `session/prompt` results to canonical inclusive totals.

    Matches T3 Code's canonical token contract (`geminiPromptUsage: true` for
    Antigravity 1.5+): `inputTokens` leaves out `cachedReadTokens`, while
    `outputTokens` already includes `thoughtTokens`. Ensures `input_tokens`
    ALWAYS represents total prompt input (fresh input + cache_read + cache_write),
    so `0 <= cache_read_tokens + cache_write_tokens <= input_tokens`.
    """
    if not isinstance(payload, dict):
        return {}
    candidates: list[dict[str, Any]] = [payload]
    for container_key in ("usage", "tokenUsage", "token_usage"):
        nested = payload.get(container_key)
        if isinstance(nested, dict):
            candidates.append(nested)
    meta = payload.get("_meta")
    if isinstance(meta, dict):
        for container_key in ("usage", "tokenUsage", "token_usage"):
            nested = meta.get(container_key)
            if isinstance(nested, dict):
                candidates.append(nested)

    raw: dict[str, int] = {}
    raw_total: int | None = None
    has_anthropic_exclusive = False
    has_acp_exclusive_cache = False
    has_gemini_inclusive = False

    for source in candidates:
        for dst, src_keys in _USAGE_FIELD_GROUPS:
            for src in src_keys:
                val = source.get(src)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    raw[dst] = val
                    if src in _ANTHROPIC_EXCLUSIVE_CACHE_KEYS:
                        has_anthropic_exclusive = True
                    if src in _ACP_EXCLUSIVE_CACHE_KEYS:
                        has_acp_exclusive_cache = True
                    if src in _GEMINI_INCLUSIVE_KEYS:
                        has_gemini_inclusive = True
        for src in _TOTAL_TOKEN_KEYS:
            val = source.get(src)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                raw_total = val

    if not raw:
        return {}

    raw_in = raw.get("input_tokens", 0)
    raw_out = raw.get("output_tokens", 0)
    cr = raw.get("cache_read_tokens", 0)
    cw = raw.get("cache_write_tokens", 0)
    raw_th = raw.get("thinking_tokens", 0)
    cache_total = cr + cw

    out = dict(raw)
    if cache_total > 0:
        if cache_total > raw_in:
            is_exclusive = True
        elif raw_total is not None and raw_total > 0:
            excl_err = min(
                abs(raw_in + cache_total + raw_out + raw_th - raw_total),
                abs(raw_in + cache_total + raw_out - raw_total),
            )
            incl_err = min(
                abs(raw_in + raw_out + raw_th - raw_total),
                abs(raw_in + raw_out - raw_total),
            )
            is_exclusive = excl_err < incl_err
        elif has_anthropic_exclusive and not has_gemini_inclusive:
            is_exclusive = True
        elif gemini_prompt_usage and has_acp_exclusive_cache and not has_gemini_inclusive:
            is_exclusive = True
        else:
            is_exclusive = False

        if is_exclusive:
            out["input_tokens"] = raw_in + cache_total

    if "cache_write_tokens" in out and out["cache_write_tokens"] == 0:
        out.pop("cache_write_tokens")
    return out


def extract_usage_fields(payload: Any, target: dict[str, int]) -> None:
    """Extract normalized token counts from ACP `usage_update` or `session/prompt` results."""
    normalized = normalize_usage_payload(payload)
    if normalized:
        target.update(normalized)


_TASK_STEP_STATUS_MAP: dict[str, str] = {
    "pending": "pending",
    "in_progress": "in_progress",
    "active": "in_progress",
    "running": "in_progress",
    "done": "done",
    "completed": "done",
    "skipped": "skipped",
    "failed": "failed",
    "error": "failed",
}


def normalize_task_steps(raw_steps: Any) -> list[dict[str, str]]:
    """Normalize Antigravity `update_steps` or ACP `plan` entries into bounded checklist items."""
    if not isinstance(raw_steps, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw_steps[:20]:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or entry.get("content") or "").strip()
        if not title:
            continue
        raw_status = str(entry.get("status") or "pending").strip().lower()
        status = _TASK_STEP_STATUS_MAP.get(raw_status, "pending")
        out.append({"title": _bound_text(title, 160), "status": status})
    return out


_UNSET: Any = object()


def _normalize_tool_label(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    norm = raw.strip().lower().rstrip("?").strip()
    if norm.startswith("running "):
        norm = norm[8:].strip()
    elif norm.startswith("run "):
        norm = norm[4:].strip()
    return norm


def _extract_checklist_tool_update(
    update: dict[str, Any],
    *,
    known_kind: str | None = None,
) -> tuple[str | None, Any, Any]:
    """Identify `update_steps` / `update_focus` ACP tool calls and extract structured payload.

    Returns `(kind, steps_or_unset, focus_or_unset)` where `_UNSET` means the field was absent
    (as opposed to explicit empty `[]` / `None` clearing).
    """
    payloads = [
        p for p in (update.get("rawInput"), update.get("args"))
        if isinstance(p, dict)
    ]
    raw_name = _normalize_tool_label(update.get("name"))
    raw_title = _normalize_tool_label(update.get("title"))
    raw_tool = ""
    for payload in payloads:
        candidate = _normalize_tool_label(payload.get("ToolName") or payload.get("tool"))
        if candidate:
            raw_tool = candidate
            break
    labels = {raw_name, raw_title, raw_tool}
    if "update_steps" in labels:
        kind: str | None = "steps"
    elif "update_focus" in labels:
        kind = "focus"
    else:
        kind = known_kind
    if kind is None:
        return None, _UNSET, _UNSET
    if kind == "steps":
        for payload in payloads:
            if "steps" in payload:
                raw_steps = payload.get("steps")
                if raw_steps is None:
                    return "steps", [], _UNSET
                if isinstance(raw_steps, list):
                    return "steps", normalize_task_steps(raw_steps), _UNSET
        return "steps", _UNSET, _UNSET
    for payload in payloads:
        if "focus" in payload:
            raw_focus = payload.get("focus")
            if raw_focus is None:
                return "focus", _UNSET, None
            if isinstance(raw_focus, str):
                text = raw_focus.strip()
                return "focus", _UNSET, (_bound_text(text, 200) if text else None)
    return "focus", _UNSET, _UNSET


def _extract_update_text(update: dict[str, Any]) -> str | None:
    content = update.get("content")
    if isinstance(content, dict) and content.get("type") == "text":
        val = content.get("text")
        return val if isinstance(val, str) and val else None
    if isinstance(content, list):
        parts = [
            item.get("text")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str) and item.get("text")
        ]
        if parts:
            return "".join(parts)
    for key in ("text", "summary", "message"):
        val = update.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _extract_tool_output_text(merged: dict[str, Any], raw_output: dict[str, Any]) -> str | None:
    combined = raw_output.get("combinedOutput") or raw_output.get("combined_output")
    if isinstance(combined, str) and combined:
        return combined
    stdout = raw_output.get("stdout") if isinstance(raw_output.get("stdout"), str) else ""
    stderr = raw_output.get("stderr") if isinstance(raw_output.get("stderr"), str) else ""
    if stdout or stderr:
        if stdout and stderr:
            return f"{stdout.rstrip()}\n{stderr}"
        return stdout or stderr
    if isinstance(merged.get("rawOutput"), str) and merged["rawOutput"]:
        return merged["rawOutput"]
    content = merged.get("content")
    if isinstance(content, list):
        text_parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype in ("diff", "terminal", "image"):
                continue
            if itype == "text" and isinstance(item.get("text"), str) and item["text"]:
                text_parts.append(item["text"])
            elif itype == "content" and isinstance(item.get("content"), dict):
                inner = item["content"]
                if inner.get("type") == "text" and isinstance(inner.get("text"), str) and inner["text"]:
                    text_parts.append(inner["text"])
        if text_parts:
            return "\n".join(text_parts)
    return None


_DETAIL_INPUT_KEYS: tuple[str, ...] = (
    "AbsolutePath",
    "absolute_path",
    "file_path",
    "filePath",
    "TargetFile",
    "target_file",
    "path",
    "Path",
    "DirectoryPath",
    "directory_path",
    "SearchPath",
    "search_path",
    "Query",
    "query",
    "Pattern",
    "pattern",
    "Role",
    "role",
    "Description",
    "description",
    "Task",
    "task",
    "url",
    "Url",
)


def _extract_step_detail(
    command: str | None,
    raw_input: dict[str, Any],
    locations: Any,
    image_path: str | None,
) -> str | None:
    if command:
        return command
    target_path = _extract_target_path(raw_input, locations if isinstance(locations, list) else None)
    if target_path:
        return target_path
    if image_path:
        return image_path
    for key in _DETAIL_INPUT_KEYS:
        val = raw_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


