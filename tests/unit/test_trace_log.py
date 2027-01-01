import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from maaura.runtime.trace_log import TraceLogger


class TraceLoggerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.logs = self.root / 'logs'
        self.now = datetime(2026, 3, 10, 12, 34, 56, 123000)
        self.logger = TraceLogger(runtime_root=self.root, now_fn=lambda: self.now)

    def record(self, detail=''):
        return self.logger.record(task_id='test', module='nav', action='定位',
                                  outcome='ok', elapsed_ms=17, detail=detail)

    def test_format_and_recent_across_midnight(self):
        self.assertEqual(self.logger.recent_lines(), [])
        path = self.record('第一步')
        self.assertEqual(path, self.logs / 'trace-2026-03-10.log')
        prefix = '2026-03-10T12:34:56.123 | test | nav | 定位 | ok | 17ms | '
        self.assertEqual(path.read_bytes(), (prefix + '第一步\n').encode())
        self.record('第二步')
        self.now += timedelta(days=1)
        self.record('第三步')
        self.assertEqual(self.logger.recent_lines(limit=2), [
            prefix + '第二步', prefix.replace('03-10', '03-11') + '第三步'])
        self.assertEqual(self.logger.recent_lines(limit=0), [])

    def test_concurrent_records(self):
        barrier = Barrier(10)

        def worker(index):
            barrier.wait(timeout=10)
            for step in range(20):
                self.assertIsNotNone(self.record(f'{index}:{step}'))

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(worker, range(10)))
        expected = [f'2026-03-10T12:34:56.123 | test | nav | 定位 | ok | 17ms | {i}:{j}'
                    for i in range(10) for j in range(20)]
        self.assertCountEqual(self.logger.recent_lines(limit=201), expected)
        self.assertEqual(len(self.logger.recent_lines()), 100)

    def test_redacts_all_fields_before_writing(self):
        path = self.logger.record(
            task_id='test\n| forged', module='token=hidden', action='password="[REDACTED_SECRET] value"',
            outcome='https://example.invalid/hook',
            detail='X:/Users/private/file\r\nY:/project/secret.txt\n尾部',
        )
        text = path.read_text(encoding='utf-8')
        self.assertEqual(len(text.splitlines()), 1)
        self.assertEqual(len(text.split(' | ')), 7)
        self.assertIn(' | 0ms | ', text)
        self.assertIn('尾部', text)
        for value in ('hidden', 'dummy', 'example.invalid', 'private', 'X:', 'Y:', 'project'):
            self.assertNotIn(value, text)

    def test_rotation_only_removes_expired_trace_files(self):
        self.logs.mkdir()
        other = ['trace-2026-02-30.log', 'trace-2025-01-01.log.bak', 'other-2020-01-01.log',
                 'Trace-2020-01-02.log', 'trace-2020-1-01.log', 'trace-2027-01-01.log']
        for name in other + ['trace-2026-03-02.log', 'trace-2026-03-03.log']:
            (self.logs / name).touch()
        self.assertIsNotNone(self.record())
        self.assertFalse((self.logs / 'trace-2026-03-02.log').exists())
        self.assertTrue((self.logs / 'trace-2026-03-03.log').exists())
        self.now += timedelta(days=1)
        self.assertIsNotNone(self.record())
        self.assertFalse((self.logs / 'trace-2026-03-03.log').exists())
        for name in other:
            self.assertTrue((self.logs / name).is_file(), name)

    def test_io_failure_is_nonfatal(self):
        self.logs.touch()
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(self.record())
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.logger.recent_lines(), [])
