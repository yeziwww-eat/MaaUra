from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from maaura.core.device import JobTimeoutError
from maaura.scheduler import SchedulerRunner, SchedulerStore, compute_next_state, pick_next_due_task
from maaura.tasks._base import RecoveryMode, TaskResult, TaskTier
from maaura.tasks._base import TaskStatus as S
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.frame_buffer import FrameRingBuffer
from tests.contract.test_scheduler_contract import DummyPlugin


class DeferContract(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.at = datetime.fromisoformat('2026-01-02T12:00:00+08:00')
        self.step = timedelta(minutes=5)
        self.bad, self.good = DummyPlugin(), DummyPlugin()
        self.good.id = 'healthy'
        self.bad.tier = self.good.tier = TaskTier.STANDARD
        self.bad.recovery_mode = RecoveryMode.SESSION_REENTER
        self.bad.run = Mock(return_value=TaskResult(S.FAILED, '页面变化'))
        self.good.run = Mock(return_value=TaskResult(S.SUCCESS, next_run=self.at + self.step))
        self.plugins = [self.bad, self.good]
        self.store = SchedulerStore(self.plugins, runtime_root=tmp.name)
        cfg = self.store.load()
        cfg.enabled = cfg.notify_enabled = True
        cfg.daily_reset_restart = False
        self.store.save(cfg)
        self.ctx, self.events, self.notify, self.recover = Mock(), Mock(), Mock(), Mock()
        self.ctx.engine.match.return_value = COMMON_HOME
        self.runs = []
        self.runner = SchedulerRunner(self.store, Mock(return_value=self.ctx), Mock(), self.runs,
                                      on_event=self.events, notifier=self.notify, hard_recovery_fn=self.recover)

    def test_late_settlement_persists_disable(self):
        started, release = Event(), Event()

        def slow(ctx):
            started.set()
            if not release.wait(timeout=5):
                raise TimeoutError('未收到释放信号')
            return TaskResult(S.SUCCESS, payload={'stage': 2})

        self.bad.run.side_effect = slow
        self.store.save = Mock(wraps=self.store.save)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.runner.tick_once, self.at)
            try:
                self.assertTrue(started.wait(timeout=3))
                self.assertFalse(self.runner.stop_and_disable(timeout_s=.01))
                self.assertTrue(self.runner.pending_disable)
            finally:
                release.set()
            self.assertEqual(future.result(timeout=3).status, S.SUCCESS)
        self.store.save.assert_called_once()
        cfg = self.store.load()
        self.assertFalse(cfg.enabled)
        self.assertFalse(self.runner.pending_disable)
        self.assertEqual(cfg.task_states[self.bad.id].payload, {'stage': 2})

    def test_stop_revokes_accepted_generation(self):
        generation = self.runner.stop_generation
        self.runner.stop()
        self.assertEqual(self.runner.stop_generation, generation + 1)
        self.assertEqual(self.runner.run_task_now(self.good.id, generation=generation).status, S.SKIPPED)
        self.good.run.assert_not_called()
        self.assertEqual(self.runner.run_task_now(self.good.id).status, S.SUCCESS)

    def test_due_healthy_first_then_retry_success(self):
        self.bad.run.side_effect = [TaskResult(S.FAILED), TaskResult(S.SUCCESS)]
        for at in (self.at, self.at + self.step):
            self.good.run.return_value = TaskResult(S.SUCCESS, next_run=at + self.step)
            if at == self.at:
                self.assertEqual(self.runner.tick_once(at).status, S.FAILED)
            self.assertEqual(self.runner.tick_once(at).status, S.SUCCESS)
            self.assertEqual(self.runs[-1].task_id, self.good.id)
        self.assertEqual(self.runner.tick_once(at).status, S.SUCCESS)
        self.assertEqual(self.bad.run.call_count, 2)
        self.recover.assert_not_called()
        self.ctx.engine.capture.assert_called_with(tag='scheduler.isolation')
        cfg = self.store.load()
        self.assertEqual(cfg.task_states[self.bad.id].consecutive_failures, 0)
        self.assertEqual(pick_next_due_task(self.plugins, cfg, at + timedelta(days=1)).plugin_id, self.bad.id)

    def test_retry_order_and_prefix(self):
        cfg = self.store.load()
        a, b = (cfg.task_states[p.id] for p in self.plugins)
        a.consecutive_failures, b.consecutive_failures = 2, 1
        a.next_run, b.next_run = self.at - self.step, self.at
        self.assertEqual(pick_next_due_task(self.plugins, cfg, self.at).plugin_id, self.good.id)
        b.consecutive_failures = 2
        self.assertEqual(pick_next_due_task(self.plugins[::-1], cfg, self.at).plugin_id, self.bad.id)
        result = TaskResult(S.RECOVERABLE, '已移出队列待更新：卡住')
        self.assertEqual(compute_next_state(a, result, self.at).last_reason, result.reason)

    def test_third_failure_evidence_and_manual_reset(self):
        ring = self.ctx.engine.frame_buffer = FrameRingBuffer()
        def fail(ctx):
            ring.push(np.zeros((10, 10, 3), dtype=np.uint8))
            return TaskResult(S.FAILED, '页面变化')
        self.bad.run.side_effect = fail
        self.good.run.return_value = TaskResult(S.SUCCESS, next_run=self.at + 3 * self.step)
        self.runner.tick_once(self.at)
        self.runner.tick_once(self.at)
        self.notify.reset_mock()
        self.assertEqual(self.runner.tick_once(self.at + self.step).status, S.FAILED)
        self.assertFalse(self.store.load().alerts)
        result = self.runner.tick_once(self.at + 2 * self.step)
        cfg = self.store.load()
        state = cfg.task_states[self.bad.id]
        self.assertEqual((state.last_status, state.next_run, state.consecutive_failures), (S.NEEDS_REVIEW, None, 3))
        self.assertEqual((result.status, result.reason), (S.NEEDS_REVIEW, '已移出队列待更新：页面变化'))
        self.assertEqual(self.runs[-1].status, S.NEEDS_REVIEW.value)
        self.assertTrue(cfg.enabled)
        alert, = cfg.alerts
        self.assertIn('现场截图：', alert['message'])
        self.events.assert_any_call('alert', alert)
        self.notify.assert_called_once_with('error', alert)
        self.assertEqual(self.runner.tick_once(self.at + 3 * self.step).status, S.SUCCESS)
        self.bad.run.side_effect = None
        self.assertEqual(self.runner.run_task_now(self.bad.id).status, S.FAILED)
        cfg = self.store.load()
        self.assertEqual(cfg.task_states[self.bad.id].consecutive_failures, 1)
        self.assertFalse(cfg.alerts)
        self.runner.reset_task_on_enable(self.bad.id)
        state = self.store.load().task_states[self.bad.id]
        self.assertEqual((state.last_status, state.next_run, state.consecutive_failures), (None, None, 0))

    def test_non_reentrant_never_replays(self):
        for mode in (RecoveryMode.TRANSACTION_VERIFY, RecoveryMode.NO_RETRY):
            self.bad.recovery_mode = mode
            for failure in (TaskResult(S.RECOVERABLE), TaskResult(S.FAILED), JobTimeoutError('超时')):
                with self.subTest(mode=mode, failure=failure):
                    self.runner.reset_task_on_enable(self.bad.id)
                    self.bad.run = Mock(side_effect=[failure])
                    self.assertEqual(self.runner.tick_once(self.at).status, S.NEEDS_REVIEW)
                    self.runner.tick_once(self.at + self.step)
                    self.bad.run.assert_called_once()
                    self.recover.assert_not_called()
                    self.assertTrue(self.store.load().enabled)

    def test_global_stops(self):
        for status in (S.BLOCKED_REDLINE, S.APP_UPDATE_REQUIRED):
            cfg = self.store.load()
            cfg.enabled = True
            self.store.save(cfg)
            self.runner.reset_task_on_enable(self.bad.id)
            self.bad.run.return_value = TaskResult(status)
            self.assertEqual(self.runner.tick_once(self.at).status, status)
            self.assertFalse(self.store.load().enabled)
            self.assertIsNone(self.runner.tick_once(self.at))
            self.good.run.assert_not_called()
            self.recover.assert_not_called()
