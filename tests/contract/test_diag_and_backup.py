import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from maaura.cli.diagnostics import main
from maaura.core.atomic_io import backup_path_for, write_json_atomic
from maaura.core.paths import runs_path
from maaura.runtime.diag_bundle import build_diagnostics_zip, sanitize_obj, sanitize_text
from maaura.scheduler.notify import notify_config_path
from maaura.tasks._base import RiskLevel
from maaura.webui import WebApi, WebUIServer
from tests.contract import test_webui_api
from tests.contract.test_webui_api import DummyPlugin


class Diagnostics(unittest.TestCase):
    request = test_webui_api.Contract.request

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        forbidden = DummyPlugin()
        forbidden.id, forbidden.risk_level = 'blocked', RiskLevel.FORBIDDEN
        self.api = WebApi(runtime_root=self.root, plugins=[DummyPlugin(), forbidden])
        self.server = WebUIServer(self.api, port=0).start()
        self.addCleanup(self.server.stop)
        self.path = self.api.store.path

    def test_roundtrip(self):
        self.request('/api/scheduler', dict(poll_interval_s=21))
        runtime = self.api.store.state_path
        self.assertFalse(runtime.exists())
        cfg = self.api.store.load()
        cfg.task_states['dummy'].daily_runs = 7
        self.api.store.save_state_only(cfg)
        state_before = runtime.read_bytes()
        original = self.request('/api/config/export')
        self.assertEqual(set(original), {'schema_version', 'scheduler', 'tasks', 'exported_at'})
        self.assertEqual(set(original['scheduler']), {'poll_interval_s', 'notify_enabled', 'idle_action',
                                                     'close_action', 'confirm_on_exit', 'daily_reset_restart'})
        self.assertEqual(original['tasks'], {'dummy': {'enabled': False}})
        self.request('/api/scheduler', dict(poll_interval_s=22))
        self.request('/api/tasks/dummy/settings', dict(enabled=True))
        before = self.path.read_bytes()
        self.assertEqual(self.request('/api/config/import', original), {'imported': True})
        self.assertEqual(runtime.read_bytes(), state_before)
        self.assertFalse(backup_path_for(runtime).exists())
        self.assertFalse({'task_states', 'alerts', 'wake_at'} & json.loads(self.path.read_bytes()).keys())
        self.assertEqual(backup_path_for(self.path).read_bytes(), before)
        restored = self.request('/api/config/export')
        for field in ('tasks', 'scheduler'):
            self.assertEqual(restored[field], original[field])
        self.assertFalse(self.request('/api/state')['scheduler']['enabled'])
        self.assertFalse(self.api.runner.is_running)

    def test_reject_without_write(self):
        self.request('/api/scheduler', dict(poll_interval_s=21))
        original = self.request('/api/config/export')
        before = self.path.read_bytes()
        invalid = [b'{', b'[]', {}, dict(original, schema_version=True), dict(original, exported_at=8),
                   dict(original, extra=True), dict(original, tasks=[]), dict(original, scheduler=None)]
        for prefs in [dict(enabled=True), dict(poll_interval_s=True), dict(poll_interval_s=0),
                      dict(poll_interval_s=86401), dict(close_action='none'), dict(idle_action='none'),
                      dict(confirm_on_exit=0), dict(last_daily_restart_day='')]:
            invalid.append(dict(original, scheduler=prefs))
        for tasks in [dict(unknown={}), dict(blocked=dict(enabled=False)), dict(dummy=1),
                      dict(dummy=dict(enabled=1)), dict(dummy=dict(enabled=True, unknown=True))]:
            invalid.append(dict(original, tasks=tasks, scheduler=dict(poll_interval_s=42)))
        for payload in invalid:
            with self.subTest(payload=payload):
                self.request('/api/config/import', payload, 400)
                self.assertEqual(self.path.read_bytes(), before)

    def check_zip(self, data):
        with ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(sorted(z.namelist()), ['config_sanitized.json', 'manifest.json', 'notify_sanitized.json',
                                                    'recent_runs.json', 'recent_trace.txt', 'task_state_sanitized.json',
                                                    'templates_sha256.json'])
            docs = {name: json.loads(z.read(name)) for name in z.namelist() if name.endswith('.json')}
            trace = z.read('recent_trace.txt').decode()
            self.assertEqual(len(trace.splitlines()), 50)
            self.assertEqual(trace.splitlines()[0], 'step 3')
            text = json.dumps(docs, ensure_ascii=False) + trace
            for marker in ('private-user', 'private-auth', 'private-value'):
                self.assertNotIn(marker, text)
            for s in ('https://', 'example.invalid', 'private-sign', '私 人', 'hidden-dir', 'raw-pixels', 'raw-token'):
                self.assertNotIn(s, text)
            self.assertNotRegex(text, r'[A-Za-z]:[\\/]')
            self.assertEqual(len(docs['recent_runs.json']), 30)
            self.assertTrue(docs['task_state_sanitized.json']['alerts'])
            self.assertNotIn('alerts', docs['config_sanitized.json'])
            self.assertEqual(docs['config_sanitized.json']['poll_interval_s'], 21)
            self.assertEqual(docs['notify_sanitized.json'], {'desktop_enabled': True, 'events': {'key_finished': False}})
            return docs

    def test_bundle_cli_http(self):
        # 故意注入非标准字段验证诊断包；关闭服务前恢复可被调度器读取的配置。
        self.addCleanup(self.api.store.save, self.api.store.load())
        url = 'https://example.invalid/hook'
        message = url + r' C:\Users\私 人\logs'
        write_json_atomic(notify_config_path(self.root), dict(webhook_url=url, webhook_secret='private-sign',
                                                             desktop_enabled=True, events={'key_finished': False}))
        write_json_atomic(self.path, dict(poll_interval_s=21, access_token='raw-token'))
        write_json_atomic(self.api.store.state_path, dict(alerts=[dict(message=message)], username='private-user'))
        logs = self.root / 'logs'
        logs.mkdir(exist_ok=True)
        lines = [f'step {i}' for i in range(50)] + [message, 'private-sign',
                'username=private-user Authorization: Bearer private-auth password=private-value']
        (logs / 'trace-2026-01-01.log').write_text('\n'.join(lines), encoding='utf-8')
        write_json_atomic(runs_path(self.root), [dict(reason=r'D:\hidden-dir\run', payload='raw-pixels'),
                                                dict(reason='private-sign')] * 20)
        templates = self.root / 'templates'
        templates.mkdir()
        (templates / 'sample.png').write_bytes(b'raw-pixels')
        data, _ = build_diagnostics_zip(runtime_root=self.root, repo_root=self.root, templates_root=templates)
        docs = self.check_zip(data)
        self.assertIsNone(docs['manifest.json']['git_head'])
        self.assertEqual(docs['templates_sha256.json']['sample.png']['sha256'], hashlib.sha256(b'raw-pixels').hexdigest())
        with redirect_stdout(io.StringIO()) as output:
            main(['export', '--runtime-root', str(self.root)])
        archive, = (self.root / 'tmp').glob('*.zip')
        self.assertIn(archive.name, output.getvalue())
        self.check_zip(archive.read_bytes())
        with urlopen(self.server.url + '/api/diagnostics/bundle', timeout=10) as response:
            self.assertEqual(response.headers.get_content_type(), 'application/zip')
            self.assertTrue(response.headers.get_filename().endswith('.zip'))
            self.check_zip(response.read())

    def test_redaction(self):
        self.assertEqual(sanitize_text(r'C:\Users\私 人\a'), r'C:\Users\<USER>\a')
        self.assertEqual(sanitize_text('HTTPS://example.invalid/hook'), '<REDACTED_URL>')
        for key in ('apiKey', 'PASSWORD', 'webhook_url', 'access_token', 'signSecret'):
            self.assertEqual(sanitize_obj([{key: 'hidden'}]), [{key: '<REDACTED>'}])
            self.assertNotIn('hidden', sanitize_text(json.dumps({key: 'hidden'})))
