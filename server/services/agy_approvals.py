"""Native-aligned Antigravity ACP permission policy, workspace rule persistence, and concurrent ApprovalBroker."""
from __future__ import annotations

import json
import os
import re
import shlex
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

PERMISSION_MODES = ("approval-required", "auto-accept-edits", "full-access")
_READ_KINDS = frozenset({"read", "search", "think"})
_MUTATION_KINDS = frozenset({"edit", "delete", "move"})
_READ_TOOL_NAMES = frozenset({
    "read_file",
    "read_text_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
    "glob",
})
_READONLY_SIMPLE_BINS = frozenset({
    "ls", "dir", "tree", "pwd", "stat", "file", "wc", "cat", "head", "tail", "nl", "type",
    "grep", "egrep", "fgrep", "ag", "ack", "findstr",
    "which", "where", "whoami", "hostname", "uname", "realpath", "readlink",
    "dirname", "basename", "cmp", "comm", "uniq", "cut", "tr", "du", "df", "printenv",
})
_READONLY_RG_BINS = frozenset({"rg", "ripgrep"})
_READONLY_FD_BINS = frozenset({"fd", "fdfind"})
_READONLY_PWSH_CMDLETS = frozenset({
    "get-childitem", "gci",
    "get-content", "gc",
    "select-string", "sls",
    "get-item", "gi",
    "get-itemproperty",
    "get-location", "gl",
    "test-path",
    "resolve-path",
    "measure-object", "measure",
    "select-object", "select",
    "sort-object",
    "format-table", "ft",
    "format-list", "fl",
    "get-filehash",
    "get-date",
})
_READONLY_GIT_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "ls-files", "ls-tree", "rev-parse", "rev-list",
    "describe", "shortlog", "blame", "grep", "cat-file", "merge-base", "name-rev",
    "for-each-ref", "show-ref", "check-ignore", "count-objects",
    "diff-tree", "diff-files", "diff-index", "whatchanged",
})
_FIND_UNSAFE_FLAGS = frozenset({
    "-exec", "-execdir", "-ok", "-okdir", "-delete",
    "-fls", "-fprint", "-fprint0", "-fprintf",
})
_RG_UNSAFE_FLAGS = frozenset({"--pre", "--pre-glob"})
_FD_UNSAFE_FLAGS = frozenset({"-x", "--exec", "-X", "--exec-batch"})
_GIT_BRANCH_UNSAFE_FLAGS = frozenset({
    "-d", "-D", "-m", "-M", "-c", "-C", "-f", "-u",
    "--delete", "--move", "--copy", "--force",
    "--set-upstream-to", "--unset-upstream", "--edit-description", "--create-reflog",
})
_GIT_BRANCH_READ_FLAGS = frozenset({
    "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose",
    "-l", "--list", "--show-current", "--merged", "--no-merged",
    "--contains", "--no-contains", "--points-at", "--abbrev", "--no-abbrev",
    "--color", "--no-color", "--column", "--no-column", "--ignore-case", "-i",
})
_GIT_TAG_UNSAFE_FLAGS = frozenset({"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-u", "-f", "--force", "-m", "-F"})
_GIT_CONFIG_READ_FLAGS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin", "--show-scope"})
_GIT_CONFIG_UNSAFE_FLAGS = frozenset({
    "--unset", "--unset-all", "--add", "--replace-all",
    "--rename-section", "--remove-section", "-e", "--edit",
})
_MAX_READONLY_CMD_LEN = 1024
_MAX_READONLY_PIPELINE_SEGMENTS = 3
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


def _extract_tool_command(tool_call: dict[str, Any]) -> str | None:
    """Extract the full command string exclusively from `toolCall.rawInput` (never truncated titles)."""
    raw_input = tool_call.get("rawInput")
    if not isinstance(raw_input, dict):
        return None
    for key in ("CommandLine", "command_line", "commandLine", "command", "cmd"):
        val = raw_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _is_builtin_read_tool_call(tool_call: dict[str, Any]) -> bool:
    """Detect builtin pure-read tools even when upstream tags `kind` as `'other'`."""
    meta = tool_call.get("_meta")
    if isinstance(meta, dict) and meta.get("is_mcp_tool_call") is True:
        return False
    if _extract_tool_command(tool_call) is not None:
        return False
    raw_input = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    for key in ("ToolName", "tool", "name"):
        raw_name = raw_input.get(key)
        if isinstance(raw_name, str) and raw_name.strip().lower() in _READ_TOOL_NAMES:
            return True
    title_low = str(tool_call.get("title") or "").strip().lower()
    return title_low in _READ_TOOL_NAMES


