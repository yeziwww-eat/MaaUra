import http.client
import json
import os
import unittest
from copy import deepcopy
from datetime import datetime
from tempfile import TemporaryDirectory
from time import monotonic
from threading import Event
from unittest.mock import Mock, patch
from maaura import __version__
from maaura.core.atomic_io import backup_path_for
from maaura.core.device_config import load_device_config
from maaura.runtime import updater
from maaura.runtime.recovery import TaskCancelledError
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from maaura.core.clock import now_local
from maaura.core.device_lease import DeviceLease
from maaura.core.paths import device_lock_path, webui_pid_path
from maaura.scheduler import SchedulerRunner
from maaura.tasks._base import RiskLevel, ScheduleDecision, TaskResult, TaskStatus
from maaura.webui import EventHub, WebApi, WebUIServer, format_sse
from maaura.webui.launcher import claim_pid

class DummyPlugin:
    id, label, help_text, verified, risk_level = 'dummy', '测试', '说明', True, RiskLevel.READ_ONLY
    def default_settings(self): return dict(enabled=False)
    def settings_schema(self): return [dict(key='enabled')]
    def can_schedule(self, state, settings, now): return ScheduleDecision(True)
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

    def test_daily_reset_settings(self):
        path = '/api/scheduler'
        initial = self.request('/api/state')['scheduler']
        self.assertIs(initial['daily_reset_restart'], True)
        self.assertEqual(initial['last_daily_restart_day'], '')
        settings = dict(daily_reset_restart=False, last_daily_restart_day='2024-02-29')
        self.assertEqual(self.request(path, settings), settings)
        for invalid in (dict(daily_reset_restart=1), dict(last_daily_restart_day='2025-02-29'),
                        dict(last_daily_restart_day='20240229'), dict(last_daily_restart_day=None)):
            self.request(path, invalid, 400)
        saved = self.request('/api/state')['scheduler']
        self.assertIs(saved['daily_reset_restart'], False)
        self.assertEqual(saved['last_daily_restart_day'], '2024-02-29')
        self.request(path, dict(daily_reset_restart=True, last_daily_restart_day=''))

    def test_device_config(self):
        path = '/api/device/config'
        self.assertIsNone(self.request(path))
        base = dict(schema_version=1, region='jp', adb_executable='adb.exe', instance_index=2,
                    mumu_manager_executable='MuMuManager.exe', adb_address=None)
        self.assertEqual(self.request(path, base), base)
        for bad in (dict(region='xx'), dict(region=None), dict(instance_index=True), dict(instance_index=-1),
                    dict(adb_executable=' '), dict(adb_address='localhost:5555'), dict(mumu_manager_executable=None),
                    dict(schema_version=True), dict(other='bad'), dict(adb_address='host:0', mumu_manager_executable=None)):
            with self.subTest(bad=bad):
                self.request(path, base | bad, 400)
                self.assertEqual(self.request(path), base)
        direct = dict(base, region='cn', adb_address='localhost:5555', mumu_manager_executable=None)
        self.assertEqual(self.request(path, direct), direct)
        cfg = load_device_config(runtime_root=self.api.store.runtime_root)
        self.assertEqual((cfg.region, cfg.adb_address), ('cn', 'localhost:5555'))
        self.assertFalse(self.engine.mock_calls)

    @patch.object(updater, 'check_for_update')
    def test_update_check(self, check):
        path = '/api/updater/check'
        status = '/api/updater/status'
        self.assertFalse(self.request(status)['checked'])
        self.request(path, {'repo': 'other'}, 400)
        self.request(status + '?force=1', code=400)
        check.assert_not_called()
        check.return_value = updater.UpdateCheckResult(True, __version__, '3.0.0', True)
        self.assertTrue(self.request(path, {})['has_update'])
        check.assert_called_once_with(__version__, timeout_s=8.0)
        check.side_effect = [updater.UpdateCheckResult(False, __version__, error='offline'), TimeoutError('timeout')]
        for reason in ('offline', 'timeout'):
            result = self.request(path, {})
            self.assertEqual(result['error'], reason)
            self.assertFalse(result['ok'])
            self.assertFalse(result['has_update'])
            self.assertEqual(self.request(status), result)
        self.assertFalse(self.engine.mock_calls)

    def test_notify(self):
        path = '/api/notify'
        url, key = 'https://example.invalid/hook/abcdef', 'private-test'
        self.assertFalse(self.request(path)['has_webhook_url'])
        saved = self.request(path, {'webhook_url': url, 'webhook_secret': key, 'desktop_enabled': False})
        self.assertEqual(saved, self.request(path))
        self.assertEqual(saved['webhook_url_masked'], 'https://example.invalid/…cdef')
        self.assertTrue(saved['has_webhook_secret'])
        self.assertFalse({'webhook_url', 'webhook_secret'} & saved.keys())
        for patch in ({'webhook_type': 'other'}, {'webhook_url': 'file:///bad'}, {'oops': key},
                      {'events': {'redline': 1}}, {'webhook_secret': 1}):
            error = self.request(path, patch, 400)
            self.assertNotIn(key, str(error))
        self.request(path + '/test', {'bad': True}, 400)
        result = self.request(path + '/test', {})
        self.assertFalse(result['ok'])
        for channel in ('desktop', 'webhook'):
            self.assertEqual(result[channel], {'sent': False, 'error': ''})
        for value in (url, key):
            self.assertNotIn(value, str((saved, result, self.request('/api/state'))))
        self.assertFalse(self.engine.mock_calls)

    def test_corrupt_stats(self):
        path = self.api.stats.path
        path.write_bytes(b'not a database')
        with self.assertLogs('maaura.webui.routes', level='WARNING'):
            api = WebApi(runtime_root=self.api.store.runtime_root, plugins=[self.plugin], engine=self.engine)
        self.server.http.api = api
        self.assertIsNone(api.stats)
        self.assertIn('scheduler', self.request('/api/state'))
        error = {'error': '统计库暂不可用'}
        self.assertEqual(self.request('/api/ledger/stats', code=503), error)
        self.assertEqual(self.request('/api/ledger/reveal', {}, 503), error)
        self.assertEqual(path.read_bytes(), b'not a database')

    def test_ledger_stats(self):
        path = '/api/ledger/stats'
        self.assertEqual(self.request(path)['period'], 'day')
        for period in ('day', 'week', 'month', 'all'):
            self.assertEqual(self.request(path + '?period=' + period)['period'], period)
        for query in ('period=', 'period=year', 'period=day&period=day', 'other=all'):
            self.request(path + '?' + query, code=400)
        self.request('/api/ledger/reveal', {'gems': 0}, 400)
        self.api.ledger.observe_assets(gold=40, gems=30)
        result = self.request('/api/ledger/reveal', {})
        self.assertEqual(result['after'], dict(gold=40, gems=30, exp=0))
        self.assertEqual(self.request(path)['locked']['revealed_at'], result['revealed_at'])
        self.assertFalse(self.engine.mock_calls)

    def test_run_metrics(self):
        self.plugin.run = Mock(return_value=TaskResult(TaskStatus.SUCCESS, payload=dict(exp=9, fans=22)))
        self.request('/api/tasks/dummy/run', {'async': False})
        stats = self.request('/api/ledger/stats?period=all')['summary']
        self.assertEqual((stats['fans'], stats['exp_delta'], stats['by_task']), (22, 9, {'dummy': 1}))
        self.assertEqual(self.api.ledger.load().exp_total, 9)

    def test_close_preferences(self):
        scheduler = self.request('/api/state')['scheduler']
        self.assertEqual(scheduler['close_action'], 'exit')
        self.assertIs(scheduler['confirm_on_exit'], True)
        path = '/api/scheduler'
        self.request(path, dict(close_action='tray', confirm_on_exit=False))
        saved = self.api.store.load()
        self.assertEqual(saved.close_action, 'tray')
        self.assertIs(saved.confirm_on_exit, False)
        for value in ('hide', '', 123):
            self.request(path, dict(close_action=value, confirm_on_exit=True), 400)
        for value in (0, 'false', None):
            self.request(path, dict(confirm_on_exit=value, close_action='exit'), 400)
        scheduler = self.request('/api/state')['scheduler']
        self.assertEqual(scheduler['close_action'], 'tray')
        self.assertIs(scheduler['confirm_on_exit'], False)
        self.assertFalse(self.engine.mock_calls)

    def test_state(self):
        state = self.request('/api/state')
        self.assertEqual(set(state), {'scheduler', 'plugins', 'ledger', 'lease', 'recent_runs'})
        p, = state['plugins']
        self.assertEqual((p['tier'], p['recovery_mode']), ('core_safe', 'session_reenter'))
        scheduler = state['scheduler']
        self.assertFalse({'degraded', 'degraded_reason', 'recovery_count'} & scheduler.keys())
        self.assertEqual((scheduler['idle_action'], scheduler['current_task_id'], scheduler['alerts']),
                         ('stay_home', None, []))
        self.assertEqual(p['category'], 'base')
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

    def test_host_allowlist(self):
        # 回环绑定时必须校验 Host，阻断 DNS rebinding 借道浏览器读取本地接口。
        port = self.server.http.server_address[1]

        def get(method, path, host, body=None):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
            headers = {'Content-Type': 'application/json'}
            if host is not None:
                headers['Host'] = host
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            conn.close()
            return response.status, payload

        for host in (f'127.0.0.1:{port}', f'localhost:{port}'):
            self.assertEqual(get('GET', '/api/state', host)[0], 200)
        for host in ('evil.example.com', '127.0.0.1.evil.example.com', f'127.0.0.1:{port + 1}', ''):
            with self.subTest(host=host):
                status, payload = get('GET', '/api/state', host)
                self.assertEqual(status, 403)
                self.assertIn('Host', payload.decode())
        status, _ = get('POST', '/api/scheduler', 'evil.example.com', b'{"enabled": true}')
        self.assertEqual((status, self.api.store.load().enabled), (403, False))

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

    def test_settings_conflict(self):
        path = '/api/tasks/dummy/settings'
        base = self.request('/api/state')['plugins'][0]['settings']
        self.assertEqual(self.request(path, dict(enabled=True, expected_settings=base)), dict(enabled=True))
        error = self.request(path, dict(enabled=False, expected_settings=base), 409)
        self.assertEqual(error, {'error': '配置已被后台更新，请刷新后重试'})
        self.request(path, dict(enabled=False, expected_settings=None), 400)
        self.assertTrue(self.api.store.load().tasks['dummy']['enabled'])
        self.assertEqual(self.request(path, dict(enabled=False)), dict(enabled=False))

    def test_settings_response_reads_disk(self):
        store = self.api.store
        save = store.save_config_only

        def persist(cfg, **kwargs):
            # 模拟磁盘落盘值与请求不同，防止接口直接回显请求体。
            cfg = deepcopy(cfg)
            cfg.tasks['dummy'] = dict(enabled=False)
            cfg.poll_interval_s = 31
            save(cfg, **kwargs)

        with patch.object(store, 'save_config_only', side_effect=persist):
            self.assertEqual(self.request('/api/tasks/dummy/settings', dict(enabled=True)), dict(enabled=False))
            self.assertEqual(self.request('/api/scheduler', dict(poll_interval_s=12)), dict(poll_interval_s=31))
        self.assertFalse(store.state_path.exists())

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

    def test_stale_lease_pid_reuse(self):
        # 重启后陈旧租约的 PID 可能属于任意活进程；必须凭 acquired_at 识别复用后放行。
        if os.name != 'nt':
            self.skipTest('PID 复用判定依赖 Windows 进程创建时间')
        lock = device_lock_path(self.api.store.runtime_root)
        lock.parent.mkdir(exist_ok=True, parents=True)
        lease = dict(owner='ghost', pid=os.getpid(), acquired_at='2000-01-01T00:00:00+08:00', task_id=None)
        lock.write_text(json.dumps(lease), encoding='utf-8')
        self.assertEqual(self.request('/api/tasks/dummy/run', {'async': False})['status'], 'success')

    def test_reset_and_alerts(self):
        reset, dismiss = '/api/tasks/dummy/reset', '/api/alerts/dismiss'
        self.request('/api/tasks/unknown/reset', {}, 404)
        self.request(reset, dict(extra=True), 400)
        for body in ({}, {'alert_id': '  '}, {'alert_id': True}, {'alert_id': 'a', 'extra': 1}):
            self.request(dismiss, body, 400)
        for status in (TaskStatus.FAILED, TaskStatus.RECOVERABLE, TaskStatus.NEEDS_REVIEW, TaskStatus.BLOCKED_REDLINE):
            cfg = self.api.store.load()
            state = cfg.task_states['dummy']
            state.last_status, state.consecutive_failures = status, 2 if status == TaskStatus.RECOVERABLE else 3
            self.api.store.save(cfg)
            first, second = [self.api.runner.push_alert('dummy', 'warning', msg) for msg in ('a', 'b')]
            self.assertEqual(self.request(dismiss, dict(alert_id=first['id'])), dict(dismissed=first['id']))
            self.assertEqual(self.request('/api/state')['scheduler']['alerts'], [second])
            self.assertEqual(self.request(reset, {}), dict(task_id='dummy', reset=True))
            cfg = self.api.store.load()
            state = cfg.task_states['dummy']
            self.assertEqual((state.last_status, state.consecutive_failures, cfg.alerts), (None, 0, []))

    def test_maintenance_probe(self):
        path = '/api/scheduler/maintenance/probe'
        for body in ({'extra': True}, {'async': 1}, {'async': 'true'}, {'async': None}):
            self.request(path, body, 400)
        api = self.api
        probe = Mock(side_effect=[TaskResult(TaskStatus.MAINTENANCE, '维护中'), TaskResult(TaskStatus.SUCCESS)])
        api.runner = SchedulerRunner(api.store, api.runner.context_factory, api.ledger, api.runs,
                                     maintenance_probe_fn=probe, on_event=api.hub.publish)
        cfg = api.store.load()
        cfg.maintenance_mode, cfg.maintenance_reason = True, '维护中'
        cfg.maintenance_since = cfg.maintenance_next_probe = now_local()
        cfg.maintenance_attempts, cfg.maintenance_backoff_s = 1, 300
        api.store.save(cfg)
        with urlopen(self.server.url + '/api/events', timeout=5) as stream:
            self.event(stream, 'snapshot')
            snap = self.request(path, {})
            self.assertEqual(self.event(stream, 'log')['level'], 'WARNING')
            self.assertEqual(self.event(stream, 'maintenance'), snap)
            self.event(stream, 'state_changed')
            self.assertEqual((snap['maintenance_attempts'], snap['maintenance_backoff_s']), (2, 600))
            scheduler = self.request('/api/state')['scheduler']
            keys = ('maintenance_mode', 'maintenance_reason', 'maintenance_attempts', 'maintenance_backoff_s',
                    'maintenance_since', 'maintenance_next_probe')
            self.assertEqual({k: scheduler[k] for k in keys}, snap)
            self.assertFalse(self.engine.mock_calls)
            self.assertEqual(self.request(path, {'async': True}, 202), {'probing': True})
            self.assertEqual(self.event(stream, 'log')['level'], 'INFO')
            self.assertFalse(self.event(stream, 'maintenance_cleared')['maintenance_mode'])
            self.event(stream, 'state_changed')
            self.assertFalse(self.request('/api/state')['scheduler']['maintenance_mode'])
            self.assertFalse(self.request(path, {'async': False})['maintenance_mode'])

    def test_idle_action_and_removed_route(self):
        self.request('/api/scheduler/degraded/clear', {}, 404)
        for value in ('close_game', 'stay_home'):
            self.request('/api/scheduler', dict(idle_action=value))
            for bad in ('', 'exit', 1, None):
                self.assertIn('idle_action', self.request('/api/scheduler', dict(idle_action=bad), 400)['error'])
            self.assertEqual(self.request('/api/state')['scheduler']['idle_action'], value)

    def test_categories(self):
        self.plugin.risk_level = RiskLevel.FREE_ENERGY
        self.assertEqual(self.request('/api/state')['plugins'][0]['category'], 'idle')
        for value in ('base', 'idle', 'daily', 'monthly'):
            for category in (value, Mock(value=value)):
                self.plugin.category = category
                self.assertEqual(self.request('/api/state')['plugins'][0]['category'], value)

    def test_reenable_preserves_runtime_until_explicit_reset(self):
        path = '/api/tasks/dummy/settings'
        for status in (TaskStatus.NEEDS_REVIEW, TaskStatus.FAILED, TaskStatus.BLOCKED_REDLINE,
                       TaskStatus.APP_UPDATE_REQUIRED):
            cfg = self.api.store.load()
            state = cfg.task_states['dummy']
            state.last_status, state.last_reason = status, '错误'
            state.consecutive_failures, state.next_run = 3, now_local()
            self.api.store.save(cfg)
            self.api.runner.push_alert('dummy', 'warning', '错误')
            runtime = self.api.store.state_path
            before = runtime.read_bytes(), backup_path_for(runtime).read_bytes()
            self.request(path, dict(enabled=False))
            self.assertEqual(self.api.store.load().task_states['dummy'].last_status, status)
            self.request(path, dict(enabled=True))
            self.request('/api/scheduler', dict(poll_interval_s=23, enabled=False))
            self.assertEqual((runtime.read_bytes(), backup_path_for(runtime).read_bytes()), before)
            saved = json.loads(self.api.store.path.read_bytes())
            self.assertTrue(saved['tasks']['dummy']['enabled'])
            self.assertFalse({'task_states', 'alerts', 'wake_at'} & saved.keys())
            self.request('/api/tasks/dummy/reset', {})
            cfg = self.api.store.load()
            state = cfg.task_states['dummy']
            self.assertEqual((state.last_status, state.last_reason, state.consecutive_failures,
                              state.next_run, cfg.alerts), (None, '', 0, None, []))

    def test_context_logs(self):
        def run(ctx):
            ctx.log('开始')
            ctx.log('[perf] total=1s')
            return TaskResult(TaskStatus.SUCCESS)
        self.plugin.run = run
        self.request('/api/tasks/dummy/run', {'async': False})
        logs = self.request('/api/logs')
        self.assertEqual([e['level'] for e in logs], ['INFO', 'INFO', 'DEBUG', 'INFO'])
        self.assertEqual([(e['level'], e['kind'], e['message']) for e in logs[1:-1]],
                         [('INFO', 'user', '开始'), ('DEBUG', 'dev', '[perf] total=1s')])

    def test_calibrate(self):
        path = '/api/ledger/calibrate'
        for body in ({}, {'tp': True}, {'tp': -1}, {'tp': 201}, {'rp': False}, {'rp': 2.0},
                     {'tp': 5, 'rp': 21}, {'rp': -1}, {'extra': 1}):
            self.request(path, body, 400)
        self.assertIsNone(self.api.ledger.load().tp)
        snapshot = self.request(path, dict(tp=200, rp=20))
        self.assertEqual((snapshot['tp'], snapshot['rp']), (200, 20))
        updated = self.request(path, dict(tp=0))
        self.assertEqual((updated['tp'], updated['rp_at']), (0, snapshot['rp_at']))
        self.assertEqual(self.request(path, dict(rp=0))['tp_at'], updated['tp_at'])
        self.assertFalse(self.engine.mock_calls)

    def event(self, stream, name):
        self.assertEqual(stream.readline(), f'event: {name}\n'.encode())
        data = stream.readline()
        self.assertTrue(data.startswith(b'data: '))
        self.assertEqual(stream.readline(), b'\n')
        return json.loads(data[6:])

    def test_disable_during_task(self):
        started, cancelled, release = Event(), Event(), Event()

        def run(ctx):
            started.set()
            try:
                for _ in range(500):
                    ctx.check_cancelled()
                    if release.wait(timeout=0.01):
                        break
            except TaskCancelledError:
                cancelled.set()
                raise
            return TaskResult(TaskStatus.SUCCESS)

        self.plugin.run = run
        self.addCleanup(self.api.runner.stop)
        self.addCleanup(release.set)
        path = '/api/scheduler'
        self.request('/api/tasks/dummy/settings', dict(enabled=True))
        self.request(path, dict(enabled=True, daily_reset_restart=False))
        self.assertTrue(started.wait(timeout=2))
        for invalid in (dict(poll_interval_s=0), dict(last_daily_restart_day='2025-02-29'), dict(close_action='bad')):
            self.request(path, dict(enabled=False, **invalid), 400)
        self.assertFalse(cancelled.wait(timeout=0.05))
        before = self.request('/api/state')['scheduler']
        self.assertEqual((before['running'], before['enabled'], before['current_task_id']), (True, True, 'dummy'))
        fields = dict(enabled=False, poll_interval_s=37, close_action='tray')
        self.assertEqual(self.request(path, fields, 200), fields)
        self.assertTrue(cancelled.is_set())
        after = self.request('/api/state')['scheduler']
        self.assertEqual((after['running'], after['enabled'], after['current_task_id']), (False, False, None))
        saved = self.api.store.load()
        self.assertEqual(saved.task_states['dummy'].last_reason, '任务已取消')
        self.assertEqual((saved.enabled, saved.poll_interval_s, saved.close_action), (False, 37, 'tray'))
        self.api.runner.tick_once()
        self.assertFalse(self.api.store.load().enabled)

    def test_timeout_no_implicit_restart(self):
        path = '/api/scheduler'
        cfg = self.api.store.load()
        cfg.enabled = True
        self.api.store.save(cfg)
        runner = self.api.runner
        with patch.object(runner, 'stop_and_disable', return_value=False), patch.object(runner, 'start') as start:
            self.assertEqual(self.request(path, dict(enabled=False), 202), dict(stopping=True))
            self.request(path, dict(poll_interval_s=37))
            self.assertEqual(self.api.store.load().poll_interval_s, 37)
            self.assertTrue(self.request('/api/state')['scheduler']['stopping'])
            start.assert_not_called()
            self.request(path, dict(enabled=True))
            start.assert_called_once_with()

    def test_stop_invalidates_accepted_run(self):
        with patch('maaura.webui.routes.Thread') as worker:
            self.request('/api/tasks/dummy/run', {}, 202)
            execute = worker.call_args.kwargs['target']
        self.request('/api/scheduler', dict(enabled=False))
        with patch.object(self.api.runner, 'run_task_now') as run:
            execute()
            run.assert_not_called()

    def test_disable_timeout_then_retry(self):
        entered, release = Event(), Event()

        def blocked(ctx):
            entered.set()
            release.wait(timeout=5)
            ctx.check_cancelled()
            return TaskResult(TaskStatus.SUCCESS)

        self.plugin.run = blocked
        self.request('/api/scheduler', dict(enabled=True, daily_reset_restart=False))
        self.request('/api/tasks/dummy/run', {}, 202)
        try:
            self.assertTrue(entered.wait(timeout=2))
            self.assertFalse(self.api.runner.stop_and_disable(timeout_s=0.01))
            self.assertTrue(self.api.store.load().enabled)
        finally:
            release.set()
        self.assertEqual(self.request('/api/scheduler', dict(enabled=False)), dict(enabled=False))
        self.assertFalse(self.api.store.load().enabled)

    def test_cancel_and_log_stream(self):
        path = '/api/scheduler/cancel'
        self.request(path, dict(force=True), 400)
        self.assertEqual(self.request(path, {}), dict(cancelled=False))
        release = Event()
        def run(ctx):
            ctx.log('等待取消')
            # 保持任务运行到取消请求返回，避免两个线程的事件顺序影响断言。
            release.wait(timeout=5)
            ctx.check_cancelled()
            return TaskResult(TaskStatus.SUCCESS)
        self.plugin.run = run
        with urlopen(self.server.url + '/api/events', timeout=5) as stream:
            self.event(stream, 'snapshot')
            self.request('/api/tasks/dummy/run', {}, 202)
            self.event(stream, 'started')
            start = self.event(stream, 'log')
            self.assertEqual(start['message'], '开始执行：测试')
            entry = self.event(stream, 'log')
            self.assertEqual(entry, dict(ts=datetime.fromisoformat(entry['ts']).isoformat(), level='INFO',
                                         kind='user', task_id='dummy', message='等待取消'))
            self.assertEqual(self.request('/api/state')['scheduler']['current_task_id'], 'dummy')
            self.assertEqual(self.request('/api/scheduler/maintenance/probe', {'async': True}, 409),
                             {'error': '当前有任务运行中，暂不可立即重探'})
            self.assertEqual(self.request(path, {}), dict(cancelled=True))
            release.set()
            self.assertEqual(self.event(stream, 'state_changed'), dict(task_id=None))
            end = self.event(stream, 'log')
            self.assertEqual(end['level'], 'ERROR')
            self.assertEqual(self.event(stream, 'error')['message'], end['message'])
            self.assertEqual(self.event(stream, 'finished')['status'], 'needs_review')
        self.assertEqual(self.request('/api/logs'), [start, entry, end])
        for i in range(201):
            self.api.hub.publish('log', dict(entry, message=str(i)))
        self.assertEqual([l['message'] for l in self.request('/api/logs')], list(map(str, range(1, 201))))
        with urlopen(self.server.url + '/api/events', timeout=3) as stream:
            self.event(stream, 'snapshot')
            self.assertEqual(self.event(stream, 'log')['message'], '1')

    def test_stop_wakes_stream(self):
        hub = EventHub(1)
        clients = [hub.subscribe(), hub.subscribe()]
        hub.publish('test', 1)
        hub.close()
        hub.publish('test', 2)
        for client in [*clients, hub.subscribe()]:
            self.assertIsNone(client.get_nowait())
        with urlopen(self.server.url + '/api/events', timeout=2) as stream:
            self.event(stream, 'snapshot')
            start = monotonic()
            self.server.stop()
            self.assertEqual(stream.read(), b'')
            self.assertLess(monotonic() - start, 0.5)

    def test_events(self):
        hub = EventHub(1)
        clients = [hub.subscribe(), hub.subscribe()]
        for i in range(2): hub.publish('test', i)
        self.assertEqual([q.get_nowait() for q in clients], [format_sse('test', 1)] * 2)
        with urlopen(self.server.url + '/api/events', timeout=3) as stream:
            self.assertEqual(stream.headers['Content-Type'], 'text/event-stream')
            self.request('/api/tasks/dummy/settings', dict(enabled=False))
            self.request('/api/tasks/dummy/run', {}, 202)
            for event in (b'snapshot', b'state_changed', b'started', b'log', b'log', b'finished'):
                self.assertEqual(stream.readline(), b'event: ' + event + b'\n')
                self.assertTrue(stream.readline().startswith(b'data: '))
                self.assertEqual(stream.readline(), b'\n')
