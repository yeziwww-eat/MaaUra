from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from maaura.core.atomic_io import write_json_atomic
from maaura.core.device_lease import read_lease_info
from maaura.scheduler import SchedulerRunner, SchedulerStore, compute_next_state, pick_next_due_task
from maaura.tasks._base import RiskLevel, ScheduleDecision, TaskResult, TaskStatus as S
from maaura.vision.redline import RedlineKind, RedlineVerdict, RedlineViolationError


class DummyPlugin:
    id, verified, risk_level = 'dummy', True, RiskLevel.READ_ONLY

    def default_settings(self):
        return {'enabled': True}

    def validate_settings(self, raw):
        if type(raw['enabled']) is not bool:
            raise ValueError(f"enabled={raw['enabled']!r} 应为 bool")
        return raw

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(True)

    def run(self, ctx):
        return ctx()


class SchedulerContract(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = DummyPlugin()
        self.store = SchedulerStore([self.p], runtime_root=tmp.name)
        self.cfg = self.store.load()
        self.cfg.enabled = True
        self.store.save(self.cfg)
        self.ctx, self.events, self.runs, self.ledger = Mock(), [], [], Mock()
        self.runner = SchedulerRunner(self.store, lambda *args: self.ctx, self.ledger, self.runs,
                                      on_event=lambda k, v: self.events.append(k))

    def test_close_preferences(self):
        self.assertEqual(self.cfg.close_action, 'exit')
        self.assertIs(self.cfg.confirm_on_exit, True)
        write_json_atomic(self.store.path, dict(schema_version=1, poll_interval_s=45))
        cfg = self.store.load()
        self.assertEqual(cfg.close_action, 'exit')
        self.assertIs(cfg.confirm_on_exit, True)
        cfg.close_action, cfg.confirm_on_exit = 'tray', False
        self.store.save(cfg)
        saved = self.store.load()
        self.assertEqual((saved.close_action, saved.poll_interval_s), ('tray', 45))
        self.assertIs(saved.confirm_on_exit, False)
        for field, value in [('close_action', 'hide'), ('confirm_on_exit', 1)]:
            write_json_atomic(self.store.path, {field: value})
            with self.assertRaisesRegex(ValueError, field):
                self.store.load()

    def test_gates(self):
        self.p.verified = False
        self.assertIsNone(self.runner.tick_once())
        with self.assertRaisesRegex(PermissionError, 'verified=False'):
            self.runner.run_task_now('dummy')
        self.ctx.return_value = TaskResult(S.SKIPPED)
        self.runner.run_task_now('dummy', allow_unverified=True)
        self.p.verified, self.p.risk_level = True, RiskLevel.FORBIDDEN
        self.assertIsNone(pick_next_due_task([self.p], self.cfg, datetime.now()).plugin_id)
        with self.assertRaises(PermissionError):
            self.runner.run_task_now('dummy', allow_unverified=True)
        self.ctx.assert_called_once()

    def test_archive(self):
        self.cfg.tasks['removed'] = {'x': 9}
        self.store.save(self.cfg)
        cfg = self.store.load()
        self.assertEqual(cfg.tasks, {'dummy': {'enabled': True}})
        self.assertEqual(self.store.load().orphaned['removed']['tasks'], {'x': 9})

    def test_day_and_results(self):
        at = datetime(2026, 1, 2, 4, 59)
        reset = at + timedelta(minutes=1)
        state = compute_next_state(self.cfg.task_states['dummy'], TaskResult(S.FAILED), at)
        self.assertEqual((state.consecutive_failures, state.next_run), (1, at + timedelta(minutes=5)))
        self.assertEqual(state.for_day(reset).daily_runs, 0)
        for status, wake in [(S.SUCCESS, reset), (S.WAITING, at), (S.BLOCKED_REDLINE, None), (S.NEEDS_REVIEW, None)]:
            result = TaskResult(status, next_run=None if status == S.SUCCESS else at)
            self.assertEqual(compute_next_state(state, result, at).next_run, wake)

    def test_lease_and_redline(self):
        def run():
            self.assertEqual(read_lease_info(runtime_root=self.store.runtime_root).task_id, 'dummy')
            raise RedlineViolationError(RedlineVerdict(True, RedlineKind.REFILL_ASK_USER))
        self.ctx.side_effect = run
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.runner.tick_once(), range(2), timeout=5))
        self.assertCountEqual([r.status if r else None for r in results], [S.BLOCKED_REDLINE, None])
        self.ctx.side_effect = None
        self.ctx.return_value = TaskResult(S.SUCCESS, spent_tp=1)
        self.assertEqual(self.runner.run_task_now('dummy').status, S.SUCCESS)
        self.assertEqual(self.ledger.record_spend.call_args.kwargs['spent_tp'], 1)
        self.assertEqual(self.events, ['started', 'finished'] * 2)
        self.assertEqual([r.status for r in self.runs], ['blocked_redline', 'success'])
