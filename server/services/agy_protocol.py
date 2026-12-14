"""ACP protocol normalization, permission policy, diff preview, and prompt builder.

Faithfully mirrors T3 Code's Antigravity ACP protocol layer
(`AntigravityAcpSupport`, `AntigravityProtocol`, `AntigravityClientFiles`,
`AntigravityEditLocation`, `clientPolicy`, `buildAntigravityPrompt`).
"""
from __future__ import annotations

import base64
import binascii
import difflib
import json
import math
import mimetypes
import os
import re
import sqlite3
import stat
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import unquote, urlsplit

from .agy_approvals import (  # noqa: F401
    ApprovalBroker,
    PERMISSION_MODES,
    PendingApproval,
    RuntimeGrants,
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
from .agy_profile import AgyProfileError

EFFORT_VARIANTS = frozenset({"low", "medium", "high", "xhigh", "max"})

PROMPT_ACTIVITY_UPDATES = frozenset({
    "agent_message",
    "agent_message_chunk",
    "agent_thought",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "tool_call_content_chunk",
    "terminal_output_chunk",
    "terminal_update",
    "plan",
    "plan_update",
    "plan_removed",
    "compaction_update",
    "compaction_summary_chunk",
})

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
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_TEXT_ATTACHMENT_BYTES = 1024 * 1024
_MAX_AUDIO_ATTACHMENT_BYTES = 20 * 1024 * 1024
_MAX_TOTAL_ATTACHMENT_BYTES = 50 * 1024 * 1024

_IMAGE_MIME_TYPES = frozenset({"image/bmp", "image/jpeg", "image/png", "image/webp"})
_IMAGE_EXT_MIMES: dict[str, str] = {
    ".bmp": "image/bmp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
_AUDIO_MIME_TYPES = frozenset({
    "audio/aac", "audio/flac", "audio/mp3", "audio/mpeg", "audio/mp4",
    "audio/m4a", "audio/x-m4a", "audio/ogg", "audio/wav", "audio/x-wav", "audio/webm",
})
_AUDIO_EXT_MIMES: dict[str, str] = {
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".weba": "audio/webm",
}
_TEXT_MIME_TYPES = frozenset({
    "application/json", "application/ld+json", "application/javascript",
    "application/typescript", "application/xml", "application/yaml",
    "application/x-yaml", "application/x-sh",
})
_TEXT_EXT_MIMES: dict[str, str] = {
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".js": "text/javascript",
    ".jsx": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".md": "text/markdown",
    ".mdx": "text/markdown",
    ".json": "application/json",
    ".jsonl": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "text/plain",
    ".py": "text/x-python",
    ".rs": "text/plain",
    ".go": "text/plain",
    ".sh": "application/x-sh",
    ".bash": "application/x-sh",
    ".zsh": "application/x-sh",
}
_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".mdx", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml",
    ".csv", ".tsv", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".html",
    ".css", ".scss", ".less", ".py", ".rs", ".go", ".java", ".kt", ".swift",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash",
    ".zsh", ".sql", ".graphql", ".svelte", ".vue", ".log", ".diff", ".patch",
    ".ini", ".conf",
})
_CLIENT_READ_TITLES = frozenset({"Running client_view_file", "Run client_view_file?"})
_SECURITY_WARNING_META_KEY = "agy.security.warning"


def parse_version(version: str | None) -> tuple[int, int, int] | None:
    if not version:
        return None
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def client_info_for_version(version: str | None) -> dict[str, str]:
    """Older agy releases (<1.5.1) allowlist editor names like zed for non-Gemini models."""
    parsed = parse_version(version)
    if parsed is not None and parsed >= (1, 5, 1):
        return {"name": "ga-hub", "title": "GA-Hub", "version": "1.0.0"}
    return {"name": "zed", "version": "0.0.0"}


def supports_prompt_steering(init_result: dict[str, Any]) -> bool:
    info = init_result.get("agentInfo")
    parsed = parse_version(info.get("version") if isinstance(info, dict) else None)
    return parsed is not None and parsed >= (1, 5, 0)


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


class AgyModelSelectionError(AgyProfileError):
    """Raised when the active profile rejects or lacks the requested model without breaking the ACP session."""

    def __init__(self, model: str, detail: str | None = None):
        self.model = model
        super().__init__(422, detail or f"当前账号不支持模型「{model}」，请切换其他可用模型后重试。")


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


