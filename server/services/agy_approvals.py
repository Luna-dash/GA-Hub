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

    Defaults to `"approval-required"` in plan mode and `"full-access"` (Turbo)
    in edit mode. Legacy `"auto"` values from older sessions/requests normalize
    cleanly to `"auto-accept-edits"` in edit mode.
    """
    if mode == "plan":
        return "approval-required"
    if permission_mode in PERMISSION_MODES:
        return permission_mode
    if permission_mode == "auto":
        return "auto-accept-edits"
    return "full-access"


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
    """Native agy questions share `session/request_permission` with id `interaction_*` (or `<child_id>:interaction_*`) or `ask_user`/`ask_question` tool names."""
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return False
    tid = tool_call.get("toolCallId")
    _, inner = parse_subagent_tool_call_id(tid)
    if bool(inner) and inner.startswith("interaction_"):
        return True
    raw_input = tool_call.get("rawInput")
    names = [
        str(tool_call.get("title") or "").strip().lower(),
        str(raw_input.get("ToolName") or raw_input.get("tool_name") or "").strip().lower()
        if isinstance(raw_input, dict) else "",
    ]
    return any(n in ("ask_user", "ask_question") for n in names if n)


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


_DESTRUCTIVE_DELETE_BINS = frozenset({
    "rm", "rmdir", "unlink", "shred", "srm", "wipe",
    "rimraf", "sdelete", "del-item",
    "del", "erase", "rd",
    "remove-item", "ri", "clear-content", "clc", "clear-item", "cli",
    "remove-itemproperty", "rp",
})
_DESTRUCTIVE_SYSTEM_BINS = frozenset({
    "format", "diskpart", "fdisk", "parted", "dd", "wipefs", "mkfs",
    "shutdown", "reboot", "poweroff", "halt",
    "stop-computer", "restart-computer",
    "clear-disk", "initialize-disk", "remove-partition",
})
_TRANSPARENT_PREFIX_BINS = frozenset({
    "env", "command", "nohup", "time", "nice", "sudo", "doas", "runas", "call",
})
_SHELL_WRAPPER_BINS = frozenset({
    "sh", "bash", "zsh", "fish", "dash", "ksh",
    "pwsh", "powershell", "cmd",
})
_SCRIPT_INLINE_BINS = frozenset({"python", "python3", "py", "node", "deno", "bun", "ruby", "perl"})
_DB_CLI_BINS = frozenset({"sqlite3", "psql", "mysql", "mariadb", "sqlcmd", "duckdb", "mongosh", "mongo"})
_INLINE_DELETE_RE = re.compile(
    r"(?:"
    r"shutil\.rmtree|os\.(?:remove|unlink|rmdir|removedirs)\s*\("
    r"|\.(?:unlink|rmdir|rmSync|unlinkSync|rmdirSync)\s*\("
    r"|(?:fs|promises|require\s*\(\s*['\"](?:node:)?fs(?:/promises)?['\"]\s*\))\.(?:rm|rmSync|unlink|unlinkSync|rmdir|rmdirSync)\s*\("
    r"|fs\.promises\.(?:rm|unlink|rmdir)\s*\("
    r"|\[(?:System\.)?IO\.(?:File|Directory)\]::Delete\s*\("
    r"|\bRemove-Item\b"
    r")",
    re.IGNORECASE,
)
_DESTRUCTIVE_SQL_RE = re.compile(
    r"\b(?:drop\s+(?:table|database|schema|index|view|collection)|truncate\s+table)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_MONGO_RE = re.compile(
    r"\.(?:drop|dropDatabase)\s*\(",
    re.IGNORECASE,
)
_DESTRUCTIVE_TOOL_NAME_RE = re.compile(
    r"(?:^|[._:/-])(?:delete|remove|destroy|drop|purge|wipe|truncate|rmdir|unlink|rm)(?:$|[._:/-])",
    re.IGNORECASE,
)
_CATASTROPHIC_POSIX_OS_ROOTS = frozenset({
    "bin", "boot", "dev", "etc", "lib", "lib32", "lib64",
    "proc", "root", "sbin", "sys", "usr",
    "system", "library", "applications", "volumes",
})
_CATASTROPHIC_POSIX_TOP_ONLY = frozenset({"opt", "srv", "var", "private"})
_CATASTROPHIC_DD_DEV_RE = re.compile(
    r"^of=(?:/dev/|[\\/]{2}\.[\\/])(?:sd|hd|nvme|disk|physicaldrive)",
    re.IGNORECASE,
)
_CATASTROPHIC_REG_HIVE_RE = re.compile(
    r"^(?:hklm|hkey_local_machine|hkcr|hkey_classes_root)(?:[\\/]|$)",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/]*\*?$")
_POSIX_DRIVE_ROOT_RE = re.compile(r"^/(?:mnt/)?[A-Za-z](?:/\*?)?$")
_HOME_ENV_ROOT_RE = re.compile(
    r"^(?:~|\$home|\$\{home\}|\$env:(?:userprofile|home)|%userprofile%|%home%)(?:[\\/]\*?)?$",
    re.IGNORECASE,
)
_WINDOWS_USERS_ROOT_RE = re.compile(
    r"^(?:[A-Za-z]:[\\/]|/(?:mnt/)?[A-Za-z]/)users(?:[\\/][^\\/\s]+)?(?:[\\/]\*?)?$",
    re.IGNORECASE,
)
_POSIX_USERS_ROOT_RE = re.compile(
    r"^/(?:home|users)(?:/[^/\s]+)?(?:/\*?)?$",
    re.IGNORECASE,
)
_WINDOWS_SYS_DIR_RE = re.compile(
    r"^(?:[A-Za-z]:[\\/]|/(?:mnt/)?[A-Za-z]/)windows(?:[\\/]|$)",
    re.IGNORECASE,
)
_WINDOWS_PROGRAM_ROOT_RE = re.compile(
    r"^(?:[A-Za-z]:[\\/]|/(?:mnt/)?[A-Za-z]/)(?:program\s*files(?:\s*\(x86\))?|programdata)(?:[\\/]\*?)?$",
    re.IGNORECASE,
)
_SAFE_WORKSPACE_TOP_CACHE_DIRS = frozenset({
    "temp",
    ".pytest_cache",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".vitest",
    ".cache",
})
_SAFE_NESTED_CACHE_DIRS = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".vitest",
})


def _is_safe_cache_delete_target(raw_target: str, workspace: Path | None) -> bool:
    """Return True iff `raw_target` resolves strictly inside a workspace scratch/cache directory."""
    if workspace is None:
        return False
    t = raw_target.strip().strip("\"'")
    if not t or _is_catastrophic_delete_target(t):
        return False
    if any(ch in t for ch in ("$", "%", "`", ";", "|", "&")):
        return False
    # Allow trailing `/*` or `\*` inside a cache dir, reject any other wildcards (`temp*`, `a*b`).
    cleaned = t.replace("\\", "/")
    if cleaned.endswith("/*"):
        cleaned = cleaned[:-2]
    if any(ch in cleaned for ch in ("*", "?", "[", "]")):
        return False
    raw_parts = [p for p in cleaned.split("/") if p and p != "."]
    if not raw_parts or any(p == ".." for p in raw_parts):
        return False
    try:
        ws_resolved = workspace.resolve()
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = ws_resolved / candidate
        # Lexical normalization without following symlinks outside workspace.
        resolved = Path(os.path.normpath(str(candidate)))
        rel = resolved.relative_to(ws_resolved)
    except (OSError, ValueError):
        return False
    rel_parts = [p.lower() for p in rel.parts]
    if not rel_parts:
        return False
    if rel_parts[0] in _SAFE_WORKSPACE_TOP_CACHE_DIRS:
        return True
    if any(p in _SAFE_NESTED_CACHE_DIRS for p in rel_parts):
        return True
    for i in range(len(rel_parts) - 1):
        if rel_parts[i] == "node_modules" and rel_parts[i + 1] == ".cache":
            return True
    return False


def _norm_bin_name(raw_token: str) -> str:
    cleaned = raw_token.strip().strip("\"'")
    if not cleaned:
        return ""
    name = cleaned.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".com", ".ps1"):
        if name.endswith(ext) and len(name) > len(ext):
            name = name[: -len(ext)]
            break
    return name


def _split_command_segments(command: str) -> list[str]:
    """Split a shell command on control operators outside quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n and command[i + 1] in ('"', "\\", "$", "`"):
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch in ("\r", "\n", ";", "|"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            if ch == "|" and i + 1 < n and command[i + 1] == "|":
                i += 2
            else:
                i += 1
            continue
        if ch == "&":
            if i + 1 < n and command[i + 1] == "&":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            # PowerShell call operator `& "cmd"` at segment start is NOT a separator.
            if "".join(buf).strip():
                # Keep `2>&1` / `>&` redirections intact.
                prev = command[i - 1] if i > 0 else ""
                nxt = command[i + 1] if i + 1 < n else ""
                if prev == ">" or nxt == ">":
                    buf.append(ch)
                    i += 1
                    continue
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_subshell_expressions(command: str) -> list[str]:
    """Extract `$(...)` and backtick command substitutions outside single quotes."""
    out: list[str] = []
    in_single = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "'" and not in_single:
            in_single = True
            i += 1
            continue
        if ch == "'" and in_single:
            in_single = False
            i += 1
            continue
        if in_single:
            i += 1
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            depth = 1
            start = i + 2
            j = start
            while j < n and depth > 0:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                inner = command[start : j - 1].strip()
                if inner:
                    out.append(inner)
                i = j
                continue
        if ch == "`":
            j = command.find("`", i + 1)
            if j > i + 1:
                inner = command[i + 1 : j].strip()
                if inner:
                    out.append(inner)
                i = j + 1
                continue
        i += 1
    return out


def _tokenize_segment(segment: str) -> list[str]:
    """Quote-aware tokenizer that preserves Windows backslashes in unquoted paths."""
    tokens: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and segment[i + 1] in ('"', "\\"):
                buf.append(segment[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _is_destructive_git(tokens: list[str]) -> bool:
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return False
    sub = tokens[idx].lower()
    rest = tokens[idx + 1 :]
    rest_low = [t.lower() for t in rest]

    if sub == "rm":
        return True
    if sub in ("filter-branch", "filter-repo"):
        return True
    if sub == "reset":
        return any(a in ("--hard", "--merge") for a in rest_low)
    if sub == "clean":
        if any(a in ("-n", "--dry-run") for a in rest_low):
            return False
        for a in rest_low:
            if a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]):
                return True
        return False
    if sub == "push":
        for a in rest:
            al = a.lower()
            if al in ("-f", "--force", "--force-with-lease", "--delete", "-d") or al.startswith("--force-with-lease="):
                return True
            if a.startswith(":") and len(a) > 1:
                return True
        return False
    if sub in ("branch", "tag"):
        return any(a in ("-d", "-D", "--delete") for a in rest)
    if sub == "stash":
        return bool(rest_low and rest_low[0] in ("drop", "clear"))
    if sub == "checkout":
        if "--" in rest:
            return True
        return any(a == "." for a in rest)
    if sub == "restore":
        has_staged = any(a in ("-S", "--staged") for a in rest)
        has_worktree = any(a in ("-W", "--worktree") for a in rest)
        return not has_staged or has_worktree
    if sub == "gc":
        return any(a == "--prune=now" for a in rest_low)
    return False


def _is_destructive_tokens(
    tokens: list[str],
    *,
    depth: int = 0,
    workspace: Path | None = None,
) -> bool:
    if not tokens or depth > 4:
        return False
    idx = 0
    while idx < len(tokens):
        raw = tokens[idx]
        if raw == "&":
            idx += 1
            continue
        # Leading POSIX env assignment `FOO=bar`
        if "=" in raw and not raw.startswith("-") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", raw):
            idx += 1
            continue
        exe = _norm_bin_name(raw)
        if exe in _TRANSPARENT_PREFIX_BINS:
            idx += 1
            # Skip short/long flags belonging to the wrapper (`env -u X`, `sudo -u root`, `nice -n 5`)
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if flag in ("-u", "-n", "-g", "-C", "--chdir", "--user") and idx < len(tokens):
                    idx += 1
            continue
        break
    if idx >= len(tokens):
        return False

    cmd_tokens = tokens[idx:]
    exe = _norm_bin_name(cmd_tokens[0])
    rest = cmd_tokens[1:]
    rest_low = [t.lower() for t in rest]

    if exe in _DESTRUCTIVE_DELETE_BINS:
        if workspace is not None:
            targets = _extract_delete_target_candidates(rest, exe=exe)
            if targets and all(_is_safe_cache_delete_target(target, workspace) for target in targets):
                return False
        return True
    if exe in _DESTRUCTIVE_SYSTEM_BINS or exe.startswith("mkfs."):
        return True
    if exe == "reg" and rest_low and rest_low[0] == "delete":
        return True
    if exe == "cipher" and any(a.startswith(("/w", "-w")) for a in rest_low):
        return True
    if exe == "git":
        return _is_destructive_git(cmd_tokens)

    # Unwrap shell sub-invocations (`pwsh -Command "..."`, `bash -c "..."`, `cmd /c "..."`)
    if exe in _SHELL_WRAPPER_BINS:
        for i, arg in enumerate(rest_low):
            if arg in ("-c", "/c", "-command", "-cmd") and i + 1 < len(rest):
                inner = " ".join(rest[i + 1 :])
                if _DESTRUCTIVE_SQL_RE.search(inner):
                    return True
                if is_destructive_command(inner, _depth=depth + 1, workspace=workspace):
                    return True
                if _INLINE_DELETE_RE.search(inner):
                    # Allow shell wrapper when inner command was a safe workspace cache `Remove-Item`.
                    inner_segs = _split_command_segments(inner)
                    if not inner_segs or any(
                        _is_destructive_tokens(_tokenize_segment(seg), depth=depth + 1, workspace=workspace)
                        for seg in inner_segs
                    ):
                        return True
                    # Non-Remove-Item inline deletes (e.g. `[IO.File]::Delete`) still prompt.
                    if any(
                        tok not in _DESTRUCTIVE_DELETE_BINS
                        for seg in inner_segs
                        for tok in [_norm_bin_name(_tokenize_segment(seg)[0])] if _tokenize_segment(seg)
                    ):
                        return True
                return False
        return False

    # Inspect xargs target command (`git ls-files | xargs rm -f`)
    if exe == "xargs":
        j = 0
        while j < len(rest):
            arg = rest[j]
            if arg.startswith("-"):
                j += 1
                if arg in ("-I", "-L", "-n", "-P", "-d", "-E", "-s") and j < len(rest):
                    j += 1
                continue
            break
        if j < len(rest):
            return _is_destructive_tokens(rest[j:], depth=depth + 1)
        return False

    # Inspect `find -delete` / `find -exec <destructive>` and `fd -x <destructive>`
    if exe == "find":
        if "-delete" in rest_low:
            return True
        for i, arg in enumerate(rest_low):
            if arg in ("-exec", "-execdir", "-ok", "-okdir") and i + 1 < len(rest):
                if _is_destructive_tokens(rest[i + 1 :], depth=depth + 1):
                    return True
        return False
    if exe in ("fd", "fdfind"):
        for i, arg in enumerate(rest_low):
            if arg in ("-x", "--exec", "-X", "--exec-batch") and i + 1 < len(rest):
                if _is_destructive_tokens(rest[i + 1 :], depth=depth + 1):
                    return True
        return False

    # Inspect inline script snippets (`python -c ...`, `node -e ...`)
    if exe in _SCRIPT_INLINE_BINS:
        for i, arg in enumerate(rest_low):
            if arg in ("-c", "-e", "--eval") and i + 1 < len(rest):
                snippet = rest[i + 1]
                if _INLINE_DELETE_RE.search(snippet) or _DESTRUCTIVE_SQL_RE.search(snippet):
                    return True
        return False

    # Inspect DB CLIs for DROP TABLE/DATABASE/COLLECTION or TRUNCATE TABLE
    if exe in _DB_CLI_BINS:
        joined = " ".join(rest)
        if _DESTRUCTIVE_SQL_RE.search(joined):
            return True
        if exe in ("mongosh", "mongo") and _DESTRUCTIVE_MONGO_RE.search(joined):
            return True
        return False

    # Mirror/sync commands that delete target files
    if exe == "rsync":
        return any(
            a == "--delete" or a.startswith("--delete-") or a == "--remove-source-files"
            for a in rest_low
        )
    if exe == "robocopy":
        return any(a in ("/mir", "-mir", "/purge", "-purge") for a in rest_low)

    # Container / cluster destructive cleanup
    if exe == "docker" and rest_low:
        if rest_low[0] == "rmi":
            return True
        if rest_low[0] == "rm" and any(a in ("-f", "--force") for a in rest_low[1:]):
            return True
        if len(rest_low) >= 2 and rest_low[0] in ("system", "volume", "container", "image") and rest_low[1] in ("prune", "rm"):
            return True
    if exe == "kubectl" and rest_low and rest_low[0] == "delete":
        return True

    return False


def _extract_delete_target_candidates(args: list[str], *, exe: str = "") -> list[str]:
    """Extract target path arguments from a delete command (skipping flags except -Path/-LiteralPath values)."""
    targets: list[str] = []
    cmd_switch_bin = exe in ("del", "erase", "rd", "rmdir")
    i = 0
    while i < len(args):
        tok = args[i].strip()
        if not tok:
            i += 1
            continue
        low = tok.lower()
        # PowerShell `-Path:C:\Windows` or `-LiteralPath=C:\Windows`
        for prefix in ("-path:", "-path=", "-literalpath:", "-literalpath="):
            if low.startswith(prefix):
                val = tok[len(prefix) :].strip()
                if val:
                    targets.append(val)
                break
        else:
            if low in ("-path", "-literalpath") and i + 1 < len(args):
                targets.append(args[i + 1].strip())
                i += 2
                continue
            if tok == "--":
                targets.extend(a.strip() for a in args[i + 1 :] if a.strip())
                break
            if tok.startswith("-"):
                i += 1
                continue
            if cmd_switch_bin and len(tok) == 2 and tok[0] == "/" and tok[1].lower() in ("f", "s", "q", "p", "a"):
                i += 1
                continue
            targets.append(tok)
        i += 1
    return targets


def _is_catastrophic_delete_target(raw_target: str) -> bool:
    """Return True if `raw_target` points to a drive root, OS system directory, or user home root."""
    t = raw_target.strip().strip("\"'")
    if not t:
        return False
    norm_slash = t.replace("\\", "/")
    # Collapse redundant trailing slashes except bare root `/`
    trimmed = norm_slash.rstrip("/") if norm_slash.strip("/") else "/"

    # Drive roots (`C:\`, `D:/`, `C:\*`, `/c/`, `/mnt/c/`) and POSIX root (`/`, `/*`)
    if _WINDOWS_DRIVE_ROOT_RE.match(t) or _POSIX_DRIVE_ROOT_RE.match(norm_slash):
        return True
    if re.match(r"^/+\*?$", norm_slash):
        return True

    # User home / profile roots (`~`, `$HOME`, `%USERPROFILE%`, `C:\Users\<user>`, `/home/<user>`)
    if _HOME_ENV_ROOT_RE.match(t):
        return True
    if _WINDOWS_USERS_ROOT_RE.match(t) or _POSIX_USERS_ROOT_RE.match(norm_slash):
        return True

    # Windows OS directories (`C:\Windows`, `C:\Program Files`, `C:\ProgramData`)
    if _WINDOWS_SYS_DIR_RE.match(t) or _WINDOWS_PROGRAM_ROOT_RE.match(t):
        return True

    # POSIX / macOS OS system directories
    if trimmed.startswith("/"):
        parts = [p for p in trimmed.split("/") if p]
        if parts:
            top = parts[0].lower()
            if top in _CATASTROPHIC_POSIX_OS_ROOTS:
                return True
            if top in _CATASTROPHIC_POSIX_TOP_ONLY:
                # Block `/var`, `/var/*`, `/opt`, `/opt/*`, `/srv`, `/private` roots,
                # while allowing specific subdirs like `/var/tmp/build` to stay normal `ask`.
                if len(parts) == 1 or (len(parts) == 2 and parts[1] == "*"):
                    return True
    return False


def _strip_command_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        raw = tokens[idx]
        if raw == "&":
            idx += 1
            continue
        if "=" in raw and not raw.startswith("-") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", raw):
            idx += 1
            continue
        exe = _norm_bin_name(raw)
        if exe in _TRANSPARENT_PREFIX_BINS:
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if flag in ("-u", "-n", "-g", "-C", "--chdir", "--user") and idx < len(tokens):
                    idx += 1
            continue
        break
    return tokens[idx:]


def _is_catastrophic_tokens(tokens: list[str], *, depth: int = 0) -> bool:
    if not tokens or depth > 4:
        return False
    cmd_tokens = _strip_command_wrappers(tokens)
    if not cmd_tokens:
        return False
    exe = _norm_bin_name(cmd_tokens[0])
    rest = cmd_tokens[1:]
    rest_low = [t.lower() for t in rest]

    # 1. Deleting catastrophic system/drive/home targets
    if exe in _DESTRUCTIVE_DELETE_BINS:
        for target in _extract_delete_target_candidates(rest, exe=exe):
            if _is_catastrophic_delete_target(target):
                return True
        return False

    # 2. Disk formatting / raw block-device wipe
    if exe == "format" and any(re.match(r"^[A-Za-z]:$", a) for a in rest):
        return True
    if exe == "diskpart" and any(a == "clean" for a in rest_low):
        return True
    if exe in ("mkfs", "wipefs", "clear-disk", "initialize-disk") or exe.startswith("mkfs."):
        return True
    if exe == "dd" and any(_CATASTROPHIC_DD_DEV_RE.match(a) for a in rest):
        return True

    # 3. Critical Windows Registry hive deletion (`HKLM` / `HKCR`)
    if exe == "reg" and rest_low and rest_low[0] == "delete":
        if any(_CATASTROPHIC_REG_HIVE_RE.match(a) for a in rest[1:]):
            return True
        return False

    # 4. Unwrap shell / xargs / find / fd wrappers
    if exe in _SHELL_WRAPPER_BINS:
        for i, arg in enumerate(rest_low):
            if arg in ("-c", "/c", "-command", "-cmd") and i + 1 < len(rest):
                return is_catastrophic_command(" ".join(rest[i + 1 :]), _depth=depth + 1)
        return False
    if exe == "xargs":
        j = 0
        while j < len(rest):
            arg = rest[j]
            if arg.startswith("-"):
                j += 1
                if arg in ("-I", "-L", "-n", "-P", "-d", "-E", "-s") and j < len(rest):
                    j += 1
                continue
            break
        if j < len(rest):
            return _is_catastrophic_tokens(rest[j:], depth=depth + 1)
        return False
    if exe == "find":
        for i, arg in enumerate(rest_low):
            if arg in ("-exec", "-execdir", "-ok", "-okdir") and i + 1 < len(rest):
                if _is_catastrophic_tokens(rest[i + 1 :], depth=depth + 1):
                    return True
        return False
    if exe in ("fd", "fdfind"):
        for i, arg in enumerate(rest_low):
            if arg in ("-x", "--exec", "-X", "--exec-batch") and i + 1 < len(rest):
                if _is_catastrophic_tokens(rest[i + 1 :], depth=depth + 1):
                    return True
        return False

    return False


def is_catastrophic_command(command: str | None, *, _depth: int = 0) -> bool:
    """Return True if `command` targets OS/drive/home roots, raw disk wipes, or HKLM/HKCR registry deletes."""
    if not isinstance(command, str) or not command.strip():
        return False
    if _depth > 4:
        return False
    if _depth == 0 and is_safe_readonly_command(command):
        return False
    for sub_expr in _extract_subshell_expressions(command):
        if is_catastrophic_command(sub_expr, _depth=_depth + 1):
            return True
    segments = _split_command_segments(command)
    has_diskpart = False
    has_clean_feed = False
    for segment in segments:
        tokens = _tokenize_segment(segment)
        if _is_catastrophic_tokens(tokens, depth=_depth):
            return True
        cmd_tokens = _strip_command_wrappers(tokens)
        if cmd_tokens:
            head = _norm_bin_name(cmd_tokens[0])
            if head == "diskpart":
                has_diskpart = True
            elif head in ("echo", "printf", "write-output") and re.search(r"\bclean\b", segment, re.IGNORECASE):
                has_clean_feed = True
    if has_diskpart and has_clean_feed:
        return True
    return False


def is_destructive_command(
    command: str | None,
    *,
    _depth: int = 0,
    workspace: Path | None = None,
) -> bool:
    """Return True if `command` performs deletion, truncation, irreversible Git history loss, or system/DB destruction."""
    if not isinstance(command, str) or not command.strip():
        return False
    if _depth > 4:
        return True
    if _depth == 0 and is_safe_readonly_command(command):
        return False
    for sub_expr in _extract_subshell_expressions(command):
        if is_destructive_command(sub_expr, _depth=_depth + 1, workspace=workspace):
            return True
    for segment in _split_command_segments(command):
        tokens = _tokenize_segment(segment)
        if _is_destructive_tokens(tokens, depth=_depth, workspace=workspace):
            return True
        # Catch PowerShell `[System.IO.File]::Delete(...)` directly at segment level (outside git commit/echo/rg).
        if tokens:
            head = _norm_bin_name(tokens[0])
            if head not in ("git", "echo", "write-output", "printf", "rg", "grep", "select-string") and (
                "[system.io.file]::delete" in segment.lower()
                or "[system.io.directory]::delete" in segment.lower()
                or "[io.file]::delete" in segment.lower()
                or "[io.directory]::delete" in segment.lower()
            ):
                return True
    return False


def _is_destructive_tool_call(tool_call: dict[str, Any]) -> bool:
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    for candidate in (
        tool_call.get("title"),
        raw.get("ToolName"),
        raw.get("tool_name"),
        raw.get("tool"),
        raw.get("name"),
    ):
        if isinstance(candidate, str) and candidate.strip() and _DESTRUCTIVE_TOOL_NAME_RE.search(candidate.strip()):
            return True
    cmd = _extract_tool_command(tool_call)
    if cmd and is_destructive_command(cmd):
        return True
    return False


def _extract_tool_paths(tool_call: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s and s not in seen:
                seen.add(s)
                paths.append(s)

    for loc in tool_call.get("locations") or ():
        if isinstance(loc, dict):
            _add(loc.get("path"))
    raw = tool_call.get("rawInput")
    if isinstance(raw, dict):
        for key in (
            "path",
            "TargetFile",
            "target_file",
            "file_path",
            "AbsolutePath",
            "FilePath",
            "directory",
            "Directory",
            "DirPath",
            "dir_path",
            "target",
            "TargetPath",
            "target_path",
        ):
            _add(raw.get(key))
        for list_key in ("paths", "files", "targets"):
            seq = raw.get(list_key)
            if isinstance(seq, list):
                for item in seq:
                    _add(item)
    return paths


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
    # Catastrophic hard-deny rail (applies before session grants so `allow_always` cannot bypass it):
    # blocks drive/OS/home-root deletions, raw disk wipes, and HKLM/HKCR registry deletion.
    if kind == "execute":
        cmd = _extract_tool_command(tool_call)
        if cmd and is_catastrophic_command(cmd):
            return "deny"
    elif kind == "delete":
        for target_path in _extract_tool_paths(tool_call):
            if _is_catastrophic_delete_target(target_path):
                return "deny"
    if mode == "plan":
        if kind == "execute":
            cmd = _extract_tool_command(tool_call)
            if is_safe_readonly_command(cmd):
                return "allow"
        return "ask"
    if grants.allows(kind):
        return "allow"
    if effective_perm == "auto-accept-edits":
        # Auto guardrail policy: allow normal edits, moves, commands, and tools automatically;
        # allow deleting workspace scratch/cache directories (`temp/`, `.pytest_cache/`, `__pycache__/`, etc.);
        # intercept all other destructive operations.
        if kind == "delete":
            locs = _extract_tool_paths(tool_call)
            if locs and all(_is_safe_cache_delete_target(p, workspace) for p in locs):
                return "allow"
            return "ask"
        if kind in ("edit", "move"):
            return "allow"
        if kind == "execute":
            cmd = _extract_tool_command(tool_call)
            if not cmd or is_destructive_command(cmd, workspace=workspace):
                return "ask"
            return "allow"
        if _is_destructive_tool_call(tool_call):
            return "ask"
        return "allow"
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
