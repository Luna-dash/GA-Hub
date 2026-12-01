"""Native-aligned Antigravity ACP permission policy, workspace rule persistence, and concurrent ApprovalBroker."""
from __future__ import annotations

import json
import os
import re
import shlex
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

PERMISSION_MODES = ("approval-required", "auto-accept-edits", "full-access")
_READ_KINDS = frozenset({"read", "search", "think"})
_MUTATION_KINDS = frozenset({"edit", "delete", "move"})
_NATIVE_SUBAGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:@/\\-]+$")
_SHELL_METACHARS_RE = re.compile(r"(?:&&|\|\||[;|><`\r\n]|\$\()")
_UNSAFE_WRAPPER_BINS = frozenset({
    "sh", "bash", "zsh", "fish", "cmd", "cmd.exe", "powershell", "powershell.exe",
    "pwsh", "pwsh.exe", "sudo", "su", "doas", "eval", "exec",
    "rm", "del", "erase", "rmdir", "rd", "format", "mkfs", "dd", "shutdown", "reboot",
})
_TWO_TOKEN_BINS = frozenset({"git", "cargo", "npm", "pnpm", "yarn", "uv", "pip", "docker", "kubectl", "gh", "agy"})
_THREE_TOKEN_SECOND = frozenset({"run", "-m"})


def default_permission_mode(mode: str, permission_mode: str | None) -> str:
    """Resolve canonical permission mode (`approval-required` | `auto-accept-edits` | `full-access`).

    Legacy `"auto"` values from older sessions/requests normalize cleanly to
    `"approval-required"` in plan mode and `"auto-accept-edits"` in edit mode.
    """
    if mode == "plan":
        return "approval-required"
    if permission_mode in PERMISSION_MODES:
        return permission_mode
    return "auto-accept-edits"


def should_skip_permissions(mode: str, permission_mode: str) -> bool:
    """Return True when the ACP process should launch with `--dangerously-skip-permissions`."""
    return mode != "plan" and permission_mode == "full-access"


def session_mode_for_policy(
    mode: str,
    permission_mode: str,
    available_modes: list[dict[str, Any]] | None = None,
) -> str:
    """Resolve the upstream ACP `session/set_mode` wire ID cleanly for native Agy modes.

    - `plan` -> `"plan"`
    - `auto-accept-edits` / `full-access` -> `"accept-edits"` when advertised (else `"default"`)
    - `approval-required` -> `"default"`
    """
    available = {str(m.get("id")) for m in (available_modes or []) if isinstance(m, dict) and m.get("id")}
    if mode == "plan":
        if not available or "plan" in available:
            return "plan"
        return "default"
    if permission_mode in ("auto-accept-edits", "full-access"):
        if not available or "accept-edits" in available:
            return "accept-edits"
    if "default" in available or not available:
        return "default"
    return "accept-edits" if "accept-edits" in available else next(iter(available))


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


@dataclass
class RuntimeGrants:
    """Session-level allow_always grants accumulated during a conversation."""

    allow_all_kinds: set[str] = field(default_factory=set)
    allow_all_session: bool = False

    def record(self, kind: str) -> None:
        if kind:
            self.allow_all_kinds.add(kind)
        else:
            self.allow_all_session = True

    def allows(self, kind: str) -> bool:
        return self.allow_all_session or (kind in self.allow_all_kinds)

    def snapshot(self) -> list[str]:
        if self.allow_all_session:
            return ["*"]
        return sorted(self.allow_all_kinds)

    def clear(self, kind: str | None = None) -> None:
        if kind is None or kind == "*":
            self.allow_all_kinds.clear()
            self.allow_all_session = False
        else:
            self.allow_all_kinds.discard(kind)


def parse_subagent_tool_call_id(tool_call_id: Any) -> tuple[str | None, str]:
    """Split forwarded child subagent `toolCallId` (`<child_id>:<inner_id>`) into `(child_id, inner_id)`.

    Returns `(None, raw)` when `tool_call_id` is not a forwarded child subagent call.
    """
    if not isinstance(tool_call_id, str):
        return None, ""
    if ":" not in tool_call_id or tool_call_id.startswith("interaction_"):
        return None, tool_call_id
    prefix, suffix = tool_call_id.split(":", 1)
    prefix_clean = prefix.strip()
    suffix_clean = suffix.strip()
    if not prefix_clean or not suffix_clean:
        return None, tool_call_id
    if not _NATIVE_SUBAGENT_ID_RE.fullmatch(prefix_clean):
        return None, tool_call_id
    return prefix_clean, suffix_clean