def _split_safe_readonly_pipeline(command: str) -> list[str] | None:
    """Split a shell command on unquoted `|` while rejecting all unsafe shell syntax."""
    text = command.strip()
    if not text or len(text) > _MAX_READONLY_CMD_LEN:
        return None
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("\r", "\n", "\x00"):
            return None
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            # Reject command substitution and backtick escapes/substitution inside double quotes.
            if ch == "`":
                return None
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                return None
            if ch == "\\" and i + 1 < n and text[i + 1] == '"':
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                quote = None
            i += 1
            continue
        # Outside quotes
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "|":
            # Reject `||` (logical OR); allow single `|` as pipeline delimiter.
            if i + 1 < n and text[i + 1] == "|":
                return None
            seg = "".join(buf).strip()
            if not seg:
                return None
            segments.append(seg)
            if len(segments) >= _MAX_READONLY_PIPELINE_SEGMENTS:
                return None
            buf.clear()
            i += 1
            continue
        if ch in (";", "&", ">", "<", "`", "(", ")", "{", "}"):
            return None
        buf.append(ch)
        i += 1
    if quote is not None:
        return None
    tail = "".join(buf).strip()
    if not tail:
        return None
    segments.append(tail)
    return segments


def _split_command_tokens(segment: str) -> list[str] | None:
    try:
        raw_tokens = shlex.split(segment, posix=False)
    except ValueError:
        return None
    if not raw_tokens:
        return None
    tokens: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
            tokens.append(tok[1:-1])
        else:
            tokens.append(tok)
    return tokens


def _is_safe_readonly_git(tokens: list[str]) -> bool:
    """Allow strictly read-only git invocations; reject `-c`, `--output`, and mutating subcommands."""
    idx = 1
    n = len(tokens)
    while idx < n and tokens[idx].startswith("-"):
        opt = tokens[idx]
        if opt in ("--no-pager", "-P", "--literal-pathspecs", "--no-optional-locks"):
            idx += 1
            continue
        if opt in ("-C", "--git-dir", "--work-tree"):
            idx += 2
            continue
        if opt.startswith(("--git-dir=", "--work-tree=")):
            idx += 1
            continue
        # Reject `-c`, `--config-env`, `--exec-path`, or any unknown global flag.
        return False
    if idx >= n:
        return False
    sub = tokens[idx].lower()
    rest = tokens[idx + 1:]
    for arg in rest:
        low = arg.lower()
        if low in ("-o", "--output", "--ext-diff") or low.startswith("--output="):
            return False
    if sub in _READONLY_GIT_SUBCOMMANDS:
        return True
    if sub == "branch":
        if not rest:
            return True
        has_read_flag = False
        for arg in rest:
            low = arg.lower()
            if low in _GIT_BRANCH_UNSAFE_FLAGS or low.startswith(("--set-upstream-to=", "--delete=")):
                return False
            if low in _GIT_BRANCH_READ_FLAGS or low.startswith(("--format=", "--sort=", "--contains=", "--merged=", "--no-merged=", "--points-at=")):
                has_read_flag = True
                continue
            if low.startswith("-"):
                return False
            # Positional args only allowed when explicitly listing (e.g. `git branch --list main*`).
            if not has_read_flag:
                return False
        return has_read_flag
    if sub == "tag":
        if not rest:
            return True
        has_list = False
        for arg in rest:
            low = arg.lower()
            if low in _GIT_TAG_UNSAFE_FLAGS:
                return False
            if low in ("-l", "--list"):
                has_list = True
        return has_list
    if sub == "remote":
        if not rest:
            return True
        if rest in (["-v"], ["--verbose"]):
            return True
        return rest[0].lower() in ("show", "get-url")
    if sub == "stash":
        return bool(rest) and rest[0].lower() in ("list", "show")
    if sub == "config":
        has_read = False
        for arg in rest:
            low = arg.lower()
            if low in _GIT_CONFIG_UNSAFE_FLAGS:
                return False
            if low in _GIT_CONFIG_READ_FLAGS:
                has_read = True
        return has_read
    return False


