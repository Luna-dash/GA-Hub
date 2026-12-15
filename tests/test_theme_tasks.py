"""Theme task metadata and run-metrics regression tests (isolated persistence)."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from server.routes import sessions
from server.error_mapping import install_error_handlers
from server.services.session_lifecycle import SessionLifecycle
from server.services.session_metadata import SessionMetadataStore
from server.services import theme_task_runs as metrics


def test_convert_persist_restore(tmp_path):
    store = SessionMetadataStore(tmp_path)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    app.state.session_lifecycle = SessionLifecycle(store=store)
    with TestClient(app) as c:
        sid = c.post('/api/sessions', json={'title': 'daily check'}).json()['id']
        config = {'instruction': 'Report only; make no changes', 'description': 'check'}
        r = c.patch(f'/api/sessions/{sid}', json={'theme_task': config})
        assert r.status_code == 200
        assert SessionMetadataStore(tmp_path).get(sid)['theme_task'] == config
        # A theme task MUST NOT silently inherit a global/default model.
        app.state.session_lifecycle._runtime_llm_key = 'default-model'
        r = c.post(f'/api/sessions/{sid}/theme-run', json={'text': config['instruction']})
        assert r.status_code == 409
        assert 'llm_unconfirmed' in r.text
        assert c.get(f'/api/sessions/{sid}/theme-run').status_code == 200
        assert c.patch(f'/api/sessions/{sid}', json={'theme_task': None}).status_code == 200
        assert SessionMetadataStore(tmp_path).get(sid)['theme_task'] is None
        assert c.post(f'/api/sessions/{sid}/theme-run', json={'text': 'test'}).status_code == 409


def test_theme_settings_survive_repeated_moves_and_store_reload(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, 'discard', lambda _: None)
    app = FastAPI()
    app.include_router(sessions.router)
    app.state.session_lifecycle = SessionLifecycle(store=SessionMetadataStore(tmp_path))
    with TestClient(app) as c:
        sid = c.post('/api/sessions', json={'title': 'daily check'}).json()['id']
        path = f'/api/sessions/{sid}'
        for config in (
            {'instruction': 'Check status', 'description': 'Daily check'},
            {'instruction': 'Check metrics', 'description': ''},
        ):
            assert c.patch(path, json={'theme_task': config}).json()['theme_task'] == config
            for _ in range(2):
                moved = c.patch(path, json={'theme_task': None}).json()
                assert moved['theme_task'] is None
                assert moved['previous_theme_task'] == config
            app.state.session_lifecycle = SessionLifecycle(store=SessionMetadataStore(tmp_path))
            session = next(row for row in c.get('/api/sessions').json()['items'] if row['id'] == sid)
            assert session['theme_task'] is None
            assert session['previous_theme_task'] == config
            restored = c.patch(path, json={'theme_task': session['previous_theme_task']}).json()
            assert restored['theme_task'] == config


def test_metrics_deduplicate_and_freeze(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    metrics.begin('s', 'r', 'assignment')
    metrics.turn('s', 'r', 'stream', 1)
    metrics.turn('s', 'r', 'stream', 1)
    metrics.turn('s', 'r', 'stream', 2)
    metrics.model_snapshot('s', 'r', 'actual/model')
    metrics.finish('s', 'r', 'completed', 'verified report')
    row = metrics.get('s')
    assert row['turns'] == 2
    assert row['finished_at'] >= row['started_at']
    assert row['report'] == 'verified report'
    assert row['model_name'] == 'actual/model'
    assert 'turn_ids' not in row
    metrics.finish('s', 'old-run', 'failed', 'wrong')
    assert metrics.get('s')['report'] == 'verified report'
    metrics.begin('s', 'r2', 'assignment')
    assert metrics.get('s')['interrupted'] is True
    assert metrics.get('s', 'r2')['outcome'] is None


def test_metrics_io_failure_never_breaks_chat(monkeypatch):
    def fail(*args):
        raise OSError('disk unavailable')
    monkeypatch.setattr(metrics, '_write', fail)
    assert metrics.begin('s', 'r', 'm') is None


def test_untracked_callbacks_never_read_or_write_metrics(monkeypatch):
    def fail(*args):
        raise AssertionError('ordinary sessions must not touch theme storage')
    monkeypatch.setattr(metrics, '_read', fail)
    monkeypatch.setattr(metrics, '_write', fail)
    metrics.turn('ordinary', 'r', 'stream', 1)
    metrics.model_snapshot('ordinary', 'r', 'model')
    metrics.finish('ordinary', 'r', 'completed', 'reply')


def test_discard_blocks_late_callbacks_and_removes_report(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    metrics.begin('s', 'r', 'model')
    metrics.discard('s')
    metrics.turn('s', 'r', 'stream', 1)
    metrics.finish('s', 'r', 'completed', 'late reply')
    assert metrics.get('s') is None


def test_new_run_ignores_old_callbacks(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    metrics.begin('s', 'old', 'model')
    metrics.begin('s', 'new', 'model')
    metrics.turn('s', 'old', 'stream', 1)
    metrics.finish('s', 'old', 'failed', 'old reply')
    assert metrics.get('s', 'new')['run_id'] == 'new'
    assert metrics.get('s', 'new')['turns'] == 0
    assert metrics.get('s', 'new')['report'] == ''


def test_corrupt_theme_runs_quarantined_and_finished_rows_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics._paths, 'ADMIN_DATA', tmp_path)
    store_file = tmp_path / 'session_metadata' / 'theme_runs.json'
    store_file.parent.mkdir(parents=True, exist_ok=True)
    store_file.write_text('{bad-json', encoding='utf-8')

    assert metrics.get('missing') is None
    assert len(list(store_file.parent.glob('theme_runs.json.corrupt.*.bak'))) == 1
    assert not store_file.exists()

    rows = {
        f's-{i:03d}': {
            'session_id': f's-{i:03d}',
            'run_id': f'r-{i:03d}',
            'started_at': float(i),
            'finished_at': float(i + 1),
            'turns': 1,
            'turn_ids': [],
            'model_key': 'm',
            'model_name': 'm',
            'outcome': 'completed',
            'report': '',
        }
        for i in range(510)
    }
    rows['active'] = {
        'session_id': 'active',
        'run_id': 'r-active',
        'started_at': 1.0,
        'finished_at': None,
        'turns': 0,
        'turn_ids': [],
        'model_key': 'm',
        'model_name': 'm',
        'outcome': None,
        'report': '',
    }
    metrics._write(rows)
    saved = metrics._read()
    assert 'active' in saved
    assert len(saved) == 501
    assert 's-000' not in saved
    assert 's-509' in saved


def test_direct_create_theme_task_and_schedule_lifecycle(tmp_path):
    from types import SimpleNamespace
    from unittest import mock
    from apscheduler.schedulers.background import BackgroundScheduler
    from server.services.app_services import AppServices
    from server.services.scheduler_host import SchedulerHost
    from server.services.session_coordinator import AgentBusyError
    from server.services.theme_scheduler import ThemeScheduleService

    store = SessionMetadataStore(tmp_path)
    lifecycle = SessionLifecycle(store=store)
    sched_runtime = BackgroundScheduler()
    host = SchedulerHost(lambda: sched_runtime)
    host.register('theme_tasks', lambda: ThemeScheduleService(lifecycle, scheduler_runtime=host.runtime))
    # Initialize service without starting background thread.
    svc = ThemeScheduleService(lifecycle, scheduler_runtime=sched_runtime)
    svc.start()
    host._registrations[0].service = svc

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(sessions.router)
    app.state.session_lifecycle = lifecycle
    app.state.services = AppServices(scheduler_host=host)

    with TestClient(app) as c:
        # Invalid cron is rejected with 422 before creating a session.
        bad = c.post('/api/sessions', json={
            'title': 'bad cron',
            'llm_key': 'model',
            'theme_task': {
                'instruction': 'hello',
                'schedule': {'enabled': True, 'type': 'cron', 'cron': 'not-a-cron'},
            },
        })
        assert bad.status_code == 422
        assert store.list() == []

        # Direct creation persists theme_task + registers APScheduler job with 6h grace + coalesce.
        created = c.post('/api/sessions', json={
            'title': '每日摘要',
            'llm_key': 'model-a',
            'theme_task': {
                'instruction': '总结今日重点',
                'description': '自动汇总',
                'schedule': {'enabled': True, 'type': 'cron', 'cron': '0 9 * * *', 'interval_minutes': 60},
            },
        })
        assert created.status_code == 201
        sid = created.json()['id']
        job = sched_runtime.get_job(f'theme_{sid}')
        assert job is not None
        assert job.misfire_grace_time == 6 * 3600
        assert job.coalesce is True

        # Firing submits directly into the session via coordinator.
        fake_coord = SimpleNamespace(submit=mock.Mock())
        with mock.patch.object(lifecycle, 'coordinator', return_value=fake_coord):
            assert svc._fire(sid) is True
            fake_coord.submit.assert_called_once_with(
                '总结今日重点',
                session_id=sid,
                source='theme_schedule',
                llm_key='model-a',
            )
            # Busy session skips cleanly without crashing.
            fake_coord.submit.side_effect = AgentBusyError(sid, 'r1', reason='session_active')
            assert svc._fire(sid) is False

        # Disabling schedule or moving back removes the APScheduler job.
        disabled = c.patch(f'/api/sessions/{sid}', json={
            'theme_task': {
                'instruction': '总结今日重点',
                'description': '自动汇总',
                'schedule': {'enabled': False, 'type': 'cron', 'cron': '0 9 * * *', 'interval_minutes': 60},
            },
        })
        assert disabled.status_code == 200
        assert sched_runtime.get_job(f'theme_{sid}') is None

        # Re-enable with interval, then delete session -> job removed.
        reenabled = c.patch(f'/api/sessions/{sid}', json={
            'theme_task': {
                'instruction': '总结今日重点',
                'schedule': {'enabled': True, 'type': 'interval', 'interval_minutes': 30},
            },
        })
        assert reenabled.status_code == 200
        assert sched_runtime.get_job(f'theme_{sid}') is not None
        assert c.delete(f'/api/sessions/{sid}').status_code == 204
        assert sched_runtime.get_job(f'theme_{sid}') is None
        assert svc.shutdown() is True
