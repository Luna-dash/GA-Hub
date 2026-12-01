"""Unified process supervision facade for GA-Hub.

Wraps :mod:`server.services.child_job` with a clean ``ManagedProcess`` and
``ProcessSupervisor`` surface for spawning, isolating (nested Windows Job
Object), terminating, and introspecting all GA-Hub managed child processes.
"""
from __future__ import annotations

from dataclasses import dataclass
import subprocess
from typing import Any, Optional

from ..process_utils import hidden_process_kwargs
from . import child_job
from .child_job import ProcessGroupHandle


@dataclass
class ManagedProcess:
    """Handle combining a spawned ``Popen`` with its isolated process group."""

    proc: subprocess.Popen
    kind: str
    marker: str
    group: ProcessGroupHandle

    @property
    def pid(self) -> int:
        return int(getattr(self.proc, "pid", 0) or 0)

    def poll(self) -> int | None:
        return self.proc.poll()

    def terminate(self, timeout: float = 3.0) -> bool:
        pid = self.pid
        try:
            return self.group.terminate(pid, timeout=timeout)
        finally:
            child_job.forget(pid)

    def close(self) -> None:
        self.group.close()
        child_job.forget(self.pid)


class ProcessSupervisor:
    """Process-wide facade over :class:`child_job.ChildJob`."""

    @staticmethod
    def spawn(
        cmd: Any,
        *,
        kind: str,
        marker: Optional[str] = None,
        isolated_group: bool = True,
        **popen_kwargs: Any,
    ) -> ManagedProcess:
        eff_marker = marker or child_job._derive_marker(cmd)
        merged_kwargs = dict(popen_kwargs)
        existing_flags = int(merged_kwargs.pop("creationflags", 0) or 0)
        proc = child_job.spawn(
            cmd,
            kind=kind,
            marker=eff_marker,
            **merged_kwargs,
            **hidden_process_kwargs(existing_creationflags=existing_flags),
        )
        group = child_job.create_process_group(proc) if isolated_group else ProcessGroupHandle()
        return ManagedProcess(proc=proc, kind=kind, marker=eff_marker, group=group)

    @staticmethod
    def adopt_existing(
        proc: Any,
        *,
        kind: str,
        marker: str = "",
        register: bool = False,
    ) -> None:
        child_job.adopt_existing(proc, kind=kind, marker=marker, register=register)

    @staticmethod
    def reap_all(timeout: float = 5.0) -> list[int]:
        return child_job.reap_all(timeout=timeout)

    @staticmethod
    def sweep_registry() -> list[int]:
        return child_job.sweep_registry()

    @staticmethod
    def snapshot() -> dict[str, Any]:
        return child_job.snapshot_processes()


def snapshot_processes() -> dict[str, Any]:
    """Return a structured diagnostic snapshot of all managed GA-Hub children."""
    return ProcessSupervisor.snapshot()