def _is_safe_readonly_segment(segment: str) -> bool:
    tokens = _split_command_tokens(segment)
    if not tokens:
        return False
    first = tokens[0]
    if not first or "=" in first:
        return False
    exe_full = Path(first).name.lower()
    if exe_full.endswith((".bat", ".cmd", ".ps1", ".sh")):
        return False
    exe = exe_full[:-4] if exe_full.endswith(".exe") else exe_full
    if not exe or exe in _UNSAFE_WRAPPER_BINS:
        return False
    rest = tokens[1:]
    rest_low = [a.lower() for a in rest]

    if exe == "git":
        return _is_safe_readonly_git(tokens)
    if exe in _READONLY_RG_BINS:
        for arg in rest_low:
            if arg in _RG_UNSAFE_FLAGS or arg.startswith(("--pre=", "--pre-glob=")):
                return False
        return True
    if exe in _READONLY_FD_BINS:
        for arg in rest_low:
            if arg in _FD_UNSAFE_FLAGS or arg.startswith(("--exec=", "--exec-batch=")):
                return False
        return True
    if exe == "find":
        return not any(arg in _FIND_UNSAFE_FLAGS for arg in rest_low)
    if exe in ("sort", "diff"):
        for arg in rest_low:
            if arg in ("-o", "--output", "--compress-program") or arg.startswith(("--output=", "--compress-program=")):
                return False
        return True
    if exe in _READONLY_SIMPLE_BINS:
        return True
    if exe in _READONLY_PWSH_CMDLETS:
        # Reject scriptblocks / output variable / file-writing flags even if quoted inside PowerShell expressions.
        for arg in rest_low:
            if "{" in arg or "}" in arg or arg in ("-outvariable", "-ov"):
                return False
        return True
    return False


def is_safe_readonly_command(command: str | None) -> bool:
    """Return True iff `command` is a strictly verified read-only inspection command/pipeline."""
    if not isinstance(command, str) or not command.strip():
        return False
    segments = _split_safe_readonly_pipeline(command)
    if not segments:
        return False
    return all(_is_safe_readonly_segment(seg) for seg in segments)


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
    if kind in _READ_KINDS or (kind == "other" and _is_builtin_read_tool_call(tool_call)):
        return "allow"
    effective_perm = default_permission_mode(mode, permission_mode)
    if effective_perm == "full-access":
        return "allow"
    if grants.allows(kind):
        return "allow"
    if kind == "execute" and (effective_perm == "auto-accept-edits" or mode == "plan"):
        cmd = _extract_tool_command(tool_call)
        if is_safe_readonly_command(cmd):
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

    def __init__(self, prompt: dict[str, Any], *, raw_params: dict[str, Any] | None = None):
        self.id = uuid4().hex
        self.prompt = prompt
        self.raw_params = raw_params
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

    def enqueue(self, prompt: dict[str, Any], *, raw_params: dict[str, Any] | None = None) -> PendingApproval:
        item = PendingApproval(prompt, raw_params=raw_params)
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

    def auto_approve_matching(self, predicate: Callable[[PendingApproval], bool]) -> int:
        """Auto-approve queued non-question approvals matching `predicate` (e.g. live policy upgrade)."""
        matched: list[PendingApproval] = []
        with self._lock:
            for aid, item in list(self._queue.items()):
                if item.prompt.get("prompt_type") != "approval":
                    continue
                if predicate(item):
                    self._queue.pop(aid, None)
                    item.decision = "allow"
                    matched.append(item)
        for item in matched:
            item.event.set()
        return len(matched)

    def cancel_all(self) -> int:
        with self._lock:
            items = list(self._queue.values())
            self._queue.clear()
            for item in items:
                item.decision = "cancel"
                item.event.set()
            return len(items)
