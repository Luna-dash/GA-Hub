"""Daily sync uses synthetic configurations and never accesses real credentials."""
import asyncio
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server.routes import mykey
from server.schemas import MyKeyAutoSyncSettings, MyKeyAutoSyncStatus, MyKeySyncResultResp
from server.services import mykey_auto_sync as auto
from server.services import mykey_service as svc


@pytest.fixture
def config(monkeypatch, tmp_path):
    path = tmp_path / 'synthetic.py'
    path.write_text("oai_config_a = {'name': 'A'}\n", encoding='utf-8')
    monkeypatch.setattr(svc, '_mykey_path', lambda: path)
    return path


def test_checked_fetch_forwards_expected_hash_and_skips_when_unchanged(monkeypatch, config):
    local_sha = auto.fingerprint(config)
    monkeypatch.setattr(
        svc,
        'sync_fetch',
        Mock(return_value={'ok': True, 'action': 'fetch', 'path': str(config), 'returncode': 0, 'stdout': '[fetch] 已是最新', 'stderr': '', 'changed': False}),
    )
    result = auto.checked_fetch()
    assert not result['changed']
    MyKeySyncResultResp(**result)
    svc.sync_fetch.assert_called_once_with(expected_sha256=local_sha, check_only_if_unchanged=True)


def test_checked_fetch_propagates_update_when_changed(monkeypatch, config):
    local_sha = auto.fingerprint(config)
    monkeypatch.setattr(
        svc,
        'sync_fetch',
        Mock(return_value={'ok': True, 'action': 'fetch', 'path': str(config), 'returncode': 0, 'stdout': '[fetch] updated', 'stderr': '', 'changed': True}),
    )
    assert auto.checked_fetch()['changed']
    svc.sync_fetch.assert_called_once_with(expected_sha256=local_sha, check_only_if_unchanged=True)


def test_schedule_noon_catchup_and_persisted_daily_dedup(monkeypatch, tmp_path):
    now = [datetime(2026, 11, 5, 11, 59, tzinfo=timezone.utc)]
    runtime = Mock()
    path = tmp_path / 'state.json'
    fetch = Mock(return_value={'changed': False})
    monkeypatch.setattr(auto, 'checked_fetch', fetch)
    service = auto.MykeyAutoSync(scheduler_runtime=runtime, path=path, now=lambda: now[0])
    assert not service.status()['enabled']
    service.configure(True)
    service.start()
    runtime.add_job.assert_called_once()
    service.tick()
    fetch.assert_not_called()
    now[0] = now[0].replace(hour=12)
    service.tick()
    service.tick()
    fetch.assert_called_once()
    assert service.status()['result'] == 'unchanged'
    MyKeyAutoSyncStatus(**service.status())
    assert service.shutdown()
    restarted = auto.MykeyAutoSync(scheduler_runtime=runtime, path=path, now=lambda: now[0])
    restarted.start()
    restarted.tick()
    assert fetch.call_count == 1
    now[0] = now[0].replace(day=6, hour=16)
    restarted.tick()
    assert fetch.call_count == 2
    restarted.configure(False)
    restarted.shutdown()
    assert not auto.MykeyAutoSync(scheduler_runtime=runtime, path=path).state['enabled']


def test_notify_mode_reports_update_without_overwriting_local(monkeypatch, tmp_path):
    status_fn = Mock(return_value={
        'in_sync': False,
        'remote_exists': True,
        'remote_meta': {'version': 9},
    })
    fetch = Mock()
    monkeypatch.setattr(svc, 'sync_status', status_fn)
    monkeypatch.setattr(auto, 'checked_fetch', fetch)

    service = auto.MykeyAutoSync(
        scheduler_runtime=Mock(),
        path=tmp_path / 'state.json',
        now=lambda: datetime(2026, 11, 5, 16, tzinfo=timezone.utc),
    )
    service.configure(True, mode='notify')
    service.start()
    service.tick()
    fetch.assert_not_called()
    status = service.status()
    assert status['mode'] == 'notify'
    assert status['result'] == 'update_available'
    assert 'v9' in status['message']


@pytest.mark.parametrize('outcome', ['updated', 'error'])
def test_updates_and_failure_status_are_persisted(monkeypatch, tmp_path, outcome):
    fetch = Mock(return_value={'changed': True}, side_effect=RuntimeError('secret') if outcome == 'error' else None)
    monkeypatch.setattr(auto, 'checked_fetch', fetch)
    service = auto.MykeyAutoSync(scheduler_runtime=Mock(), path=tmp_path / 'state.json',
                                now=lambda: datetime(2026, 11, 5, 16, tzinfo=timezone.utc))
    service.configure(True)
    service.start()
    service.tick()
    service.tick()
    assert fetch.call_count == 1
    status = service.status()
    assert status['result'] == outcome and not status['running']
    assert bool(status['last_updated']) == (outcome == 'updated')
    assert 'secret' not in service.path.read_text('utf-8')


def test_disabled_stopped_and_inflight_do_not_start_work(monkeypatch, tmp_path):
    fetch = Mock()
    monkeypatch.setattr(auto, 'checked_fetch', fetch)
    service = auto.MykeyAutoSync(scheduler_runtime=Mock(), path=tmp_path / 'state.json',
                                now=lambda: datetime(2026, 11, 5, 16, tzinfo=timezone.utc))
    service.tick()
    service.start()
    service.configure(False)
    service.tick()
    service.configure(True)
    service.running = True
    service.tick()
    assert service.shutdown() is False
    fetch.assert_not_called()


def test_auto_routes_use_owned_service(tmp_path):
    service = auto.MykeyAutoSync(scheduler_runtime=Mock(), path=tmp_path / 'state.json')
    app = SimpleNamespace(state=SimpleNamespace(services=SimpleNamespace(mykey_sync=service)))
    request = Request({'type': 'http', 'app': app})
    assert not asyncio.run(mykey.auto_sync_status(request))['enabled']
    assert asyncio.run(mykey.auto_sync_settings(request, MyKeyAutoSyncSettings(enabled=True, mode='notify')))['mode'] == 'notify'
    assert not asyncio.run(mykey.auto_sync_settings(request, MyKeyAutoSyncSettings(enabled=False)))['enabled']
    app.state.services.mykey_sync = None
    with pytest.raises(HTTPException) as exc:
        asyncio.run(mykey.auto_sync_status(request))
    assert exc.value.status_code == 503


def test_concurrent_edit_during_fetch_is_not_overwritten(monkeypatch, config, tmp_path):
    original = auto.fingerprint(config)

    def fetch(base_url, target, **kwargs):
        assert target != config and not target.exists()
        target.write_text("oai_config_cloud = {'name': 'Cloud'}\n", encoding='utf-8')
        config.write_text("oai_config_local = {'name': 'Local edit'}\n", encoding='utf-8')
        return {'returncode': 0, 'changed': True, 'stdout': '', 'stderr': ''}

    monkeypatch.setattr(svc._paths, 'ADMIN_DATA', tmp_path)
    monkeypatch.setattr(svc, '_sync_base_url', lambda: 'https://synthetic.invalid')
    monkeypatch.setattr(svc.mykey_sync_client, 'fetch_mykey', fetch)
    backup, reload = Mock(), Mock()
    monkeypatch.setattr(svc, '_backup_current', backup)
    monkeypatch.setattr(svc, '_trigger_reload', reload)
    with pytest.raises(svc.MykeyHttpError) as exc:
        svc.sync_fetch(expected_sha256=original)
    assert exc.value.status_code == 409
    assert 'Local edit' in config.read_text('utf-8')
    backup.assert_not_called()
    reload.assert_not_called()
