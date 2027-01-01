import base64
import hmac
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import parse_qs

from maaura.scheduler import (
    NotificationDispatcher,
    NotifyConfigStore,
    SchedulerRunner,
    SchedulerStore,
)
from maaura.scheduler.notify import build_webhook_payload, classify_notification
from maaura.tasks._base import TaskResult
from maaura.tasks._base import TaskStatus as S
from tests.contract.test_scheduler_contract import DummyPlugin


class NotifyContract(TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.store = NotifyConfigStore(self.root)
        self.url, self.key = 'https://example.invalid/path/abcdef', 'fake-key'
        self.credentials = {'webhook_url': self.url, 'webhook_secret': self.key}

    def test_isolation(self):
        scheduler = SchedulerStore([], runtime_root=self.root)
        scheduler.save(scheduler.load())
        cfg = self.store.update(self.credentials)
        self.assertEqual(self.store.path, scheduler.path.with_name('notify.local.json'))
        view = cfg.to_redacted_dict()
        self.assertEqual(view['webhook_url_masked'], 'https://example.invalid/…cdef')
        self.assertFalse(self.credentials.keys() & view.keys())
        for value in self.credentials.values():
            self.assertNotIn(value, scheduler.path.read_text(encoding='utf-8'))
            self.assertNotIn(value, str(view))
        for patch in ({'desktop_enabled': False}, dict.fromkeys(self.credentials)):
            self.store.update(patch)
            cfg = self.store.load()
            self.assertEqual((cfg.webhook_url, cfg.webhook_secret), (self.url, self.key))
        for patch in ({'webhook_url': 'ftp://bad'}, {'webhook_url': 'http://'}, {'events': {'unknown': True}},
                      {'schema_version': True}, {'webhook_enabled': 1}, {'other': None}):
            with self.assertRaises(ValueError):
                self.store.update(patch)
        self.store.update(dict.fromkeys(self.credentials, ''))
        cfg = self.store.load()
        self.assertEqual((cfg.webhook_url, cfg.webhook_secret), ('', ''))

    def test_payloads(self):
        def build(kind):
            return build_webhook_payload(kind, '提示', '消息', event_category='redline', level='error',
                                         timestamp=123, **{'secret': self.key})
        self.assertEqual(build('generic'), ('', dict(app='MaaUra', title='提示', message='消息',
                                                     category='redline', level='error', ts=123)))
        text = '[提示] 消息'
        digest = hmac.new(b'123\nfake-key', b'', 'sha256').digest()
        self.assertEqual(build('feishu'), ('', dict(msg_type='text', content=dict(text=text), timestamp='123',
                                                    sign=base64.b64encode(digest).decode())))
        payload = dict(msgtype='text', text=dict(content=text))
        self.assertEqual(build('wecom'), ('', payload))
        query, data = build('dingtalk')
        self.assertEqual(data, payload)
        digest = hmac.new(b'fake-key', b'123000\nfake-key', 'sha256').digest()
        self.assertEqual(parse_qs(query), dict(timestamp=['123000'], sign=[base64.b64encode(digest).decode()]))

    def test_robot_response(self):
        from unittest.mock import patch
        url = self.url + '?key=abc'
        self.store.update(dict(self.credentials, desktop_enabled=False, webhook_enabled=True,
                               webhook_type='dingtalk', webhook_url=url))
        with patch('maaura.scheduler.notify.urlopen') as post:
            response = post.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"errcode":0}'
            dispatcher = NotificationDispatcher(self.store)
            self.assertTrue(dispatcher.send_test()['ok'])
            address = post.call_args.args[0].full_url
            self.assertTrue(address.startswith(url + '&timestamp='))
            self.assertIn('&sign=', address)
            response.read.return_value = b'{"errcode":1}'
            with self.assertLogs(level='WARNING'):
                self.assertFalse(dispatcher.send_test()['ok'])

    def test_filters(self):
        desktop, posted = Mock(), Event()
        post = Mock(side_effect=lambda *_: posted.set())
        dispatch = NotificationDispatcher(self.store, desktop_sender=desktop, http_post=post)
        self.store.update(dict(self.credentials, webhook_enabled=True))
        self.assertFalse(dispatch.notify('started', {}))
        self.assertFalse(dispatch.notify('log', {'level': 'ERROR'}))
        for kind, data, category in [('finished', {'status': S.NEEDS_REVIEW}, 'degraded'),
                                     ('finished', {'status': S.BLOCKED_REDLINE}, 'redline'),
                                     ('degraded', {}, 'degraded'), ('maintenance', {}, 'maintenance'),
                                     ('maintenance_cleared', {}, 'maintenance'), ('warning', {}, 'race_degrade'),
                                     ('error', {}, 'race_degrade'), ('finished', {'status': S.WAITING}, 'key_finished'),
                                     ('finished', {'status': S.APP_UPDATE_REQUIRED}, 'app_update')]:
            with self.subTest(kind=kind, category=category):
                posted.clear()
                desktop.reset_mock()
                post.reset_mock()
                self.store.update({'events': {category: False}})
                self.assertFalse(dispatch.notify(kind, data))
                self.store.update({'events': {category: True}})
                self.assertTrue(dispatch.notify(kind, data))
                self.assertTrue(posted.wait(timeout=1))
                desktop.assert_called_once()
                post.assert_called_once()
                self.assertEqual(post.call_args.args[1]['category'], category)

    def test_nonblocking(self):
        self.store.update(dict(self.credentials, webhook_enabled=True))
        entered, release, desktop = Event(), Event(), Mock()
        def block(url, payload, timeout):
            entered.set()
            release.wait(timeout=2)
        dispatch = NotificationDispatcher(self.store, desktop_sender=desktop, http_post=block)
        try:
            start = monotonic()
            self.assertTrue(dispatch.notify('degraded', {}))
            self.assertLess(monotonic() - start, .2)
            self.assertTrue(entered.wait(timeout=1))
            desktop.assert_called_once()
            result = dispatch.send_test(timeout_s=.05)
            self.assertTrue(result['desktop']['sent'])
            self.assertFalse(result['webhook']['sent'])
            self.assertIn('超时', result['webhook']['error'])
        finally:
            release.set()
        post = Mock(side_effect=TimeoutError(self.url + self.key))
        dispatch = NotificationDispatcher(self.store, desktop_sender=desktop, http_post=post)
        with self.assertLogs(level='WARNING') as log:
            result = dispatch.send_test()
        self.assertFalse(result['ok'])
        self.assertTrue(result['desktop']['sent'])
        self.assertEqual(post.call_args.args[2], 8.0)
        for value in self.credentials.values():
            self.assertNotIn(value, str((result, log.output)))

    def test_runner(self):
        plugin, events = DummyPlugin(), []
        store = SchedulerStore([plugin], runtime_root=self.root)
        cfg = store.load()
        cfg.notify_enabled = True
        store.save(cfg)
        def collect(kind, payload):
            if item := classify_notification(kind, payload):
                events.append(item[0])
        runner = SchedulerRunner(store, Mock(), Mock(), [], notifier=collect,
                                 maintenance_probe_fn=Mock(return_value=TaskResult(S.SUCCESS)))
        plugin.run = Mock(return_value=TaskResult(S.MAINTENANCE))
        runner.run_task_now(plugin.id)
        runner.probe_maintenance_now()
        runner.push_alert(plugin.id, 'degraded', '恢复过多')
        for status in (S.SUCCESS, S.BLOCKED_REDLINE, S.APP_UPDATE_REQUIRED):
            plugin.run.return_value = TaskResult(status)
            runner.run_task_now(plugin.id)
        self.assertEqual(events, ['maintenance', 'maintenance', 'degraded', 'key_finished', 'redline', 'app_update'])
