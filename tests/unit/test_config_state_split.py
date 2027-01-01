import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from maaura.core.atomic_io import backup_path_for, write_json_atomic
from maaura.scheduler.models import TaskRuntimeState
from maaura.scheduler.store import SchedulerStore
from tests.contract.test_scheduler_contract import DummyPlugin


class ConfigStateSplit(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SchedulerStore([DummyPlugin()], runtime_root=tmp.name)
        self.config = self.store.path
        self.state = self.store.state_path
        self.assertEqual(self.state, Path(tmp.name) / 'state' / 'task_state.json')

    def test_keys_and_independent_writes(self):
        cfg = self.store.load()
        self.store.save(cfg)
        static = self.store.load_config_only()
        self.assertEqual(static, json.loads(self.config.read_bytes()))
        self.assertEqual(set(static), {'schema_version', 'enabled', 'poll_interval_s', 'notify_enabled',
                         'idle_action', 'close_action', 'confirm_on_exit', 'daily_reset_restart', 'tasks', '_orphaned'})
        self.assertEqual(set(json.loads(self.state.read_bytes())), {
            'schema_version', 'wake_at', 'alerts', 'maintenance_mode', 'maintenance_reason',
            'maintenance_attempts', 'maintenance_backoff_s', 'maintenance_next_probe',
            'maintenance_since', 'last_daily_restart_day', 'task_states'})
        cfg.enabled = True
        cfg.task_states['dummy'].weekly_runs = 7
        self.store.save_config_only(cfg)
        self.assertFalse(backup_path_for(self.state).exists())
        self.assertEqual(self.store.load().task_states['dummy'].weekly_runs, 0)
        cfg.enabled = False
        self.store.save_state_only(cfg)
        self.assertTrue(self.store.load().enabled)
        self.assertEqual(self.store.load().task_states['dummy'].weekly_runs, 7)
        self.assertEqual(json.loads(backup_path_for(self.config).read_bytes()), static)

    def test_migration_and_recovery_of_legacy_backup(self):
        stamp = '2026-12-31T23:00:00+08:00'
        old = dict(enabled=True, wake_at=stamp, maintenance_attempts=2, last_daily_restart_day='2026-12-31',
                   tasks={'dummy': {'enabled': False}}, _orphaned={'old': {'tasks': {}}},
                   task_states={'dummy': dict(daily_runs=2, last_run=stamp, payload={'x': 1})})
        write_json_atomic(self.config, old)
        cfg = self.store.load()
        self.assertEqual(json.loads(backup_path_for(self.config).read_bytes()), old)
        self.assertNotIn('wake_at', json.loads(self.config.read_bytes()))
        self.assertEqual(cfg.wake_at, datetime.fromisoformat(stamp))
        self.assertEqual(cfg.task_states['dummy'].payload, {'x': 1})
        self.assertEqual(cfg.orphaned, old['_orphaned'])
        self.assertEqual(cfg, self.store.load())
        cfg.task_states['dummy'].daily_runs = 3
        self.store.save_state_only(cfg)
        self.config.write_bytes(b'{')
        self.assertEqual(self.store.load(), cfg)
        self.assertEqual(json.loads(backup_path_for(self.config).read_bytes()), old)

    def test_independent_backup_recovery(self):
        cfg = self.store.load()
        self.store.save(cfg)
        cfg.enabled = True
        cfg.maintenance_attempts = 3
        self.store.save(cfg)
        for broken, intact in ((self.state, self.config), (self.config, self.state)):
            before = intact.read_bytes(), backup_path_for(intact).read_bytes()
            expected = backup_path_for(broken).read_bytes()
            broken.write_bytes(b'{')
            if broken == self.state:
                self.assertTrue(self.store.load_config_only()['enabled'])
            self.store.load()
            self.assertEqual(broken.read_bytes(), expected)
            self.assertEqual(backup_path_for(broken).read_bytes(), expected)
            self.assertEqual((intact.read_bytes(), backup_path_for(intact).read_bytes()), before)

    def test_counts(self):
        for field in ('daily_runs', 'weekly_runs', 'monthly_runs', 'consecutive_failures'):
            for value in (-1, True, 1.5, '1'):
                write_json_atomic(self.state, {'task_states': {'dummy': {field: value}}})
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    self.store.load()

    def test_periods(self):
        for date, weekly, monthly, week in [('2025-01-02', 4, 5, '2025-W01'),
                                            ('2024-12-30', 0, 5, '2025-W01'),
                                            ('2025-01-01', 4, 0, '2025-W01'),
                                            ('2024-01-01', 0, 0, '2024-W01')]:
            with self.subTest(date=date):
                reset = datetime.fromisoformat(date + 'T05:00:00')
                before = reset - timedelta(minutes=1)
                state = TaskRuntimeState(consecutive_failures=2).for_day(before)
                state.daily_runs, state.weekly_runs, state.monthly_runs = 3, 4, 5
                self.assertIs(state.for_period(reset - timedelta(microseconds=1)), state)
                new = state.for_day(reset)
                self.assertEqual((new.daily_runs, new.weekly_runs, new.monthly_runs), (0, weekly, monthly))
                self.assertEqual((new.daily_day_key, new.weekly_key, new.monthly_key), (date, week, date[:7]))
                self.assertEqual(new.consecutive_failures, 2)
