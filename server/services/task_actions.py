"""Administrator-owned allowlist for model-free Gyra tasks.

The API exposes argument metadata, never executable paths, and cannot edit
this registry. Actions run under the Gyra OS account, not in a sandbox.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from threading import Event

from ..process_utils import hidden_process_kwargs
from ..task_action_config import ACTION_ID_PATTERN, ActionRegistration
from . import child_job

_LOG_LIMIT = 64 * 1024


class ActionRegistry:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict[str, ActionRegistration]:
        try:
            content = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError:
            raise ValueError("cannot read action registry") from None
        try:
            rows = json.loads(content)
            if not isinstance(rows, dict) or not all(ACTION_ID_PATTERN.fullmatch(key) for key in rows):
                raise ValueError("invalid action IDs")
            return {key: ActionRegistration.model_validate(row) for key, row in rows.items()}
        except ValueError:
            raise ValueError("invalid action registry; check task_actions.json") from None

    def public(self) -> list[dict]:
        return [dict(id=key, label=entry.label, parameters=entry.parameters,
                     timeout_seconds=entry.timeout_seconds) for key, entry in sorted(self._load().items())]

    def resolve(self, action_id: str, args: dict[str, str]) -> tuple[ActionRegistration, list[str]]:
        entry = self._load().get(action_id)
        if entry is None:
            raise ValueError("action is not registered")
        # Windows may implicitly invoke cmd.exe for .bat/.cmd even with
        # shell=False. Require real executables; scripts use an interpreter.
        if entry.executable.suffix.lower() in {".bat", ".cmd", ".ps1"} or not entry.executable.is_file() or not entry.cwd.is_dir():
            raise ValueError("registered action executable or working directory is unavailable")
        return entry, entry.command(args)


def execute(
    entry: ActionRegistration, command: list[str], stop: Event, *, shutdown: Event | None = None,
) -> tuple[str, int | None, str]:
    """Read merged output continuously, retaining only a bounded log prefix."""
    import threading

    proc = child_job.spawn(
        command,
        kind="scheduled_action",
        marker=str(entry.executable),
        cwd=entry.cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        shell=False,
        **hidden_process_kwargs(),
    )
    group = child_job.create_process_group(proc)
    captured = bytearray()
    truncated = False

    def drain() -> None:
        nonlocal truncated
        assert proc.stdout is not None
        with proc.stdout:
            while chunk := proc.stdout.read1(8192):
                remaining = _LOG_LIMIT - len(captured)
                captured.extend(chunk[:remaining])
                truncated |= len(chunk) > remaining

    reader = threading.Thread(target=drain, name="task-action-output", daemon=True)
    reader.start()
    status = "done"
    deadline = time.monotonic() + entry.timeout_seconds
    try:
        while proc.poll() is None:
            if stop.wait(min(0.1, max(0, deadline - time.monotonic()))) or (shutdown and shutdown.is_set()):
                status = "cancelled"
                break
            if time.monotonic() >= deadline:
                status = "timeout"
                break
        if status != "done" and proc.poll() is None:
            group.terminate(proc.pid, timeout=1)
            if proc.poll() is None:
                proc.kill()
        code = proc.wait(timeout=2)
        if status == "done" and code != 0:
            status = "error"
    finally:
        group.close()
        if proc.poll() is not None:
            child_job.forget(proc.pid)
        reader.join(timeout=0.5)
    result = captured.decode("utf-8", errors="replace")
    if truncated or reader.is_alive():
        result += "\n[output truncated]"
    return status, code, result
