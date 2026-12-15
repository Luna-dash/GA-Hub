"""Shared prompt classification rules for non-user control/inject turns.

Pure Python with zero GA imports so both lightweight adapter modules and
archive projection readers can share identical non-user prompt filtering.
"""
from __future__ import annotations

import re

CONTROL_PROMPTS = frozenset((
    "[GA_CONTINUE] Continue from the interruption. Do not repeat completed work.",
    "[ERROR] Blank response, regenerate and tooluse",
    "[ERROR] Incomplete response. Regenerate and tooluse.",
    "[ERROR] Tool call format invalid; no tool was called. Regenerate using proper tool calls.",
    "[ERROR] max_tokens limit reached. Use multi small steps to do it.",
    "继续上一条回复，从中断处继续，不要重复已经完成的内容。",
))
LEGACY_ERROR_RETRY_RE = re.compile(
    r"上一条回复因可恢复的传输/网络错误（[^（）\r\n]+）中断。"
    r"请自动重试并从中断处继续，不要重复已经完成的内容。"
)
INJECT_PREFIXES = (
    "### [WORKING MEMORY]",
    "[SYSTEM TIPS]",
    "[SYSTEM]",
    "[System]",
    "[DANGER]",
    "### [总结提炼经验]",
    "Continue from where you left off",
)
CONTROL_TAIL_PREFIXES = ("cwd = ", "---", "<global_memory>", "[TIPS]") + INJECT_PREFIXES


def is_control_prompt(content: str) -> bool:
    """Recognize complete emitted templates, not arbitrary user prefixes.

    Old archives do not encode provenance: an exact user quotation of an
    emitted template remains indistinguishable from the original injection.
    Similar prefixes or templates followed by a user question are preserved.
    GA archives the injection together with its runtime context (a leading
    ``cwd = ...`` line, the ``---\\n[PROJECT MODE ...]`` wrapper, or runtime
    ``[DANGER]``/injection headers), so also accept the template as the first
    line when every following line begins with that machine context.
    """
    text = (content or "").strip()
    if text in CONTROL_PROMPTS or LEGACY_ERROR_RETRY_RE.fullmatch(text) is not None:
        return True
    head, _, rest = text.partition("\n")
    head = head.strip()
    if head not in CONTROL_PROMPTS and LEGACY_ERROR_RETRY_RE.fullmatch(head) is None:
        return False
    return rest.lstrip().startswith(CONTROL_TAIL_PREFIXES)


def is_non_user_prompt(content: str) -> bool:
    """True when ``content`` is empty, runtime-injected context, or a control prompt."""
    text = (content or "").strip()
    return not text or text.startswith(INJECT_PREFIXES) or is_control_prompt(text)


def is_tool_runtime_context(content: str) -> bool:
    """True for GA-injected runtime text blocks attached alongside ``tool_result``."""
    text = (content or "").strip()
    return (
        text.startswith("<global_memory>")
        or (text.startswith("cwd =") and "[Memory]" in text)
        or text.startswith("[TIPS]")
    )
