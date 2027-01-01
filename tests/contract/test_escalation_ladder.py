from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from maaura.runtime.recovery import HardRecoveryResult
from maaura.scheduler import SchedulerRunner, SchedulerStore
from maaura.tasks._base import RecoveryMode, TaskResult, TaskTier
from maaura.tasks._base import TaskStatus as S
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.frame_buffer import FrameRingBuffer
from tests.contract.test_scheduler_contract import DummyPlugin


class EscalationLadder(TestCase):
    at = datetime.fromisoformat('2026-12-01T12:00:00+08:00')
    step = timedelta(minutes=5)

    def setup_queue(self, mode=RecoveryMode.SESSION_REENTER):
        root = self.enterContext(TemporaryDirectory())
        self.bad, self.good = DummyPlugin(), DummyPlugin()
        self.good.id = 'healthy'
        self.bad.tier = self.good.tier = TaskTier.STANDARD
        self.bad.recovery_mode = mode
        self.bad.run = Mock(return_value=TaskResult(S.RECOVERABLE, '页面未响应'))
        self.good.run = Mock(return_value=TaskResult(S.SUCCESS))
        self.store = SchedulerStore([self.bad, self.good], runtime_root=root)
        cfg = self.store.load()
        cfg.enabled, cfg.daily_reset_restart = True, False
        self.store.save(cfg)
        self.events, self.runs, ctx = Mock(), [], Mock()
        ctx.engine.match.return_value = COMMON_HOME
        ctx.engine.frame_buffer = FrameRingBuffer()
        ctx.engine.frame_buffer.push(np.zeros((10, 10, 3), dtype=np.uint8))
        self.recover = Mock(return_value=HardRecoveryResult(True, '已归位'))
        self.runner = SchedulerRunner(self.store, lambda *args: ctx, Mock(), self.runs,
                                      on_event=self.events, hard_recovery_fn=self.recover)

    def test_recover_on_first_or_second_retry(self):
        for n in (1, 2):
            with self.subTest(n=n):
                self.setup_queue()
                self.bad.run.side_effect = [TaskResult(S.RECOVERABLE)] * n + [TaskResult(S.SUCCESS)]
                self.assertEqual(self.runner.tick_once(self.at).status, S.SUCCESS)
                self.assertEqual((self.bad.run.call_count, self.recover.call_count), (n + 1, n))
                state = self.store.load().task_states[self.bad.id]
                self.assertEqual((state.consecutive_failures, state.daily_runs, len(self.runs)), (0, 1, 1))
                self.good.run.assert_not_called()

    def test_two_deferrals_then_isolate(self):
        self.setup_queue()
        for i in range(3):
            at = self.at + i * self.step
            self.good.run.return_value = TaskResult(S.SUCCESS, next_run=at + self.step)
            if i:
                self.assertEqual(self.runner.tick_once(at).status, S.SUCCESS)
                self.assertEqual(self.runs[-1].task_id, self.good.id)
            result = self.runner.tick_once(at)
            cfg = self.store.load()
            state = cfg.task_states[self.bad.id]
            self.assertTrue(cfg.enabled)
            self.assertEqual((state.daily_runs, state.consecutive_failures), (i + 1, i + 1))
            self.assertEqual((self.bad.run.call_count, self.recover.call_count), (3 * (i + 1), 2 * (i + 1)))
            if i < 2:
                self.assertEqual((result.status, state.next_run), (S.RECOVERABLE, at + self.step))
                self.assertFalse(cfg.alerts)
                if not i:
                    self.assertEqual(self.runner.tick_once(at).status, S.SUCCESS)
                    self.good.run.assert_called_once()
                self.assertIsNone(self.runner.tick_once(at + self.step - timedelta(seconds=1)))
        self.assertEqual((state.last_status, state.next_run, result.status), (S.NEEDS_REVIEW, None, S.NEEDS_REVIEW))
        self.assertEqual(state.last_reason, '已移出队列待更新：页面未响应')
        alert, = cfg.alerts
        self.events.assert_any_call('alert', alert)
        self.assertTrue(any(k == 'log' and v['level'] == 'ERROR' and v['message'] == alert['message']
                            for k, v in (c.args for c in self.events.call_args_list)))
        directory = Path(alert['message'].split('现场截图：')[1].rstrip('）'))
        self.assertTrue(any(directory.glob('*.png')))
        self.assertEqual(self.runner.tick_once(at + self.step).status, S.SUCCESS)
        self.assertEqual((self.good.run.call_count, self.bad.run.call_count), (4, 9))

    def test_never_replay(self):
        for mode in (RecoveryMode.TRANSACTION_VERIFY, RecoveryMode.NO_RETRY):
            for status in (S.RECOVERABLE, S.FAILED):
                with self.subTest(mode=mode, status=status):
                    self.setup_queue(mode)
                    self.bad.run.return_value = TaskResult(status)
                    self.assertEqual(self.runner.tick_once(self.at).status, S.NEEDS_REVIEW)
                    self.assertEqual(self.runner.tick_once(self.at + self.step).status, S.SUCCESS)
                    self.assertIsNone(self.runner.tick_once(self.at + self.step))
                    self.bad.run.assert_called_once()
                    self.recover.assert_not_called()
                    self.assertTrue(self.store.load().enabled)

    def test_terminal_notice_before_or_during_recovery(self):
        for status in (S.BLOCKED_REDLINE, S.APP_UPDATE_REQUIRED, S.MAINTENANCE):
            for during in (False, True):
                with self.subTest(status=status, during=during):
                    self.setup_queue()
                    if during:
                        self.recover.return_value = HardRecoveryResult(False, '中止', status=status)
                    else:
                        self.bad.run.return_value = TaskResult(status)
                    self.assertEqual(self.runner.tick_once(self.at).status, status)
                    self.assertIsNone(self.runner.tick_once(self.at))
                    self.bad.run.assert_called_once()
                    self.good.run.assert_not_called()
                    self.assertEqual(self.recover.call_count, int(during))
                    cfg = self.store.load()
                    self.assertEqual(cfg.enabled, status == S.MAINTENANCE)
                    self.assertEqual(cfg.maintenance_mode, status == S.MAINTENANCE)

    def test_cancel_during_recovery(self):
        self.setup_queue()

        def cancel(*args, **kwargs):
            self.assertTrue(self.runner.cancel_current())
            return HardRecoveryResult(True, '已归位')

        self.recover.side_effect = cancel
        self.assertEqual(self.runner.tick_once(self.at).reason, '任务已取消')
        self.recover.assert_called_once()
        self.bad.run.assert_called_once()
        self.assertTrue(self.store.load().enabled)
