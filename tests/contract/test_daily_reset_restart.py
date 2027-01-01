from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from maaura.core.atomic_io import write_json_atomic
from maaura.core.device import JobTimeoutError
from maaura.core.device_lease import read_lease_info
from maaura.runtime import HardRecoveryResult, ResourceLedger
from maaura.scheduler import SchedulerRunner, SchedulerStore
from maaura.tasks._base import TaskResult
from maaura.tasks._base import TaskStatus as S
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.frame_buffer import FrameRingBuffer
from tests.contract.test_scheduler_contract import DummyPlugin

RESET = datetime.fromisoformat('2026-02-01T05:00:00+08:00')
RESUME = RESET + timedelta(seconds=5)
OLD, NEW = '2026-01-31', '2026-02-01'


class DailyResetContract(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.plugin = DummyPlugin()
        self.plugin.run = Mock(return_value=TaskResult(S.SUCCESS))
        self.store = SchedulerStore([self.plugin], runtime_root=root)
        self.cfg = self.store.load()
        self.cfg.enabled, self.cfg.last_daily_restart_day = True, OLD
        self.store.save(self.cfg)
        self.engine, self.ledger = Mock(), ResourceLedger(runtime_root=root)
        self.recover = Mock(return_value=HardRecoveryResult(True, 'ok'))
        self.event = Mock()
        def factory(*args):
            return SimpleNamespace(engine=self.engine)
        self.runner = SchedulerRunner(self.store, factory, self.ledger, [], on_event=self.event,
                                      hard_recovery_fn=self.recover)

    def clean_state(self):
        cfg = self.store.load()
        self.assertFalse(hasattr(cfg, 'degraded'))
        self.assertFalse(hasattr(cfg, 'recovery_timestamps'))
        for state in cfg.task_states.values():
            self.assertEqual(state.consecutive_failures, 0)
        self.assertIsNone(self.runner.current_task_id)
        self.assertIsNone(read_lease_info(runtime_root=self.store.runtime_root))
        return cfg

    def test_legacy_and_validation(self):
        legacy = SchedulerStore([self.plugin], runtime_root=self.enterContext(TemporaryDirectory()))
        write_json_atomic(legacy.path, {'enabled': True})
        cfg = legacy.load()
        self.assertIs(cfg.daily_reset_restart, True)
        self.assertEqual(cfg.last_daily_restart_day, '')
        for field, value in [('daily_reset_restart', 1), ('last_daily_restart_day', None),
                             ('last_daily_restart_day', '20260201'), ('last_daily_restart_day', '2026-02-29')]:
            with self.subTest(value=value):
                write_json_atomic(legacy.path, {field: value})
                with self.assertRaisesRegex(ValueError, field):
                    legacy.load()
                setattr(self.cfg, field, value)
                with self.assertRaisesRegex(ValueError, field):
                    self.store.save(self.cfg)
                setattr(self.cfg, field, getattr(cfg, field))

    def test_first_enable_and_same_day(self):
        self.cfg.last_daily_restart_day = ''
        self.store.save(self.cfg)
        self.runner.tick_once(RESET - timedelta(seconds=121))
        self.assertEqual(self.store.load().last_daily_restart_day, OLD)
        self.runner.tick_once(RESET - timedelta(seconds=121))
        self.plugin.run.assert_called_once()
        self.recover.assert_not_called()

    def test_long_poll_wakes_at_quiet_start(self):
        self.cfg.poll_interval_s = 3600
        self.cfg.tasks[self.plugin.id]['enabled'] = False
        self.store.save(self.cfg)
        self.runner.tick_once(RESET - timedelta(minutes=3))
        self.assertEqual(self.store.load().wake_at, RESET - timedelta(minutes=2))
        self.plugin.run.assert_not_called()
        self.recover.assert_not_called()

    def test_quiet_restart_and_dispatch(self):
        for seconds in (120, 30):
            self.runner.tick_once(RESET - timedelta(seconds=seconds))
            self.assertEqual(self.store.load().wake_at, RESUME)
        self.recover.assert_not_called()
        self.runner.tick_once(RESUME)
        self.plugin.run.assert_not_called()
        cfg = self.clean_state()
        self.assertEqual(cfg.last_daily_restart_day, NEW)
        self.assertIsNone(cfg.wake_at)
        self.assertEqual([c.args[0] for c in self.event.call_args_list], ['log', 'log', 'daily_reset_completed'])
        self.event.assert_called_with('daily_reset_completed', {'day': NEW})
        self.runner.tick_once(RESUME)
        self.plugin.run.assert_called_once()
        self.recover.assert_called_once()

    def test_disabled(self):
        self.cfg.daily_reset_restart = False
        self.store.save(self.cfg)
        self.runner.tick_once(RESET - timedelta(seconds=30))
        self.runner.tick_once(RESUME)
        self.assertEqual(self.plugin.run.call_count, 2)
        self.recover.assert_not_called()

    def test_maintenance_update_redline(self):
        for status in (S.MAINTENANCE, S.APP_UPDATE_REQUIRED, S.BLOCKED_REDLINE):
            with self.subTest(status=status):
                self.store.save(self.cfg)
                self.recover.return_value = HardRecoveryResult(False, '通知', status=status)
                self.runner.tick_once(RESUME)
                cfg = self.clean_state()
                self.assertEqual(cfg.last_daily_restart_day, OLD)
                self.assertEqual(cfg.maintenance_mode, status == S.MAINTENANCE)
                self.assertEqual(cfg.enabled, cfg.maintenance_mode)
                if not cfg.enabled:
                    self.assertEqual(cfg.alerts[0]['level'], 'error')
                self.plugin.run.assert_not_called()

    def test_timeout_budget(self):
        self.recover.side_effect = [JobTimeoutError('timeout'), TimeoutError(), HardRecoveryResult(False, '失败')]
        with self.assertLogs(level='WARNING'):
            for i in range(3):
                self.runner.tick_once(RESUME + timedelta(seconds=i * 30))
                self.assertEqual(self.clean_state().last_daily_restart_day, OLD if i < 2 else NEW)
        self.assertEqual([(c.args[0], c.args[1]['level']) for c in self.event.call_args_list],
                         [('log', 'INFO'), ('log', 'WARNING')] * 3)
        self.plugin.run.assert_not_called()
        self.runner.tick_once(RESUME + timedelta(seconds=61))
        self.plugin.run.assert_called_once()
        self.assertEqual(self.recover.call_count, 3)

    def test_cached_home_assets(self):
        def recover(engine, ledger, *, cancel_event):
            self.assertEqual(self.runner.current_task_id, 'daily_reset')
            self.assertFalse(cancel_event.is_set())
            engine.frame_buffer.push(np.zeros((2, 2, 3), dtype=np.uint8))
            return HardRecoveryResult(True, '主页')

        self.recover.side_effect = recover
        self.engine.frame_buffer = FrameRingBuffer()
        self.engine.match.return_value = COMMON_HOME
        self.engine.read_gold_gems.return_value = (200, 10)
        self.runner.tick_once(RESUME)
        self.engine.capture.assert_not_called()
        self.assertEqual((self.ledger.load().gold, self.ledger.load().gems), (200, 10))
