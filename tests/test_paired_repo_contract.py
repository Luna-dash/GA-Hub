"""Paired-checkout contract tests without importing GA runtime code.

Hub consumes two GA-side declarations that live in the *other* checkout:

* the native archive block format — Hub slices archives inside bounded byte
  windows itself, because the bridge only projects whole archives;
* the failure copy Hub matches to tell "unreadable archive" (rotate it) from
  "occupied / transient" (raise).

Each is asserted against the paired GA source here so a GA change fails a named
test, instead of silently degrading a feature. Every test skips when no paired
checkout is present (e.g. CI without GA).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server import _paths


ROOT = Path(__file__).resolve().parents[1]


pytestmark = pytest.mark.requires_ga


def _ga_root() -> Path:
    return Path(_paths.GA_ROOT) if _paths.GA_ROOT else ROOT.parent / "GA"


def _require(checkout_relative: str) -> Path:
    path = _ga_root() / checkout_relative
    try:
        exists = path.is_file()
    except OSError:
        exists = False
    if not exists:
        pytest.skip(f"requires a paired GA checkout ({checkout_relative})")
    return path


def _literal_assignments(path: Path) -> dict[str, object]:
    tree = ast.parse(path.read_text("utf-8"), filename=str(path))
    values = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name):
            try:
                values[target.id] = ast.literal_eval(node.value)
            except (TypeError, ValueError):
                pass
    return values


def test_hub_matches_the_ga_failure_copy_it_classifies():
    """``_CONTENT_FAILURE_MARKERS`` decides rotate-vs-raise for a bad archive.

    Hub has no structured failure reason from GA (``continue_inplace`` returns
    ``(message, ok)``), so it matches GA's copy. Reword the copy in GA and this
    fails, which is the point: without the pin the same change silently turns
    "rotate the unreadable archive" into "refuse to open the session forever".
    """
    markers = _literal_assignments(
        ROOT / "server" / "services" / "session_runtime_factory.py"
    )["_CONTENT_FAILURE_MARKERS"]
    assert markers, "marker list vanished — update this pin"

    frontends = _ga_root() / "frontends"
    if not frontends.is_dir():
        pytest.skip("requires a paired GA checkout (frontends/)")
    haystack = "\n".join(
        path.read_text("utf-8", errors="replace")
        for path in sorted(frontends.glob("*.py"))
    )
    missing = [marker for marker in markers if marker not in haystack]
    assert not missing, (
        "GA no longer produces this failure copy, so Hub cannot tell an "
        f"unreadable archive from a transient failure: {missing}"
    )


def _regex_pattern(path: Path, constant: str) -> str:
    """The literal pattern compiled into a module-level ``re.compile`` constant."""
    tree = ast.parse(path.read_text("utf-8"), filename=str(path))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == constant
        ):
            call = node.value
            assert isinstance(call, ast.Call) and call.args, f"{constant} is not re.compile"
            pattern = call.args[0]
            assert isinstance(pattern, ast.Constant) and isinstance(pattern.value, str)
            return pattern.value
    raise AssertionError(f"{constant} not found in {path}")


def test_hub_archive_block_format_matches_the_ga_writer():
    """Hub slices ``model_responses`` blocks itself, inside byte windows.

    The registered archive bridge projects a whole archive; Hub needs a bounded
    window (multi-GB logs), so the block header spelling is a real dependency on
    GA's writer. This asserts the header the *parser* requires, not merely that
    the bytes appear somewhere in the file, and pins it against GA's writer — a
    format change fails here rather than quietly emptying session previews and
    archive search.
    """
    headers = ("=== Prompt ===", "=== Response ===")
    source = ROOT / "server" / "services" / "archive_messages.py"
    parser = _regex_pattern(source, "_PROMPT_BLOCK_RE")
    # The parser anchors on the Prompt header and treats either header as the
    # end of a block, so only the opener has to appear verbatim.
    assert "=== Prompt ===" in parser, (
        f"Hub's block parser no longer matches the block header: {parser!r}"
    )

    # Hub also *writes* whole blocks: its synthetic probes are appended to the
    # archive for GA to read back, so both headers must stay recognizable in
    # both directions.
    unparsed = [
        header for header in headers if header not in source.read_text("utf-8")
    ]
    assert not unparsed, f"Hub stopped emitting block headers: {unparsed}"

    writer = _require("frontends/worldline.py").read_text("utf-8")
    missing = [header for header in headers if header not in writer]
    assert not missing, (
        f"GA's archive writer renamed a block header Hub parses: {missing}"
    )
