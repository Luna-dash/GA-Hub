"""History list metrics: human dialogues are not native model turns."""
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routes import conversations
from server.services import archive_messages, archive_summary_cache

pytestmark = pytest.mark.requires_ga


def prompt(text: str) -> str:
    import json
    return '=== Prompt ===\n' + json.dumps({'role': 'user', 'content': [{'type': 'text', 'text': text}]}) + '\n'


def response() -> str:
    return "=== Response ===\n[{'type': 'text', 'text': 'answer'}]\n"


def test_counts_include_tools_and_retries_only_in_model_turns(tmp_path: Path):
    archive = tmp_path / 'history.txt'
    archive.write_text(
        prompt('question one') + response()
        + '=== Prompt ===\n{"type":"tool_result","content":"question fake"}\n' + response()
        + prompt('[ERROR] Incomplete response. Regenerate and tooluse.') + response()
        + prompt('question two') + response(), encoding='utf-8',
    )
    assert archive_messages.read_archive_counts(archive) == (2, 4)
    # Unchanged archives reuse the index; don't decode/project every list refresh.
    with mock.patch.object(archive_messages, '_extract_ui_messages_from_text', side_effect=AssertionError('cache miss')):
        assert archive_messages.read_archive_counts(archive) == (2, 4)
    # Pending input is a human dialogue but not a completed model turn.
    with archive.open('a', encoding='utf-8') as out:
        out.write(prompt('pending question'))
    assert archive_messages.read_archive_counts(archive) == (3, 4)
    with archive.open('a', encoding='utf-8') as out:
        out.write(response())
    assert archive_messages.read_archive_counts(archive) == (3, 5)


@pytest.mark.parametrize('append_reply', [False, True])
def test_legacy_disk_index_is_rebuilt_without_discarding_summaries(tmp_path, monkeypatch, append_reply):
    archive = tmp_path / 'legacy.txt'
    archive.write_text(prompt('one') + response() + prompt('two') + response() + prompt('pending'),
                       encoding='utf-8')
    db = tmp_path / 'cache.sqlite3'
    monkeypatch.setattr(archive_summary_cache, '_db_path', lambda: db)
    # Seed the persisted pre-fix format: v3 did not count the pending prompt.
    assert archive_messages.read_archive_counts(archive) == (3, 2)
    index = archive_messages._archive_index(archive)
    payload = archive_messages._serialize_archive_index(index)
    payload['dialogue_count'] = 2
    summaries = [{'role': 'user'}]
    archive_summary_cache.save_cached_group_summaries([('group', summaries)])
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE archive_indexes SET schema_version=3, payload=?',
                     (archive_summary_cache._pack(payload),))
    if append_reply:
        with archive.open('a', encoding='utf-8') as out:
            out.write(response())
    archive_messages._build_archive_index.cache_clear()
    with mock.patch.object(archive_messages, '_compute_archive_index',
                           wraps=archive_messages._compute_archive_index) as scan:
        assert archive_messages.read_archive_counts(archive) == (3, 3 if append_reply else 2)
        scan.assert_called_once_with(str(archive.resolve()), prev_idx=None)
    assert archive_summary_cache.load_cached_group_summaries(['group']) == {'group': summaries}
    archive_messages._build_archive_index.cache_clear()
    with mock.patch.object(archive_messages, '_compute_archive_index', side_effect=AssertionError('cache miss')):
        assert archive_messages.read_archive_counts(archive) == (3, 3 if append_reply else 2)


def test_empty_and_missing_archive_counts(tmp_path: Path):
    archive = tmp_path / 'empty.txt'
    archive.touch()
    assert archive_messages.read_archive_counts(archive) == (0, 0)
    with pytest.raises(archive_messages.HistoryUnavailableError):
        archive_messages.read_archive_counts(tmp_path / 'missing.txt')


def test_list_returns_cached_counts_without_parsing_uncached_archives(tmp_path: Path, monkeypatch):
    archive_messages._COUNTS_CACHE.clear()
    paths = [tmp_path / f'{i}.txt' for i in range(3)]
    for path in paths:
        path.write_text(prompt('hello') + response() + prompt('next') + response(), encoding='utf-8')
    monkeypatch.setattr(conversations, 'list_archive_sessions', lambda: [
        (str(path), 0, '', 0) for path in paths
    ])
    monkeypatch.setattr(conversations, '_bound_session_id', lambda _: None)
    monkeypatch.setattr(conversations._metadata, 'title_for_archive', lambda _: 'Title')
    monkeypatch.setattr(conversations, '_conversation_source', lambda _: 'local')
    app = FastAPI()
    app.include_router(conversations.router)
    client = TestClient(app)

    uncached = client.get('/api/conversations?offset=1&limit=1')
    assert uncached.status_code == 200
    row = uncached.json()['items'][0]
    assert row['dialogue_count'] is None and row['turn_count'] is None

    # Opening the detail endpoint warms the summary counts cache without list-side parsing.
    monkeypatch.setattr(conversations, 'archive_session_by_id', lambda cid: (str(paths[1]), 0, '', 0) if cid == '1.txt' else None)
    detail = client.get('/api/conversations/1.txt')
    assert detail.status_code == 200

    warmed = client.get('/api/conversations?offset=1&limit=1')
    assert warmed.status_code == 200
    warmed_row = warmed.json()['items'][0]
    assert (warmed_row['dialogue_count'], warmed_row['turn_count']) == (2, 2)


def test_list_missing_archive_counts_are_unknown(monkeypatch):
    monkeypatch.setattr(conversations, 'list_archive_sessions', lambda: [('missing.txt', 0, '', 1)])
    monkeypatch.setattr(conversations, '_bound_session_id', lambda _: None)
    monkeypatch.setattr(conversations._metadata, 'title_for_archive', lambda _: 'Title')
    monkeypatch.setattr(conversations, '_conversation_source', lambda _: 'local')
    app = FastAPI()
    app.include_router(conversations.router)
    result = TestClient(app).get('/api/conversations')
    assert result.status_code == 200
    row = result.json()['items'][0]
    assert row['dialogue_count'] is None and row['turn_count'] is None
