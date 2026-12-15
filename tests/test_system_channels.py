"""System channels: background producers entering the merged chat chain."""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from server.services.session_metadata import SessionMetadataStore
from server.services.system_channels import (
    SYSTEM_CHANNEL_TITLES,
    SystemChannel,
    SystemChannels,
    system_session_id,
)


@dataclass
class FakeHandle:
    stream_id: str = "stream-1"
    finished: bool = False


class FakeCoordinator:
    def __init__(self) -> None:
        self.stream_calls: list[dict] = []

    def submit_stream(self, text: str, **kwargs):
        self.stream_calls.append({"text": text, **kwargs})
        return object(), FakeHandle()


@pytest.fixture()
def store(tmp_path) -> SessionMetadataStore:
    return SessionMetadataStore(base_dir=tmp_path)


def _channel(store: SessionMetadataStore, coordinator: FakeCoordinator) -> SystemChannel:
    return SystemChannel(
        "scheduled_task",
        coordinator=lambda: coordinator,
        store=store,
        llm_key_resolver=lambda row: "resolved-key" if row.get("llm_key") is None else row["llm_key"],
    )


def test_system_session_id_is_stable_and_prefixed() -> None:
    assert system_session_id("scheduled_task") == "system-scheduled_task"
    assert set(SYSTEM_CHANNEL_TITLES) == {"scheduled_task"}


def test_unknown_channel_is_rejected(store: SessionMetadataStore) -> None:
    coordinator = FakeCoordinator()
    with pytest.raises(ValueError):
        SystemChannel(
            "feishu",
            coordinator=lambda: coordinator,
            store=store,
            llm_key_resolver=lambda row: None,
        )


def test_submit_creates_system_row_once_and_routes_through_coordinator(
    store: SessionMetadataStore,
) -> None:
    coordinator = FakeCoordinator()
    channel = _channel(store, coordinator)

    handle = channel.submit("hello", source="scheduled_task")

    row = store.get("system-scheduled_task")
    assert row["kind"] == "system"
    assert row["title"] == "定时任务"
    # Routing: same session id every time, resolved llm key, original source tag.
    assert coordinator.stream_calls == [
        {
            "text": "hello",
            "session_id": "system-scheduled_task",
            "source": "scheduled_task",
            "images": None,
            "llm_key": "resolved-key",
        }
    ]
    assert handle.stream_id == "stream-1"

    channel.submit("again", source="scheduled_task")
    rows = [r for r in store.list() if r["id"] == "system-scheduled_task"]
    assert len(rows) == 1


def test_system_channels_registry_caches_channels(store: SessionMetadataStore) -> None:
    coordinator = FakeCoordinator()
    registry = SystemChannels(
        coordinator=lambda: coordinator,
        store=store,
        llm_key_resolver=lambda row: None,
    )
    assert registry.channel("scheduled_task") is registry.channel("scheduled_task")
    assert registry.channel("scheduled_task").session_id == "system-scheduled_task"
