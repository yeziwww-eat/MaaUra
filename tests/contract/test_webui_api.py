import json
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from maauma.core.device_lease import DeviceLease
from maauma.core.paths import device_lock_path, webui_pid_path
from maauma.tasks._base import RiskLevel, TaskResult, TaskStatus
from maauma.webui import EventHub, WebApi, WebUIServer, format_sse
from maauma.webui.launcher import claim_pid

class DummyPlugin:
    id, label, help_text, verified, risk_level = 'dummy', '测试', '说明', True, RiskLevel.READ_ONLY
    def default_settings(self): return dict(enabled=False)
    def settings_schema(self): return [dict(key='enabled')]
    def run(self, ctx): return TaskResult(TaskStatus.SUCCESS)
    def validate_settings(self, raw):
        if set(raw) != {'enabled'} or type(raw['enabled']) is not bool:
            raise ValueError(f'{raw!r} 应只有布尔 enabled')
        return raw

class Contract(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.plugin, self.engine = DummyPlugin(), Mock()
        self.engine.capture.side_effect = self.engine.connect.side_effect = AssertionError
        self.api = WebApi(runtime_root=root, plugins=[self.plugin], engine=self.engine)
        self.server = WebUIServer(self.api, port=0).start()
        self.addCleanup(self.server.stop)

    def request(self, path, body=None, code=200):
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        try:
            response = urlopen(Request(self.server.url + path, data, {'Content-Type': 'application/json'}), timeout=3)
        except HTTPError as exc:
            response = exc
        with response:
            self.assertEqual(response.status, code)
            return json.load(response)

    def test_state(self):
        state = self.request('/api/state')
        self.assertEqual(set(state), {'scheduler', 'plugins', 'ledger', 'lease', 'recent_runs'})
        p, = state['plugins']
        self.assertEqual((p['settings_schema'], p['settings']), ([{'key': 'enabled'}], {'enabled': False}))
        self.assertEqual((p['state']['daily_runs'], state['ledger']['tp']), (0, None))
        self.assertIsNone(state['lease'])
        lock = device_lock_path(self.api.store.runtime_root)
        lock.parent.mkdir(exist_ok=True, parents=True)
        lock.write_bytes(b'{')
        self.assertIsNone(self.request('/api/state')['lease'])
        self.assertEqual(lock.read_bytes(), b'{')
        self.assertFalse(self.engine.mock_calls)
        self.assertFalse(self.api.store.path.exists())

    def test_static(self):
        for path in ('/', '/api.js', '/style.css', '/vendor/vue.global.prod.js', '/static/api.js'):
            with urlopen(self.server.url + path, timeout=3) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())
        for path in ('/../server.py', '/static/../server.py', '/%2e%2e/server.py'):
            self.request(path, code=404)

    def test_pid(self):
        pid = webui_pid_path(self.api.store.runtime_root)
        pid.parent.mkdir(exist_ok=True, parents=True)
        for invalid in ('broken', '4294967296'):
            pid.write_text(invalid, encoding='utf-8')
            claim_pid(pid)
            with self.assertRaisesRegex(SystemExit, str(os.getpid())):
                claim_pid(pid)
            self.assertEqual(pid.read_text(encoding='utf-8'), str(os.getpid()))

    def test_settings(self):
        path = '/api/tasks/dummy/settings'
        self.request(path, dict(enabled=True))
        self.assertTrue(self.api.store.load().tasks['dummy']['enabled'])
        self.assertIn('bad', self.request(path, dict(bad=1), 400)['error'])
        self.request('/api/tasks/unknown/settings', {}, 404)
        for value in (b'{', [], dict(enabled=1)):
            self.request(path, value, 400)

    def test_scheduler(self):
        path = '/api/scheduler'
        for invalid in (True, 0, 86401, '1'):
            self.request(path, dict(poll_interval_s=invalid), 400)
        for enabled in (True, False):
            self.request(path, dict(enabled=enabled, poll_interval_s=10))
            self.assertEqual(self.request('/api/state')['scheduler']['running'], enabled)
            self.assertEqual(self.api.store.load().poll_interval_s, 10)

    def test_run(self):
        path, sync = '/api/tasks/dummy/run', {'async': False}
        self.assertEqual(self.request(path, sync)['status'], 'success')
        with DeviceLease('busy', runtime_root=self.api.store.runtime_root):
            self.assertEqual(self.request('/api/state')['lease']['owner'], 'busy')
            self.request(path, sync, 409)
        self.plugin.verified = False
        self.request(path, {}, 403)
        self.request(path, dict(allow_unverified='false'), 400)
        sync['allow_unverified'] = True
        self.request(path, sync)
        self.plugin.risk_level = RiskLevel.FORBIDDEN
        self.request(path, sync, 403)
        self.assertEqual(self.request('/api/runs?task_id=dummy&limit=1')[0]['status'], 'success')

    def test_events(self):
        hub = EventHub(1)
        clients = [hub.subscribe(), hub.subscribe()]
        for i in range(2): hub.publish('test', i)
        self.assertEqual([q.get_nowait() for q in clients], [format_sse('test', 1)] * 2)
        with urlopen(self.server.url + '/api/events', timeout=3) as stream:
            self.assertEqual(stream.headers['Content-Type'], 'text/event-stream')
            self.request('/api/tasks/dummy/settings', dict(enabled=False))
            self.request('/api/tasks/dummy/run', {}, 202)
            for event in (b'snapshot', b'state_changed', b'started', b'finished'):
                self.assertEqual(stream.readline(), b'event: ' + event + b'\n')
                self.assertTrue(stream.readline().startswith(b'data: '))
                self.assertEqual(stream.readline(), b'\n')
