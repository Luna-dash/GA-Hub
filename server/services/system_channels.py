"""Background producers as system sessions on the single chat chain.

Scheduled tasks own a stable ``kind="system"`` session row and enter the SAME
``SessionCoordinator`` as web sessions, so one admission gate and one abort
semantics cover the whole hub.

A system session is deliberately invisible in the default session list
(``GET /api/sessions`` hides ``kind="system"`` unless asked otherwise): it is
plumbing for unattended producers, not something a user chats into.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

# Under TYPE_CHECKING not for a cycle but so this lightweight module
# never pulls the agent_service GA-bootstrap chain into its importers.
if TYPE_CHECKING:  # pragma: no cover
    from .agent_service import StreamHandle
    from .session_coordinator import SessionCoordinator
    from .session_metadata import SessionMetadataStore

log = logging.getLogger(__name__)

# Stable, self-describing session ids. The id IS the channel key so the row is
# idempotent across restarts (ensure() is a no-op once it exists).
SYSTEM_CHANNEL_TITLES: dict[str, str] = {
    "scheduled_task": "定时任务",
}


def system_session_id(channel: str) -> str:
    return f"system-{channel}"


class SystemChannel:
    """One background producer's session-scoped submission surface."""

    def __init__(
        self,
        channel: str,
        *,
        coordinator: Callable[[], "SessionCoordinator"],
        store: "SessionMetadataStore",
        llm_key_resolver: Callable[[dict], str | None],
    ) -> None:
        if channel not in SYSTEM_CHANNEL_TITLES:
            raise ValueError(f"unknown system channel: {channel}")
        self.channel = channel
        self._coordinator_factory = coordinator
        self._store = store
        self._llm_key_resolver = llm_key_resolver

    @property
    def session_id(self) -> str:
        return system_session_id(self.channel)

    @property
    def title(self) -> str:
        return SYSTEM_CHANNEL_TITLES[self.channel]

    def _ensure_row(self) -> dict[str, Any]:
        row, created = self._store.ensure(
            self.session_id, title=self.title, kind="system"
        )
        if created:
            log.info("created system session for channel %s", self.channel)
        return row

    def submit(
        self,
        text: str,
        *,
        source: str,
        images: list[str] | None = None,
        llm_key: str | None = None,
    ) -> "StreamHandle":
        """Admit one task through the shared coordinator; return its stream."""
        coordinator = self._coordinator_factory()
        self._ensure_row()
        row = self._store.get(self.session_id)
        llm_key = llm_key or self._llm_key_resolver(row)
        _, handle = coordinator.submit_stream(
            text,
            session_id=self.session_id,
            source=source,
            images=images,
            llm_key=llm_key,
        )
        return handle


class SystemChannels:
    """Registry of the hub's system channels (one per background producer)."""

    def __init__(
        self,
        *,
        coordinator: Callable[[], "SessionCoordinator"],
        store: "SessionMetadataStore",
        llm_key_resolver: Callable[[dict], str | None],
    ) -> None:
        self._coordinator = coordinator
        self._store = store
        self._llm_key_resolver = llm_key_resolver
        self._channels: dict[str, SystemChannel] = {}

    @property
    def store(self) -> "SessionMetadataStore":
        return self._store

    def channel(self, channel: str) -> SystemChannel:
        if channel not in self._channels:
            self._channels[channel] = SystemChannel(
                channel,
                coordinator=self._coordinator,
                store=self._store,
                llm_key_resolver=self._llm_key_resolver,
            )
        return self._channels[channel]