def is_user_input_request(params: dict[str, Any]) -> bool:
    """Native agy questions share `session/request_permission` with id `interaction_*` (or `<child_id>:interaction_*`)."""
    tool_call = params.get("toolCall")
    tid = tool_call.get("toolCallId") if isinstance(tool_call, dict) else None
    _, inner = parse_subagent_tool_call_id(tid)
    return bool(inner) and inner.startswith("interaction_")


def parse_subagent_source_id(tool_call_id: Any) -> str | None:
    """Extract forwarded child subagent conversation ID from `agy >= 1.5.16` `toolCallId` (`<child_id>:<call_id>`)."""
    child_id, _ = parse_subagent_tool_call_id(tool_call_id)
    return child_id


def resolve_subagent_label(
    app_data_dir: Path | None,
    root_session_id: str | None,
    child_id: str | None,
) -> str | None:
    """Best-effort lookup of a subagent's human-readable role/type from on-disk metadata."""
    if not child_id:
        return None
    if app_data_dir is None or not root_session_id:
        return child_id[:8]
    if not _NATIVE_SUBAGENT_ID_RE.fullmatch(root_session_id) or not _NATIVE_SUBAGENT_ID_RE.fullmatch(child_id):
        return child_id[:8]
    try:
        sub_file = app_data_dir / "brain" / root_session_id / ".system_generated" / "subagents" / f"{child_id}.json"
        if sub_file.is_file() and not sub_file.is_symlink() and sub_file.stat().st_size <= 64 * 1024:
            rec = json.loads(sub_file.read_text(encoding="utf-8"))
            if isinstance(rec, dict):
                desc = rec.get("subagentDescriptor")
                if isinstance(desc, dict):
                    role = str(desc.get("role") or "").strip()
                    tname = str(desc.get("typeName") or desc.get("type_name") or "").strip()
                    if role:
                        return role
                    if tname:
                        return tname
                role = str(rec.get("role") or "").strip()
                tname = str(rec.get("typeName") or rec.get("type_name") or "").strip()
                if role:
                    return role
                if tname:
                    return tname
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    return child_id[:8]


def evaluate_permission(
    mode: str,
    permission_mode: str,
    params: dict[str, Any],
    grants: RuntimeGrants,
    workspace: Path | None,
    extra_roots: list[Path] | None = None,
) -> str:
    """Return 'allow', 'ask', or 'deny' against live session policy and runtime grants."""
    if is_user_input_request(params):
        return "ask"
    tool_call = params.get("toolCall") or {}
    kind = str(tool_call.get("kind") or "other")
    if kind in _READ_KINDS:
        return "allow"
    effective_perm = default_permission_mode(mode, permission_mode)
    if effective_perm == "full-access":
        return "allow"
    if grants.allows(kind):
        return "allow"
    if effective_perm == "auto-accept-edits":
        if kind in _MUTATION_KINDS:
            locations = tool_call.get("locations") or []
            roots = [r for r in [workspace, *(extra_roots or [])] if r is not None]
            if not locations and workspace is not None:
                raw_input = tool_call.get("rawInput") or {}
                for key in ("path", "TargetFile", "target_file", "file_path", "AbsolutePath"):
                    val = raw_input.get(key) if isinstance(raw_input, dict) else None
                    if isinstance(val, str) and val.strip():
                        locations = [{"path": val.strip()}]
                        break
            if roots and locations and all(
                isinstance(loc, dict)
                and isinstance(loc.get("path"), str)
                and (resolved := _resolve_permission_path(loc["path"], workspace)) is not None
                and _is_within_roots(resolved, roots)
                for loc in locations
            ):
                return "allow"
        return "ask"
    return "ask"


