"""Local-only Nova setup and connector lifecycle contracts."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from server.routes.nova import build_nova_router
from server.services.nova_service import NovaService


class NovaComponentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.component = NovaService()
        self.component.connector = SimpleNamespace(STATE=Path(self.tmp.name), identity=lambda: 'a'*24,
            win32cred=SimpleNamespace(CredDelete=Mock()), credential_target=lambda s: 'target')
        app = FastAPI()
        app.include_router(build_nova_router(self.component))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_frozen_artifact_roots_use_configured_deliverables_not_bundle(self):
        import server._paths as paths
        connector = SimpleNamespace()
        component = NovaService()
        configured = Path(self.tmp.name) / 'actual-ga' / 'temp'
        with patch('server.services.nova_service.importlib.import_module', return_value=connector), \
             patch.object(paths, 'ga_deliverables_dir', return_value=configured), \
             patch.object(sys, 'frozen', True, create=True), \
             patch.object(sys, '_MEIPASS', str(Path(self.tmp.name) / 'bundle'), create=True), \
             patch.object(sys, 'path', list(sys.path)):
            self.assertIs(component.load(), connector)
        self.assertEqual(connector.ARTIFACT_ROOTS, (configured,))

    def test_local_status_and_csrf(self):
        self.assertEqual(self.client.get('/nova/status').json()['device'], 'a'*24)
        self.assertEqual(self.client.post('/nova/pause', json={}).status_code, 403)
        self.assertEqual(self.client.post('/nova/pause', json={}, headers={
            'Origin': 'https://evil.example', 'X-Nova-Local': self.component.nonce}).status_code, 403)

    def test_remote_configuration_blocked(self):
        app=FastAPI();app.include_router(build_nova_router(self.component))
        with TestClient(app, client=('203.0.113.7',5000)) as client:
            self.assertEqual(client.get('/nova/status').status_code,403)
            self.assertEqual(client.get('/nova/settings').status_code,403)

    def test_optional_connector_unavailable_returns_503_on_mutation(self):
        self.component.connector = None
        headers = {'Origin': 'http://testserver', 'X-Nova-Local': self.component.nonce}
        body = {'username': 'example', 'password': 'example-password', 'confirm': True}
        with patch('server.services.nova_service.sys.platform', 'linux'), patch.object(self.component, 'load') as load:
            response = self.client.post('/nova/associate', json=body, headers=headers)
        self.assertEqual(response.status_code, 503, response.text)
        load.assert_not_called()


class NovaLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_optional_import_failure_does_not_stop_hub(self):
        c=NovaService()
        with patch.object(c,'load',side_effect=ImportError):
            await c.start()
        self.assertEqual(c.error,'ImportError')
        await c.stop()

    async def test_panel_tracks_connection_without_starting_connector(self):
        from server.services.service_registry import ServiceRegistry

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            online = asyncio.Event()
            disconnect = asyncio.Event()
            offline = asyncio.Event()
            fail = asyncio.Event()

            async def run(backend, *, on_connection):
                self.assertTrue(backend.startswith('http://127.0.0.1:'))
                on_connection(True)
                online.set()
                await disconnect.wait()
                on_connection(False)
                offline.set()
                await fail.wait()
                raise RuntimeError('sensitive connection details')

            c = NovaService()
            registry = ServiceRegistry(nova=c)

            def panel_entry():
                return next(item for item in registry.panel()['services'] if item['id'] == 'nova')

            with patch.object(c, 'load', side_effect=AssertionError('unexpected load')) as load:
                self.assertEqual(panel_entry()['health'], 'unknown')
                load.assert_not_called()
            c.connector = SimpleNamespace(STATE=path, run=run)
            self.assertEqual(panel_entry()['summary'], '未绑定 Nova 账号')
            self.assertEqual(panel_entry()['health'], 'healthy')
            self.assertIsNone(c.task)
            (path / 'device.json').write_text('{}', encoding='utf-8')
            self.assertEqual(panel_entry()['summary'], '已绑定，连通器未运行')
            await c.start()
            try:
                self.assertEqual(panel_entry()['summary'], '正在连接或重试')
                await asyncio.wait_for(online.wait(), 2)
                self.assertEqual(panel_entry()['summary'], '已连接 Nova 云端')
                self.assertEqual(panel_entry()['health'], 'healthy')
                disconnect.set()
                await asyncio.wait_for(offline.wait(), 2)
                self.assertFalse(c.runtime_status()['connected'])
                self.assertEqual(panel_entry()['summary'], '正在连接或重试')
                fail.set()
                await asyncio.gather(c.task, return_exceptions=True)
                entry = panel_entry()
                self.assertEqual(entry['health'], 'attention')
                self.assertIn('连通器异常', entry['summary'])
                self.assertNotIn('sensitive connection details', str(entry))
            finally:
                await c.stop()
            self.assertIsNone(c.task)
            self.assertFalse(c.runtime_status()['connected'])


class IdentityTest(unittest.TestCase):
    def test_identity_survives_unpair_and_uses_legacy_id(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'assets'/'nova'))
        import connector
        with tempfile.TemporaryDirectory() as tmp, patch.object(connector,'STATE',Path(tmp)):
            p=Path(tmp)/'device.json';p.write_text(json.dumps({'device':'b'*24}))
            self.assertEqual(connector.identity(),'b'*24)
            p.unlink();self.assertEqual(connector.identity(),'b'*24)
        with tempfile.TemporaryDirectory() as tmp, patch.object(connector,'STATE',Path(tmp)):
            value=connector.identity();self.assertEqual(len(value),24)
            self.assertEqual(connector.identity(),value)


class EmbeddedSettingsTest(unittest.TestCase):
    def test_settings_protection_and_explicit_confirmation(self):
        app=FastAPI(); component=NovaService(); app.include_router(build_nova_router(component))
        with tempfile.TemporaryDirectory() as tmp:
            component.connector=SimpleNamespace(STATE=Path(tmp), identity=lambda:'d'*24)
            client=TestClient(app,base_url='http://localhost',client=('127.0.0.1',5000))
            response=client.get('/nova/settings')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers['cache-control'],'no-store')
            nonce=response.json()['local_token']
            body={'username':'example','password':'example-password','confirm':False}
            for headers in ({}, {'Origin':'https://evil.example','X-Nova-Local':nonce}):
                self.assertEqual(client.post('/nova/associate',json=body,headers=headers).status_code,403)
            headers={'Origin':'tauri://localhost','X-Nova-Local':nonce}
            self.assertEqual(client.post('/nova/associate',json=body,headers=headers).status_code,400)
            remote=TestClient(app,base_url='http://localhost',client=('203.0.113.3',5000))
            self.assertEqual(remote.get('/nova/settings').status_code,403)

    def test_identity_survives_module_reload_and_relocation(self):
        import importlib.util
        source=Path(__file__).resolve().parents[1]/'assets'/'nova'/'connector.py'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); state=root/'user-state'
            ids=[]
            for version in ('old-package','new-package'):
                dest=root/version/'connector.py'; dest.parent.mkdir(); dest.write_bytes(source.read_bytes())
                spec=importlib.util.spec_from_file_location('connector_'+version.replace('-','_'),dest)
                module=importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules,{'gateway':SimpleNamespace(Gateway=object)}):
                    spec.loader.exec_module(module)
                module.STATE=state
                ids.append(module.identity())
            self.assertEqual(ids[0],ids[1]); self.assertEqual(len(ids[0]),24)


class ConnectorAgyParityTest(unittest.IsolatedAsyncioTestCase):
    async def test_agy_gateway_supports_acp_parity_and_read_only_profiles_quota(self):
        from aiohttp import web
        from aiohttp.test_utils import make_mocked_request

        connector_dir = str(Path(__file__).resolve().parents[1] / 'assets' / 'nova')
        sys.path.insert(0, connector_dir)
        try:
            import connector
        finally:
            if connector_dir in sys.path:
                sys.path.remove(connector_dir)

        gw = connector.LocalGateway()
        calls = []

        async def fake_anti(method, path, payload=None, *, action=None):
            calls.append((method, path, payload, action))
            if path == '/profiles':
                return {
                    'active': 'p1',
                    'profiles': [{
                        'id': 'p1',
                        'name': 'Work',
                        'has_credentials': True,
                        'auth_state': 'authenticated',
                        'cooldown_seconds': 25,
                        'secret_path': 'C:/should-not-leak',
                        'usage': {'min_remaining_pct': 70.0},
                    }],
                }
            if path == '/quota':
                return [{'model_group': 'gemini-4', 'display_name': 'Gemini 4',
                         'status': 'cooling_down', 'cooldown_remaining_seconds': 25, 'internal': 'hidden'}]
            if path == '/sessions/s1/reset':
                return {'id': 's1', 'project': 'demo', 'title': 'Demo',
                        'acp_connected': False, 'has_conversation': True, 'workspace': 'C:/secret'}
            if path == '/sessions/s1/runs' and method == 'GET':
                return [{
                    'id': 'r1', 'status': 'success', 'operation': 'op-1', 'prompt': 'hi', 'answer': 'done',
                    'error': None, 'error_detail': 'detail-note', 'model': 'm0', 'effective_model': 'm1',
                    'fallback_notice': '已回退至 m1', 'mode': 'plan', 'permission_mode': 'approval-required',
                    'created_at': '2026-11-29T00:00:00Z', 'started_at': '2026-11-29T00:00:01Z',
                    'finished_at': '2026-11-29T00:00:05Z',
                    'progress_messages': ['阶段一', '  ', '阶段二'],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'model_calls': 2, 'generation_ms': 4000, 'cost': 99},
                    'secret_workspace': 'C:/should-not-leak',
                }]
            if path == '/sessions/s1/runs' and method == 'POST':
                return {'id': 'r1', 'status': 'running', 'prompt': 'hi', 'mode': 'accept-edits',
                        'permission_mode': payload.get('permission_mode')}
            if path == '/sessions/s1/runs/r1/approval':
                return {'id': 'r1', 'status': 'running', 'prompt': 'hi'}
            if path == '/acp/config':
                return {}
            if path.startswith('/sessions/s1/runs/r1/events'):
                return [{'seq': 1, 'type': 'step.update',
                         'step': {'index': 0, 'kind': 'tool_call', 'tool': 'read_file', 'state': 'DONE', 'cwd': 'C:/secret'}}]
            raise AssertionError((method, path))

        gw.anti_json = fake_anti
        headers = {'Origin': 'https://' + connector.gateway.PUBLIC}

        r_prof = await gw.handle_agy(make_mocked_request('GET', '/api/agy/profiles', headers=headers))
        prof_body = json.loads(r_prof.text)
        self.assertEqual(prof_body['profiles'][0]['cooldown_seconds'], 25)
        self.assertEqual(prof_body['profiles'][0]['min_remaining_pct'], 70.0)
        self.assertNotIn('secret_path', prof_body['profiles'][0])

        r_quota = await gw.handle_agy(make_mocked_request('GET', '/api/agy/quota', headers=headers))
        quota_body = json.loads(r_quota.text)
        self.assertEqual(quota_body[0]['cooldown_remaining_seconds'], 25)
        self.assertNotIn('internal', quota_body[0])

        r_reset = await gw.handle_agy(make_mocked_request('POST', '/api/agy/sessions/s1/reset', headers=headers))
        reset_body = json.loads(r_reset.text)
        self.assertTrue(reset_body['has_conversation'])
        self.assertNotIn('workspace', reset_body)

        # Feed request JSON via StreamReader to exercise agy_body parsing directly
        from aiohttp import streams

        def stream_req(method, path, body):
            raw = json.dumps(body).encode()
            protocol = type('Proto', (), {'_reading_paused': False, 'pause_reading': lambda self: None, 'resume_reading': lambda self: None})()
            reader = streams.StreamReader(protocol, 2**16, loop=asyncio.get_running_loop())
            reader.feed_data(raw)
            reader.feed_eof()
            return make_mocked_request(
                method,
                path,
                headers={**headers, 'Content-Type': 'application/json', 'Content-Length': str(len(raw))},
                payload=reader,
            )

        r_run = await gw.handle_agy(stream_req('POST', '/api/agy/sessions/s1/runs', {
            'text': 'go',
            'request_id': '11111111-1111-1111-1111-111111111111',
            'mode': 'accept-edits',
            'permission_mode': 'auto-accept-edits',
        }))
        self.assertEqual(json.loads(r_run.text)['permission_mode'], 'auto-accept-edits')

        for bad_perm in ('invalid-perm', 'auto'):
            with self.assertRaises(web.HTTPBadRequest):
                await gw.handle_agy(stream_req('POST', '/api/agy/sessions/s1/runs', {
                    'text': 'go',
                    'request_id': '22222222-2222-2222-2222-222222222222',
                    'permission_mode': bad_perm,
                }))

        await gw.handle_agy(stream_req('POST', '/api/agy/sessions/s1/runs/r1/approval', {
            'approval_id': 'a' * 32,
            'decision': 'allow_always',
            'option_id': 'opt-dev',
        }))
        self.assertEqual(calls[-1][2], {'approval_id': 'a' * 32, 'decision': 'allow_always', 'option_id': 'opt-dev'})

        r_evt = await gw.handle_agy(make_mocked_request('GET', '/api/agy/sessions/s1/runs/r1/events?after=0', headers=headers))
        evts = json.loads(r_evt.text)
        self.assertEqual(evts[0]['step'], {'index': 0, 'kind': 'tool_call', 'state': 'DONE', 'tool': 'read_file'})

        r_runs = await gw.handle_agy(make_mocked_request('GET', '/api/agy/sessions/s1/runs?view=compact&limit=40', headers=headers))
        runs_page = json.loads(r_runs.text)
        item = runs_page['items'][0]
        self.assertEqual(item['progress_messages'], ['阶段一', '阶段二'])
        self.assertEqual(item['effective_model'], 'm1')
        self.assertEqual(item['fallback_notice'], '已回退至 m1')
        self.assertEqual(item['error_detail'], 'detail-note')
        self.assertEqual(item['operation'], 'op-1')
        self.assertEqual(item['usage'], {'input_tokens': 10, 'output_tokens': 5, 'model_calls': 2, 'generation_ms': 4000})
        self.assertNotIn('secret_workspace', item)

    async def test_agy_v3_preferences_approvals_queue_steer_compact_window_and_artifacts(self):
        from aiohttp import streams, web
        from aiohttp.test_utils import make_mocked_request

        connector_dir = str(Path(__file__).resolve().parents[1] / 'assets' / 'nova')
        sys.path.insert(0, connector_dir)
        try:
            import connector
        finally:
            if connector_dir in sys.path:
                sys.path.remove(connector_dir)

        gw = connector.LocalGateway()
        calls = []

        async def fake_anti(method, path, payload=None, *, action=None):
            calls.append((method, path, payload, action))
            if path == '/models':
                return {
                    'items': [
                        {'id': 'g4-pro', 'display_name': 'Gemini 4 Pro', 'efforts': ['low', 'high'], 'default_effort': 'high', 'is_default': True},
                        {'id': 'orch-1', 'display_name': 'Orchestrator', 'is_orchestrator': True},
                    ],
                    'default_model': 'g4-pro',
                    'default_effort': 'high',
                }
            if path == '/models/config':
                return {'hidden_models': ['legacy-x']}
            if path == '/commands':
                return {'items': [{'name': 'compact', 'description': '压缩上下文', 'hint': None}]}
            if path == '/restart?force=true':
                return {'state': 'running', 'managed': True, 'active_count': 0, 'supports_steering': True, 'auth_state': 'authenticated'}
            if path == '/acp/config' and method == 'GET':
                return {
                    'saved_path': 'C:/secret/agy.exe',
                    'resolved_path': 'C:/secret/agy.exe',
                    'supports_steering': True,
                    'effective_auto_compact_override': '256K',
                    'compact_idle_minutes': 30,
                    'compact_cold_minutes': 45,
                    'compact_idle_model': 'gemini-3-flash',
                    'compact_idle_auto': False,
                    'compact_idle_min_tokens': '256K',
                }
            if path == '/acp/config' and method == 'PUT':
                return {
                    'resolved_path': 'C:/secret/agy.exe',
                    'supports_steering': True,
                    'effective_auto_compact_override': '256K',
                    'compact_idle_minutes': payload.get('compact_idle_minutes', 30),
                    'compact_cold_minutes': payload.get('compact_cold_minutes', 45),
                    'compact_idle_model': payload.get('compact_idle_model', ''),
                    'compact_idle_auto': payload.get('compact_idle_auto', False),
                    'compact_idle_min_tokens': payload.get('compact_idle_min_tokens', '256K'),
                }
            if path == '/thoughts/translate' and method == 'POST':
                return {'mode': payload.get('mode', 'summary'), 'translation': '译文', 'cached': False}
            if path == '/progress/translate' and method == 'POST':
                return {'translations': {t: f'中文:{t}' for t in payload.get('texts', [])}}
            if path == '/sessions/s1/preferences':
                return {
                    'id': 's1', 'project': 'demo', 'title': 'Demo', 'model': payload.get('model'),
                    'effort': payload.get('effort'), 'mode': payload.get('mode'), 'permission_mode': payload.get('permission_mode'),
                    'context_used': 64000, 'context_size': 1000000,
                    'task_steps': [{'title': 'Step 1', 'status': 'in_progress'}],
                    'artifacts': [{'name': 'plan.md', 'path': 'C:/secret/plan.md', 'size': 42, 'updated_at': '2026-12-01T00:00:00Z'}],
                }
            if path == '/sessions/s1/approvals' and method == 'GET':
                return [{'id': 'b' * 32, 'title': 'Run cmd', 'details': 'rm', 'command': 'rm -rf x', 'source_subagent_label': 'Helper', 'persistable_rule': 'Bash(rm)'}]
            if path == '/sessions/s1/approvals/' + 'b' * 32 and method == 'POST':
                return []
            if path == '/sessions/s1/queue' and method == 'POST':
                return {'items': [{'id': 'q1', 'session_id': 's1', 'position': 0, 'prompt': payload['prompt'], 'created_at': '2026-12-01T00:00:00Z'}], 'paused': False}
            if path == '/sessions/s1/queue/q1/steer' and method == 'POST':
                return {'run': {'id': 'r1', 'status': 'running', 'prompt': 'next'}, 'queue': {'items': [], 'paused': False}}
            if path == '/sessions/s1/runs/r1/steer' and method == 'POST':
                return {'id': 'r1', 'status': 'running', 'prompt': 'hi'}
            if path == '/sessions/s1/runs/r1/cancel?force=true' and method == 'POST':
                return {'id': 'r1', 'status': 'cancelled', 'prompt': 'hi'}
            if path == '/sessions/s1/compact' and method == 'POST':
                return {'id': 'r2', 'status': 'running', 'prompt': '/compact'}
            if path.startswith('/sessions/s1/runs/window'):
                return {'total': 2, 'start': 1, 'end': 2, 'has_more_before': True, 'has_more_after': False, 'runs': [{'id': 'r2', 'status': 'success', 'prompt': 'ok'}]}
            if path == '/sessions/s1/artifacts/plan.md':
                return {'name': 'plan.md', 'path': 'C:/secret/plan.md', 'content': '# Plan', 'truncated': False, 'updated_at': '2026-12-01T00:00:00Z'}
            raise AssertionError((method, path))

        gw.anti_json = fake_anti
        headers = {'Origin': 'https://' + connector.gateway.PUBLIC}

        def json_req(method, path, body):
            raw = json.dumps(body).encode()
            protocol = type('Proto', (), {'_reading_paused': False, 'pause_reading': lambda self: None, 'resume_reading': lambda self: None})()
            reader = streams.StreamReader(protocol, 2**16, loop=asyncio.get_running_loop())
            reader.feed_data(raw)
            reader.feed_eof()
            return make_mocked_request(method, path, headers={**headers, 'Content-Type': 'application/json', 'Content-Length': str(len(raw))}, payload=reader)

        r_models = await gw.handle_agy(make_mocked_request('GET', '/api/agy/models', headers=headers))
        m_body = json.loads(r_models.text)
        self.assertEqual(m_body['default_model'], 'g4-pro')
        self.assertEqual(m_body['hidden_models'], ['legacy-x'])
        self.assertTrue(m_body['items'][1]['is_orchestrator'])

        r_cmds = await gw.handle_agy(make_mocked_request('GET', '/api/agy/commands', headers=headers))
        self.assertEqual(json.loads(r_cmds.text)['items'][0]['name'], 'compact')

        r_restart = await gw.handle_agy(make_mocked_request('POST', '/api/agy/daemon/restart?force=true', headers=headers))
        self.assertTrue(json.loads(r_restart.text)['supports_steering'])
        self.assertEqual(calls[-1][3], 'restart-anti')

        r_prefs = await gw.handle_agy(json_req('PATCH', '/api/agy/sessions/s1/preferences', {
            'model': 'g4-pro', 'effort': 'high', 'mode': 'accept-edits', 'permission_mode': 'auto-accept-edits',
        }))
        p_body = json.loads(r_prefs.text)
        self.assertEqual(p_body['permission_mode'], 'auto-accept-edits')
        self.assertEqual(p_body['context_size'], 256000)
        from server.routes import anti as anti_routes
        self.assertTrue(any(
            getattr(route, 'path', None) == '/api/anti/acp/config' and 'GET' in getattr(route, 'methods', set())
            for route in anti_routes.router.routes
        ))
        self.assertEqual(p_body['task_steps'][0]['title'], 'Step 1')
        self.assertNotIn('path', p_body['artifacts'][0])

        r_ap_list = await gw.handle_agy(make_mocked_request('GET', '/api/agy/sessions/s1/approvals', headers=headers))
        ap_list = json.loads(r_ap_list.text)
        self.assertEqual(ap_list[0]['command'], 'rm -rf x')
        self.assertEqual(ap_list[0]['source_subagent_label'], 'Helper')
        self.assertNotIn('persistable_rule', ap_list[0])

        # Persistent allowlist flag must be rejected from cloud
        with self.assertRaises(web.HTTPBadRequest):
            await gw.handle_agy(json_req('POST', '/api/agy/sessions/s1/approvals/' + 'b' * 32, {'decision': 'allow', 'persist': True}))

        r_ap_dec = await gw.handle_agy(json_req('POST', '/api/agy/sessions/s1/approvals/' + 'b' * 32, {'decision': 'cancel'}))
        self.assertEqual(json.loads(r_ap_dec.text), [])

        r_q = await gw.handle_agy(json_req('POST', '/api/agy/sessions/s1/queue', {'text': 'a' * 12000}))
        self.assertEqual(len(json.loads(r_q.text)['items']), 1)

        r_q_steer = await gw.handle_agy(make_mocked_request('POST', '/api/agy/sessions/s1/queue/q1/steer', headers=headers))
        self.assertEqual(json.loads(r_q_steer.text)['run']['id'], 'r1')

        r_steer = await gw.handle_agy(json_req('POST', '/api/agy/sessions/s1/runs/r1/steer', {'text': 'adjust'}))
        self.assertEqual(json.loads(r_steer.text)['status'], 'running')

        r_force_cancel = await gw.handle_agy(make_mocked_request('POST', '/api/agy/sessions/s1/runs/r1/cancel?force=true', headers=headers))
        self.assertEqual(json.loads(r_force_cancel.text)['status'], 'cancelled')

        r_compact = await gw.handle_agy(make_mocked_request('POST', '/api/agy/sessions/s1/compact', headers=headers))
        self.assertEqual(json.loads(r_compact.text)['id'], 'r2')

        r_acp_get = await gw.handle_agy(make_mocked_request('GET', '/api/agy/acp/config', headers=headers))
        acp_body = json.loads(r_acp_get.text)
        self.assertEqual(acp_body['compact_idle_minutes'], 30)
        self.assertEqual(acp_body['compact_idle_model'], 'gemini-3-flash')
        self.assertNotIn('saved_path', acp_body)
        self.assertNotIn('resolved_path', acp_body)

        with self.assertRaises(web.HTTPForbidden):
            await gw.handle_agy(json_req('PUT', '/api/agy/acp/config', {
                'compact_idle_minutes': 20,
                'compact_cold_minutes': 40,
                'compact_idle_model': 'gemini-3-flash',
                'compact_idle_auto': True,
                'compact_idle_min_tokens': '200K',
            }))

        r_tr_prog = await gw.handle_agy(json_req('POST', '/api/agy/thoughts/translate', {'text': 'Inspect tests', 'mode': 'progress'}))
        self.assertEqual(json.loads(r_tr_prog.text)['mode'], 'progress')

        r_prog_batch = await gw.handle_agy(json_req('POST', '/api/agy/progress/translate', {'texts': ['Inspect tests', 'Fix bug']}))
        self.assertEqual(json.loads(r_prog_batch.text)['translations']['Fix bug'], '中文:Fix bug')

        with self.assertRaises(web.HTTPBadRequest):
            await gw.handle_agy(json_req('POST', '/api/agy/progress/translate', {'texts': []}))

        r_win = await gw.handle_agy(make_mocked_request('GET', '/api/agy/sessions/s1/runs/window?limit=40&include_outline=false', headers=headers))
        w_body = json.loads(r_win.text)
        self.assertTrue(w_body['has_more_before'])
        self.assertEqual(w_body['runs'][0]['id'], 'r2')

        r_art = await gw.handle_agy(make_mocked_request('GET', '/api/agy/sessions/s1/artifacts/plan.md', headers=headers))
        art_body = json.loads(r_art.text)
        self.assertEqual(art_body['content'], '# Plan')
        self.assertNotIn('path', art_body)

        # Path traversal on artifact filename must be forbidden
        with self.assertRaises(web.HTTPForbidden):
            await gw.handle_agy(make_mocked_request('GET', '/api/agy/sessions/s1/artifacts/..secret', headers=headers))

        # Event sanitization preserves steps.update, context.update, and approval.queue_updated
        ev_steps = connector._public_agy_event({'seq': 2, 'type': 'steps.update', 'focus': 'Testing', 'steps': [{'title': 'Run', 'status': 'in_progress'}]})
        self.assertEqual(ev_steps['focus'], 'Testing')
        self.assertEqual(ev_steps['steps'][0]['status'], 'in_progress')
        ev_ctx = connector._public_agy_event({'seq': 3, 'type': 'context.update', 'used': 12000, 'size': 1000000})
        self.assertEqual(ev_ctx['used'], 12000)
        self.assertEqual(ev_ctx['size'], 512000)
        self.assertEqual(connector._public_agy_event({'seq': 3, 'type': 'context.update', 'used': 12000, 'size': 1000000}, compact_override='256K')['size'], 256000)
        self.assertEqual(connector._public_agy_event({'seq': 3, 'type': 'context.update', 'used': 12000, 'size': 1000000}, compact_override='40%')['size'], 400000)
        _, ctrl_ctx = connector._sanitize_control_event({'topic': 'anti:runtime', 'payload': {'session_id': 's1', 'context_used': 64000, 'context_size': 1000000}}, agy_compact_override='256K')
        self.assertEqual(ctrl_ctx['context_size'], 256000)
        ev_q = connector._public_agy_event({'seq': 0, 'type': 'approval.queue_updated', 'approvals': []})
        self.assertEqual(ev_q['approvals'], [])

        # _public_run and _public_queue expose sanitized attachment & reference names without leaking host paths
        pub_run = connector._public_run({
            'id': 'r-att',
            'status': 'success',
            'prompt': '看下附件',
            'attachments': [{'path': r'C:\Users\secret\uploads\a.png', 'name': 'screen.png', 'size': 2048, 'source': 'managed_upload'}],
            'references': [{'id': 19, 'path': r'C:\Users\secret\transfer_documents\NOVA-审计.md'}],
        })
        self.assertEqual(
            pub_run['attachments'],
            [{'name': 'screen.png', 'size': 2048}, {'name': 'NOVA-审计.md'}],
        )
        self.assertNotIn('references', pub_run)
        pub_q = connector._public_queue({
            'items': [{
                'id': 'q1', 'session_id': 's1', 'position': 0, 'prompt': '',
                'references': [{'id': 7, 'path': r'D:\private\spec.md'}],
            }],
            'paused': False,
        })
        self.assertEqual(pub_q['items'][0]['attachments'], [{'name': 'spec.md'}])

    async def test_agy_session_create_does_not_poison_chat_submit_on_same_connector(self):
        from aiohttp import streams, web
        from aiohttp.test_utils import make_mocked_request

        connector_dir = str(Path(__file__).resolve().parents[1] / 'assets' / 'nova')
        sys.path.insert(0, connector_dir)
        try:
            import connector
        finally:
            if connector_dir in sys.path:
                sys.path.remove(connector_dir)

        gw = connector.LocalGateway()
        gw.fixed_backend = 'http://127.0.0.1:18765'
        cookie_val = 'a' * 64
        common_headers = {
            'Host': connector.gateway.PUBLIC,
            'Origin': 'https://' + connector.gateway.PUBLIC,
            'Authorization': 'Bearer ' + gw.local_secret,
            'Cookie': f'{connector.gateway.COOKIE}={cookie_val}',
        }

        class FakeResp:
            def __init__(self, status, payload):
                self.status = status
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self):
                return self._payload

            async def read(self):
                return json.dumps(self._payload).encode()

        class FakeHttp:
            def get(self, url, **kwargs):
                if url.endswith('/api/projects'):
                    return FakeResp(200, {'items': [{'name': 'demo', 'path': 'D:/demo', 'dangling': False}]})
                raise AssertionError(url)

            def post(self, url, **kwargs):
                if url.endswith('/api/sessions/chat-1/runs'):
                    return FakeResp(200, {'run_id': 'chat-run-1', 'accepted': True})
                raise AssertionError(url)

        gw.http = FakeHttp()
        create_attempts = {'count': 0, 'fail_once': True}

        async def fake_anti(method, path, payload=None, *, action=None):
            if method == 'POST' and path == '/sessions':
                create_attempts['count'] += 1
                if create_attempts['fail_once']:
                    create_attempts['fail_once'] = False
                    raise web.HTTPBadGateway(text='transient upstream error')
                return {'id': 'agy-created-1', 'project': payload['project'], 'title': 'Agy'}
            raise AssertionError((method, path))

        gw.anti_json = fake_anti

        def json_req(method, path, body):
            raw = json.dumps(body).encode()
            protocol = type(
                'Proto',
                (),
                {'_reading_paused': False, 'pause_reading': lambda self: None, 'resume_reading': lambda self: None},
            )()
            reader = streams.StreamReader(protocol, 2**16, loop=asyncio.get_running_loop())
            reader.feed_data(raw)
            reader.feed_eof()
            return make_mocked_request(
                method,
                path,
                headers={**common_headers, 'Content-Type': 'application/json', 'Content-Length': str(len(raw))},
                payload=reader,
            )

        catalog = await gw.project_catalog()
        project_id = next(iter(catalog))

        # A failed Agy creation must be evicted so retrying the same request_id can succeed.
        agy_req_id = '33333333-3333-3333-3333-333333333333'
        with self.assertRaises(web.HTTPBadGateway):
            await gw.handle(json_req('POST', '/api/agy/sessions', {
                'project_id': project_id,
                'request_id': agy_req_id,
            }))

        created = await gw.handle(json_req('POST', '/api/agy/sessions', {
            'project_id': project_id,
            'request_id': agy_req_id,
        }))
        self.assertEqual(created.status, 200)
        self.assertEqual(json.loads(created.text), {'id': 'agy-created-1'})

        # Repeating the succeeded request_id coalesces onto the cached creation.
        coalesced = await gw.handle(json_req('POST', '/api/agy/sessions', {
            'project_id': project_id,
            'request_id': agy_req_id,
        }))
        self.assertEqual(json.loads(coalesced.text), {'id': 'agy-created-1'})
        self.assertEqual(create_attempts['count'], 2)

        # Submitting a normal Chat message on the same LocalGateway instance must not IndexError.
        chat_resp = await gw.handle(json_req('POST', '/api/sessions/chat-1/runs', {
            'text': 'hello after agy create',
            'request_id': '44444444-4444-4444-4444-444444444444',
        }))
        self.assertEqual(chat_resp.status, 200)
        self.assertEqual(json.loads(chat_resp.body.decode()), {'run_id': 'chat-run-1', 'accepted': True})


class ConnectorHardeningTests(unittest.IsolatedAsyncioTestCase):
    def test_single_instance_lock_rejects_duplicate_and_releases(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector
        with tempfile.TemporaryDirectory() as tmp:
            handle = connector.acquire_instance_lock(tmp)
            try:
                with self.assertRaises(connector.ConnectorConflictError):
                    connector.acquire_instance_lock(tmp)
            finally:
                connector.release_instance_lock(handle)
            reacquired = connector.acquire_instance_lock(tmp)
            connector.release_instance_lock(reacquired)

    async def test_loopback_ignores_proxy_and_runtime_persists_state(self):
        from aiohttp import web
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        app = web.Application()
        app.router.add_get('/api/health', lambda r: web.json_response({'status': 'healthy'}))
        app.router.add_get('/api/sessions', lambda r: web.json_response({'items': []}))
        from aiohttp.test_utils import TestServer
        srv = TestServer(app)
        await srv.start_server()
        runtime = connector.LocalGatewayRuntime(str(srv.make_url('')).rstrip('/'))
        try:
            with patch.dict('os.environ', {'HTTP_PROXY': 'http://127.0.0.1:1', 'HTTPS_PROXY': 'http://127.0.0.1:1'}):
                await runtime.start()
                base = await runtime.local.backend()
                async with runtime.local_http.get(base + '/api/health') as resp:
                    self.assertEqual(resp.status, 200)
                runtime.local.uploads['u-persist'] = (10**12, 'owner', {'name': 'a.txt'})
                self.assertIn('u-persist', runtime.local.uploads)
        finally:
            await runtime.close()
            await srv.close()

    async def test_pause_resume_and_auth_error_detail(self):
        import httpx
        from server.services.service_registry import ServiceRegistry

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / 'device.json').write_text(json.dumps({'name': 'Studio PC'}), encoding='utf-8')
            started = asyncio.Event()
            stop_evt = asyncio.Event()

            class ConnectorAuthError(RuntimeError):
                pass

            fail_auth = False

            async def run(backend, *, on_connection, on_heartbeat=None):
                on_connection(True)
                if on_heartbeat:
                    on_heartbeat(ready=True, rtt_ms=19)
                started.set()
                if fail_auth:
                    raise ConnectorAuthError('设备已撤销或凭证无效，请重新配对。')
                await stop_evt.wait()

            svc = NovaService()
            svc.connector = SimpleNamespace(
                STATE=path,
                identity=lambda: 'e' * 24,
                CONNECTOR_VERSION='2.0.0',
                run=run,
            )
            registry = ServiceRegistry(nova=svc)
            app = FastAPI()
            app.include_router(build_nova_router(svc))
            transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 5000))
            async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
                try:
                    await svc.start()
                    await asyncio.wait_for(started.wait(), 2)
                    st = (await client.get('/nova/status')).json()
                    self.assertTrue(st['connected'])
                    self.assertEqual(st['rtt_ms'], 19)
                    self.assertEqual(st['device_name'], 'Studio PC')
                    self.assertFalse(st['paused'])

                    headers = {'Origin': 'http://testserver', 'X-Nova-Local': svc.nonce}
                    paused = (await client.post('/nova/pause', headers=headers)).json()
                    self.assertTrue(paused['paused'])
                    self.assertFalse(paused['running'])
                    panel_item = next(i for i in registry.panel()['services'] if i['id'] == 'nova')
                    self.assertEqual(panel_item['summary'], '已暂停连接 Nova 云端')

                    started.clear()
                    fail_auth = True
                    resumed = (await client.post('/nova/resume', headers=headers)).json()
                    self.assertFalse(resumed['paused'])
                    await asyncio.wait_for(started.wait(), 2)
                    await asyncio.gather(svc.task, return_exceptions=True)
                    err_st = (await client.get('/nova/status')).json()
                    self.assertEqual(err_st['error'], 'ConnectorAuthError')
                    self.assertIn('设备已撤销', err_st['error_detail'])
                finally:
                    stop_evt.set()
                    await svc.stop()

    async def test_heartbeat_probes_health_and_falls_back_on_404(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        health_mode = {'status': 'unavailable'}
        seen_paths = []

        async def health(r):
            seen_paths.append('/api/health')
            if health_mode['status'] == 404:
                return web.Response(status=404)
            return web.json_response({'status': health_mode['status']})

        async def sessions(r):
            seen_paths.append('/api/sessions')
            return web.json_response({'items': []})

        backend_app = web.Application()
        backend_app.router.add_get('/api/health', health)
        backend_app.router.add_get('/api/sessions', sessions)
        backend = TestServer(backend_app)
        await backend.start_server()

        pings = []

        async def agent_ws(r):
            ws = web.WebSocketResponse()
            await ws.prepare(r)
            await ws.send_json({'kind': 'hello', 'protocol': 2})
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if data.get('kind') in ('hello_ack', 'ping'):
                        pings.append(data.get('ready'))
                        if data.get('kind') == 'ping':
                            await ws.send_json({'kind': 'pong'})
                        if len(pings) == 2:
                            health_mode['status'] = 'healthy'
                        elif len(pings) == 4:
                            health_mode['status'] = 404
                        elif len(pings) >= 6:
                            await ws.close()
            return ws

        cloud_app = web.Application()
        cloud_app.router.add_get('/v1/agent/connect', agent_ws)
        cloud_srv = TestServer(cloud_app)
        await cloud_srv.start_server()
        heartbeats = []
        real_sleep = asyncio.sleep

        async def yield_sleep(_delay):
            await real_sleep(0)

        try:
            with patch.object(asyncio, 'sleep', side_effect=yield_sleep):
                await connector.connect_once(
                    str(cloud_srv.make_url('')).rstrip('/'),
                    'f' * 24,
                    'tok',
                    str(backend.make_url('')).rstrip('/'),
                    on_heartbeat=lambda **kw: heartbeats.append(kw),
                )
            self.assertFalse(pings[0])
            self.assertIn(True, pings)
            self.assertIn('/api/sessions', seen_paths)
            self.assertTrue(heartbeats)
            self.assertIsInstance(heartbeats[0]['rtt_ms'], int)
        finally:
            await cloud_srv.close()
            await backend.close()

    def test_sanitize_control_event_allowlist(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        valid = connector._sanitize_control_event({
            'topic': 'session:runtime',
            'payload': {
                'session_id': 's1',
                'status': 'idle',
                'completed_run_id': 'run-1',
                'outcome': 'completed',
                'prompt': 'secret prompt',
                'path': 'D:/secret',
            },
        })
        self.assertEqual(valid, ('session.runtime', {
            'session_id': 's1',
            'status': 'idle',
            'completed_run_id': 'run-1',
            'outcome': 'completed',
        }))
        self.assertIsNone(connector._sanitize_control_event({'topic': 'conductor:log', 'payload': {'session_id': 's1'}}))
        self.assertIsNone(connector._sanitize_control_event({'topic': 'session:runtime', 'payload': {'status': 'idle'}}))
        self.assertIsNone(connector._sanitize_control_event({'topic': 'session:runtime', 'payload': {'session_id': 's\n1'}}))
        waiting = connector._sanitize_control_event({
            'topic': 'anti:runtime',
            'payload': {'session_id': 'a1', 'status': 'waiting_input', 'run_id': 'r1', 'prompt_type': 'question', 'prompt': 'secret'},
        })
        self.assertEqual(waiting, ('agy.runtime', {
            'session_id': 'a1', 'status': 'waiting_input', 'run_id': 'r1', 'prompt_type': 'question',
        }))
        invalid_pt = connector._sanitize_control_event({
            'topic': 'anti:runtime',
            'payload': {'session_id': 'a1', 'status': 'waiting_input', 'prompt_type': 'evil'},
        })
        self.assertEqual(invalid_pt, ('agy.runtime', {'session_id': 'a1', 'status': 'waiting_input'}))

    def test_cross_platform_credential_backends_and_diagnostics(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        with tempfile.TemporaryDirectory() as tmp:
            backend = connector.FileCredentialBackend(Path(tmp))
            self.assertEqual(backend.name, 'file_0600')
            backend.write('t1', 'dev1', 'secret-token-1')
            self.assertEqual(backend.read('t1'), 'secret-token-1')
            backend.write('t1', 'dev1', 'secret-token-2')
            self.assertEqual(backend.read('t1'), 'secret-token-2')
            backend.delete('t1')
            with self.assertRaises(FileNotFoundError):
                backend.read('t1')
            # Deleting non-existent credential is idempotent
            backend.delete('t1')

            with patch.object(connector.sys, 'platform', 'linux'):
                b_linux = connector.get_credential_backend(Path(tmp))
                self.assertEqual(b_linux.name, 'file_0600')
            with patch.object(connector.sys, 'platform', 'darwin'):
                b_mac = connector.get_credential_backend(Path(tmp))
                self.assertEqual(b_mac.name, 'macos_keychain')
            with patch.object(connector.sys, 'platform', 'win32'), patch.object(connector, 'win32cred', None):
                b_win_fallback = connector.get_credential_backend(Path(tmp))
                self.assertEqual(b_win_fallback.name, 'file_0600')

        diag = connector.ConnectorDiagnostics(max_events=3)
        for i in range(5):
            diag.record('evt', f'detail-{i}')
        snap = diag.snapshot()
        self.assertEqual(len(snap['events']), 3)
        self.assertEqual(snap['events'][0]['detail'], 'detail-2')
        self.assertEqual(snap['events'][-1]['detail'], 'detail-4')

        svc = NovaService()
        svc.connector = SimpleNamespace(
            STATE=Path(self.tmp_dir) if hasattr(self, 'tmp_dir') else Path(tempfile.gettempdir()),
            identity=lambda: 'a' * 24,
            CONNECTOR_VERSION='2.2.0',
            ConnectorDiagnostics=connector.ConnectorDiagnostics,
            credential_backend_name=lambda: 'file_0600',
        )
        svc.diagnostics = diag
        out = svc.snapshot()
        self.assertEqual(out['diagnostics']['credential_backend'], 'file_0600')
        self.assertEqual(len(out['diagnostics']['events']), 3)

    async def test_draining_signal_resets_backoff_without_escalation(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        sleeps = []
        calls = {'n': 0}

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        async def fake_connect_once(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] <= 2:
                return 0.25
            raise connector.ConnectorAuthError('done')

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'device.json').write_text(json.dumps({'server': 'https://nova.invalid', 'device': 'd' * 24, 'name': 'Test'}))
            cred = {'CredentialBlob': 'test-token-value-long-enough-12345'.encode('utf-16-le')}
            with patch.object(connector.win32cred, 'CredRead', return_value=cred), \
                 patch.object(connector, 'connect_once', side_effect=fake_connect_once), \
                 patch.object(connector.asyncio, 'sleep', side_effect=fake_sleep):
                with self.assertRaises(connector.ConnectorAuthError):
                    await connector.run('http://127.0.0.1:9', state_dir=state)
        self.assertEqual(calls['n'], 3)
        self.assertTrue(all(0.2 <= s <= 0.8 for s in sleeps), sleeps)

    def test_public_run_forwards_compact_context_delta_tokens(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        out = connector._public_run({
            'id': 'run-c1',
            'status': 'success',
            'operation': 'compact_abc123',
            'prompt': '/compact',
            'usage': {
                'input_tokens': 464000,
                'output_tokens': 5500,
                'context_before_tokens': 470000,
                'context_after_tokens': 18000,
                'secret_internal': 'drop-me',
            },
        })
        self.assertEqual(out['usage']['context_before_tokens'], 470000)
        self.assertEqual(out['usage']['context_after_tokens'], 18000)
        self.assertNotIn('secret_internal', out['usage'])

    def test_public_session_forwards_subagent_hierarchy_and_recency(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        out = connector._public_session({
            'id': 's-sub-1',
            'project': 'demo',
            'title': 'Subagent Session',
            'updated_at': '2026-12-14T07:00:00Z',
            'subagent_state': 'working',
            'subagent_count': 2,
            'active_subagents': [
                {
                    'conversation_id': 'c-parent',
                    'role': 'Lead',
                    'type_name': 'self',
                    'state': 'working',
                    'depth': 1,
                    'parent_conversation_id': None,
                    'latest_activity': '派发子代理',
                    'last_activity_at': 1765700010.5,
                    'internal_secret': 'drop-me',
                },
                {
                    'conversation_id': 'c-child',
                    'role': 'Leaf',
                    'type_name': 'research',
                    'state': 'working',
                    'depth': 2,
                    'parent_conversation_id': 'c-parent',
                    'latest_activity': '检索与阅读代码',
                    'last_activity_at': 1765700025.0,
                },
            ],
        })
        self.assertEqual(out['active_subagents'][0]['last_activity_at'], 1765700010.5)
        self.assertNotIn('internal_secret', out['active_subagents'][0])
        self.assertEqual(out['active_subagents'][1]['parent_conversation_id'], 'c-parent')
        self.assertEqual(out['active_subagents'][1]['last_activity_at'], 1765700025.0)

    def test_public_usage_and_usage_update_event_forward_rich_metrics(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        rich_usage = {
            'input_tokens': 12000,
            'output_tokens': 1500,
            'cache_read_tokens': 8000,
            'avg_ttft_ms': 640,
            'ttft_samples': 3,
            'tokens_per_sec': 62.5,
            'estimated_cost_usd': 0.042,
            'actual_model': 'gemini-helium-high',
            'actual_model_enum': 'MODEL_GEMINI_HELIUM_HIGH',
            'model_breakdown': [{
                'model': 'gemini-helium-high',
                'display_name': 'Gemini Helium (High)',
                'role': 'model',
                'calls': 3,
                'input_tokens': 12000,
                'output_tokens': 1500,
                'estimated_cost_usd': 0.042,
                'pricing_source': 'catalog',
                'secret_key': 'drop-me',
            }],
            'actual_models': [{
                'model': 'gemini-helium-high',
                'model_enum': 'MODEL_GEMINI_HELIUM_HIGH',
                'role': 'model',
                'calls': 3,
                'matches_requested': True,
                'secret_key': 'drop-me',
            }],
            '_usage_slices': [{'internal': True}],
        }
        ev = connector._public_agy_event({'seq': 0, 'type': 'usage.update', 'usage': rich_usage})
        self.assertEqual(ev['type'], 'usage.update')
        self.assertEqual(ev['usage']['ttft_samples'], 3)
        self.assertEqual(ev['usage']['actual_model'], 'gemini-helium-high')
        self.assertEqual(ev['usage']['actual_model_enum'], 'MODEL_GEMINI_HELIUM_HIGH')
        self.assertEqual(ev['usage']['model_breakdown'][0]['estimated_cost_usd'], 0.042)
        self.assertNotIn('secret_key', ev['usage']['model_breakdown'][0])
        self.assertEqual(ev['usage']['actual_models'][0]['matches_requested'], True)
        self.assertNotIn('secret_key', ev['usage']['actual_models'][0])
        self.assertNotIn('_usage_slices', ev['usage'])

        run_out = connector._public_run({
            'id': 'run-u1', 'status': 'running', 'operation': 'op-u1', 'prompt': 'hi', 'usage': rich_usage,
        })
        self.assertEqual(run_out['usage'], ev['usage'])

    def test_on_usage_snapshot_emits_ephemeral_usage_update(self):
        from server.services import agy_engine_events, agy_engine_run, agy_runtime

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'anti.db'
            captured = {}

            release = __import__('threading').Event()

            class SnapRuntime:
                def __init__(self):
                    self.app_data_dir = Path(tmp) / 'app'

                def start(self):
                    pass

                def stop(self):
                    pass

                def status(self):
                    return {'state': 'ready'}

                def register_turn(self, _db_path, _run_id, _worker):
                    pass

                def unregister_turn(self, _db_path, _run_id):
                    pass

                def active_turn_approval(self, _db_path, _run_id):
                    return None

                def next_conv(self, _profile_id, _run_id):
                    return 'conv-snap'

                def get_worker(self, _db_key, _profile_id, _sid, _ws):
                    class W:
                        def run_turn(self, *, on_usage_snapshot=None, **_kw):
                            captured['snap'] = on_usage_snapshot
                            on_usage_snapshot({
                                'input_tokens': 2000,
                                'output_tokens': 300,
                                'model_calls': 1,
                                'generation_ms': 4000,
                            })
                            release.wait(3.0)
                            return {'status': 'success', 'answer': 'done', 'usage': {
                                'input_tokens': 2000, 'output_tokens': 300, 'model_calls': 1, 'generation_ms': 4000,
                            }}
                    return W()

            from server.services import anti_engine
            with patch.object(anti_engine, 'project', return_value=(Path(tmp), Path(tmp) / 'arts')):
                svc = anti_engine.AntiSessions(db, SnapRuntime())
                sess = svc.create('demo', 'Usage SSE Test')
                run = svc.submit(sess['id'], 'op-usage-sse', 'hello')
                deadline = __import__('time').monotonic() + 3.0
                found = None
                key = (svc._db_key, run['id'])
                try:
                    while __import__('time').monotonic() < deadline:
                        _, ephs = agy_engine_events._EVENT_BUS.ephemeral_after(key, 0)
                        hits = [e for e in ephs if e.get('type') == 'usage.update']
                        if hits:
                            found = hits[-1]
                            break
                        __import__('time').sleep(0.02)
                finally:
                    release.set()
                # Wait for turn thread to settle cleanly
                deadline = __import__('time').monotonic() + 3.0
                while __import__('time').monotonic() < deadline:
                    if not svc._local_runs:
                        break
                    __import__('time').sleep(0.02)
            self.assertIsNotNone(found)
            self.assertEqual(found['usage']['input_tokens'], 2000)
            self.assertEqual(found['usage']['output_tokens'], 300)

    async def test_agy_quota_stats_switch_breaker_orch_presets_and_grants(self):
        from aiohttp import web
        from aiohttp.test_utils import make_mocked_request
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'assets' / 'nova'))
        import connector

        gw = connector.LocalGateway()
        headers = {'Origin': 'http://localhost'}
        calls = []

        async def fake_anti_json(method, path, payload=None, *, action=None):
            calls.append((method, path, payload, action))
            if path == '/models':
                return {'items': [
                    {'id': 'gemini-helium-high', 'display_name': 'Gemini Helium (High)', 'efforts': ['low', 'high']},
                    {'id': 'gemini-pro-orchestrator-neon', 'display_name': 'Orch Neon', 'is_orchestrator': True},
                ]}
            if path == '/models/config':
                return {
                    'hidden_models': ['legacy-m'],
                    'orchestrator_presets': [
                        {'id': 'preset-1', 'name': 'Neon', 'planner': 'gemini-4-neon-high', 'executor': 'gemini-helium-high'},
                        {'id': 'bad', 'name': 'Evil', 'planner': '../escape', 'executor': None},
                    ],
                }
            if path.startswith('/account-usage'):
                return {
                    'state': 'authenticated',
                    'account_tier': 'ultra',
                    'account_tier_name': 'Ultra',
                    'detail': '额度已刷新',
                    'secret_path': 'C:/nope',
                    'rows': [{'model': 'Gemini', 'limit': '5h', 'remaining_pct': 82.5, 'resets_at': '2026-12-20T12:00:00Z', 'internal': 'drop'}],
                }
            if path.startswith('/stats'):
                return {
                    'window_hours': 24, 'total_runs': 5, 'success_runs': 4, 'active_runs': 1,
                    'failed_runs': 0, 'rate_limited_runs': 0, 'total_tokens': 50000,
                    'model_calls': 10, 'tokens_per_sec': 55.2, 'cache_hit_ratio': 0.72,
                    'estimated_cost_usd': 0.15, 'secret': 'drop',
                    'by_model': [{'model': 'gemini-helium-high', 'display_name': 'Gemini Helium (High)', 'runs': 5, 'calls': 10, 'input_tokens': 45000, 'output_tokens': 5000, 'estimated_cost_usd': 0.15, 'extra': 'drop'}],
                }
            if path == '/profiles/p2/switch':
                return {
                    'active': 'p2',
                    'profiles': [{'id': 'p2', 'name': 'Backup', 'has_credentials': True, 'auth_state': 'authenticated',
                                  'usage': {'checked_at': '2026-12-20T03:00:00Z', 'min_remaining_pct': 95.0, 'rows': []}}],
                }
            if path == '/breaker/reset':
                return None
            if path == '/acp/config':
                return {}
            if path.startswith('/sessions/s1/grants'):
                return {'id': 's1', 'project': 'demo', 'title': 'S1', 'updated_at': '2026-12-20T00:00:00Z', 'active_run_id': None, 'grants': []}
            if path == '/sessions/s1/runs' and method == 'POST':
                return {'id': 'r-orch', 'status': 'running', 'operation': payload['operation'], 'prompt': payload['prompt']}
            if path == '/sessions/s1/queue' and method == 'POST':
                return {'items': [{'id': 'q-orch', 'session_id': 's1', 'position': 0, 'prompt': payload['prompt'],
                                   'orchestrator_planner': payload.get('orchestrator_planner'),
                                   'orchestrator_executor': payload.get('orchestrator_executor'),
                                   'created_at': '2026-12-20T00:00:00Z'}], 'paused': False}
            raise AssertionError((method, path, payload, action))

        def json_req(method, url, body):
            from aiohttp import streams
            raw = json.dumps(body).encode('utf-8')
            protocol = type('Proto', (), {'_reading_paused': False, 'pause_reading': lambda self: None, 'resume_reading': lambda self: None})()
            reader = streams.StreamReader(protocol, 2**16, loop=asyncio.get_running_loop())
            reader.feed_data(raw)
            reader.feed_eof()
            return make_mocked_request(method, url, headers={**headers, 'Content-Type': 'application/json', 'Content-Length': str(len(raw))}, payload=reader)

        with patch.object(gw, 'anti_json', side_effect=fake_anti_json):
            r_models = await gw.handle_agy(make_mocked_request('GET', '/api/agy/models', headers=headers))
            m_data = json.loads(r_models.text)
            self.assertEqual(m_data['orchestrator_presets'][0]['planner'], 'gemini-4-neon-high')
            self.assertIsNone(m_data['orchestrator_presets'][1]['planner'])

            r_usage = await gw.handle_agy(make_mocked_request('POST', '/api/agy/account-usage?profile_id=p1', headers=headers))
            u_data = json.loads(r_usage.text)
            self.assertEqual(u_data['account_tier'], 'ultra')
            self.assertNotIn('secret_path', u_data)
            self.assertNotIn('internal', u_data['rows'][0])
            self.assertEqual(calls[-1][3], 'check-anti-usage')

            r_stats = await gw.handle_agy(make_mocked_request('GET', '/api/agy/stats?today=true&profile_id=p1', headers=headers))
            s_data = json.loads(r_stats.text)
            self.assertEqual(s_data['total_runs'], 5)
            self.assertNotIn('secret', s_data)
            self.assertNotIn('extra', s_data['by_model'][0])

            with self.assertRaises(web.HTTPForbidden):
                await gw.handle_agy(make_mocked_request('GET', '/api/agy/stats?evil=1', headers=headers))
            with self.assertRaises(web.HTTPBadRequest):
                await gw.handle_agy(make_mocked_request('GET', '/api/agy/stats?window_hours=9999', headers=headers))

            r_sw = await gw.handle_agy(make_mocked_request('POST', '/api/agy/profiles/p2/switch', headers=headers))
            sw_data = json.loads(r_sw.text)
            self.assertEqual(sw_data['active'], 'p2')
            self.assertEqual(sw_data['profiles'][0]['checked_at'], '2026-12-20T03:00:00Z')
            self.assertEqual(calls[-1][3], 'manage-agy-profiles')

            r_brk = await gw.handle_agy(json_req('POST', '/api/agy/breaker/reset', {'model_group': 'gemini-4', 'profile_id': 'p1'}))
            self.assertEqual(r_brk.status, 204)
            self.assertEqual(calls[-1][3], 'manage-anti-gateway')

            with self.assertRaises(web.HTTPBadRequest):
                await gw.handle_agy(json_req('POST', '/api/agy/breaker/reset', {'model_group': '../bad'}))

            r_run = await gw.handle_agy(json_req('POST', '/api/agy/sessions/s1/runs', {
                'text': 'hi orch', 'request_id': '11111111-1111-1111-1111-111111111111',
                'model': 'gemini-pro-orchestrator-neon',
                'orchestrator_planner': 'gemini-4-neon-high',
                'orchestrator_executor': 'gemini-helium-high',
            }))
            self.assertEqual(r_run.status, 200)
            self.assertEqual(calls[-1][2]['orchestrator_planner'], 'gemini-4-neon-high')
            self.assertEqual(calls[-1][2]['orchestrator_executor'], 'gemini-helium-high')

            r_q = await gw.handle_agy(json_req('POST', '/api/agy/sessions/s1/queue', {
                'text': 'queued orch',
                'orchestrator_planner': 'gemini-4-carbon-high',
                'orchestrator_executor': 'gemini-helium-high',
            }))
            q_data = json.loads(r_q.text)
            self.assertEqual(q_data['items'][0]['orchestrator_planner'], 'gemini-4-carbon-high')

            pub_sess = connector._public_session({
                'id': 's1', 'project': 'demo', 'title': 'S1', 'updated_at': '2026-12-20T00:00:00Z',
                'active_run_id': None, 'grants': ['edit', 'command', 123, 'x' * 80],
            })
            self.assertEqual(pub_sess['grants'], ['edit', 'command'])

            r_clr = await gw.handle_agy(make_mocked_request('DELETE', '/api/agy/sessions/s1/grants?kind=edit', headers=headers))
            self.assertEqual(r_clr.status, 200)
            self.assertEqual(json.loads(r_clr.text)['grants'], [])
            with self.assertRaises(web.HTTPBadRequest):
                await gw.handle_agy(make_mocked_request('DELETE', '/api/agy/sessions/s1/grants?kind=../bad', headers=headers))