class SessionUpdateNormalizer:
    """Translates raw ACP `session/update` notifications into GA-Hub AntiEvent dicts."""

    def __init__(self, pre_edit_reader: Any = None, *, clock: Any = None) -> None:
        self._seq = 0
        self._next_step_idx = 0
        self._tool_indices: dict[str, int] = {}
        self._tool_snapshots: dict[str, dict[str, Any]] = {}
        self._terminals: dict[str, dict[str, Any]] = {}
        self._terminal_to_tools: dict[str, list[str]] = {}
        self._last_terminal_emit: dict[str, float] = {}
        self._last_tool_chunk_emit: dict[str, float] = {}
        self._last_compaction_emit: float | None = None
        self._clock = clock or time.monotonic
        self._thought_idx: int | None = None
        self._reply_idx: int | None = None
        self._plan_idx: int | None = None
        self._compaction_idx: int | None = None
        self._compaction_summary_chunks: list[str] = []
        self._pre_edit_reader = pre_edit_reader or read_pre_edit_file
        self.answer_chunks: list[str] = []
        self._current_reply_chunks: list[str] = []
        self._soft_flush_pending = False
        self.progress_messages: list[str] = []
        self.usage: dict[str, int] = {}
        self.available_commands: list[dict[str, Any]] = []
        self.config_options: list[dict[str, Any]] = []
        self.current_mode_id: str | None = None
        self.task_steps: list[dict[str, str]] = []
        self.task_focus: str | None = None
        self._last_checklist_sig: tuple[tuple[tuple[str, str], ...], str | None] | None = None
        self._checklist_tool_kinds: dict[str, str] = {}
        self.context_used: int | None = None
        self.context_size: int | None = None
        self._last_context_sig: tuple[int, int] | None = None
        self.session_title: str | None = None
        self._last_session_title: str | None = None
        self._last_session_mode: str | None = None
        self.prompt_settled = False
        self.reply_open = False
        self._gen_burst_start: float | None = None
        self._gen_last_chunk: float | None = None
        self._gen_active_seconds: float = 0.0
        self._llm_wait_start: float | None = None
        self._ttft_samples_ms: list[int] = []
        self._scheduled_waits: dict[str, dict[str, Any]] = {}
        self._wire_task_event_seq: int = 0
        self._wire_task_events: list[tuple[int, str, dict[str, Any]]] = []
        self._wire_started_task_ids: set[str] = set()
        self._wire_emitted_keys: set[tuple[str, str]] = set()
        self._wait_heartbeat_idx: int | None = None
        self._trailing_blank_reply_signal = False
        self._saw_compaction = False
        self._post_compaction_usage_grace = False
        self._saw_permission_denied = False
        self._last_message_delta_at: float | None = None

    def mark_llm_wait_start(self) -> None:
        self._llm_wait_start = float(self._clock())

    def clear_llm_wait(self) -> None:
        self._llm_wait_start = None

    def _record_ttft_if_waiting(self) -> None:
        if self._llm_wait_start is None:
            return
        now = float(self._clock())
        delta_sec = now - self._llm_wait_start
        self._llm_wait_start = None
        if 0.0 < delta_sec <= 300.0:
            self._ttft_samples_ms.append(max(1, int(round(delta_sec * 1000.0))))

    @property
    def ttft_samples_ms(self) -> list[int]:
        return list(self._ttft_samples_ms)

    @property
    def avg_ttft_ms(self) -> int:
        if not self._ttft_samples_ms:
            return 0
        return max(1, int(round(sum(self._ttft_samples_ms) / len(self._ttft_samples_ms))))

    def _touch_generation_burst(self) -> None:
        now = float(self._clock())
        if self._gen_burst_start is None or self._gen_last_chunk is None:
            self._gen_burst_start = now
            self._gen_last_chunk = now
            return
        if (now - self._gen_last_chunk) > 2.5:
            self._gen_active_seconds += max(0.0, self._gen_last_chunk - self._gen_burst_start)
            self._gen_burst_start = now
        self._gen_last_chunk = now

    def _flush_generation_burst(self) -> None:
        if self._gen_burst_start is not None and self._gen_last_chunk is not None:
            self._gen_active_seconds += max(0.0, self._gen_last_chunk - self._gen_burst_start)
        self._gen_burst_start = None
        self._gen_last_chunk = None

    @property
    def generation_ms(self) -> int:
        total = self._gen_active_seconds
        if self._gen_burst_start is not None and self._gen_last_chunk is not None:
            total += max(0.0, self._gen_last_chunk - self._gen_burst_start)
        return max(0, int(round(total * 1000.0)))

    @property
    def final_answer(self) -> str:
        return "".join(self._current_reply_chunks)

    @property
    def has_blank_reply_signal(self) -> bool:
        return bool(self._trailing_blank_reply_signal and not self.final_answer.strip())

    @property
    def has_compaction(self) -> bool:
        return self._saw_compaction

    @property
    def has_permission_denied(self) -> bool:
        return self._saw_permission_denied

    @property
    def last_message_delta_at(self) -> float | None:
        return self._last_message_delta_at

    def discard_blank_reply(self, events: list[dict[str, Any]]) -> bool:
        """Close and drop an empty/whitespace-only trailing reply buffer before an auto-recovery steer."""
        self._trailing_blank_reply_signal = False
        if not self._current_reply_chunks:
            return False
        if "".join(self._current_reply_chunks).strip():
            return False
        self._soft_flush_pending = False
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        self._current_reply_chunks.clear()
        return True

    def backfill_disk_final_answer(self, text: str) -> list[dict[str, Any]]:
        """Backfill a terminal reply observed in Agy's on-disk transcript when ACP stopped streaming updates."""
        if not isinstance(text, str) or not text.strip():
            return []
        if self.final_answer.strip() == text.strip():
            return []
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        self._close_thought(events)
        if self._current_reply_chunks:
            if "".join(self._current_reply_chunks).strip():
                self._flush_reply_as_progress(events)
            else:
                self.discard_blank_reply(events)
        self.answer_chunks.append(text)
        self._current_reply_chunks.append(text)
        self._trailing_blank_reply_signal = False
        self._last_message_delta_at = float(self._clock())
        self._reply_idx = self._alloc_idx()
        events.append(
            self._emit(
                "message.delta",
                text=text,
                step={"index": self._reply_idx, "kind": "agent_response", "state": "ACTIVE"},
            )
        )
        events.append(
            self._emit(
                "step.update",
                step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"},
            )
        )
        self._reply_idx = None
        return events

    def _mark_soft_reply_boundary(self, events: list[dict[str, Any]]) -> None:
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        if self._current_reply_chunks and "".join(self._current_reply_chunks).strip():
            self._soft_flush_pending = True

    def _flush_reply_as_progress(self, events: list[dict[str, Any]]) -> None:
        self._soft_flush_pending = False
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        if self._current_reply_chunks:
            text = "".join(self._current_reply_chunks).strip()
            if text:
                self.progress_messages.append(text)
            self._current_reply_chunks.clear()

    def _emit(self, event_type: str, **payload: Any) -> dict[str, Any]:
        self._seq += 1
        return {"seq": self._seq, "type": event_type, **payload}

    def _alloc_idx(self) -> int:
        idx = self._next_step_idx
        self._next_step_idx += 1
        return idx

    def _prune_expired_waits(self, now: float | None = None) -> None:
        cur = float(self._clock()) if now is None else float(now)
        for key, entry in list(self._scheduled_waits.items()):
            if cur > float(entry["deadline"]) + float(entry.get("grace", _SCHEDULE_WAIT_GRACE_SECONDS)):
                self._scheduled_waits.pop(key, None)

    def clear_scheduled_waits(self, *, kind: str | None = None) -> None:
        if kind is None:
            self._scheduled_waits.clear()
            return
        for key, entry in list(self._scheduled_waits.items()):
            if entry.get("kind") == kind:
                self._scheduled_waits.pop(key, None)

    def has_active_scheduled_wait(self, now: float | None = None) -> bool:
        self._prune_expired_waits(now)
        return bool(self._scheduled_waits)

    def next_wait_deadline(self, now: float | None = None) -> float | None:
        self._prune_expired_waits(now)
        if not self._scheduled_waits:
            return None
        return max(float(entry["deadline"]) for entry in self._scheduled_waits.values())

    def scheduled_wait_summary(self, now: float | None = None) -> str | None:
        cur = float(self._clock()) if now is None else float(now)
        deadline = self.next_wait_deadline(cur)
        if deadline is None:
            return None
        rem = max(0, int(round(deadline - cur)))
        if rem > 0:
            return f"正在等待后台任务或定时检查（预计剩余约 {rem}s）"
        return "正在等待后台定时检查唤醒"

    def scheduled_wait_info(self, now: float | None = None) -> tuple[str | None, float | None]:
        cur = float(self._clock()) if now is None else float(now)
        deadline = self.next_wait_deadline(cur)
        if deadline is None:
            return None, None
        has_schedule = any(entry.get("kind") == "schedule" for entry in self._scheduled_waits.values())
        return ("schedule" if has_schedule else "tool"), max(0.0, float(deadline) - cur)

    def max_schedule_wait_duration(self, now: float | None = None) -> float | None:
        self._prune_expired_waits(now)
        durations = [
            float(entry["duration"])
            for entry in self._scheduled_waits.values()
            if entry.get("kind") == "schedule"
            and entry.get("explicit") is True
            and isinstance(entry.get("duration"), (int, float))
        ]
        return max(durations) if durations else None

    @property
    def wire_task_event_seq(self) -> int:
        return self._wire_task_event_seq

    def _record_wire_task_event(self, dedup_key: tuple[str, str] | None, kind: str, payload: dict[str, Any]) -> None:
        if dedup_key is not None:
            if dedup_key in self._wire_emitted_keys:
                return
            self._wire_emitted_keys.add(dedup_key)
        self._wire_task_event_seq += 1
        self._wire_task_events.append((self._wire_task_event_seq, kind, payload))
        if len(self._wire_task_events) > 256:
            self._wire_task_events = self._wire_task_events[-128:]

    def drain_wire_task_events(self, after_seq: int) -> tuple[int, list[tuple[int, str, dict[str, Any]]]]:
        if self._wire_task_event_seq <= after_seq:
            return after_seq, []
        out = [ev for ev in self._wire_task_events if ev[0] > after_seq]
        return self._wire_task_event_seq, out

    def _sync_scheduled_wait(
        self,
        tid: str,
        merged: dict[str, Any],
        mapped_status: str,
        output_text: str | None,
    ) -> None:
        if _is_mcp_tool_call(merged):
            return
        now = float(self._clock())
        raw_input = merged.get("rawInput") if isinstance(merged.get("rawInput"), dict) else {}
        raw_output = merged.get("rawOutput") if isinstance(merged.get("rawOutput"), dict) else {}
        out_str = output_text if isinstance(output_text, str) and output_text else ""
        if not out_str and raw_output:
            for rk in ("output", "result", "message", "text", "error"):
                rv = raw_output.get(rk)
                if isinstance(rv, str) and rv:
                    out_str = rv
                    break
        if _is_manage_task_tool(merged):
            # Waking up to inspect/manage background tasks supersedes prior timer waits.
            self.clear_scheduled_waits(kind="schedule")
            self._record_wire_task_event((tid, "clear_timers"), "clear_timers", {})
            action = str(_unquote_transcript_arg(raw_input.get("Action") or raw_input.get("action") or "") or "").strip().lower()
            if action == "list" and mapped_status == "DONE" and out_str and _BG_NO_RUNNING_TASKS_RE.search(out_str):
                self.clear_scheduled_waits()
                self._record_wire_task_event(
                    (tid, "clear_all"),
                    "clear_all",
                    {"seen_task_ids": frozenset(self._wire_started_task_ids)},
                )
            elif action == "kill" and mapped_status != "FAILED":
                raw_tid = str(_unquote_transcript_arg(raw_input.get("TaskId") or raw_input.get("taskId") or "") or "").strip()
                if "/" in raw_tid:
                    raw_tid = raw_tid.rsplit("/", 1)[-1]
                tid_match = _BG_TASK_ID_ONLY_RE.search(raw_tid) or (_BG_TASK_ID_ONLY_RE.search(out_str) if out_str else None)
                if tid_match:
                    task_id = tid_match.group(1)
                    self._record_wire_task_event((tid, f"finish:{task_id}"), "finish", {"task_id": task_id})
            elif action == "status" and mapped_status != "ACTIVE" and out_str:
                raw_tid = str(_unquote_transcript_arg(raw_input.get("TaskId") or raw_input.get("taskId") or "") or "").strip()
                header_match = _BG_TASK_STATUS_HEADER_RE.search(out_str)
                task_sid = header_match.group(1) if header_match else ""
                if not task_sid and "/" in raw_tid:
                    cand_sid, _, _ = raw_tid.rpartition("/")
                    if _NATIVE_ID_RE.fullmatch(cand_sid):
                        task_sid = cand_sid
                if _BG_TASK_RUNNING_STATUS_RE.search(out_str):
                    tid_short = raw_tid.rsplit("/", 1)[-1] if "/" in raw_tid else raw_tid
                    tid_match = _BG_TASK_ID_ONLY_RE.search(tid_short) or (header_match and _BG_TASK_ID_ONLY_RE.search(header_match.group(2)))
                    if tid_match:
                        task_id = tid_match.group(1)
                        payload: dict[str, Any] = {"task_id": task_id}
                        if task_sid:
                            payload["session_id"] = task_sid
                        self._record_wire_task_event((tid, f"running:{task_id}"), "running", payload)
                    return
                if _BG_TASK_TERMINAL_STATUS_RE.search(out_str):
                    if "/" in raw_tid:
                        raw_tid = raw_tid.rsplit("/", 1)[-1]
                    tid_match = _BG_TASK_ID_ONLY_RE.search(raw_tid) or _BG_TASK_ID_ONLY_RE.search(out_str)
                    if tid_match:
                        task_id = tid_match.group(1)
                        self._record_wire_task_event((tid, f"finish:{task_id}"), "finish", {"task_id": task_id})
            if mapped_status != "ACTIVE" and out_str:
                for pat in (_BG_TASK_FINISH_MSG_RE, _BG_TASK_DONE_TEXT_RE):
                    for m in pat.finditer(out_str):
                        task_id = m.group(2)
                        self._record_wire_task_event(
                            (tid, f"finish:{task_id}"),
                            "finish",
                            {"session_id": m.group(1), "task_id": task_id},
                        )
            return
        if _is_schedule_tool(merged):
            is_daemon = _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon"))
            out_low = out_str.lower()
            start_match = _BG_TASK_START_RE.search(out_str) if out_str else None
            if is_daemon and start_match:
                self._record_wire_task_event(
                    (tid, f"daemon:{start_match.group(2)}"),
                    "daemon",
                    {"session_id": start_match.group(1), "task_id": start_match.group(2)},
                )
            if (
                is_daemon
                or mapped_status == "FAILED"
                or "wait cancelled" in out_low
                or "wait canceled" in out_low
            ):
                self._scheduled_waits.pop(tid, None)
                return
            dur = _parse_positive_float(_unquote_transcript_arg(raw_input.get("DurationSeconds") or raw_input.get("durationSeconds")))
            cron_expr = str(_unquote_transcript_arg(raw_input.get("CronExpression") or raw_input.get("cronExpression") or "") or "").strip()
            if dur is not None or cron_expr or mapped_status == "ACTIVE":
                window = min(dur, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS) if dur is not None else _DEFAULT_CRON_WAIT_WINDOW_SECONDS
                existing = self._scheduled_waits.get(tid)
                started_at = float(existing["started_at"]) if existing else now
                timer_cond = str(_unquote_transcript_arg(raw_input.get("TimerCondition") or raw_input.get("timerCondition") or "") or "").strip().lower()
                cancel_on_wake = bool(timer_cond and timer_cond != "never")
                if existing is not None and "cancel_on_wake" in existing and not timer_cond:
                    cancel_on_wake = bool(existing["cancel_on_wake"])
                armed_in_prompt = bool(existing["armed_in_prompt"]) if existing is not None else (not self.prompt_settled)
                self._scheduled_waits[tid] = {
                    "kind": "schedule",
                    "explicit": bool(dur is not None or cron_expr),
                    "started_at": started_at,
                    "deadline": started_at + window,
                    "duration": window,
                    "grace": _SCHEDULE_WAIT_GRACE_SECONDS,
                    "cancel_on_wake": cancel_on_wake,
                    "timer_condition": timer_cond,
                    "armed_in_prompt": armed_in_prompt,
                }
                if start_match:
                    task_sid, task_id = start_match.group(1), start_match.group(2)
                    self._wire_started_task_ids.add(task_id)
                    self._record_wire_task_event(
                        (tid, f"timer:{task_id}"),
                        "timer",
                        {
                            "session_id": task_sid,
                            "task_id": task_id,
                            "duration": window,
                            "cancel_on_wake": cancel_on_wake,
                            "timer_condition": timer_cond,
                            "armed_in_prompt": armed_in_prompt,
                        },
                    )
            elif mapped_status != "ACTIVE":
                self._scheduled_waits.pop(tid, None)
            return
        start_match = _BG_TASK_START_RE.search(out_str) if out_str else None
        if start_match:
            task_sid, task_id = start_match.group(1), start_match.group(2)
            if _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon")):
                self._record_wire_task_event(
                    (tid, f"daemon:{task_id}"),
                    "daemon",
                    {"session_id": task_sid, "task_id": task_id},
                )
            else:
                self._wire_started_task_ids.add(task_id)
                self._record_wire_task_event(
                    (tid, f"start:{task_id}"),
                    "start",
                    {"session_id": task_sid, "task_id": task_id},
                )
        cmd_key = f"cmd:{tid}"
        if mapped_status == "ACTIVE":
            notif = _parse_positive_float(
                raw_input.get("NotificationTimeoutSeconds") or raw_input.get("notificationTimeoutSeconds")
            )
            if notif is not None:
                window = min(notif, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                existing = self._scheduled_waits.get(cmd_key)
                started_at = float(existing["started_at"]) if existing else now
                self._scheduled_waits[cmd_key] = {
                    "kind": "command_notify",
                    "started_at": started_at,
                    "deadline": started_at + window,
                    "duration": window,
                    "grace": _SCHEDULE_WAIT_GRACE_SECONDS,
                }
        else:
            self._scheduled_waits.pop(cmd_key, None)

    def clear_scheduled_waits_after_prompt_wake(self, *, only_cancel_on_wake: bool = True) -> None:
        for key, entry in list(self._scheduled_waits.items()):
            if entry.get("kind") != "schedule":
                continue
            if not entry.get("armed_in_prompt"):
                continue
            if only_cancel_on_wake and not entry.get("cancel_on_wake"):
                continue
            self._scheduled_waits.pop(key, None)

    def has_active_tools(self) -> bool:
        for snap in self._tool_snapshots.values():
            if _map_tool_status(snap.get("status")) == "ACTIVE":
                return True
        for term in self._terminals.values():
            if term.get("exit_status") is None:
                return True
        return False

    def has_active_compaction(self) -> bool:
        return self._compaction_idx is not None

    def has_active_command_tools(self) -> bool:
        """Return True when a non-MCP, non-daemon command execution tool or terminal is currently active."""
        for snap in list(self._tool_snapshots.values()):
            if _map_tool_status(snap.get("status")) != "ACTIVE":
                continue
            if _is_mcp_tool_call(snap):
                continue
            raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
            if _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon")):
                continue
            kind = str(snap.get("kind") or "").strip().lower()
            title_low = str(snap.get("title") or "").strip().lower()
            raw_tool = str(raw_input.get("ToolName") or raw_input.get("tool") or "").strip().lower()
            if (
                kind == "execute"
                or raw_tool == "run_command"
                or title_low in ("run_command", "terminal")
                or any(k in raw_input for k in ("CommandLine", "commandLine", "command", "cmd"))
            ):
                return True
        for term_id, term in list(self._terminals.items()):
            if term.get("exit_status") is not None:
                continue
            linked = list(self._terminal_to_tools.get(term_id) or ())
            if not linked:
                return True
            for tid in linked:
                snap = self._tool_snapshots.get(tid) or {}
                if _is_mcp_tool_call(snap):
                    continue
                raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
                if not _is_truthy_arg(raw_input.get("IsDaemon") or raw_input.get("isDaemon")):
                    return True
        return False

    def has_outliving_non_schedule_work(self) -> bool:
        for snap in self._tool_snapshots.values():
            if _is_schedule_tool(snap):
                continue
            if is_background_outliving_tool(snap, self._terminals):
                return True
        for term_id, term in self._terminals.items():
            if term.get("exit_status") is None and not self._terminal_to_tools.get(term_id):
                return True
        return False

    def has_outliving_background_work(self, now: float | None = None) -> bool:
        return self.has_outliving_non_schedule_work() or self.has_active_scheduled_wait(now)

    def collect_subagent_tool_ids(self) -> list[str]:
        """Return toolCallIds of non-MCP subagent/workflow/swarm launches observed during this turn."""
        return [
            tid
            for tid, snap in self._tool_snapshots.items()
            if _matches_builtin_tool(snap, ("invoke_subagent", "start_subagent", "run_workflow", "swarm"))
        ]

    def collect_send_message_calls(self) -> tuple[list[str], set[str]]:
        """Return (toolCallIds, recipient conversationIds) for `send_message` calls in this turn."""
        call_ids: list[str] = []
        recipients: set[str] = set()
        for tid, snap in self._tool_snapshots.items():
            if not _matches_builtin_tool(snap, ("send_message",)):
                continue
            call_ids.append(tid)
            raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
            recipient = raw_input.get("Recipient") or raw_input.get("recipient")
            if isinstance(recipient, str):
                cleaned = recipient.strip()
                if cleaned and _NATIVE_ID_RE.fullmatch(cleaned):
                    recipients.add(cleaned)
        return call_ids, recipients

    def emit_steer(self, prompt_text: str) -> list[dict[str, Any]]:
        self._flush_generation_burst()
        self.clear_llm_wait()
        self.clear_scheduled_waits(kind="schedule")
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        self._close_thought(events)
        self._flush_reply_as_progress(events)
        idx = self._alloc_idx()
        cleaned = (prompt_text or "").strip()
        steer_step: dict[str, Any] = {
            "index": idx,
            "kind": "user_steer",
            "state": "DONE",
            "tool": "user_steer",
            "text_delta": _bound_text(cleaned, 2000),
        }
        if cleaned:
            steer_step["detail"] = _bound_text(cleaned, 512)
        events.append(self._emit("step.update", step=steer_step))
        return events

    def _project_terminal_steps(
        self,
        terminal_id: str,
        events: list[dict[str, Any]],
        *,
        force_emit: bool = False,
    ) -> None:
        term = self._terminals.get(terminal_id)
        if term is None:
            return
        linked_ids = self._terminal_to_tools.get(terminal_id)
        now = float(self._clock())
        last_emit = self._last_terminal_emit.get(terminal_id)
        if not force_emit and last_emit is not None and (now - last_emit) < _TERMINAL_EMIT_INTERVAL:
            term["dirty"] = True
            return
        term["dirty"] = False
        self._last_terminal_emit[terminal_id] = now
        output_text = _bound_text(term["output"], _TOOL_TEXT_LIMIT, tail=True) if term.get("output") else None
        if linked_ids:
            for tid in linked_ids:
                idx = self._tool_indices.get(tid)
                if idx is None:
                    continue
                prev = self._tool_snapshots.get(tid, {})
                raw_input = prev.get("rawInput") if isinstance(prev.get("rawInput"), dict) else {}
                raw_output = prev.get("rawOutput") if isinstance(prev.get("rawOutput"), dict) else {}
                title = str(prev.get("title") or "").strip()
                tool_kind = str(prev.get("kind") or "execute")
                command = term.get("command") or _extract_command(raw_input, raw_output)
                cwd = term.get("cwd") or _extract_cwd(raw_input, raw_output)
                exit_code = term.get("exit_code")
                if exit_code is None:
                    raw_ec = raw_output.get("exitCode") if raw_output.get("exitCode") is not None else raw_output.get("exit_code")
                    if isinstance(raw_ec, int) and not isinstance(raw_ec, bool):
                        exit_code = raw_ec
                resolved_tool = (
                    "run_command"
                    if command and (not title or title == command or title == "Terminal" or tool_kind == "execute")
                    else (title or tool_kind)
                )
                step: dict[str, Any] = {
                    "index": idx,
                    "kind": "tool_call",
                    "state": _map_tool_status(prev.get("status")),
                    "tool": _bound_text(resolved_tool, 128),
                }
                if command:
                    step["command"] = command
                if cwd:
                    step["cwd"] = cwd
                eff_output = output_text or (
                    _bound_text(prev["_chunk_output"], _TOOL_TEXT_LIMIT, tail=True)
                    if isinstance(prev.get("_chunk_output"), str) and prev["_chunk_output"]
                    else None
                )
                if eff_output:
                    step["output"] = eff_output
                if isinstance(exit_code, int):
                    step["exit_code"] = exit_code
                events.append(self._emit("step.update", step=step))
            return

        synth_tid = f"acp-agent-terminal:{terminal_id}"
        if synth_tid not in self._tool_indices:
            self._close_thought(events)
            self._flush_reply_as_progress(events)
            self._tool_indices[synth_tid] = self._alloc_idx()
            self._tool_snapshots[synth_tid] = {
                "toolCallId": synth_tid,
                "kind": "execute",
                "title": term.get("command") or "Terminal",
                "status": "in_progress",
            }
        idx = self._tool_indices[synth_tid]
        snap = self._tool_snapshots[synth_tid]
        exit_status = term.get("exit_status")
        if exit_status is None:
            state = "ACTIVE"
            snap["status"] = "in_progress"
        elif term.get("exit_code") == 0:
            state = "DONE"
            snap["status"] = "completed"
        else:
            state = "FAILED"
            snap["status"] = "failed"
        cmd = term.get("command")
        if cmd:
            snap["title"] = cmd
        step = {
            "index": idx,
            "kind": "tool_call",
            "state": state,
            "tool": "run_command" if cmd else "Terminal",
        }
        if cmd:
            step["command"] = cmd
        if term.get("cwd"):
            step["cwd"] = term["cwd"]
        if output_text:
            step["output"] = output_text
        if isinstance(term.get("exit_code"), int):
            step["exit_code"] = term["exit_code"]
        events.append(self._emit("step.update", step=step))

    def flush_pending_terminals(self, events: list[dict[str, Any]]) -> None:
        for term_id, term in list(self._terminals.items()):
            if term.get("dirty"):
                self._project_terminal_steps(term_id, events, force_emit=True)

    def emit_notice(self, tool: str, detail: str) -> dict[str, Any]:
        idx = self._alloc_idx()
        return self._emit(
            "step.update",
            step={
                "index": idx,
                "kind": "tool_call",
                "state": "DONE",
                "tool": _bound_text(tool, 128),
                "detail": _bound_text(detail, 512),
            },
        )

    def emit_wait_heartbeat(
        self,
        detail: str,
        *,
        wait_kind: str | None = None,
        wait_until: float | None = None,
    ) -> dict[str, Any]:
        self.clear_llm_wait()
        if self._wait_heartbeat_idx is None:
            self._wait_heartbeat_idx = self._alloc_idx()
        step: dict[str, Any] = {
            "index": self._wait_heartbeat_idx,
            "kind": "tool_call",
            "state": "ACTIVE",
            "tool": "agy_wait",
            "detail": _bound_text(detail, 512),
        }
        if wait_kind:
            step["wait_kind"] = wait_kind
        self._wait_heartbeat_kind: str | None = wait_kind
        if isinstance(wait_until, (int, float)):
            step["wait_until"] = float(wait_until)
        return self._emit("step.update", step=step)

    def close_wait_heartbeat(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        return events

    def _close_wait_heartbeat(self, events: list[dict[str, Any]]) -> None:
        if self._wait_heartbeat_idx is not None:
            events.append(
                self._emit(
                    "step.update",
                    step={
                        "index": self._wait_heartbeat_idx,
                        "kind": "tool_call",
                        "state": "DONE",
                        "tool": "agy_wait",
                        "detail": "后台等待阶段结束，继续执行",
                    },
                )
            )
            self._wait_heartbeat_idx = None
            self._wait_heartbeat_kind = None

    def _close_thought(self, events: list[dict[str, Any]]) -> None:
        if self._thought_idx is not None:
            events.append(self._emit("step.update", step={"index": self._thought_idx, "kind": "thought", "state": "DONE"}))
            self._thought_idx = None

    def _apply_checklist_change(
        self,
        events: list[dict[str, Any]],
        *,
        steps: Any = _UNSET,
        focus: Any = _UNSET,
    ) -> None:
        if steps is not _UNSET:
            self.task_steps = steps
        if focus is not _UNSET:
            self.task_focus = focus
        sig = (tuple((s["title"], s["status"]) for s in self.task_steps), self.task_focus)
        if sig != self._last_checklist_sig and (bool(self.task_steps or self.task_focus) or self._last_checklist_sig is not None):
            self._close_thought(events)
            self._flush_generation_burst()
            self._mark_soft_reply_boundary(events)
            self._last_checklist_sig = sig
            events.append(
                self._emit(
                    "steps.update",
                    steps=[dict(s) for s in self.task_steps],
                    focus=self.task_focus,
                )
            )

    def _close_compaction(self, events: list[dict[str, Any]]) -> None:
        if self._compaction_idx is None:
            return
        summary_text = "".join(self._compaction_summary_chunks).strip()
        step: dict[str, Any] = {
            "index": self._compaction_idx,
            "kind": "tool_call",
            "state": "DONE",
            "tool": "compact",
            "detail": "上下文压缩完成",
        }
        if summary_text:
            step["output"] = _bound_text(summary_text, _TOOL_TEXT_LIMIT, tail=True)
        events.append(self._emit("step.update", step=step))
        self._compaction_idx = None
        self._last_compaction_emit = None
        self._compaction_summary_chunks.clear()

    def finish_turn(self) -> list[dict[str, Any]]:
        self._flush_generation_burst()
        self.clear_llm_wait()
        events: list[dict[str, Any]] = []
        self._close_wait_heartbeat(events)
        self.flush_pending_terminals(events)
        self._close_thought(events)
        self._close_compaction(events)
        if self._reply_idx is not None:
            events.append(self._emit("step.update", step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"}))
            self._reply_idx = None
        return events

    def normalize(self, update: dict[str, Any]) -> list[dict[str, Any]]:
        kind = update.get("sessionUpdate")
        events: list[dict[str, Any]] = []

        if kind in ("agent_message_chunk", "agent_message"):
            text = _extract_update_text(update)
            if isinstance(text, str) and text:
                if text.strip():
                    self._trailing_blank_reply_signal = False
                    self._last_message_delta_at = float(self._clock())
                else:
                    self._trailing_blank_reply_signal = True
                self._close_wait_heartbeat(events)
                self._close_compaction(events)
                self._post_compaction_usage_grace = False
                self._record_ttft_if_waiting()
                self._touch_generation_burst()
                if self.prompt_settled:
                    self.reply_open = True
                if self._soft_flush_pending:
                    self._flush_reply_as_progress(events)
                self.answer_chunks.append(text)
                self._current_reply_chunks.append(text)
                self._close_thought(events)
                if self._reply_idx is None:
                    self._reply_idx = self._alloc_idx()
                events.append(
                    self._emit(
                        "message.delta",
                        text=text,
                        step={"index": self._reply_idx, "kind": "agent_response", "state": "ACTIVE"},
                    )
                )
                if kind == "agent_message":
                    events.append(
                        self._emit(
                            "step.update",
                            step={"index": self._reply_idx, "kind": "agent_response", "state": "DONE"},
                        )
                    )
                    self._reply_idx = None
            return events

        if kind in ("agent_thought_chunk", "agent_thought"):
            text = _extract_update_text(update)
            if isinstance(text, str) and text:
                self._trailing_blank_reply_signal = True
                self._close_wait_heartbeat(events)
                self._close_compaction(events)
                self._post_compaction_usage_grace = False
                self._record_ttft_if_waiting()
                self._touch_generation_burst()
                if self.prompt_settled:
                    self.reply_open = True
                self._mark_soft_reply_boundary(events)
                if self._thought_idx is None:
                    self._thought_idx = self._alloc_idx()
                events.append(
                    self._emit(
                        "step.update",
                        step={
                            "index": self._thought_idx,
                            "kind": "thought",
                            "state": "DONE" if kind == "agent_thought" else "ACTIVE",
                            "text_delta": text,
                        },
                    )
                )
                if kind == "agent_thought":
                    self._thought_idx = None
            return events

        if kind in ("compaction_update", "compaction_summary_chunk"):
            self._saw_compaction = True
            self._trailing_blank_reply_signal = False
            if self.prompt_settled:
                self.reply_open = True
            self._close_wait_heartbeat(events)
            self._close_thought(events)
            self._flush_reply_as_progress(events)
            if self._compaction_idx is None:
                self._compaction_idx = self._alloc_idx()
                self._compaction_summary_chunks.clear()
            text = _extract_update_text(update)
            if isinstance(text, str) and text:
                self._compaction_summary_chunks.append(text)
            raw_status = update.get("status") or update.get("state")
            mapped_state = _map_tool_status(raw_status) if raw_status is not None else "ACTIVE"
            if kind == "compaction_summary_chunk" and raw_status is None:
                mapped_state = "ACTIVE"
            now_ts = float(self._clock())
            should_emit_compaction = (
                kind == "compaction_update"
                or mapped_state != "ACTIVE"
                or len(self._compaction_summary_chunks) <= 1
                or self._last_compaction_emit is None
                or (now_ts - self._last_compaction_emit) >= _TERMINAL_EMIT_INTERVAL
            )
            if should_emit_compaction:
                self._last_compaction_emit = now_ts
                summary_text = "".join(self._compaction_summary_chunks).strip()
                detail_val = (
                    str(update.get("detail") or update.get("message") or "").strip()
                    or ("上下文压缩完成" if mapped_state == "DONE" else "正在压缩上下文")
                )
                step: dict[str, Any] = {
                    "index": self._compaction_idx,
                    "kind": "tool_call",
                    "state": mapped_state,
                    "tool": "compact",
                    "detail": _bound_text(detail_val, 512),
                }
                if summary_text:
                    step["output"] = _bound_text(summary_text, _TOOL_TEXT_LIMIT, tail=True)
                events.append(self._emit("step.update", step=step))
            if mapped_state != "ACTIVE":
                self._compaction_idx = None
                self._last_compaction_emit = None
                self._compaction_summary_chunks.clear()
                if self.prompt_settled:
                    self._post_compaction_usage_grace = True
            return events

        if kind == "tool_call_content_chunk":
            tid = str(update.get("toolCallId") or "")
            if not tid:
                return events
            content = update.get("content")
            chunk = (
                content.get("text")
                if isinstance(content, dict) and content.get("type") == "text"
                else update.get("text")
            )
            if not isinstance(chunk, str) or not chunk:
                return events
            if self.prompt_settled:
                self.reply_open = True
            first_chunk = tid not in self._tool_indices
            if first_chunk:
                self._close_thought(events)
                self._flush_reply_as_progress(events)
                self._tool_indices[tid] = self._alloc_idx()
                self._tool_snapshots[tid] = {"toolCallId": tid, "kind": "other", "status": "in_progress"}
            idx = self._tool_indices[tid]
            snap = self._tool_snapshots[tid]
            had_chunk = bool(snap.get("_chunk_output"))
            snap["_chunk_output"] = _trim_utf8_tail(
                str(snap.get("_chunk_output") or "") + chunk,
                _MAX_TERMINAL_OUTPUT_BYTES,
            )
            now_ts = float(self._clock())
            last_emit = self._last_tool_chunk_emit.get(tid)
            if not first_chunk and had_chunk and last_emit is not None and (now_ts - last_emit) < _TERMINAL_EMIT_INTERVAL:
                return events
            self._last_tool_chunk_emit[tid] = now_ts
            raw_input = snap.get("rawInput") if isinstance(snap.get("rawInput"), dict) else {}
            raw_output = snap.get("rawOutput") if isinstance(snap.get("rawOutput"), dict) else {}
            title = str(snap.get("title") or "").strip()
            tool_kind = str(snap.get("kind") or "other")
            step: dict[str, Any] = {
                "index": idx,
                "kind": "tool_call",
                "state": _map_tool_status(snap.get("status")),
                "tool": _bound_text(title or tool_kind, 128),
                "output": _bound_text(snap["_chunk_output"], _TOOL_TEXT_LIMIT, tail=True),
            }
            command = _extract_command(raw_input, raw_output)
            cwd = _extract_cwd(raw_input, raw_output)
            if command:
                step["command"] = command
            if cwd:
                step["cwd"] = cwd
            events.append(self._emit("step.update", step=step))
            return events

        if kind == "terminal_output_chunk":
            term_id = update.get("terminalId")
            encoded = update.get("data")
            if not isinstance(term_id, str) or not term_id or not isinstance(encoded, str):
                return events
            if self.prompt_settled:
                self.reply_open = True
            first_seen = term_id not in self._terminals
            term = self._terminals.setdefault(term_id, {
                "command": None,
                "cwd": None,
                "output": "",
                "pending_bytes": b"",
                "exit_code": None,
                "exit_status": None,
                "dirty": False,
            })
            decoded = _decode_terminal_chunk(term["pending_bytes"], encoded)
            if decoded is None:
                return events
            chunk_text, rest = decoded
            term["pending_bytes"] = rest
            had_output = bool(term["output"])
            if chunk_text:
                term["output"] = _trim_utf8_tail(term["output"] + chunk_text, _MAX_TERMINAL_OUTPUT_BYTES)
            self._project_terminal_steps(term_id, events, force_emit=first_seen or not had_output)
            return events

        if kind == "terminal_update":
            term_id = update.get("terminalId")
            if not isinstance(term_id, str) or not term_id:
                return events
            if self.prompt_settled:
                self.reply_open = True
            first_seen = term_id not in self._terminals
            term = self._terminals.setdefault(term_id, {
                "command": None,
                "cwd": None,
                "output": "",
                "pending_bytes": b"",
                "exit_code": None,
                "exit_status": None,
                "dirty": False,
            })
            if "command" in update:
                cmd_val = update["command"]
                term["command"] = (
                    _bound_text(cmd_val.strip(), _TOOL_TEXT_LIMIT, tail=True)
                    if isinstance(cmd_val, str) and cmd_val.strip()
                    else None
                )
            if "cwd" in update:
                cwd_val = update["cwd"]
                term["cwd"] = (
                    _bound_text(cwd_val.strip(), 512)
                    if isinstance(cwd_val, str) and cwd_val.strip()
                    else None
                )
            if "output" in update:
                out_val = update["output"]
                if out_val is None:
                    term["output"] = ""
                    term["pending_bytes"] = b""
                elif isinstance(out_val, dict) and isinstance(out_val.get("data"), str):
                    decoded = _decode_terminal_chunk(b"", out_val["data"])
                    if decoded is not None:
                        term["output"] = _trim_utf8_tail(decoded[0], _MAX_TERMINAL_OUTPUT_BYTES)
                        term["pending_bytes"] = decoded[1]
            if "exitStatus" in update:
                exit_val = update["exitStatus"]
                if exit_val is None:
                    term["exit_status"] = None
                    term["exit_code"] = None
                elif isinstance(exit_val, dict):
                    if term["pending_bytes"]:
                        flushed = bytes(term["pending_bytes"]).decode("utf-8", errors="replace")
                        term["output"] = _trim_utf8_tail(term["output"] + flushed, _MAX_TERMINAL_OUTPUT_BYTES)
                        term["pending_bytes"] = b""
                    term["exit_status"] = exit_val
                    term["exit_code"] = _extract_terminal_exit_code(exit_val)
            force_emit = bool(first_seen or "command" in update or "exitStatus" in update or "output" in update)
            self._project_terminal_steps(term_id, events, force_emit=force_emit)
            return events

        if kind in ("tool_call", "tool_call_update"):
            tid = str(update.get("toolCallId") or "")
            if not tid:
                return events
            known_cl_kind = self._checklist_tool_kinds.get(tid)
            cl_kind, cl_steps, cl_focus = _extract_checklist_tool_update(update, known_kind=known_cl_kind)
            if cl_kind is not None:
                if kind == "tool_call" or tid not in self._checklist_tool_kinds:
                    self._close_thought(events)
                    self._flush_generation_burst()
                    self._mark_soft_reply_boundary(events)
                self._checklist_tool_kinds[tid] = cl_kind
                self._apply_checklist_change(events, steps=cl_steps, focus=cl_focus)
                return events
            prev_was_active = (
                tid in self._tool_indices
                and _map_tool_status(self._tool_snapshots.get(tid, {}).get("status")) == "ACTIVE"
            )
            if kind == "tool_call":
                self._close_wait_heartbeat(events)
                self._close_compaction(events)
                self._post_compaction_usage_grace = False
                self.clear_llm_wait()
            if self.prompt_settled and kind == "tool_call":
                self.reply_open = True
            if kind == "tool_call" or tid not in self._tool_indices:
                self._trailing_blank_reply_signal = False
                self._close_thought(events)
                self._flush_generation_burst()
                self._flush_reply_as_progress(events)
            if tid not in self._tool_indices:
                self._tool_indices[tid] = self._alloc_idx()
                self._tool_snapshots[tid] = {}
            idx = self._tool_indices[tid]
            prev = self._tool_snapshots[tid]
            sanitized_update: dict[str, Any] = {}
            for k, v in update.items():
                if v is None:
                    continue
                if k in ("rawInput", "rawOutput"):
                    sanitized_val = sanitize_tool_payload(v)
                    if sanitized_val is not None:
                        sanitized_update[k] = sanitized_val
                else:
                    sanitized_update[k] = v
            merged = {**prev, **sanitized_update}
            self._tool_snapshots[tid] = merged

            term_ids = _embedded_terminal_ids(merged.get("content"))
            for term_id in term_ids:
                linked = self._terminal_to_tools.setdefault(term_id, [])
                if tid not in linked:
                    linked.append(tid)
                synth_tid = f"acp-agent-terminal:{term_id}"
                if synth_tid in self._tool_snapshots:
                    self._tool_snapshots[synth_tid]["status"] = "completed"

            raw_input = merged.get("rawInput") if isinstance(merged.get("rawInput"), dict) else {}
            raw_output = merged.get("rawOutput") if isinstance(merged.get("rawOutput"), dict) else {}
            title = str(merged.get("title") or "").strip()
            tool_kind = str(merged.get("kind") or "other")
            command = _extract_command(raw_input, raw_output)
            cwd = _extract_cwd(raw_input, raw_output)
            image_path = extract_local_image_path(raw_output.get("imagePath"))
            output_text = _extract_tool_output_text(merged, raw_output)
            exit_code = raw_output.get("exitCode") if raw_output.get("exitCode") is not None else raw_output.get("exit_code")
            for term_id in term_ids:
                term = self._terminals.get(term_id)
                if not term:
                    continue
                if not command and term.get("command"):
                    command = term["command"]
                if not cwd and term.get("cwd"):
                    cwd = term["cwd"]
                if output_text is None and term.get("output"):
                    output_text = term["output"]
                if exit_code is None and term.get("exit_code") is not None:
                    exit_code = term["exit_code"]
                term["dirty"] = False
                self._last_terminal_emit[term_id] = float(self._clock())
            if output_text is None and isinstance(merged.get("_chunk_output"), str) and merged["_chunk_output"]:
                output_text = merged["_chunk_output"]

            mapped_status = _map_tool_status(merged.get("status"))
            if mapped_status == "FAILED":
                deny_candidates: list[str] = []
                if isinstance(output_text, str) and output_text:
                    deny_candidates.append(output_text)
                for rk in ("output", "error", "message"):
                    rv = raw_output.get(rk)
                    if isinstance(rv, str) and rv:
                        deny_candidates.append(rv)
                for cand in deny_candidates:
                    low_out = cand.lower()
                    if "permission check failed" in low_out or "user denied permission" in low_out:
                        self._saw_permission_denied = True
                        break
            self._sync_scheduled_wait(tid, merged, mapped_status, output_text)
            if mapped_status != "ACTIVE":
                for term_id, linked_tools in self._terminal_to_tools.items():
                    if tid in linked_tools:
                        term = self._terminals.get(term_id)
                        if term is not None and term.get("exit_status") is None and all(
                            _map_tool_status(self._tool_snapshots.get(other, {}).get("status")) != "ACTIVE"
                            for other in linked_tools
                        ):
                            term["exit_status"] = {"inferred": True}

            diff_text = _extract_diff_from_content(merged.get("content"))
            diff_omitted = False
            if diff_text is None and tool_kind == "edit":
                locs = merged.get("locations") if isinstance(merged.get("locations"), list) else []
                target_path = _extract_target_path(raw_input, locs)
                if isinstance(target_path, str) and target_path:
                    diff_text, diff_omitted = build_edit_patch_with_status(
                        target_path,
                        raw_input,
                        locs,
                        self._pre_edit_reader if merged.get("status") in (None, "pending", "in_progress") else None,
                    )
                elif not any(
                    isinstance(entry, dict) and entry.get("type") == "diff"
                    for entry in (merged.get("content") if isinstance(merged.get("content"), list) else ())
                ):
                    diff_omitted = True

            resolved_tool = (
                "run_command"
                if command and (not title or title == command or title == "Terminal" or tool_kind == "execute")
                else (title or tool_kind)
            )
            step: dict[str, Any] = {
                "index": idx,
                "kind": "tool_call",
                "state": mapped_status,
                "tool": _bound_text(resolved_tool, 128),
            }
            if command:
                step["command"] = command
            if cwd:
                step["cwd"] = cwd
            if image_path:
                step["image_path"] = image_path
            if isinstance(output_text, str) and output_text:
                step["output"] = _bound_text(output_text, _TOOL_TEXT_LIMIT, tail=True)
            if isinstance(exit_code, int):
                step["exit_code"] = exit_code
            if diff_text:
                step["diff"] = diff_text
            elif diff_omitted:
                step["diff_omitted"] = True
            detail = _extract_step_detail(command, raw_input, merged.get("locations"), image_path)
            if isinstance(detail, str) and detail:
                step["detail"] = _bound_text(detail, 512)
            events.append(self._emit("step.update", step=step))
            if (
                self._wait_heartbeat_idx is not None
                and mapped_status != "ACTIVE"
                and not self.has_outliving_background_work()
            ):
                self._close_wait_heartbeat(events)
            if (prev_was_active or kind == "tool_call") and mapped_status != "ACTIVE":
                has_active_tools = any(
                    _map_tool_status(snap.get("status")) == "ACTIVE"
                    for snap in self._tool_snapshots.values()
                )
                now_mono = float(self._clock())
                if (
                    not has_active_tools
                    and not self.prompt_settled
                    and not self.has_outliving_background_work(now_mono)
                ):
                    self.mark_llm_wait_start()
            return events

        if kind in ("plan", "plan_update"):
            entries = update.get("entries")
            if entries is None and isinstance(update.get("steps"), list):
                entries = update.get("steps")
            if isinstance(entries, list):
                self._apply_checklist_change(events, steps=normalize_task_steps(entries))
            return events

        if kind == "plan_removed":
            self._apply_checklist_change(events, steps=[], focus=None)
            return events

        if kind == "usage_update":
            parsed_usage = normalize_usage_payload(update)
            if parsed_usage:
                self.usage = parsed_usage
            raw_used = update.get("used")
            raw_size = update.get("size")
            if (
                isinstance(raw_used, int)
                and not isinstance(raw_used, bool)
                and isinstance(raw_size, int)
                and not isinstance(raw_size, bool)
                and raw_used >= 0
                and raw_size > 0
            ):
                self.context_used = raw_used
                self.context_size = raw_size
                ctx_sig = (raw_used, raw_size)
                if ctx_sig != self._last_context_sig:
                    self._last_context_sig = ctx_sig
                    events.append(self._emit("context.update", used=raw_used, size=raw_size))
            if self.prompt_settled and not self.has_active_compaction():
                if self._post_compaction_usage_grace:
                    # Compaction completion is typically followed immediately by a context-reset
                    # usage_update before the resumed reply begins; consume that once without closing reply_open.
                    self._post_compaction_usage_grace = False
                else:
                    self.reply_open = False
            return events

        if kind == "available_commands_update":
            cmds = update.get("availableCommands")
            if isinstance(cmds, list):
                self.available_commands = cmds
            return events

        if kind == "config_option_update":
            opts = update.get("configOptions")
            if isinstance(opts, list):
                self.config_options = opts
            return events

        if kind == "current_mode_update":
            mid = update.get("currentModeId")
            if isinstance(mid, str) and mid:
                self.current_mode_id = mid
                mapped = map_acp_mode_to_hub_mode(mid)
                if mapped and mapped != self._last_session_mode:
                    self._last_session_mode = mapped
                    events.append({"seq": 0, "type": "session.mode", "mode": mapped, "raw_mode_id": mid})
            return events

        if kind == "session_info_update":
            raw_title = update.get("title")
            if isinstance(raw_title, str):
                cleaned = " ".join(raw_title.split()).strip()
                if cleaned:
                    bounded = _bound_text(cleaned, 120)
                    self.session_title = bounded
                    if bounded != self._last_session_title:
                        self._last_session_title = bounded
                        events.append({"seq": 0, "type": "session.title", "title": bounded})
            return events

        return events


def build_prompt_blocks(
    prompt_text: str,
    staged_paths: list[Path],
    attachments: list[dict[str, Any]],
    prompt_capabilities: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build ACP content blocks (`text`, `image`, `audio`, `resource`, `resource_link`)."""
    caps = prompt_capabilities if isinstance(prompt_capabilities, dict) else {}
    blocks: list[dict[str, Any]] = []
    if prompt_text.strip():
        blocks.append({"type": "text", "text": prompt_text})

    # Staged files already referenced in prompt_text stay available via workspace/add-dir,
    # while explicit images/audio/PDFs/small text attachments are embedded natively when supported.
    total_bytes = 0
    seen_paths: set[str] = set()

    def _mark_seen(p: Path, raw: str = "") -> None:
        if raw:
            seen_paths.add(raw)
        seen_paths.add(str(p))
        with suppress(OSError):
            seen_paths.add(str(p.resolve()))

    def _is_seen(p: Path, raw: str = "") -> bool:
        if raw and raw in seen_paths:
            return True
        if str(p) in seen_paths:
            return True
        try:
            return str(p.resolve()) in seen_paths
        except OSError:
            return False

    def _append_file_block(p: Path, name: str, *, allow_text: bool) -> None:
        nonlocal total_bytes
        if not p.is_file():
            return
        ext = p.suffix.lower()
        guessed_mime, _ = mimetypes.guess_type(name)
        guessed_mime = (guessed_mime or "").lower()
        if ext in _IMAGE_EXT_MIMES:
            mime = _IMAGE_EXT_MIMES[ext]
        elif ext in _AUDIO_EXT_MIMES:
            mime = _AUDIO_EXT_MIMES[ext]
        elif ext == ".pdf":
            mime = "application/pdf"
        elif ext in _TEXT_EXT_MIMES:
            mime = _TEXT_EXT_MIMES[ext]
        else:
            mime = guessed_mime
        size = p.stat().st_size

        is_img = mime in _IMAGE_MIME_TYPES
        is_aud = mime in _AUDIO_MIME_TYPES
        is_pdf = mime == "application/pdf" or ext == ".pdf"
        is_txt = mime.startswith("text/") or mime in _TEXT_MIME_TYPES or ext in _TEXT_EXTENSIONS

        if is_img and caps.get("image") is True and size <= _MAX_IMAGE_BYTES and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            total_bytes += size
            data = base64.b64encode(p.read_bytes()).decode("ascii")
            blocks.append({"type": "image", "data": data, "mimeType": mime})
        elif is_aud and caps.get("audio") is True and size <= _MAX_AUDIO_ATTACHMENT_BYTES and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            total_bytes += size
            data = base64.b64encode(p.read_bytes()).decode("ascii")
            blocks.append({"type": "audio", "data": data, "mimeType": mime})
        elif caps.get("embeddedContext") is True and is_pdf and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            total_bytes += size
            blocks.append({
                "type": "resource_link",
                "uri": p.resolve().as_uri(),
                "name": name,
                "mimeType": "application/pdf",
                "size": size,
            })
        elif allow_text and caps.get("embeddedContext") is True and is_txt and size <= _MAX_TEXT_ATTACHMENT_BYTES and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            try:
                raw_bytes = p.read_bytes()
                if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
                    decoded = raw_bytes.decode("utf-16")
                else:
                    decoded = raw_bytes.decode("utf-8")
                if "\0" not in decoded:
                    total_bytes += size
                    text_mime = mime if (mime.startswith("text/") or mime in _TEXT_MIME_TYPES) else "text/plain"
                    blocks.append({
                        "type": "resource",
                        "resource": {
                            "uri": p.resolve().as_uri(),
                            "mimeType": text_mime,
                            "text": decoded,
                        },
                    })
            except (OSError, UnicodeDecodeError):
                pass

    for att in attachments:
        raw_path = str(att.get("path") or "").strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if att.get("is_path_only") or att.get("source_tag") == "pasted-text":
            _mark_seen(p, raw_path)
            continue
        if _is_seen(p, raw_path):
            continue
        _mark_seen(p, raw_path)
        _append_file_block(p, str(att.get("name") or p.name), allow_text=True)

    for staged in staged_paths:
        p = Path(staged)
        if _is_seen(p):
            continue
        _mark_seen(p)
        _append_file_block(p, p.name, allow_text=False)

    if not blocks:
        if staged_paths:
            blocks.append({"type": "text", "text": "请查看已附带的文件。"})
        else:
            raise AgyProfileError(422, "请输入内容或添加附件")
    return blocks


def is_orchestrator_model_id(model_id: str) -> bool:
    return "orchestrator" in (model_id or "").lower()


def find_model_config_option(config_options: Any) -> dict[str, Any] | None:
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if isinstance(opt, dict) and (opt.get("id") == "model" or opt.get("category") == "model"):
            return opt
    return None


def find_thought_level_option(config_options: Any) -> tuple[str, list[str], str | None] | None:
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if not isinstance(opt, dict) or opt.get("category") != "thought_level":
            continue
        cid = opt.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        values: list[str] = []
        seen: set[str] = set()
        for entry in opt.get("options") or []:
            if not isinstance(entry, dict):
                continue
            if "options" in entry and isinstance(entry["options"], list):
                for sub in entry["options"]:
                    val = sub.get("value") if isinstance(sub, dict) else None
                    if isinstance(val, str) and val and val not in seen:
                        seen.add(val)
                        values.append(val)
            else:
                val = entry.get("value")
                if isinstance(val, str) and val and val not in seen:
                    seen.add(val)
                    values.append(val)
        cur = opt.get("currentValue")
        return cid, values, (cur if isinstance(cur, str) else None)
    return None


def _advertised_model_config_values(config_options: Any) -> set[str]:
    opt = find_model_config_option(config_options)
    if not isinstance(opt, dict):
        return set()
    values: set[str] = set()
    for entry in opt.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if "options" in entry and isinstance(entry["options"], list):
            for sub in entry["options"]:
                val = sub.get("value") if isinstance(sub, dict) else None
                if isinstance(val, str) and val:
                    values.add(val)
        else:
            val = entry.get("value")
            if isinstance(val, str) and val:
                values.add(val)
    return values


def _extract_concrete_efforts_by_family(setup_result: dict[str, Any]) -> tuple[dict[str, list[str]], str | None]:
    models_block = setup_result.get("models")
    by_family: dict[str, list[str]] = {}
    current_id: str | None = None
    if not isinstance(models_block, dict):
        return by_family, None
    raw_cur = models_block.get("currentModelId")
    if isinstance(raw_cur, str) and raw_cur.strip():
        current_id = raw_cur.strip()
    for m in models_block.get("availableModels") or []:
        if not isinstance(m, dict) or m.get("isInternal") is True:
            continue
        mid = m.get("modelId")
        if not isinstance(mid, str) or not mid.strip():
            continue
        mid = mid.strip()
        if is_orchestrator_model_id(mid):
            continue
        family, _, suffix = mid.rpartition("-")
        if family and suffix.lower() in EFFORT_VARIANTS:
            levels = by_family.setdefault(family, [])
            lvl = suffix.lower()
            if lvl not in levels:
                levels.append(lvl)
    return by_family, current_id


def _is_entry_deprecated(entry: dict[str, Any]) -> bool:
    if entry.get("deprecated") is True or entry.get("isDeprecated") is True:
        return True
    meta = entry.get("_meta") or entry.get("meta")
    return isinstance(meta, dict) and (meta.get("deprecated") is True or meta.get("isDeprecated") is True)


def extract_model_catalog_from_setup(setup_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized `{id, display_name}` models from ACP `session/new` or `session/resume`."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    config_options = setup_result.get("configOptions")
    if isinstance(config_options, list):
        for opt in config_options:
            if not isinstance(opt, dict) or (opt.get("id") != "model" and opt.get("category") != "model"):
                continue
            for entry in opt.get("options") or []:
                if not isinstance(entry, dict):
                    continue
                if "options" in entry and isinstance(entry["options"], list):
                    for sub in entry["options"]:
                        if not isinstance(sub, dict):
                            continue
                        val = sub.get("value")
                        if isinstance(val, str) and val and val not in seen:
                            seen.add(val)
                            row: dict[str, Any] = {"id": val, "display_name": str(sub.get("name") or val)}
                            if _is_entry_deprecated(sub):
                                row["deprecated"] = True
                            items.append(row)
                else:
                    val = entry.get("value")
                    if isinstance(val, str) and val and val not in seen:
                        seen.add(val)
                        row = {"id": val, "display_name": str(entry.get("name") or val)}
                        if _is_entry_deprecated(entry):
                            row["deprecated"] = True
                        items.append(row)
    models_block = setup_result.get("models")
    if not items and isinstance(models_block, dict):
        for m in models_block.get("availableModels") or []:
            if not isinstance(m, dict) or m.get("isInternal") is True:
                continue
            if isinstance(m.get("modelId"), str) and m["modelId"] and m["modelId"] not in seen:
                seen.add(m["modelId"])
                row = {"id": m["modelId"], "display_name": str(m.get("name") or m["modelId"])}
                if _is_entry_deprecated(m):
                    row["deprecated"] = True
                items.append(row)
    return items


def extract_enriched_model_catalog_from_setup(setup_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract models with per-family efforts, default flags, and orchestrator markers."""
    base_items = extract_model_catalog_from_setup(setup_result)
    efforts_by_family, current_model_id = _extract_concrete_efforts_by_family(setup_result)
    model_opt = find_model_config_option(setup_result.get("configOptions"))
    current_opt_val = model_opt.get("currentValue") if isinstance(model_opt, dict) else None
    cur_family = current_opt_val if isinstance(current_opt_val, str) else None
    if cur_family is None and isinstance(current_model_id, str):
        fam, _, suf = current_model_id.rpartition("-")
        cur_family = fam if fam and suf.lower() in EFFORT_VARIANTS else current_model_id

    enriched: list[dict[str, Any]] = []
    for item in base_items:
        mid = item["id"]
        entry: dict[str, Any] = {
            "id": mid,
            "display_name": item["display_name"],
        }
        if item.get("deprecated"):
            entry["deprecated"] = True
        if is_orchestrator_model_id(mid):
            entry["is_orchestrator"] = True
        elif mid in efforts_by_family:
            entry["efforts"] = list(efforts_by_family[mid])
        if cur_family and mid == cur_family:
            entry["is_default"] = True
        enriched.append(entry)
    return enriched


def _match_in_available(model: str, available_set: set[str]) -> tuple[str, str | None] | None:
    if model in available_set:
        return model, None
    family, _, suffix = model.rpartition("-")
    if family and suffix.lower() in EFFORT_VARIANTS and family in available_set:
        return family, suffix.lower()
    return None


def resolve_model_target(
    setup_result: dict[str, Any],
    model: str,
    effort: str,
    *,
    default_model: str | None = None,
    aliases: dict[str, str] | None = None,
    allow_auto_fallback: bool = True,
) -> dict[str, Any]:
    """Resolve alias + upstream target model + auto-fallback candidates against live ACP setup."""
    requested = (model or "").strip()
    alias_from: str | None = None
    resolved_req = requested
    if isinstance(aliases, dict) and requested:
        seen = {requested}
        for _ in range(4):
            nxt = aliases.get(resolved_req)
            if not isinstance(nxt, str) or not nxt.strip() or nxt.strip() in seen:
                break
            alias_from = requested
            resolved_req = nxt.strip()
            seen.add(resolved_req)

    catalog = extract_model_catalog_from_setup(setup_result)
    available_order = [m["id"] for m in catalog]
    available_set = set(available_order)
    config_options = setup_result.get("configOptions")
    model_opt = find_model_config_option(config_options)
    model_cfg_values = _advertised_model_config_values(config_options)

    models_block = setup_result.get("models") if isinstance(setup_result.get("models"), dict) else {}
    current_candidates: list[str] = []
    if default_model and default_model.strip():
        current_candidates.append(default_model.strip())
    if isinstance(model_opt, dict) and isinstance(model_opt.get("currentValue"), str) and model_opt["currentValue"].strip():
        current_candidates.append(model_opt["currentValue"].strip())
    if isinstance(models_block.get("currentModelId"), str) and models_block["currentModelId"].strip():
        current_candidates.append(models_block["currentModelId"].strip())
    if available_order:
        current_candidates.append(available_order[0])

    resolved_effort = effort
    fallback_reason: str | None = None

    matched = _match_in_available(resolved_req, available_set) if available_set else (resolved_req, None)
    if matched is not None:
        target_model, suffix_effort = matched
        if suffix_effort:
            resolved_effort = suffix_effort
    else:
        if not allow_auto_fallback:
            raise AgyModelSelectionError(resolved_req)
        chosen: tuple[str, str | None] | None = None
        for cand in current_candidates:
            hit = _match_in_available(cand, available_set)
            if hit is not None:
                chosen = hit
                break
        if chosen is None:
            raise AgyModelSelectionError(resolved_req)
        target_model, suffix_effort = chosen
        if suffix_effort:
            resolved_effort = suffix_effort
        fallback_reason = f"当前账号不支持模型「{resolved_req}」"

    fallback_candidates: list[str] = []
    for cand in current_candidates:
        hit = _match_in_available(cand, available_set) if available_set else (cand, None)
        if hit is not None and hit[0] != target_model and hit[0] not in fallback_candidates:
            fallback_candidates.append(hit[0])

    use_config_option_id = (
        str(model_opt["id"])
        if isinstance(model_opt, dict) and isinstance(model_opt.get("id"), str) and target_model in model_cfg_values
        else None
    )

    return {
        "requested_model": requested,
        "alias_from": alias_from,
        "target_model": target_model,
        "resolved_effort": resolved_effort,
        "use_config_option_id": use_config_option_id,
        "fallback_reason": fallback_reason,
        "fallback_candidates": fallback_candidates,
    }


def select_effort_call_for_config(
    config_options: Any,
    target_model: str,
    effort: str,
) -> tuple[tuple[str, dict[str, Any]] | None, str | None]:
    """Build `session/set_config_option` for `thought_level` using live post-model configOptions."""
    if is_orchestrator_model_id(target_model):
        return None, None
    thought = find_thought_level_option(config_options)
    if thought is None:
        return None, None
    cid, values, current_val = thought
    if not values:
        return None, None
    desired = (effort or "high").strip().lower()
    if desired in values:
        return ("session/set_config_option", {"configId": cid, "value": desired}), None
    chosen = "high" if "high" in values else (current_val if isinstance(current_val, str) and current_val in values else values[0])
    return (
        ("session/set_config_option", {"configId": cid, "value": chosen}),
        f"模型「{target_model}」不支持思考档位「{desired}」，已自动调整为「{chosen}」",
    )


def select_model_and_effort_calls(
    setup_result: dict[str, Any],
    model: str,
    effort: str,
    *,
    validate: bool = False,
) -> list[tuple[str, dict[str, Any]]]:
    """Compute ACP RPC calls to apply model + thought_level across agy 1.3..1.5+."""
    calls: list[tuple[str, dict[str, Any]]] = []
    config_options = setup_result.get("configOptions")
    available = {m["id"] for m in extract_model_catalog_from_setup(setup_result)}

    family, _, suffix = model.rpartition("-")
    has_variant_suffix = bool(family and suffix.lower() in EFFORT_VARIANTS)

    target_model = model
    resolved_effort = suffix.lower() if has_variant_suffix else effort
    if available and model not in available and has_variant_suffix and family in available:
        target_model = family
    elif validate and available and model not in available:
        raise AgyModelSelectionError(model)

    calls.append(("session/set_model", {"modelId": target_model}))

    if isinstance(config_options, list) and not is_orchestrator_model_id(target_model):
        for opt in config_options:
            if not isinstance(opt, dict) or opt.get("category") != "thought_level":
                continue
            cid = opt.get("id")
            values = {
                str(o.get("value"))
                for o in (opt.get("options") or [])
                if isinstance(o, dict) and o.get("value") is not None
            }
            if isinstance(cid, str) and resolved_effort in values:
                calls.append(("session/set_config_option", {"configId": cid, "value": resolved_effort}))
            break
    return calls


# ---------------------------------------------------------------------------
# Managed profile-path safety, turn-outcome diagnostics, and detached child work
# (mirrors T3 Code's AntigravityProfilePaths, AntigravityTurnOutcome, AntigravityChildWork)
# ---------------------------------------------------------------------------

_NATIVE_ID_RE = re.compile(r"^[\w-]+$")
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

_PENDING_REPLY_TAIL_BYTES = 64 * 1024
_TRANSCRIPT_BYTE_CAP = 1024 * 1024
_MAX_STEP_BYTES = 1024 * 1024
_PLANNER_META_PREFIX_BYTES = 4096
_PROTO_TS_MIN_SEC = 1_000_000_000
_PROTO_TS_MAX_SEC = 4_102_444_800
_MAX_PLANNER_STEP_DURATION_SEC = 3600.0
_MAX_MESSAGE_FILES = 500
_MAX_DETACHED_CHILDREN = 256
_MAX_DESCENDANT_CONVERSATIONS = 256
_LAST_MODEL_TAIL_BYTES = 64 * 1024
_HIGH_PRIORITY_MESSAGE = "MESSAGE_PRIORITY_HIGH"
_LOW_PRIORITY_MESSAGE = "MESSAGE_PRIORITY_LOW"


def _resolve_managed_path(
    app_data_dir: Path,
    segments: tuple[str, ...],
    kind: Literal["file", "directory"],
) -> tuple[Path, os.stat_result] | None:
    """Prove `app_data_dir / segments` exists with the expected type and no symlinks/junctions."""
    try:
        root_st = app_data_dir.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return None
    cur = app_data_dir
    st: os.stat_result | None = None
    for idx, seg in enumerate(segments):
        if not seg or "/" in seg or "\\" in seg or seg in (".", ".."):
            return None
        cur = cur / seg
        try:
            st = cur.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
        expect_file = kind == "file" and idx == len(segments) - 1
        if expect_file and not stat.S_ISREG(st.st_mode):
            return None
        if not expect_file and not stat.S_ISDIR(st.st_mode):
            return None
    if st is None:
        return None
    root_real = os.path.normcase(os.path.realpath(app_data_dir))
    expected_real = os.path.normcase(os.path.join(root_real, *segments))
    if os.path.normcase(os.path.realpath(cur)) != expected_real:
        return None
    return cur, st


_MANAGED_JSON_CACHE_LOCK = threading.Lock()
_MANAGED_JSON_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_MANAGED_JSON_CACHE_MAX = 1024

_TRANSCRIPT_SCAN_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_SCAN_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_TRANSCRIPT_SCAN_CACHE_MAX = 64
_TRANSCRIPT_ANCHOR_BYTES = 64


def _stat_sig(st: os.stat_result) -> tuple[int, int]:
    return (int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))


def _iter_managed_dir_files(
    app_data_dir: Path,
    dir_segs: tuple[str, ...],
    *,
    suffix: str = "",
    exclude_names: set[str] | frozenset[str] = frozenset(),
    sort: bool = False,
    sort_by: Literal["name", "mtime_desc"] = "name",
    priority_names: set[str] | frozenset[str] = frozenset(),
    limit: int | None = None,
    strict: bool = False,
) -> list[tuple[str, Path, os.stat_result]] | None:
    """List verified regular (non-symlink) files directly under managed directory `dir_segs`.

    Validates the parent directory chain once with `_resolve_managed_path`, then uses
    `os.scandir` + `follow_symlinks=False` to avoid per-file `realpath` syscalls.
    When `strict=True`, any symlink / non-regular matching entry fails closed (`None`).
    """
    resolved = _resolve_managed_path(app_data_dir, dir_segs, "directory")
    if resolved is None:
        return None
    dir_path, _ = resolved
    rows: list[tuple[str, Path, os.stat_result]] = []
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                name = entry.name
                if suffix and not name.endswith(suffix):
                    continue
                if name in exclude_names or not name or "/" in name or "\\" in name or name in (".", ".."):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    if strict:
                        return None
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    if strict:
                        return None
                    continue
                rows.append((name, Path(entry.path), st))
    except OSError:
        return None
    if sort:
        if sort_by == "mtime_desc":
            if priority_names:
                rows.sort(key=lambda r: (0 if r[0] in priority_names else 1, -_stat_sig(r[2])[1], r[0]))
            else:
                rows.sort(key=lambda r: (-_stat_sig(r[2])[1], r[0]))
        elif priority_names:
            rows.sort(key=lambda r: (0 if r[0] in priority_names else 1, r[0]))
        else:
            rows.sort(key=lambda r: r[0])
    if limit is not None and len(rows) > limit:
        rows = rows[:limit]
    return rows


def _read_cached_managed_json(path: Path, st: os.stat_result) -> tuple[bool, dict[str, Any] | None]:
    """Read and parse a managed JSON dict with `(size, mtime_ns)` memoization.

    Returns `(ok, data)`: `ok=False` on oversize/IO/parse error; `ok=True, data=None` if valid non-dict JSON.
    """
    if st.st_size > _MAX_STEP_BYTES:
        return False, None
    key = str(path)
    sig = _stat_sig(st)
    with _MANAGED_JSON_CACHE_LOCK:
        hit = _MANAGED_JSON_CACHE.get(key)
        if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
            return True, hit[2]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False, None
    if not isinstance(data, dict):
        return True, None
    with _MANAGED_JSON_CACHE_LOCK:
        if len(_MANAGED_JSON_CACHE) >= _MANAGED_JSON_CACHE_MAX:
            _MANAGED_JSON_CACHE.clear()
        _MANAGED_JSON_CACHE[key] = (sig[0], sig[1], data)
    return True, data


def _scan_transcript_subagent_state(
    t_path: Path,
    t_st: os.stat_result,
    session_id: str,
) -> tuple[int, int | None, frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
    """Incrementally extract subagent lifecycle markers from a managed `transcript.jsonl`."""
    size, mtime_ns = _stat_sig(t_st)
    if size <= 0:
        return mtime_ns, None, frozenset(), frozenset(), frozenset(), frozenset()

    cache_key = (str(t_path), session_id)
    with _TRANSCRIPT_SCAN_CACHE_LOCK:
        cached = _TRANSCRIPT_SCAN_CACHE.get(cache_key)
        if cached is not None and cached["size"] == size and cached["mtime_ns"] == mtime_ns:
            return (
                mtime_ns,
                cached["stop_step"],
                cached["reported"],
                cached["awakened"],
                cached["revived"],
                cached["killed"],
            )
        prev = dict(cached) if cached is not None else None

    # Try O(delta) incremental read when the file grew cleanly from the last anchor.
    if (
        prev is not None
        and prev["size"] > 0
        and size > prev["size"]
        and (size - prev["size"]) <= _TRANSCRIPT_BYTE_CAP
    ):
        anchor: bytes = prev["anchor"]
        anchor_start = max(0, prev["size"] - len(anchor))
        try:
            with t_path.open("rb") as fh:
                fh.seek(anchor_start)
                buf = fh.read(len(anchor) + (size - prev["size"]))
            if len(buf) >= len(anchor) and buf[: len(anchor)] == anchor:
                delta = buf[len(anchor) :]
                combined = prev["partial"] + delta
                lines = combined.splitlines(keepends=True)
                if lines and not lines[-1].endswith((b"\n", b"\r")):
                    next_partial = lines.pop()
                else:
                    next_partial = b""
                stop_step = prev["stop_step"]
                reported = set(prev["reported"])
                awakened = set(prev["awakened"])
                revived = set(prev["revived"])
                killed = set(prev["killed"])
                for raw_line in lines:
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stop_step, _ = _apply_subagent_transcript_step(
                        obj,
                        session_id,
                        reported=reported,
                        turn_reported=None,
                        awakened=awakened,
                        revived=revived,
                        killed=killed,
                        stop_step=stop_step,
                    )
                next_anchor = buf[-_TRANSCRIPT_ANCHOR_BYTES:]
                entry = {
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "anchor": next_anchor,
                    "partial": next_partial,
                    "stop_step": stop_step,
                    "reported": frozenset(reported),
                    "awakened": frozenset(awakened),
                    "revived": frozenset(revived),
                    "killed": frozenset(killed),
                }
                with _TRANSCRIPT_SCAN_CACHE_LOCK:
                    if len(_TRANSCRIPT_SCAN_CACHE) >= _TRANSCRIPT_SCAN_CACHE_MAX:
                        _TRANSCRIPT_SCAN_CACHE.clear()
                    _TRANSCRIPT_SCAN_CACHE[cache_key] = entry
                return (
                    mtime_ns,
                    entry["stop_step"],
                    entry["reported"],
                    entry["awakened"],
                    entry["revived"],
                    entry["killed"],
                )
        except OSError:
            pass

    # Full bounded tail scan (first visit, truncation, in-place rewrite, or large jump).
    read_start = max(0, size - _TRANSCRIPT_BYTE_CAP)
    stop_step = None
    reported: set[str] = set()
    awakened: set[str] = set()
    revived: set[str] = set()
    killed: set[str] = set()
    next_anchor = b""
    next_partial = b""
    try:
        with t_path.open("rb") as fh:
            if read_start > 0:
                fh.seek(read_start)
            chunk = fh.read(_TRANSCRIPT_BYTE_CAP)
        next_anchor = chunk[-_TRANSCRIPT_ANCHOR_BYTES:]
        lines = chunk.splitlines(keepends=True)
        if read_start > 0 and lines:
            lines = lines[1:]
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            next_partial = lines.pop()
        for raw_line in lines:
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            stop_step, _ = _apply_subagent_transcript_step(
                obj,
                session_id,
                reported=reported,
                turn_reported=None,
                awakened=awakened,
                revived=revived,
                killed=killed,
                stop_step=stop_step,
            )
        # Also inspect trailing unterminated JSON line if valid (preserves exact behavior on non-newline-terminated files).
        if next_partial:
            text = next_partial.decode("utf-8", errors="replace").strip()
            if text:
                try:
                    obj = json.loads(text)
                except ValueError:
                    obj = None
                if isinstance(obj, dict):
                    stop_step, _ = _apply_subagent_transcript_step(
                        obj,
                        session_id,
                        reported=reported,
                        turn_reported=None,
                        awakened=awakened,
                        revived=revived,
                        killed=killed,
                        stop_step=stop_step,
                    )
                    next_partial = b""
    except OSError:
        return mtime_ns, None, frozenset(), frozenset(), frozenset(), frozenset()

    entry = {
        "size": read_start + len(chunk),
        "mtime_ns": mtime_ns,
        "anchor": next_anchor,
        "partial": next_partial,
        "stop_step": stop_step,
        "reported": frozenset(reported),
        "awakened": frozenset(awakened),
        "revived": frozenset(revived),
        "killed": frozenset(killed),
    }
    with _TRANSCRIPT_SCAN_CACHE_LOCK:
        if len(_TRANSCRIPT_SCAN_CACHE) >= _TRANSCRIPT_SCAN_CACHE_MAX:
            _TRANSCRIPT_SCAN_CACHE.clear()
        _TRANSCRIPT_SCAN_CACHE[cache_key] = entry
    return (
        mtime_ns,
        entry["stop_step"],
        entry["reported"],
        entry["awakened"],
        entry["revived"],
        entry["killed"],
    )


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
    r"|\binvalid\s+credentials?\b|\btoken\s+expired\b|\bcredentials?\s+expired\b|未登录|需要登录|登录已过期)",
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


def _discover_subagent_json_children(app_data_dir: Path, parent_id: str) -> list[str]:
    if not _NATIVE_ID_RE.fullmatch(parent_id):
        return []
    sub_dir = ("brain", parent_id, ".system_generated", "subagents")
    try:
        os.lstat(app_data_dir.joinpath(*sub_dir))
    except OSError:
        return []
    rows = _iter_managed_dir_files(app_data_dir, sub_dir, suffix=".json", sort=True)
    if not rows:
        return []
    matched = [
        (name[:-5], path, st)
        for name, path, st in rows
        if _NATIVE_ID_RE.fullmatch(name[:-5]) and name[:-5] != parent_id
    ]
    if not matched or len(matched) > _MAX_DETACHED_CHILDREN:
        return []
    valid: list[str] = []
    for child_id, sub_path, sub_st in matched:
        if sub_st.st_size > _MAX_STEP_BYTES:
            continue
        ok, record = _read_cached_managed_json(sub_path, sub_st)
        if not ok:
            valid.append(child_id)
            continue
        if isinstance(record, dict):
            rec_cid = record.get("conversationId")
            if rec_cid is not None and rec_cid != child_id:
                continue
        valid.append(child_id)
    return valid


def discover_descendant_conversations(
    app_data_dir: Path,
    root_session_id: str,
    *,
    max_descendants: int = _MAX_DESCENDANT_CONVERSATIONS,
) -> list[str]:
    """Discover descendant conversation IDs rooted at `root_session_id` via summaries DB + subagent JSONs."""
    if max_descendants <= 0 or not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    children_by_parent: dict[str, list[str]] = {}
    resolved = _resolve_managed_path(app_data_dir, ("conversation_summaries.db",), "file")
    if resolved is not None:
        db_path, _ = resolved
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        except (OSError, sqlite3.Error):
            conn = None
        if conn is not None:
            try:
                conn.execute("PRAGMA busy_timeout = 100")
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'conversation_summaries'"
                ).fetchone()
                if has_table is not None:
                    cols = {
                        row[1]
                        for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                        if len(row) > 1
                    }
                    if "conversation_id" in cols and "parent_conversation_id" in cols:
                        rows = conn.execute(
                            "SELECT conversation_id, parent_conversation_id FROM conversation_summaries"
                        ).fetchall()
                        for row in rows:
                            if len(row) < 2:
                                continue
                            cid = str(row[0] or "").strip()
                            pid = str(row[1] or "").strip()
                            if (
                                not cid
                                or not pid
                                or cid == pid
                                or not _NATIVE_ID_RE.fullmatch(cid)
                                or not _NATIVE_ID_RE.fullmatch(pid)
                            ):
                                continue
                            children_by_parent.setdefault(pid, []).append(cid)
            except sqlite3.Error:
                pass
            finally:
                conn.close()

    descendants: list[str] = []
    seen: set[str] = {root_session_id}
    queue: list[str] = [root_session_id]
    q_idx = 0
    while q_idx < len(queue) and len(descendants) < max_descendants:
        cur = queue[q_idx]
        q_idx += 1
        candidates = set(children_by_parent.get(cur, ()))
        candidates.update(_discover_subagent_json_children(app_data_dir, cur))
        for child_id in sorted(candidates):
            if child_id in seen:
                continue
            seen.add(child_id)
            descendants.append(child_id)
            queue.append(child_id)
            if len(descendants) >= max_descendants:
                break
    return descendants


class PromptOutcomeWatcher:
    """Ports T3 Code's `watchAntigravityPromptOutcome` against `<app_data_dir>/conversations/<sid>.db`."""

    def __init__(self, app_data_dir: Path, session_id: str) -> None:
        self.app_data_dir = app_data_dir
        self.session_id = session_id
        self._untrusted = False
        self._identity: tuple[int, int] | None = None
        self._start_index: int = -1
        self._turn_start_index: int = -1
        self._turn_transcript_offset: int = 0
        self._turn_descendant_offsets: dict[str, int] = {}
        self._consumed_step_index: int = -1
        self._consumed_transcript_offset: int = 0
        self._consumed_descendant_offsets: dict[str, int] = {}
        self._transcript_cache: dict[str, dict[str, Any]] = {}
        self._known_descendants: set[str] = set()
        self._descendant_lookback_model: dict[str, str] = {}
        self._metrics_cache: tuple[tuple[int, int, int, int, int, int], tuple[int, int]] | None = None
        self._step_model_meta_cache: dict[str, tuple[tuple[int, int, int, int, int, int, tuple[int, ...]], dict[int, dict[str, Any]]]] = {}

    def prepare(self, *, reset_turn: bool = True) -> None:
        self._untrusted = False
        self._identity = None
        self._start_index = -1
        if reset_turn:
            self._turn_start_index = -1
            self._turn_transcript_offset = 0
            self._turn_descendant_offsets = {}
            self._consumed_step_index = -1
            self._consumed_transcript_offset = 0
            self._consumed_descendant_offsets = {}
            self._transcript_cache.clear()
            self._known_descendants.clear()
            self._descendant_lookback_model.clear()
            self._metrics_cache = None
            self._step_model_meta_cache.clear()
        if not _NATIVE_ID_RE.fullmatch(self.session_id):
            self._untrusted = True
            return
        if reset_turn:
            t_resolved = _resolve_managed_path(
                self.app_data_dir,
                ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if t_resolved is not None:
                self._turn_transcript_offset = int(t_resolved[1].st_size)
                self._consumed_transcript_offset = self._turn_transcript_offset
            for cid in discover_descendant_conversations(self.app_data_dir, self.session_id):
                c_resolved = _resolve_managed_path(
                    self.app_data_dir,
                    ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                    "file",
                )
                off = int(c_resolved[1].st_size) if c_resolved is not None else 0
                self._turn_descendant_offsets[cid] = off
                self._consumed_descendant_offsets[cid] = off
        if _resolve_managed_path(self.app_data_dir, ("conversations",), "directory") is None:
            return
        seg = ("conversations", f"{self.session_id}.db")
        resolved = _resolve_managed_path(self.app_data_dir, seg, "file")
        if resolved is None:
            # Fail closed if a symlink/foreign entry sits at the DB path.
            try:
                (self.app_data_dir / seg[0] / seg[1]).lstat()
                self._untrusted = True
            except OSError:
                pass
            return
        db_path, st = resolved
        self._identity = (st.st_dev, st.st_ino)
        idx = _read_steps_readonly(db_path, lambda conn: conn.execute("SELECT max(idx) FROM steps").fetchone())
        if isinstance(idx, tuple) and isinstance(idx[0], int):
            self._start_index = idx[0]
            if reset_turn:
                self._turn_start_index = idx[0]
                self._consumed_step_index = idx[0]

    def export_cursor(self) -> dict[str, Any]:
        """Serialize incremental turn start cursors so orphaned runs can recover usage after restart."""
        return {
            "conversation_id": self.session_id,
            "turn_start_index": self._turn_start_index,
            "transcript_offset": self._turn_transcript_offset,
            "descendant_offsets": dict(self._turn_descendant_offsets),
        }

    def export_handoff_cursor(self) -> dict[str, Any]:
        """Serialize advanced high-water cursors for continuation turns so previous-turn usage is never double-billed."""
        next_step_index = max(self._turn_start_index, self._start_index, self._consumed_step_index)
        if not self._untrusted and _NATIVE_ID_RE.fullmatch(self.session_id):
            db_res = _resolve_managed_path(self.app_data_dir, ("conversations", f"{self.session_id}.db"), "file")
            if db_res is not None:
                idx = _read_steps_readonly(db_res[0], lambda conn: conn.execute("SELECT max(idx) FROM steps").fetchone())
                if isinstance(idx, tuple) and isinstance(idx[0], int) and idx[0] > next_step_index:
                    next_step_index = idx[0]

        next_transcript_offset = max(self._turn_transcript_offset, self._consumed_transcript_offset)
        if self.session_id in self._transcript_cache:
            cached_off = self._transcript_cache[self.session_id].get("consumed_offset")
            if isinstance(cached_off, int) and cached_off > next_transcript_offset:
                next_transcript_offset = cached_off
        elif not self._untrusted and _NATIVE_ID_RE.fullmatch(self.session_id):
            t_res = _resolve_managed_path(
                self.app_data_dir,
                ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if t_res is not None and int(t_res[1].st_size) > next_transcript_offset:
                next_transcript_offset = int(t_res[1].st_size)

        descendant_offsets = dict(self._turn_descendant_offsets)
        for cid, off in self._consumed_descendant_offsets.items():
            if off > descendant_offsets.get(cid, 0):
                descendant_offsets[cid] = off
        all_descendants = set(descendant_offsets.keys()) | set(self._known_descendants)
        if not self._untrusted and _NATIVE_ID_RE.fullmatch(self.session_id):
            all_descendants.update(discover_descendant_conversations(self.app_data_dir, self.session_id))
        for cid in sorted(all_descendants):
            if cid in self._transcript_cache:
                cached_off = self._transcript_cache[cid].get("consumed_offset")
                if isinstance(cached_off, int) and cached_off >= descendant_offsets.get(cid, 0):
                    descendant_offsets[cid] = cached_off
            elif cid not in descendant_offsets:
                c_res = _resolve_managed_path(
                    self.app_data_dir,
                    ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                    "file",
                )
                descendant_offsets[cid] = int(c_res[1].st_size) if c_res is not None else 0

        return {
            "conversation_id": self.session_id,
            "turn_start_index": next_step_index,
            "transcript_offset": next_transcript_offset,
            "descendant_offsets": descendant_offsets,
        }

    @classmethod
    def from_cursor(cls, app_data_dir: Path, cursor: dict[str, Any]) -> "PromptOutcomeWatcher | None":
        """Reconstruct a watcher from a persisted cursor dict, failing closed on invalid inputs."""
        if not isinstance(cursor, dict):
            return None
        cid = str(cursor.get("conversation_id") or "").strip()
        if not cid or not _NATIVE_ID_RE.fullmatch(cid):
            return None
        watcher = cls(app_data_dir, cid)
        watcher._untrusted = False
        watcher._identity = None

        raw_start_idx = cursor.get("turn_start_index")
        start_idx = (
            raw_start_idx
            if isinstance(raw_start_idx, int) and not isinstance(raw_start_idx, bool)
            else -1
        )
        raw_transcript_off = cursor.get("transcript_offset")
        transcript_off = (
            raw_transcript_off
            if isinstance(raw_transcript_off, int) and not isinstance(raw_transcript_off, bool) and raw_transcript_off >= 0
            else 0
        )
        cleaned_descendants: dict[str, int] = {}
        raw_descendants = cursor.get("descendant_offsets")
        if isinstance(raw_descendants, dict):
            for k, v in raw_descendants.items():
                if (
                    isinstance(k, str)
                    and _NATIVE_ID_RE.fullmatch(k)
                    and isinstance(v, int)
                    and not isinstance(v, bool)
                    and v >= 0
                ):
                    cleaned_descendants[k] = v

        watcher._start_index = start_idx
        watcher._turn_start_index = start_idx
        watcher._turn_transcript_offset = transcript_off
        watcher._turn_descendant_offsets = cleaned_descendants
        watcher._consumed_step_index = start_idx
        watcher._consumed_transcript_offset = transcript_off
        watcher._consumed_descendant_offsets = dict(cleaned_descendants)
        return watcher

    def check(self, prompt_result: dict[str, Any] | None) -> dict[str, Any] | None:
        stop_reason = prompt_result.get("stopReason") if isinstance(prompt_result, dict) else None
        if not isinstance(stop_reason, str):
            stop_reason = None
        if self._untrusted:
            return evaluate_turn_outcome(stop_reason, None, None, False)

        seg = ("conversations", f"{self.session_id}.db")
        after = _resolve_managed_path(self.app_data_dir, seg, "file")
        step_type: int | None = None
        payload: bytes | None = None
        reached_model = False
        if after is not None:
            after_path, after_st = after
            same_file = self._identity is None or (after_st.st_dev, after_st.st_ino) == self._identity
            if same_file:
                start_idx = self._start_index

                def _query(conn: sqlite3.Connection) -> tuple[int | None, bytes | None, bool]:
                    row = conn.execute(
                        "SELECT step_type, substr(step_payload, 1, ?) FROM steps WHERE idx > ? ORDER BY idx DESC LIMIT 1",
                        (_MAX_ERROR_PAYLOAD_BYTES, start_idx),
                    ).fetchone()
                    if not row or not isinstance(row[0], int):
                        return None, None, False
                    reached = (
                        conn.execute(
                            "SELECT 1 FROM steps WHERE idx > ? AND step_type = ? LIMIT 1",
                            (start_idx, _PLANNER_RESPONSE_STEP_TYPE),
                        ).fetchone()
                        is not None
                    )
                    raw_payload = bytes(row[1]) if isinstance(row[1], (bytes, bytearray, memoryview)) else (
                        row[1].encode("utf-8", errors="replace") if isinstance(row[1], str) else None
                    )
                    return row[0], raw_payload, reached

                res = _read_steps_readonly(after_path, _query)
                if isinstance(res, tuple):
                    step_type, payload, reached_model = res

        return evaluate_turn_outcome(stop_reason, step_type, payload, reached_model)

    def turn_model_metrics(self) -> tuple[int, int]:
        """Return `(model_calls, generation_ms)` for planner steps recorded during this turn."""
        if self._untrusted:
            return 0, 0
        seg = ("conversations", f"{self.session_id}.db")
        resolved = _resolve_managed_path(self.app_data_dir, seg, "file")
        if resolved is None:
            return 0, 0
        db_path, st = resolved
        if self._identity is not None and (st.st_dev, st.st_ino) != self._identity:
            return 0, 0
        wal_res = _resolve_managed_path(self.app_data_dir, ("conversations", f"{self.session_id}.db-wal"), "file")
        sig = (
            st.st_dev,
            st.st_ino,
            int(st.st_mtime_ns),
            int(st.st_size),
            int(wal_res[1].st_mtime_ns) if wal_res is not None else 0,
            int(wal_res[1].st_size) if wal_res is not None else 0,
        )
        if self._metrics_cache is not None and self._metrics_cache[0] == sig:
            return self._metrics_cache[1]
        start_idx = self._turn_start_index

        def _query(conn: sqlite3.Connection) -> tuple[int, int]:
            rows = conn.execute(
                "SELECT idx, substr(step_payload, 1, ?), length(step_payload) "
                "FROM steps WHERE idx > ? AND step_type = ? ORDER BY idx",
                (_PLANNER_META_PREFIX_BYTES, start_idx, _PLANNER_RESPONSE_STEP_TYPE),
            ).fetchall()
            model_calls = len(rows)
            if model_calls == 0:
                return 0, 0
            total_ms = 0
            timed_calls = 0
            for idx, prefix, full_len in rows:
                raw = (
                    bytes(prefix)
                    if isinstance(prefix, (bytes, bytearray, memoryview))
                    else (prefix.encode("utf-8", errors="replace") if isinstance(prefix, str) else b"")
                )
                dur_ms = _extract_planner_step_duration_ms(raw)
                if (
                    dur_ms is None
                    and isinstance(full_len, int)
                    and _PLANNER_META_PREFIX_BYTES < full_len <= _MAX_STEP_BYTES
                ):
                    full_row = conn.execute("SELECT step_payload FROM steps WHERE idx = ?", (idx,)).fetchone()
                    if full_row and isinstance(full_row[0], (bytes, bytearray, memoryview)):
                        dur_ms = _extract_planner_step_duration_ms(bytes(full_row[0]))
                if dur_ms is not None:
                    total_ms += dur_ms
                    timed_calls += 1
            return model_calls, total_ms if timed_calls == model_calls else 0

        res = _read_steps_readonly(db_path, _query)
        if isinstance(res, tuple):
            self._metrics_cache = (sig, res)
            return res
        return 0, 0

    def model_call_count(self) -> int:
        """Count planner/model generation steps recorded in local `steps` during this turn."""
        return self.turn_model_metrics()[0]

    def _enrich_steps_from_db(self, cid: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._untrusted or not steps or not _NATIVE_ID_RE.fullmatch(cid):
            return steps
        indices = tuple(
            sorted({
                int(s["step_index"])
                for s in steps
                if isinstance(s, dict) and isinstance(s.get("step_index"), int) and not isinstance(s.get("step_index"), bool)
            })
        )
        if not indices:
            return steps
        resolved = _resolve_managed_path(self.app_data_dir, ("conversations", f"{cid}.db"), "file")
        if resolved is None:
            return steps
        db_path, st = resolved
        if cid == self.session_id and self._identity is not None and (st.st_dev, st.st_ino) != self._identity:
            return steps
        wal_res = _resolve_managed_path(self.app_data_dir, ("conversations", f"{cid}.db-wal"), "file")
        sig = (
            st.st_dev,
            st.st_ino,
            int(st.st_mtime_ns),
            int(st.st_size),
            int(wal_res[1].st_mtime_ns) if wal_res is not None else 0,
            int(wal_res[1].st_size) if wal_res is not None else 0,
            indices,
        )
        cached = self._step_model_meta_cache.get(cid)
        if cached is not None and cached[0] == sig:
            meta_map = cached[1]
        else:
            meta_map = _read_db_step_model_map(db_path, list(indices))
            self._step_model_meta_cache[cid] = (sig, meta_map)
        if not meta_map:
            return steps
        for step in steps:
            if not isinstance(step, dict):
                continue
            sidx = step.get("step_index")
            info = meta_map.get(sidx) if isinstance(sidx, int) else None
            if not info:
                continue
            if info.get("model_enum"):
                step["model_enum"] = info["model_enum"]
            if info.get("gen_model"):
                step["gen_model"] = info["gen_model"]
            if not step.get("model"):
                step["model"] = str(info.get("gen_model") or info.get("model_enum") or "").strip()
        return steps

    def turn_step_usages(self) -> list[dict[str, Any]]:
        """Read incremental PLANNER_RESPONSE and CHECKPOINT usage steps from transcript.jsonl for this turn."""
        if self._untrusted or not _NATIVE_ID_RE.fullmatch(self.session_id):
            return []
        seg = ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl")
        resolved = _resolve_managed_path(self.app_data_dir, seg, "file")
        if resolved is None:
            return []
        path, st = resolved
        steps, cache_entry = _read_transcript_step_usages_incremental(
            path,
            st,
            self._turn_transcript_offset,
            self._transcript_cache.get(self.session_id),
        )
        self._transcript_cache[self.session_id] = cache_entry
        consumed = cache_entry.get("consumed_offset")
        if isinstance(consumed, int) and consumed > self._consumed_transcript_offset:
            self._consumed_transcript_offset = consumed
        return self._enrich_steps_from_db(self.session_id, steps)

    def turn_subagent_step_usages(self) -> list[dict[str, Any]]:
        """Read incremental usage steps from all descendant conversations spawned/used during this turn."""
        if self._untrusted or not _NATIVE_ID_RE.fullmatch(self.session_id):
            return []
        for cid in discover_descendant_conversations(self.app_data_dir, self.session_id):
            if len(self._known_descendants) >= _MAX_DESCENDANT_CONVERSATIONS:
                break
            self._known_descendants.add(cid)
        collected: list[dict[str, Any]] = []
        for cid in sorted(self._known_descendants):
            resolved = _resolve_managed_path(
                self.app_data_dir,
                ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if resolved is None:
                continue
            path, st = resolved
            raw_start = self._turn_descendant_offsets.get(cid, 0)
            start_offset = raw_start if 0 <= raw_start <= st.st_size else 0
            steps, cache_entry = _read_transcript_step_usages_incremental(
                path,
                st,
                start_offset,
                self._transcript_cache.get(cid),
            )
            self._transcript_cache[cid] = cache_entry
            consumed = cache_entry.get("consumed_offset")
            if isinstance(consumed, int) and consumed >= self._consumed_descendant_offsets.get(cid, 0):
                self._consumed_descendant_offsets[cid] = consumed
            if not steps:
                continue
            steps = self._enrich_steps_from_db(cid, steps)
            prev_model = ""
            looked_back = False
            for step in steps:
                if step["model"]:
                    prev_model = step["model"]
                else:
                    if not prev_model and not looked_back and start_offset > 0:
                        looked_back = True
                        if cid not in self._descendant_lookback_model:
                            self._descendant_lookback_model[cid] = _read_transcript_last_model(path, st, start_offset)
                        prev_model = self._descendant_lookback_model[cid]
                    if prev_model:
                        step["model"] = prev_model
                step["role"] = "subagent"
                step["conversation_id"] = cid
            collected.extend(steps)
        return collected


def _read_inbox_messages(app_data_dir: Path, conversation_id: str) -> list[dict[str, Any]] | None:
    if not _NATIVE_ID_RE.fullmatch(conversation_id):
        return None
    directory = ("brain", conversation_id, ".system_generated", "messages")
    try:
        os.lstat(app_data_dir.joinpath(*directory))
    except OSError:
        return []
    rows = _iter_managed_dir_files(
        app_data_dir,
        directory,
        suffix=".json",
        exclude_names={"read.json"},
        strict=True,
    )
    if rows is None:
        return None
    if len(rows) > _MAX_MESSAGE_FILES:
        return None
    out: list[dict[str, Any]] = []
    for _, msg_path, msg_st in rows:
        ok, data = _read_cached_managed_json(msg_path, msg_st)
        if not ok:
            return None
        if isinstance(data, dict):
            out.append(data)
    return out


def _is_wake_system_message(step: dict[str, Any]) -> bool:
    """Return True when a transcript `SYSTEM_MESSAGE` represents a real wake/reply signal."""
    if not isinstance(step, dict) or step.get("type") != "SYSTEM_MESSAGE":
        return False
    if str(step.get("source") or "").strip().upper() == "SYSTEM_SDK":
        return False
    content = step.get("content")
    if content is None:
        return True
    if not isinstance(content, str):
        return False
    if f"priority={_LOW_PRIORITY_MESSAGE}" in content or _SERVER_RESTART_STOPPED_MARKER in content:
        return False
    if f"priority={_HIGH_PRIORITY_MESSAGE}" in content:
        return True
    if "Reminder:" in content or "periodic system reminder" in content.lower():
        return False
    return bool(
        "[Message]" in content
        or "sender=" in content
        or "timer has expired" in content.lower()
        or _BG_TASK_FINISH_MSG_RE.search(content)
    )


def has_pending_reply_on_disk(app_data_dir: Path, session_id: str) -> bool:
    """Mirror `readAntigravityPendingReply`: unread high-priority inbox wake or trailing SYSTEM_MESSAGE."""
    if not _NATIVE_ID_RE.fullmatch(session_id):
        return False

    msg_dir = ("brain", session_id, ".system_generated", "messages")
    inbox = _resolve_managed_path(app_data_dir, msg_dir, "directory")
    if inbox is not None:
        inbox_path, _ = inbox
        try:
            entries = os.listdir(inbox_path)
        except OSError:
            entries = []
        msg_names = [e for e in entries if e.endswith(".json") and e != "read.json"]
        if 0 < len(msg_names) <= _MAX_MESSAGE_FILES:
            read_receipts: dict[str, bool] = {}
            if "read.json" in entries:
                rf = _resolve_managed_path(app_data_dir, (*msg_dir, "read.json"), "file")
                if rf is not None and rf[1].st_size <= _MAX_STEP_BYTES:
                    try:
                        parsed_rcpts = json.loads(rf[0].read_text(encoding="utf-8"))
                        if isinstance(parsed_rcpts, dict):
                            read_receipts = {str(k): bool(v) for k, v in parsed_rcpts.items()}
                    except (OSError, UnicodeDecodeError, ValueError):
                        read_receipts = {}
            for name in msg_names:
                file_id = name[:-5]
                if read_receipts.get(file_id) is True:
                    continue
                mf = _resolve_managed_path(app_data_dir, (*msg_dir, name), "file")
                if mf is None or mf[1].st_size > _MAX_STEP_BYTES:
                    continue
                try:
                    msg = json.loads(mf[0].read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                if isinstance(mid, str) and read_receipts.get(mid) is True:
                    continue
                if msg.get("priority") == _HIGH_PRIORITY_MESSAGE:
                    return True

    transcript = _resolve_managed_path(
        app_data_dir,
        ("brain", session_id, ".system_generated", "logs", "transcript.jsonl"),
        "file",
    )
    if transcript is None or transcript[1].st_size == 0:
        return False
    t_path, t_st = transcript
    try:
        with open(t_path, "rb") as fp:
            for byte_cap in (_PENDING_REPLY_TAIL_BYTES, _TRANSCRIPT_BYTE_CAP):
                start = max(0, t_st.st_size - byte_cap)
                fp.seek(start)
                raw = fp.read(t_st.st_size - start).rstrip(b"\r\n")
                if not raw:
                    if start == 0:
                        return False
                    continue
                nl = raw.rfind(b"\n")
                if nl == -1 and start > 0:
                    continue
                line = raw[nl + 1 :].decode("utf-8", errors="replace")
                try:
                    step = json.loads(line)
                except ValueError:
                    return False
                return _is_wake_system_message(step)
    except OSError:
        return False
    return False


def _iter_live_subagent_records(
    app_data_dir: Path,
    root_session_id: str,
    killed_set: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, dict[str, Any]]]:
    """Load non-terminal subagent metadata records for `root_session_id`."""
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    sub_dir = ("brain", root_session_id, ".system_generated", "subagents")
    # Fast single-syscall short-circuit when this session has never spawned subagents.
    try:
        os.lstat(app_data_dir.joinpath(*sub_dir))
    except OSError:
        return []
    rows = _iter_managed_dir_files(app_data_dir, sub_dir, suffix=".json")
    if not rows:
        return []
    matched = [
        (name[:-5], path, st)
        for name, path, st in rows
        if _NATIVE_ID_RE.fullmatch(name[:-5])
    ]
    if not matched or len(matched) > _MAX_DETACHED_CHILDREN:
        return []
    records: list[tuple[str, dict[str, Any]]] = []
    for child_id, sub_path, sub_st in matched:
        if child_id in killed_set:
            continue
        ok, record = _read_cached_managed_json(sub_path, sub_st)
        if not ok or not isinstance(record, dict):
            continue
        rec_cid = record.get("conversationId")
        if rec_cid is not None and rec_cid != child_id:
            continue
        state = record.get("state")
        if state is not None and state not in ("", "SUBAGENT_STATE_ALIVE", "SUBAGENT_STATE_RUNNING"):
            continue
        records.append((child_id, record))
    return records


def read_detached_children_at_work(
    app_data_dir: Path,
    root_session_id: str,
    tool_call_ids: set[str] | list[str] | tuple[str, ...],
    *,
    extra_reported_senders: set[str] | frozenset[str] | None = None,
    killed_subagents: set[str] | frozenset[str] | None = None,
    stop_before_step: int | None = None,
) -> list[str]:
    """Mirror `readAntigravityChildrenAtWork`: return subagent call IDs with live unreported children."""
    if not tool_call_ids or not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    target_ids = set(tool_call_ids)
    killed_set = set(killed_subagents) if killed_subagents else set()
    live_records = _iter_live_subagent_records(app_data_dir, root_session_id, killed_set)
    if not live_records:
        return []
    parent_inbox = _read_inbox_messages(app_data_dir, root_session_id)
    if parent_inbox is None:
        return []
    reported_senders = {str(m.get("sender")) for m in parent_inbox if isinstance(m.get("sender"), str)}
    for m in parent_inbox:
        m_text = str(m.get("content") or m.get("message") or "")
        for idle_cid in _extract_idle_without_report_subagents(m_text, root_session_id):
            reported_senders.add(idle_cid)
    if extra_reported_senders:
        reported_senders.update(extra_reported_senders)
    at_work: list[str] = []
    for child_id, record in live_records:
        if child_id in reported_senders:
            continue
        if stop_before_step is not None:
            spawn_step = record.get("spawnStepIndex")
            if not (isinstance(spawn_step, int) and not isinstance(spawn_step, bool) and spawn_step > stop_before_step):
                continue
        child_inbox = _read_inbox_messages(app_data_dir, child_id)
        if not child_inbox:
            continue
        for msg in child_inbox:
            if msg.get("sender") != root_session_id:
                continue
            tool_meta = (msg.get("sourceMetadata") or {}).get("tool") if isinstance(msg.get("sourceMetadata"), dict) else None
            if not isinstance(tool_meta, dict):
                continue
            meta_cid = tool_meta.get("conversationId")
            if meta_cid is not None and meta_cid != root_session_id:
                continue
            call = tool_meta.get("toolCall")
            if isinstance(call, dict) and call.get("name") in ("invoke_subagent", "start_subagent", "run_workflow", "swarm"):
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id in target_ids:
                    at_work.append(call_id)
    return at_work


def read_awakened_subagents_at_work(
    app_data_dir: Path,
    root_session_id: str,
    *,
    send_tool_call_ids: set[str] | list[str] | tuple[str, ...] = (),
    send_recipients: set[str] | frozenset[str] = frozenset(),
    disk_awakened: set[str] | frozenset[str] = frozenset(),
    turn_reported_senders: set[str] | frozenset[str] = frozenset(),
    killed_subagents: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """Return live subagent conversationIds currently awakened by `send_message` and awaiting reply."""
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return []
    if not (send_tool_call_ids or send_recipients or disk_awakened):
        return []
    killed_set = set(killed_subagents) if killed_subagents else set()
    live_records = _iter_live_subagent_records(app_data_dir, root_session_id, killed_set)
    if not live_records:
        return []
    send_tid_set = set(send_tool_call_ids)
    reported_set = set(turn_reported_senders)
    disk_set = set(disk_awakened)
    acp_recip_set = set(send_recipients)
    working: list[str] = []
    for child_id, _ in live_records:
        if child_id in disk_set:
            working.append(child_id)
            continue
        if child_id in reported_set:
            continue
        if child_id in acp_recip_set:
            working.append(child_id)
            continue
        if not send_tid_set:
            continue
        child_inbox = _read_inbox_messages(app_data_dir, child_id)
        if not child_inbox:
            continue
        for msg in child_inbox:
            if msg.get("sender") != root_session_id:
                continue
            tool_meta = (msg.get("sourceMetadata") or {}).get("tool") if isinstance(msg.get("sourceMetadata"), dict) else None
            if not isinstance(tool_meta, dict):
                continue
            meta_cid = tool_meta.get("conversationId")
            if meta_cid is not None and meta_cid != root_session_id:
                continue
            call = tool_meta.get("toolCall")
            if isinstance(call, dict) and call.get("name") == "send_message":
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id in send_tid_set:
                    working.append(child_id)
                    break
    return working


def _apply_subagent_transcript_step(
    obj: dict[str, Any],
    root_session_id: str,
    *,
    reported: set[str],
    turn_reported: set[str] | None,
    awakened: set[str],
    revived: set[str] | None = None,
    killed: set[str],
    stop_step: int | None,
) -> tuple[int | None, bool]:
    """Update subagent tracking sets from one parsed transcript step.

    Returns `(updated_stop_step, is_server_restart_marker)`.
    """
    step_type = obj.get("type")
    raw_step = obj.get("step_index")
    step_idx = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
    content = obj.get("content") or ""
    if step_type == "SYSTEM_MESSAGE" and isinstance(content, str):
        if _SERVER_RESTART_STOPPED_MARKER in content:
            awakened.clear()
            if revived is not None:
                revived.clear()
            next_stop = step_idx if step_idx is not None else (stop_step if stop_step is not None else 0)
            return next_stop, True
        matches = list(_SUBAGENT_SENDER_RE.finditer(content))
        for idx_m, m in enumerate(matches):
            sender = m.group(1)
            seg_start = m.start()
            seg_end = matches[idx_m + 1].start() if (idx_m + 1) < len(matches) else len(content)
            segment = content[seg_start:seg_end]
            if (
                sender != root_session_id
                and sender != "system"
                and _NATIVE_ID_RE.fullmatch(sender)
                and f"{sender}/task-" not in segment
            ):
                reported.add(sender)
                if turn_reported is not None:
                    turn_reported.add(sender)
                awakened.discard(sender)
        for idle_cid in _extract_idle_without_report_subagents(content, root_session_id):
            reported.add(idle_cid)
            if turn_reported is not None:
                turn_reported.add(idle_cid)
            awakened.discard(idle_cid)
        return stop_step, False
    if step_type == "PLANNER_RESPONSE":
        for call in obj.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "").strip().lower()
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            if name == "manage_subagents":
                action = str(_unquote_transcript_arg(args.get("Action") or args.get("action") or "") or "").strip().lower()
                if action == "kill_all":
                    awakened.clear()
                    if revived is not None:
                        revived.clear()
                    stop_step = step_idx if step_idx is not None else (stop_step if stop_step is not None else 0)
                elif action == "kill":
                    raw_cids = _unquote_transcript_arg(args.get("ConversationIds") or args.get("conversationIds"))
                    if isinstance(raw_cids, list):
                        for item in raw_cids:
                            cid_str = str(item or "").strip()
                            if cid_str and _NATIVE_ID_RE.fullmatch(cid_str):
                                killed.add(cid_str)
                                awakened.discard(cid_str)
                                if revived is not None:
                                    revived.discard(cid_str)
            elif name == "send_message":
                recip = str(_unquote_transcript_arg(args.get("Recipient") or args.get("recipient") or "") or "").strip()
                if recip and _NATIVE_ID_RE.fullmatch(recip) and recip != root_session_id:
                    awakened.add(recip)
                    if revived is not None:
                        revived.add(recip)
                    reported.discard(recip)
                    if turn_reported is not None:
                        turn_reported.discard(recip)
    return stop_step, False


_WAITING_USER_STEP_STATUSES = frozenset({
    "WAITING",
    "WAITING_FOR_USER",
    "CORTEX_STEP_STATUS_WAITING",
    "PENDING_APPROVAL",
})
_WAITING_USER_STEP_STATUS_INT = 6


@dataclass(frozen=True)
class SubagentDiskItem:
    conversation_id: str
    role: str = ""
    type_name: str = ""
    state: Literal["working", "standby", "blocked"] = "standby"
    blocked_reason: str | None = None
    last_activity_at: float | None = None
    depth: int = 1
    parent_conversation_id: str | None = None
    latest_activity: str | None = None

    def label(self) -> str:
        return self.role or self.type_name or self.conversation_id[:8]


@dataclass(frozen=True)
class SubagentDiskSummary:
    state: Literal["none", "working", "standby", "blocked"] = "none"
    items: tuple[SubagentDiskItem, ...] = ()

    @property
    def has_live(self) -> bool:
        return bool(self.items)

    @property
    def has_busy(self) -> bool:
        return self.state in ("working", "blocked")

    @property
    def working_count(self) -> int:
        return sum(1 for item in self.items if item.state == "working")

    @property
    def standby_count(self) -> int:
        return sum(1 for item in self.items if item.state == "standby")

    @property
    def blocked_count(self) -> int:
        return sum(1 for item in self.items if item.state == "blocked")


def _extract_subagent_descriptor(record: dict[str, Any]) -> tuple[str, str]:
    desc = record.get("subagentDescriptor")
    if isinstance(desc, dict):
        role = str(desc.get("role") or "").strip()
        type_name = str(desc.get("typeName") or desc.get("type_name") or "").strip()
        if role or type_name:
            return role, type_name
    role = str(record.get("role") or "").strip()
    type_name = str(record.get("typeName") or record.get("type_name") or "").strip()
    return role, type_name


def _read_tail_transcript_step(app_data_dir: Path, session_id: str) -> tuple[dict[str, Any] | None, float | None]:
    t_res = _resolve_managed_path(
        app_data_dir,
        ("brain", session_id, ".system_generated", "logs", "transcript.jsonl"),
        "file",
    )
    if t_res is None:
        return None, None
    t_path, t_st = t_res
    mtime = float(t_st.st_mtime)
    if t_st.st_size <= 0:
        return None, mtime
    try:
        with t_path.open("rb") as fh:
            for byte_cap in (_PENDING_REPLY_TAIL_BYTES, _TRANSCRIPT_BYTE_CAP):
                start = max(0, int(t_st.st_size) - byte_cap)
                fh.seek(start)
                raw = fh.read(int(t_st.st_size) - start).rstrip(b"\r\n")
                if not raw:
                    if start == 0:
                        return None, mtime
                    continue
                nl = raw.rfind(b"\n")
                if nl == -1 and start > 0:
                    continue
                line = raw[nl + 1 :].decode("utf-8", errors="replace").strip()
                if not line:
                    return None, mtime
                try:
                    parsed = json.loads(line)
                except ValueError:
                    return None, mtime
                return (parsed if isinstance(parsed, dict) else None), mtime
    except OSError:
        return None, mtime
    return None, mtime


def _max_activity_mtime(current: float | None, candidate: float | None) -> float | None:
    if candidate is None:
        return current
    return candidate if current is None or candidate > current else current


def _collect_child_activity_mtime(
    app_data_dir: Path,
    child_id: str,
    last_activity_at: float | None,
    *,
    db_stat: os.stat_result | None = None,
) -> float | None:
    if db_stat is not None:
        last_activity_at = _max_activity_mtime(last_activity_at, float(db_stat.st_mtime))
    else:
        db_res = _resolve_managed_path(app_data_dir, ("conversations", f"{child_id}.db"), "file")
        if db_res is not None:
            last_activity_at = _max_activity_mtime(last_activity_at, float(db_res[1].st_mtime))
    wal_res = _resolve_managed_path(app_data_dir, ("conversations", f"{child_id}.db-wal"), "file")
    if wal_res is not None:
        last_activity_at = _max_activity_mtime(last_activity_at, float(wal_res[1].st_mtime))
    for segs, suffix, excl in (
        (("brain", child_id, ".system_generated", "tasks"), ".log", frozenset()),
        (("brain", child_id, ".system_generated", "messages"), ".json", frozenset({"read.json"})),
    ):
        rows = _iter_managed_dir_files(
            app_data_dir,
            segs,
            suffix=suffix,
            exclude_names=excl,
            sort=True,
            sort_by="mtime_desc",
            limit=_MAX_MESSAGE_FILES,
        )
        if rows:
            last_activity_at = _max_activity_mtime(last_activity_at, float(rows[0][2].st_mtime))
    return last_activity_at


def _inspect_child_waiting_for_user(
    app_data_dir: Path,
    child_id: str,
    *,
    check_blocked: bool = True,
    tail_step_hint: tuple[dict[str, Any] | None, float | None] | None = None,
) -> tuple[str | None, float | None]:
    """Check whether a child subagent is stalled in `WAITING_FOR_USER` on disk."""
    if tail_step_hint is not None:
        last_step, last_activity_at = tail_step_hint
    else:
        last_step, last_activity_at = _read_tail_transcript_step(app_data_dir, child_id)
    if not check_blocked:
        return None, _collect_child_activity_mtime(app_data_dir, child_id, last_activity_at)

    if isinstance(last_step, dict):
        raw_status = str(last_step.get("status") or "").strip().upper()
        if raw_status in _WAITING_USER_STEP_STATUSES:
            step_type = str(last_step.get("type") or "").strip()
            detail = f"等待用户审批或输入（{step_type}）" if step_type else "等待用户审批或输入"
            return detail, _collect_child_activity_mtime(app_data_dir, child_id, last_activity_at)

    db_res = _resolve_managed_path(app_data_dir, ("conversations", f"{child_id}.db"), "file")
    last_activity_at = _collect_child_activity_mtime(
        app_data_dir,
        child_id,
        last_activity_at,
        db_stat=db_res[1] if db_res is not None else None,
    )
    if db_res is not None:
        db_path, _ = db_res

        def _query_latest_status(conn: sqlite3.Connection) -> Any:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(steps)").fetchall()
                if len(row) > 1
            }
            if "status" not in cols:
                return None
            row = conn.execute("SELECT status FROM steps ORDER BY idx DESC LIMIT 1").fetchone()
            return row[0] if row else None

        latest_status = _read_steps_readonly(db_path, _query_latest_status)
        if latest_status == _WAITING_USER_STEP_STATUS_INT or (
            isinstance(latest_status, str) and latest_status.strip().upper() in _WAITING_USER_STEP_STATUSES
        ):
            return "等待用户审批或输入", last_activity_at
    return None, last_activity_at


def summarize_session_subagents_on_disk(
    app_data_dir: Path,
    root_session_id: str,
    *,
    extra_reported_senders: set[str] | frozenset[str] | None = None,
    extra_awakened_subagents: set[str] | frozenset[str] | None = None,
    killed_subagents: set[str] | frozenset[str] | None = None,
    stop_before_step: int | None = None,
) -> SubagentDiskSummary:
    """Inspect live subagents for `root_session_id`, classifying working, standby, and blocked states."""
    if not _NATIVE_ID_RE.fullmatch(root_session_id):
        return SubagentDiskSummary()
    live_records = _iter_live_subagent_records(app_data_dir, root_session_id)
    if not live_records:
        return SubagentDiskSummary()

    stop_step: int | None = stop_before_step
    killed_cids: set[str] = set(killed_subagents) if killed_subagents else set()
    reported_senders: set[str] = set()
    awakened_cids: set[str] = set()
    revived_cids: set[str] = set()
    parent_inbox = _read_inbox_messages(app_data_dir, root_session_id) or []
    for msg in parent_inbox:
        sender = msg.get("sender")
        if isinstance(sender, str) and sender:
            reported_senders.add(sender)
        m_text = str(msg.get("content") or msg.get("message") or "")
        for idle_cid in _extract_idle_without_report_subagents(m_text, root_session_id):
            reported_senders.add(idle_cid)

    t_res = _resolve_managed_path(
        app_data_dir,
        ("brain", root_session_id, ".system_generated", "logs", "transcript.jsonl"),
        "file",
    )
    transcript_mtime_ns = 0
    if t_res is not None and t_res[1].st_size > 0:
        t_path, t_st = t_res
        transcript_mtime_ns, scanned_stop, scanned_reported, scanned_awakened, scanned_revived, scanned_killed = (
            _scan_transcript_subagent_state(t_path, t_st, root_session_id)
        )
        if scanned_stop is not None and (stop_step is None or scanned_stop > stop_step):
            stop_step = scanned_stop
        reported_senders.update(scanned_reported)
        awakened_cids.update(scanned_awakened)
        revived_cids.update(scanned_revived)
        killed_cids.update(scanned_killed)

    if awakened_cids and transcript_mtime_ns > 0:
        msg_dir = ("brain", root_session_id, ".system_generated", "messages")
        msg_rows = _iter_managed_dir_files(
            app_data_dir,
            msg_dir,
            suffix=".json",
            exclude_names={"read.json"},
            sort=True,
            sort_by="mtime_desc",
            limit=_MAX_MESSAGE_FILES,
        )
        for _, m_path, m_st in msg_rows or ():
            if m_st.st_size > _MAX_STEP_BYTES:
                continue
            m_mtime = _stat_sig(m_st)[1]
            if m_mtime <= transcript_mtime_ns:
                continue
            ok, m_data = _read_cached_managed_json(m_path, m_st)
            if not ok or not isinstance(m_data, dict):
                continue
            sender = m_data.get("sender")
            if isinstance(sender, str) and sender in awakened_cids:
                awakened_cids.discard(sender)
                reported_senders.add(sender)
            m_text = str(m_data.get("content") or m_data.get("message") or "")
            for idle_cid in _extract_idle_without_report_subagents(m_text, root_session_id):
                if idle_cid in awakened_cids:
                    awakened_cids.discard(idle_cid)
                    reported_senders.add(idle_cid)

    if extra_reported_senders:
        reported_senders.update(extra_reported_senders)
        awakened_cids.difference_update(extra_reported_senders)
    if extra_awakened_subagents:
        for cid in extra_awakened_subagents:
            if cid not in killed_cids:
                awakened_cids.add(cid)
                revived_cids.add(cid)

    items: list[SubagentDiskItem] = []
    for child_id, record in live_records:
        if child_id in killed_cids:
            continue
        alive_after_stop = True
        if stop_step is not None and child_id not in revived_cids:
            spawn_step = record.get("spawnStepIndex")
            alive_after_stop = isinstance(spawn_step, int) and not isinstance(spawn_step, bool) and spawn_step > stop_step
        if not alive_after_stop:
            continue
        role, type_name = _extract_subagent_descriptor(record)
        is_busy = child_id in awakened_cids or child_id not in reported_senders
        blocked_reason, last_activity_at = _inspect_child_waiting_for_user(
            app_data_dir,
            child_id,
            check_blocked=is_busy,
        )
        if is_busy and blocked_reason:
            item_state: Literal["working", "standby", "blocked"] = "blocked"
        elif is_busy:
            item_state = "working"
        else:
            item_state = "standby"
        items.append(
            SubagentDiskItem(
                conversation_id=child_id,
                role=role,
                type_name=type_name,
                state=item_state,
                blocked_reason=blocked_reason,
                last_activity_at=last_activity_at,
            )
        )

    if not items:
        return SubagentDiskSummary()
    order = {"blocked": 0, "working": 1, "standby": 2}
    items.sort(key=lambda it: (order.get(it.state, 9), it.conversation_id))
    if any(it.state == "blocked" for it in items):
        overall: Literal["none", "working", "standby", "blocked"] = "blocked"
    elif any(it.state == "working" for it in items):
        overall = "working"
    else:
        overall = "standby"
    return SubagentDiskSummary(state=overall, items=tuple(items))


def inspect_session_subagents_on_disk(
    app_data_dir: Path,
    root_session_id: str,
) -> tuple[bool, bool]:
    """Return `(has_live_subagents, has_busy_subagents)` for idle reaper safety checks."""
    summary = summarize_session_subagents_on_disk(app_data_dir, root_session_id)
    return (summary.has_live, summary.has_busy)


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
_SUBAGENT_SENDER_RE = re.compile(r"\bsender=([A-Za-z0-9_-]+)(?=\s|$)")
_SUBAGENT_IDLE_WITHOUT_REPORT_RE = re.compile(
    r"\bSubagent\s+([A-Za-z0-9_-]+)\s+went\s+idle\s+without\s+reporting\b"
)
_SERVER_RESTART_STOPPED_MARKER = "All your subagents and background tasks have been stopped"


def _is_bg_task_still_running_content(text: str) -> bool:
    """Return True when a task message body is a non-terminal 'still running' heartbeat."""
    return bool(text and _BG_TASK_STILL_RUNNING_PREFIX_RE.search(text))


def _parse_system_message_entries(content: str) -> list[tuple[str | None, bool, str]]:
    """Split a transcript `SYSTEM_MESSAGE` into `(sender, is_high_priority, body)` entries."""
    if not content:
        return []
    inner = content
    start_tag = inner.find("<SYSTEM_MESSAGE>")
    if start_tag >= 0:
        inner = inner[start_tag + len("<SYSTEM_MESSAGE>") :]
        end_tag = inner.rfind("</SYSTEM_MESSAGE>")
        if end_tag >= 0:
            inner = inner[:end_tag]
    inner = inner.strip()
    if not inner:
        return []
    parts = [p.strip() for p in _SYS_MSG_SPLIT_RE.split(inner) if p.strip()]
    if not parts:
        parts = [inner]
    entries: list[tuple[str | None, bool, str]] = []
    for seg in parts:
        # Restrict header parsing to the prefix before `content=` so quoted logs inside body cannot spoof sender/priority.
        content_match = _SYS_MSG_CONTENT_RE.search(seg)
        header = seg[: content_match.start()] if content_match else seg
        body = content_match.group(1).strip() if content_match else seg
        sender_match = _SYS_MSG_SENDER_ANY_RE.search(header)
        sender = sender_match.group(1).strip() if sender_match else None
        is_high = _HIGH_PRIORITY_MESSAGE in header
        entries.append((sender, is_high, body))
    return entries


def _extract_idle_without_report_subagents(text: str, root_session_id: str) -> list[str]:
    if not text or "went idle without reporting" not in text:
        return []
    out: list[str] = []
    for m in _SUBAGENT_IDLE_WITHOUT_REPORT_RE.finditer(text):
        cid = m.group(1)
        if cid != root_session_id and cid != "system" and _NATIVE_ID_RE.fullmatch(cid):
            out.append(cid)
    return out
_MAX_DISK_TASKS_FILES = 256
_MAX_TRACKED_DESCENDANTS = 64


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


@dataclass(frozen=True)
class DiskActivitySnapshot:
    progressed: bool
    has_running_tasks: bool
    wait_remaining_seconds: float | None = None
    running_task_count: int = 0
    wait_duration_seconds: float | None = None
    terminal_reply_observed: bool = False
    root_transcript_progressed: bool = False
    timer_clear_seq: int = 0
    reported_subagents: frozenset[str] = frozenset()
    killed_subagents: frozenset[str] = frozenset()
    subagent_stop_step: int | None = None
    awakened_subagents: frozenset[str] = frozenset()
    turn_reported_subagents: frozenset[str] = frozenset()
    has_running_command_tasks: bool = False


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class DiskTaskActivityTracker:
    """Tracks Agy `.system_generated` task logs, timers, messages, and subagent progress."""

    def __init__(self, app_data_dir: Path, session_id: str, *, wall_clock: Any = None) -> None:
        self.app_data_dir = app_data_dir
        self.session_id = session_id
        self._wall_clock = wall_clock or time.time
        self._valid_session = bool(_NATIVE_ID_RE.fullmatch(session_id))
        self._baseline_ready = False
        self._file_sigs: dict[str, tuple[int, int]] = {}
        self._transcript_offset = 0
        self._partial_line = b""
        self._tasks: dict[str, dict[str, Any]] = {}
        self._descendants: list[str] = []
        self._last_descendant_scan = -1e9
        self._terminal_reply_observed = False
        self._last_terminal_reply_step: int | None = None
        self._last_terminal_reply_text: str | None = None
        self._last_terminal_reply_truncated = False
        self._saw_system_wake = False
        self._terminal_reply_after_wake = False
        self._timer_clear_seq = 0
        self._daemon_task_ids: set[str] = set()
        self._finished_task_ids: set[str] = set()
        self._task_terminal_ts: dict[str, float] = {}
        self._pending_daemon_commands: list[tuple[str, str]] = []
        self._pending_schedules: list[dict[str, Any]] = []
        self._wire_timer_hints: dict[str, dict[str, Any]] = {}
        self._prompt_settled: bool = False
        self._reported_subagents: set[str] = set()
        self._turn_reported_subagents: set[str] = set()
        self._awakened_subagents: set[str] = set()
        self._killed_subagents: set[str] = set()
        self._subagent_stop_step: int | None = None
        self._last_root_transcript_sig: tuple[int, int] | None = None

    def reset_terminal_reply(self) -> None:
        self._terminal_reply_observed = False
        self._last_terminal_reply_step = None
        self._last_terminal_reply_text = None
        self._last_terminal_reply_truncated = False
        self._saw_system_wake = False
        self._terminal_reply_after_wake = False

    @property
    def saw_system_wake(self) -> bool:
        return self._saw_system_wake

    @property
    def terminal_reply_after_wake(self) -> bool:
        return self._terminal_reply_after_wake

    def read_terminal_reply(self) -> str | None:
        """Return the latest terminal PLANNER_RESPONSE content observed this turn, upgrading from transcript_full.jsonl if truncated."""
        if not self._terminal_reply_observed or self._last_terminal_reply_text is None:
            return None
        if not self._last_terminal_reply_truncated or not self._valid_session:
            return self._last_terminal_reply_text
        full_res = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript_full.jsonl"),
            "file",
        )
        if full_res is None:
            return self._last_terminal_reply_text
        full_path, full_st = full_res
        full_size = int(full_st.st_size)
        if full_size <= 0:
            return self._last_terminal_reply_text
        tail_cap = max(_TRANSCRIPT_BYTE_CAP, 2 * 1024 * 1024)
        try:
            with full_path.open("rb") as fh:
                if full_size > tail_cap:
                    fh.seek(full_size - tail_cap)
                    # Discard the first partial line when seeking mid-file.
                    fh.readline()
                raw_tail = fh.read()
        except OSError:
            return self._last_terminal_reply_text
        target_step = self._last_terminal_reply_step
        fallback_match: str | None = None
        for raw_line in reversed(raw_tail.splitlines()):
            line_text = raw_line.decode("utf-8", errors="replace").strip()
            if not line_text:
                continue
            try:
                obj = json.loads(line_text)
            except ValueError:
                continue
            if not isinstance(obj, dict) or str(obj.get("type") or "") != "PLANNER_RESPONSE":
                continue
            status = str(obj.get("status") or "").upper()
            raw_tc = obj.get("tool_calls")
            has_tc = isinstance(raw_tc, list) and len(raw_tc) > 0
            if status != "DONE" or has_tc:
                continue
            full_content = str(obj.get("content") or "")
            obj_step = obj.get("step_index")
            if target_step is not None and isinstance(obj_step, int) and not isinstance(obj_step, bool):
                if obj_step == target_step:
                    return full_content
                continue
            if fallback_match is None:
                fallback_match = full_content
                if target_step is None:
                    return fallback_match
        return fallback_match if fallback_match is not None else self._last_terminal_reply_text

    def prepare(self) -> None:
        self._baseline_ready = False
        self._file_sigs.clear()
        self._tasks.clear()
        self._partial_line = b""
        self._transcript_offset = 0
        self._descendants = []
        self._last_descendant_scan = -1e9
        self._terminal_reply_observed = False
        self._last_terminal_reply_step = None
        self._last_terminal_reply_text = None
        self._last_terminal_reply_truncated = False
        self._saw_system_wake = False
        self._terminal_reply_after_wake = False
        self._timer_clear_seq = 0
        self._daemon_task_ids.clear()
        self._finished_task_ids.clear()
        self._task_terminal_ts.clear()
        self._pending_daemon_commands.clear()
        self._pending_schedules.clear()
        self._wire_timer_hints.clear()
        self._prompt_settled = False
        self._reported_subagents.clear()
        self._turn_reported_subagents.clear()
        self._awakened_subagents.clear()
        self._killed_subagents.clear()
        self._subagent_stop_step = None
        self._last_root_transcript_sig = None
        if not self._valid_session:
            return
        t_res = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
            "file",
        )
        if t_res is not None:
            self._transcript_offset = int(t_res[1].st_size)
        self.poll()

    def _collect_dir_sigs(
        self,
        segs: tuple[str, ...],
        suffix: str,
        out: dict[str, tuple[int, int]],
        *,
        exclude_names: set[str] | frozenset[str] = frozenset(),
        priority_names: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        rows = _iter_managed_dir_files(
            self.app_data_dir,
            segs,
            suffix=suffix,
            exclude_names=exclude_names,
            sort=True,
            sort_by="mtime_desc",
            priority_names=priority_names,
            limit=_MAX_DISK_TASKS_FILES,
        )
        if not rows:
            return
        prefix = "/".join(segs)
        for name, _, st in rows:
            out[f"{prefix}/{name}"] = _stat_sig(st)

    def mark_prompt_settled(self) -> None:
        self._prompt_settled = True

    def mark_prompt_unsettled(self) -> None:
        self._prompt_settled = False

    def _pop_task(self, task_id: str, *, terminal_ts: float | None = None) -> None:
        info = self._tasks.pop(task_id, None)
        self._wire_timer_hints.pop(task_id, None)
        self._finished_task_ids.add(task_id)
        ts = float(self._wall_clock()) if terminal_ts is None else float(terminal_ts)
        prev = self._task_terminal_ts.get(task_id)
        if prev is None or ts > prev:
            self._task_terminal_ts[task_id] = ts
        if info is not None and info.get("kind") == "timer":
            self._timer_clear_seq += 1

    def _ensure_command_task_running(self, task_id: str, event_ts: float) -> bool:
        """Keep or restore a live background command task when a non-terminal heartbeat/status arrives."""
        if not task_id or task_id in self._daemon_task_ids:
            return False
        if task_id in self._finished_task_ids:
            term_ts = self._task_terminal_ts.get(task_id)
            if term_ts is not None and event_ts <= term_ts:
                return False
            self._finished_task_ids.discard(task_id)
        if task_id not in self._tasks:
            self._tasks[task_id] = {"kind": "command", "created_ts": float(event_ts)}
            return True
        return False

    def _pop_tasks_from_text(self, text: str, *, terminal_ts: float | None = None) -> bool:
        if not text:
            return False
        popped = False
        for pat in (_BG_TASK_FINISH_MSG_RE, _BG_TASK_DONE_TEXT_RE):
            for m in pat.finditer(text):
                if m.group(1) == self.session_id:
                    self._pop_task(m.group(2), terminal_ts=terminal_ts)
                    popped = True
        return popped

    def _process_inbox_message(
        self,
        sender: str | None,
        msg_content: str,
        *,
        is_high_priority: bool,
        msg_ts: float,
    ) -> bool:
        """Apply task/timer lifecycle updates for a single inbox or transcript message.

        Returns True when this message is a non-heartbeat high-priority or timer-expired signal.
        """
        is_still_running = _is_bg_task_still_running_content(msg_content)
        if isinstance(sender, str) and "/" in sender:
            s_sid, _, s_tid = sender.partition("/")
            if s_sid == self.session_id and _BG_TASK_ID_ONLY_RE.fullmatch(s_tid):
                if is_still_running:
                    self._ensure_command_task_running(s_tid, msg_ts)
                else:
                    self._pop_task(s_tid, terminal_ts=msg_ts)
        if not is_still_running and msg_content:
            self._pop_tasks_from_text(msg_content, terminal_ts=msg_ts)

        is_expired = "timer has expired" in msg_content.lower()
        if is_still_running:
            # Progress heartbeats carry MESSAGE_PRIORITY_HIGH in agy, but must only cancel timers
            # whose TimerCondition explicitly matches this sender (or "any"), never "never" timers.
            if isinstance(sender, str) and sender and sender != self.session_id:
                self._clear_timers_for_sender(sender, msg_ts, is_high_priority=False)
            return False

        is_high_or_expired = bool(is_high_priority or is_expired)
        if isinstance(sender, str) and sender and sender != self.session_id:
            self._clear_timers_for_sender(sender, msg_ts, is_high_priority=is_high_or_expired)
        elif is_high_or_expired:
            cleared = False
            for tid, info in list(self._tasks.items()):
                if info.get("kind") == "timer" and float(info.get("created_ts", 0.0)) <= msg_ts:
                    self._tasks.pop(tid, None)
                    self._finished_task_ids.add(tid)
                    self._task_terminal_ts[tid] = msg_ts
                    cleared = True
            if cleared:
                self._timer_clear_seq += 1
        return is_high_or_expired

    def _clear_all_tasks(
        self,
        *,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
        terminal_ts: float | None = None,
    ) -> bool:
        cleared_any = False
        cleared_timer = False
        ts = float(self._wall_clock()) if terminal_ts is None else float(terminal_ts)
        for tid, info in list(self._tasks.items()):
            if tid in exclude_ids:
                continue
            self._tasks.pop(tid, None)
            self._wire_timer_hints.pop(tid, None)
            self._finished_task_ids.add(tid)
            prev = self._task_terminal_ts.get(tid)
            if prev is None or ts > prev:
                self._task_terminal_ts[tid] = ts
            cleared_any = True
            if info.get("kind") == "timer":
                cleared_timer = True
        for tid in list(self._wire_timer_hints):
            if tid not in exclude_ids:
                self._wire_timer_hints.pop(tid, None)
                self._finished_task_ids.add(tid)
                prev = self._task_terminal_ts.get(tid)
                if prev is None or ts > prev:
                    self._task_terminal_ts[tid] = ts
        if cleared_timer:
            self._timer_clear_seq += 1
        return cleared_any

    def _clear_all_timers(self) -> None:
        cleared = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") == "timer":
                self._tasks.pop(tid, None)
                self._finished_task_ids.add(tid)
                cleared = True
        if cleared:
            self._timer_clear_seq += 1

    def _clear_timers_for_sender(self, sender: str, msg_ts: float, *, is_high_priority: bool = False) -> bool:
        sender_low = sender.strip().lower()
        cleared = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") != "timer":
                continue
            created = float(info.get("created_ts", 0.0))
            if created > msg_ts:
                continue
            cond = str(info.get("timer_condition") or "").strip().lower()
            matched_cond = bool(
                sender_low
                and sender_low != "system"
                and (cond == "any" or (cond and cond != "never" and cond == sender_low))
            )
            if is_high_priority or matched_cond:
                self._tasks.pop(tid, None)
                self._finished_task_ids.add(tid)
                cleared = True
        if cleared:
            self._timer_clear_seq += 1
        return cleared

    def clear_timers_after_prompt_wake(self, *, only_cancel_on_wake: bool = True) -> bool:
        cleared = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") != "timer":
                continue
            if not info.get("armed_in_prompt", True):
                continue
            if only_cancel_on_wake and not info.get("cancel_on_wake", False):
                continue
            self._tasks.pop(tid, None)
            self._finished_task_ids.add(tid)
            cleared = True
        if cleared:
            self._timer_clear_seq += 1
        return cleared

    def reconcile_wire_events(self, events: list[tuple[int, str, dict[str, Any]]]) -> bool:
        """Apply authoritative wire-side task lifecycle events into the disk tracker."""
        if not events:
            return False
        changed = False
        now_wall = float(self._wall_clock())
        for idx, (seq, kind, payload) in enumerate(events):
            ev_sid = payload.get("session_id")
            if isinstance(ev_sid, str) and ev_sid and ev_sid != self.session_id:
                continue
            if kind == "daemon":
                task_id = str(payload.get("task_id") or "")
                if task_id:
                    self._daemon_task_ids.add(task_id)
                    self._wire_timer_hints.pop(task_id, None)
                    if self._tasks.pop(task_id, None) is not None:
                        changed = True
            elif kind == "timer":
                task_id = str(payload.get("task_id") or "")
                if not task_id or task_id in self._daemon_task_ids or task_id in self._finished_task_ids:
                    continue
                dur = float(payload.get("duration") or _DEFAULT_CRON_WAIT_WINDOW_SECONDS)
                window = min(max(0.0, dur), _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                cancel_on_wake = bool(payload.get("cancel_on_wake", False))
                timer_cond = str(payload.get("timer_condition") or "").strip().lower()
                armed_in_prompt = bool(payload.get("armed_in_prompt", not self._prompt_settled))
                existing = self._tasks.get(task_id)
                if existing is not None:
                    created_ts = float(existing.get("created_ts", now_wall))
                    self._tasks[task_id] = {
                        "kind": "timer",
                        "created_ts": created_ts,
                        "deadline_wall": created_ts + window,
                        "duration": window,
                        "cancel_on_wake": cancel_on_wake,
                        "timer_condition": timer_cond,
                        "armed_in_prompt": armed_in_prompt,
                    }
                    changed = True
                else:
                    self._wire_timer_hints[task_id] = {
                        "duration": window,
                        "cancel_on_wake": cancel_on_wake,
                        "timer_condition": timer_cond,
                        "armed_in_prompt": armed_in_prompt,
                    }
            elif kind == "running":
                task_id = str(payload.get("task_id") or "")
                if task_id and self._ensure_command_task_running(task_id, now_wall):
                    changed = True
            elif kind == "finish":
                task_id = str(payload.get("task_id") or "")
                if task_id:
                    had = task_id in self._tasks
                    self._pop_task(task_id, terminal_ts=now_wall)
                    if had:
                        changed = True
            elif kind == "clear_timers":
                protected_timers: set[str] = set()
                for later_seq, later_kind, later_payload in events[idx + 1 :]:
                    if later_seq > seq and later_kind == "timer":
                        l_sid = later_payload.get("session_id")
                        if isinstance(l_sid, str) and l_sid and l_sid != self.session_id:
                            continue
                        l_tid = str(later_payload.get("task_id") or "")
                        if l_tid:
                            protected_timers.add(l_tid)
                cleared_timer = False
                for t_id, info in list(self._tasks.items()):
                    if info.get("kind") == "timer" and t_id not in protected_timers:
                        self._tasks.pop(t_id, None)
                        self._finished_task_ids.add(t_id)
                        cleared_timer = True
                for t_id in list(self._wire_timer_hints):
                    if t_id not in protected_timers:
                        self._wire_timer_hints.pop(t_id, None)
                        self._finished_task_ids.add(t_id)
                if cleared_timer:
                    self._timer_clear_seq += 1
                    changed = True
            elif kind == "clear_all":
                protected: set[str] = set()
                for later_seq, later_kind, later_payload in events[idx + 1 :]:
                    if later_seq > seq and later_kind in ("start", "timer", "running"):
                        l_sid = later_payload.get("session_id")
                        if isinstance(l_sid, str) and l_sid and l_sid != self.session_id:
                            continue
                        l_tid = str(later_payload.get("task_id") or "")
                        if l_tid:
                            protected.add(l_tid)
                if self._clear_all_tasks(exclude_ids=protected, terminal_ts=now_wall):
                    changed = True
                seen = payload.get("seen_task_ids")
                if isinstance(seen, (set, frozenset)):
                    for seen_tid in seen:
                        if isinstance(seen_tid, str) and seen_tid and seen_tid not in protected:
                            self._finished_task_ids.add(seen_tid)
                            prev = self._task_terminal_ts.get(seen_tid)
                            if prev is None or now_wall > prev:
                                self._task_terminal_ts[seen_tid] = now_wall
        return changed

    def _match_pending_schedule(self, content: str) -> dict[str, Any] | None:
        if not self._pending_schedules:
            return None
        desc_idx = content.find("Task Description:")
        if desc_idx >= 0:
            desc_text = content[desc_idx + len("Task Description:") :].strip()
            desc_low = desc_text.lower()
            for idx, entry in enumerate(self._pending_schedules):
                cron = str(entry.get("cron") or "")
                prompt = str(entry.get("prompt") or "")
                if (
                    desc_low.startswith(("timer:", "cron:", "schedule:"))
                    or "timer" in desc_low
                    or "cron" in desc_low
                    or (cron and cron in desc_text)
                    or (prompt and prompt[:40] in desc_text)
                ):
                    return self._pending_schedules.pop(idx)
            return None
        # No Task Description line (e.g. concise schedule background ack): only claim when unambiguous.
        for idx, entry in enumerate(self._pending_schedules):
            if not entry.get("had_concurrent_cmd", False):
                return self._pending_schedules.pop(idx)
        return None

    def _match_pending_daemon(self, content: str) -> bool:
        if not self._pending_daemon_commands:
            return False
        desc_idx = content.find("Task Description:")
        desc_text = content[desc_idx + len("Task Description:") :] if desc_idx >= 0 else content
        is_timer_entry = bool(_BG_TIMER_DESC_RE.search(content))
        for idx, (kind_hint, pattern) in enumerate(self._pending_daemon_commands):
            if kind_hint == "schedule":
                if is_timer_entry:
                    continue
                if not pattern or pattern in desc_text or "cron" in desc_text.lower() or "daemon" in desc_text.lower():
                    self._pending_daemon_commands.pop(idx)
                    return True
            else:
                if not pattern or pattern in desc_text:
                    self._pending_daemon_commands.pop(idx)
                    return True
        return False

    def _ingest_transcript_line(self, line: str, now_wall: float) -> None:
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        step_type = str(obj.get("type") or "")
        status = str(obj.get("status") or "").upper()
        content = str(obj.get("content") or "")
        created_ts = _parse_iso_epoch(obj.get("created_at")) or now_wall
        raw_step_idx = obj.get("step_index")
        step_idx = raw_step_idx if isinstance(raw_step_idx, int) and not isinstance(raw_step_idx, bool) else None

        if step_type == "USER_INPUT":
            self._terminal_reply_observed = False
            self._last_terminal_reply_step = None
            self._last_terminal_reply_text = None
            self._last_terminal_reply_truncated = False
            self._terminal_reply_after_wake = False
            return

        if step_type == "GENERIC" and status == "RUNNING":
            match = _BG_TASK_START_RE.search(content)
            if match and match.group(1) == self.session_id:
                task_id = match.group(2)
                if task_id in self._daemon_task_ids or task_id in self._finished_task_ids:
                    return
                if self._match_pending_daemon(content):
                    self._daemon_task_ids.add(task_id)
                    return
                self._terminal_reply_observed = False
                self._last_terminal_reply_step = None
                self._last_terminal_reply_text = None
                self._last_terminal_reply_truncated = False
                self._terminal_reply_after_wake = False
                wire_hint = self._wire_timer_hints.pop(task_id, None)
                if wire_hint is not None:
                    window = float(wire_hint["duration"])
                    self._tasks[task_id] = {
                        "kind": "timer",
                        "created_ts": created_ts,
                        "deadline_wall": created_ts + window,
                        "duration": window,
                        "cancel_on_wake": bool(wire_hint.get("cancel_on_wake", False)),
                        "timer_condition": str(wire_hint.get("timer_condition") or ""),
                        "armed_in_prompt": bool(wire_hint.get("armed_in_prompt", not self._prompt_settled)),
                    }
                    return
                timer_match = _BG_TIMER_DESC_RE.search(content)
                if timer_match:
                    dur = _parse_positive_float(timer_match.group(1))
                    if dur is not None:
                        sched_hint = self._match_pending_schedule(content)
                        window = min(dur, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS)
                        self._tasks[task_id] = {
                            "kind": "timer",
                            "created_ts": created_ts,
                            "deadline_wall": created_ts + window,
                            "duration": window,
                            "cancel_on_wake": bool(sched_hint.get("cancel_on_wake", False)) if sched_hint else False,
                            "timer_condition": str(sched_hint.get("timer_condition") or "") if sched_hint else "",
                            "armed_in_prompt": not self._prompt_settled,
                        }
                        return
                sched_hint = self._match_pending_schedule(content)
                if sched_hint is not None:
                    window = float(sched_hint["duration"])
                    self._tasks[task_id] = {
                        "kind": "timer",
                        "created_ts": created_ts,
                        "deadline_wall": created_ts + window,
                        "duration": window,
                        "cancel_on_wake": bool(sched_hint.get("cancel_on_wake", False)),
                        "timer_condition": str(sched_hint.get("timer_condition") or ""),
                        "armed_in_prompt": not self._prompt_settled,
                    }
                else:
                    self._tasks[task_id] = {"kind": "command", "created_ts": created_ts}
            return

        if step_type == "GENERIC" and status in ("DONE", "ERROR", "INVALID"):
            status_hdr = _BG_TASK_STATUS_HEADER_RE.search(content)
            if status_hdr and status_hdr.group(1) == self.session_id:
                s_tid = status_hdr.group(2)
                if _BG_TASK_RUNNING_STATUS_RE.search(content):
                    self._ensure_command_task_running(s_tid, created_ts)
                    return
                if _BG_TASK_TERMINAL_STATUS_RE.search(content):
                    self._pop_task(s_tid, terminal_ts=created_ts)
            if not _READ_FILE_OUTPUT_RE.match(content):
                self._pop_tasks_from_text(content, terminal_ts=created_ts)
                if status == "DONE" and _BG_NO_RUNNING_TASKS_RE.search(content):
                    self._clear_all_tasks(terminal_ts=created_ts)
            return

        if step_type == "SYSTEM_MESSAGE":
            self._subagent_stop_step, restart_stopped = _apply_subagent_transcript_step(
                obj,
                self.session_id,
                reported=self._reported_subagents,
                turn_reported=self._turn_reported_subagents,
                awakened=self._awakened_subagents,
                killed=self._killed_subagents,
                stop_step=self._subagent_stop_step,
            )
            if restart_stopped:
                for tid in list(self._tasks):
                    self._finished_task_ids.add(tid)
                    self._task_terminal_ts[tid] = created_ts
                self._tasks.clear()
                self._wire_timer_hints.clear()
                self._timer_clear_seq += 1
                return
            seq_before = self._timer_clear_seq
            any_high_wake = False
            for entry_sender, entry_high, entry_body in _parse_system_message_entries(content):
                if self._process_inbox_message(
                    entry_sender,
                    entry_body,
                    is_high_priority=entry_high,
                    msg_ts=created_ts,
                ):
                    any_high_wake = True
            if any_high_wake and self._timer_clear_seq == seq_before:
                self._timer_clear_seq += 1
            if _is_wake_system_message(obj):
                self._terminal_reply_observed = False
                self._saw_system_wake = True
                self._last_terminal_reply_step = None
                self._last_terminal_reply_text = None
                self._last_terminal_reply_truncated = False
                self._terminal_reply_after_wake = False
            return

        if step_type == "PLANNER_RESPONSE":
            raw_tool_calls = obj.get("tool_calls")
            has_tool_calls = isinstance(raw_tool_calls, list) and len(raw_tool_calls) > 0
            is_terminal = (status == "DONE" and not has_tool_calls)
            self._terminal_reply_observed = is_terminal
            if is_terminal:
                self._last_terminal_reply_step = step_idx
                self._last_terminal_reply_text = content
                raw_trunc = obj.get("truncated_fields")
                self._last_terminal_reply_truncated = isinstance(raw_trunc, list) and "content" in raw_trunc
                self._terminal_reply_after_wake = self._saw_system_wake
            else:
                self._last_terminal_reply_step = None
                self._last_terminal_reply_text = None
                self._last_terminal_reply_truncated = False
                self._terminal_reply_after_wake = False
            self._subagent_stop_step, _ = _apply_subagent_transcript_step(
                obj,
                self.session_id,
                reported=self._reported_subagents,
                turn_reported=self._turn_reported_subagents,
                awakened=self._awakened_subagents,
                killed=self._killed_subagents,
                stop_step=self._subagent_stop_step,
            )
            has_non_daemon_cmd = any(
                isinstance(call, dict)
                and str(call.get("name") or "").strip().lower() == "run_command"
                and not _is_truthy_arg(
                    (call.get("args") if isinstance(call.get("args"), dict) else {}).get("IsDaemon")
                    or (call.get("args") if isinstance(call.get("args"), dict) else {}).get("isDaemon")
                )
                for call in raw_tool_calls or ()
            )
            for call in raw_tool_calls or ():
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "").strip().lower()
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                if name == "run_command" and _is_truthy_arg(args.get("IsDaemon") or args.get("isDaemon")):
                    cmd = str(_unquote_transcript_arg(args.get("CommandLine") or args.get("commandLine") or "") or "").strip()
                    self._pending_daemon_commands.append(("command", cmd))
                    if len(self._pending_daemon_commands) > 16:
                        self._pending_daemon_commands = self._pending_daemon_commands[-16:]
                elif name == "schedule" and _is_truthy_arg(args.get("IsDaemon") or args.get("isDaemon")):
                    cron = str(_unquote_transcript_arg(args.get("CronExpression") or args.get("cronExpression") or "") or "").strip()
                    self._pending_daemon_commands.append(("schedule", cron))
                    if len(self._pending_daemon_commands) > 16:
                        self._pending_daemon_commands = self._pending_daemon_commands[-16:]
                elif name == "schedule":
                    dur = _parse_positive_float(_unquote_transcript_arg(args.get("DurationSeconds") or args.get("durationSeconds")))
                    cron = str(_unquote_transcript_arg(args.get("CronExpression") or args.get("cronExpression") or "") or "").strip()
                    prompt_hint = str(_unquote_transcript_arg(args.get("Prompt") or args.get("prompt") or "") or "").strip()
                    timer_cond = str(_unquote_transcript_arg(args.get("TimerCondition") or args.get("timerCondition") or "") or "").strip().lower()
                    window = min(dur, _MAX_SCHEDULE_WAIT_WINDOW_SECONDS) if dur is not None else _DEFAULT_CRON_WAIT_WINDOW_SECONDS
                    self._pending_schedules.append({
                        "duration": window,
                        "cron": cron,
                        "prompt": prompt_hint,
                        "timer_condition": timer_cond,
                        "cancel_on_wake": bool(timer_cond and timer_cond != "never"),
                        "had_concurrent_cmd": has_non_daemon_cmd,
                    })
                    if len(self._pending_schedules) > 16:
                        self._pending_schedules = self._pending_schedules[-16:]
                elif name == "manage_task":
                    self._clear_all_timers()
                    action = str(_unquote_transcript_arg(args.get("Action") or args.get("action") or "") or "").strip().lower()
                    if action == "kill":
                        raw_tid = str(_unquote_transcript_arg(args.get("TaskId") or args.get("taskId") or "") or "").strip()
                        if "/" in raw_tid:
                            raw_tid = raw_tid.rsplit("/", 1)[-1]
                        tid_match = _BG_TASK_ID_ONLY_RE.search(raw_tid)
                        if tid_match:
                            self._pop_task(tid_match.group(1))

    def _poll_transcript(self, now_wall: float) -> None:
        t_res = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
            "file",
        )
        if t_res is None:
            return
        path, st = t_res
        size = int(st.st_size)
        if size < self._transcript_offset:
            self._transcript_offset = 0
            self._partial_line = b""
        if size == self._transcript_offset:
            return
        max_bytes_per_poll = _TRANSCRIPT_BYTE_CAP * 16
        chunks: list[bytes] = []
        total_read = 0
        try:
            with path.open("rb") as fh:
                if self._transcript_offset > 0:
                    fh.seek(self._transcript_offset)
                while total_read < max_bytes_per_poll:
                    part = fh.read(min(_TRANSCRIPT_BYTE_CAP, max_bytes_per_poll - total_read))
                    if not part:
                        break
                    chunks.append(part)
                    total_read += len(part)
                self._transcript_offset += total_read
        except OSError:
            return
        if not chunks:
            return
        chunk = b"".join(chunks)
        buf = self._partial_line + chunk
        lines = buf.splitlines(keepends=True)
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            self._partial_line = lines.pop()
        else:
            self._partial_line = b""
        for raw_line in lines:
            text = raw_line.decode("utf-8", errors="replace").strip()
            if text:
                self._ingest_transcript_line(text, now_wall)

    def poll(self) -> DiskActivitySnapshot:
        if not self._valid_session:
            return DiskActivitySnapshot(progressed=False, has_running_tasks=False)
        now_wall = float(self._wall_clock())
        self._poll_transcript(now_wall)

        # Prune expired timer markers after grace window so stale entries cannot hold indefinitely.
        expired_timers = False
        for tid, info in list(self._tasks.items()):
            if info.get("kind") == "timer" and now_wall > float(info["deadline_wall"]) + _SCHEDULE_WAIT_GRACE_SECONDS:
                self._tasks.pop(tid, None)
                self._finished_task_ids.add(tid)
                expired_timers = True
        if expired_timers:
            self._timer_clear_seq += 1

        ignored_task_logs = {f"{tid}.log" for tid in (self._daemon_task_ids | self._finished_task_ids)}
        active_task_logs = {f"{tid}.log" for tid in self._tasks}
        cur_sigs: dict[str, tuple[int, int]] = {}
        self._collect_dir_sigs(
            ("brain", self.session_id, ".system_generated", "tasks"),
            ".log",
            cur_sigs,
            exclude_names=ignored_task_logs,
            priority_names=active_task_logs,
        )
        self._collect_dir_sigs(
            ("brain", self.session_id, ".system_generated", "messages"),
            ".json",
            cur_sigs,
            exclude_names={"read.json"},
        )
        root_t = _resolve_managed_path(
            self.app_data_dir,
            ("brain", self.session_id, ".system_generated", "logs", "transcript.jsonl"),
            "file",
        )
        cur_root_sig: tuple[int, int] | None = None
        if root_t is not None:
            _, st = root_t
            cur_root_sig = (
                int(st.st_size),
                int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
            )
            cur_sigs["root/transcript.jsonl"] = cur_root_sig

        if self._last_descendant_scan <= 0.0 or (now_wall - self._last_descendant_scan) >= 5.0:
            self._descendants = discover_descendant_conversations(
                self.app_data_dir,
                self.session_id,
                max_descendants=_MAX_TRACKED_DESCENDANTS,
            )
            self._last_descendant_scan = now_wall
        for cid in self._descendants:
            c_t = _resolve_managed_path(
                self.app_data_dir,
                ("brain", cid, ".system_generated", "logs", "transcript.jsonl"),
                "file",
            )
            if c_t is not None:
                _, st = c_t
                cur_sigs[f"child/{cid}/transcript.jsonl"] = _stat_sig(st)
            c_db = _resolve_managed_path(
                self.app_data_dir,
                ("conversations", f"{cid}.db"),
                "file",
            )
            if c_db is not None:
                _, st = c_db
                cur_sigs[f"child/{cid}/db"] = _stat_sig(st)
            c_wal = _resolve_managed_path(
                self.app_data_dir,
                ("conversations", f"{cid}.db-wal"),
                "file",
            )
            if c_wal is not None:
                _, st = c_wal
                cur_sigs[f"child/{cid}/db-wal"] = _stat_sig(st)
            self._collect_dir_sigs(("brain", cid, ".system_generated", "tasks"), ".log", cur_sigs)
            self._collect_dir_sigs(
                ("brain", cid, ".system_generated", "messages"),
                ".json",
                cur_sigs,
                exclude_names={"read.json"},
            )
            self._collect_dir_sigs(("brain", cid, ".system_generated", "subagents"), ".json", cur_sigs)

        if self._baseline_ready:
            msg_prefix = f"brain/{self.session_id}/.system_generated/messages/"
            parsed_msgs: list[tuple[float, int, str, dict[str, Any]]] = []
            for key, sig in cur_sigs.items():
                if not key.startswith(msg_prefix) or sig == self._file_sigs.get(key):
                    continue
                msg_name = key[len(msg_prefix) :]
                mf = _resolve_managed_path(
                    self.app_data_dir,
                    ("brain", self.session_id, ".system_generated", "messages", msg_name),
                    "file",
                )
                if mf is None or mf[1].st_size > _MAX_STEP_BYTES:
                    continue
                try:
                    msg_obj = json.loads(mf[0].read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg_obj, dict):
                    continue
                msg_ts = _parse_iso_epoch(msg_obj.get("timestamp") or msg_obj.get("created_at")) or now_wall
                parsed_msgs.append((msg_ts, sig[1], msg_name, msg_obj))
            # Replay newly arrived inbox messages chronologically so older heartbeats cannot override newer completions.
            parsed_msgs.sort(key=lambda item: (item[0], item[1], item[2]))
            for msg_ts, _, _, msg_obj in parsed_msgs:
                sender = msg_obj.get("sender")
                msg_content = str(msg_obj.get("content") or msg_obj.get("message") or "")
                msg_priority = str(msg_obj.get("priority") or "").strip()
                self._process_inbox_message(
                    sender if isinstance(sender, str) else None,
                    msg_content,
                    is_high_priority=(msg_priority == _HIGH_PRIORITY_MESSAGE),
                    msg_ts=msg_ts,
                )
                if (
                    isinstance(sender, str)
                    and sender != self.session_id
                    and sender != "system"
                    and _NATIVE_ID_RE.fullmatch(sender)
                ):
                    self._reported_subagents.add(sender)
                    self._turn_reported_subagents.add(sender)
                    self._awakened_subagents.discard(sender)
                for idle_cid in _extract_idle_without_report_subagents(msg_content, self.session_id):
                    self._reported_subagents.add(idle_cid)
                    self._turn_reported_subagents.add(idle_cid)
                    self._awakened_subagents.discard(idle_cid)

        progressed = self._baseline_ready and cur_sigs != self._file_sigs
        root_transcript_progressed = self._baseline_ready and cur_root_sig != self._last_root_transcript_sig
        self._file_sigs = cur_sigs
        self._last_root_transcript_sig = cur_root_sig
        self._baseline_ready = True

        wait_rem: float | None = None
        wait_dur: float | None = None
        has_cmd_tasks = False
        for info in self._tasks.values():
            if info.get("kind") == "timer":
                rem = float(info["deadline_wall"]) - now_wall
                if wait_rem is None or rem > wait_rem:
                    wait_rem = rem
                dur = info.get("duration")
                if isinstance(dur, (int, float)) and (wait_dur is None or float(dur) > wait_dur):
                    wait_dur = float(dur)
            else:
                has_cmd_tasks = True

        return DiskActivitySnapshot(
            progressed=progressed,
            has_running_tasks=bool(self._tasks),
            wait_remaining_seconds=wait_rem,
            running_task_count=len(self._tasks),
            wait_duration_seconds=wait_dur,
            terminal_reply_observed=self._terminal_reply_observed,
            root_transcript_progressed=root_transcript_progressed,
            timer_clear_seq=self._timer_clear_seq,
            reported_subagents=frozenset(self._reported_subagents),
            killed_subagents=frozenset(self._killed_subagents),
            subagent_stop_step=self._subagent_stop_step,
            awakened_subagents=frozenset(self._awakened_subagents),
            turn_reported_subagents=frozenset(self._turn_reported_subagents),
            has_running_command_tasks=has_cmd_tasks,
        )