def build_persistent_permission_rule(
    prompt_info: dict[str, Any],
    workspace: Path | None = None,
) -> str | None:
    """Build a safe, narrow `action(target)` rule suitable for `antigravity-cli/settings.json` `permissions.allow`.

    Returns `None` for interactive questions, shell wrappers, chained/redirected commands,
    or destructive operations so persistent allowlists stay tightly scoped.
    """
    if prompt_info.get("prompt_type") != "approval":
        return None
    kind = str(prompt_info.get("tool_kind") or "other").strip().lower()
    if kind == "execute":
        cmd = str(prompt_info.get("command") or "").strip()
        if not cmd or len(cmd) > 512 or _SHELL_METACHARS_RE.search(cmd):
            return None
        try:
            tokens = shlex.split(cmd, posix=(os.name != "nt"))
        except ValueError:
            tokens = cmd.split()
        if not tokens:
            return None
        first = tokens[0].strip("\"'")
        exe_name = Path(first).name.lower()
        if not exe_name or exe_name in _UNSAFE_WRAPPER_BINS:
            return None
        if not _SAFE_TOKEN_RE.fullmatch(first):
            return None
        chosen = [exe_name]
        if len(tokens) >= 2:
            second = tokens[1].strip("\"'")
            if exe_name in _TWO_TOKEN_BINS and _SAFE_TOKEN_RE.fullmatch(second) and not second.startswith("-"):
                chosen.append(second)
                if second in _THREE_TOKEN_SECOND and len(tokens) >= 3:
                    third = tokens[2].strip("\"'")
                    if _SAFE_TOKEN_RE.fullmatch(third) and not third.startswith("-"):
                        chosen.append(third)
            elif exe_name in ("python", "python3", "python.exe", "py") and second == "-m" and len(tokens) >= 3:
                third = tokens[2].strip("\"'")
                if _SAFE_TOKEN_RE.fullmatch(third) and not third.startswith("-"):
                    chosen.extend(["-m", third])
            elif exe_name in ("python", "python3", "python.exe", "py"):
                # Do not blindly allow arbitrary `python -c ...` or arbitrary script invocations globally.
                return None
        return f"command({' '.join(chosen)})"
    if kind in _MUTATION_KINDS:
        raw_details = str(prompt_info.get("details") or "").split(" · ")[0].strip()
        if not raw_details:
            return None
        resolved = _resolve_permission_path(raw_details, workspace)
        if resolved is None:
            return None
        if workspace is not None and not _is_within_roots(resolved, [workspace]):
            return None
        return f"write_file({resolved.as_posix()})"
    return None


class PendingApproval:
    """Single in-flight permission/question request inside `ApprovalBroker`."""

    def __init__(self, prompt: dict[str, Any]):
        self.id = uuid4().hex
        self.prompt = prompt
        self.event = threading.Event()
        self.decision: str | None = None
        self.option_id: str | None = None
        self.persist: bool = False

    def public_view(self) -> dict[str, Any]:
        view: dict[str, Any] = {
            "id": self.id,
            "title": self.prompt["title"],
            "details": self.prompt["details"],
            "prompt_type": self.prompt.get("prompt_type", "approval"),
            "tool_kind": self.prompt.get("tool_kind", "other"),
            "allow_always": bool(self.prompt.get("allow_always")),
        }
        if self.prompt.get("security_warning"):
            view["security_warning"] = self.prompt["security_warning"]
        if self.prompt.get("command"):
            view["command"] = self.prompt["command"]
        if self.prompt.get("diff"):
            view["diff"] = self.prompt["diff"]
        if self.prompt.get("question"):
            view["question"] = self.prompt["question"]
        if self.prompt.get("source_subagent_id"):
            view["source_subagent_id"] = self.prompt["source_subagent_id"]
        if self.prompt.get("source_subagent_label"):
            view["source_subagent_label"] = self.prompt["source_subagent_label"]
        if self.prompt.get("persistable_rule"):
            view["persistable_rule"] = self.prompt["persistable_rule"]
        return view


class ApprovalBroker:
    """Worker-scoped FIFO concurrent approval queue eliminating single-slot overwrites."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue: OrderedDict[str, PendingApproval] = OrderedDict()

    def enqueue(self, prompt: dict[str, Any]) -> PendingApproval:
        item = PendingApproval(prompt)
        with self._lock:
            self._queue[item.id] = item
        return item

    def remove(self, approval_id: str) -> None:
        with self._lock:
            self._queue.pop(approval_id, None)

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._queue)

    def count(self) -> int:
        with self._lock:
            return len(self._queue)

    def list_views(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item.public_view() for item in self._queue.values()]

    def first_view(self) -> dict[str, Any] | None:
        with self._lock:
            for item in self._queue.values():
                return item.public_view()
            return None

    def decide(
        self,
        approval_id: str,
        decision: str,
        option_id: str | None = None,
        *,
        persist: bool = False,
    ) -> bool:
        with self._lock:
            item = self._queue.pop(approval_id, None)
            if item is None:
                return False
            item.decision = decision
            item.option_id = option_id
            item.persist = bool(persist)
            item.event.set()
            return True

    def cancel_all(self) -> int:
        with self._lock:
            items = list(self._queue.values())
            self._queue.clear()
            for item in items:
                item.decision = "cancel"
                item.event.set()
            return len(items)
