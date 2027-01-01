from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from maaura.core.clock import game_day_key
from maaura.core.device import JobTimeoutError
from maaura.runtime import HardRecoveryResult, ResourceLedger, TaskContext, perform_hard_recovery
from maaura.scheduler import SchedulerRunner, SchedulerStore, pick_next_due_task
from maaura.tasks._base import RecoveryMode, RiskLevel, TaskResult, TaskTier, is_home_baseline
from maaura.tasks._base import TaskStatus as S
from maaura.tasks.registry import list_plugins
from maaura.vision.common_screens import COMMON_HOME, COMMON_REFILL_PANEL
from maaura.vision.redline import RedlineViolationError
from tests.contract.test_scheduler_contract import DummyPlugin


class RecoveryContract(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p, self.safe = DummyPlugin(), DummyPlugin()
        self.p.risk_level, self.safe.id = RiskLevel.FREE_ENERGY, 'probe'
        self.p.run, self.safe.run = Mock(), Mock(return_value=TaskResult(S.SUCCESS))
        self.store = SchedulerStore([self.p, self.safe], runtime_root=tmp.name)
        self.now = datetime(2026, 12, 27, 12, tzinfo=timezone(timedelta(hours=8)))
        clock = patch('maaura.scheduler.runner.now_local', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        cfg = self.store.load()
        cfg.enabled = True
        cfg.last_daily_restart_day = game_day_key(self.now)
        self.store.save(cfg)
        self.engine, self.ledger = Mock(), ResourceLedger(runtime_root=tmp.name)
        self.engine.match.return_value = COMMON_HOME
        self.engine.read_tp.return_value, self.engine.read_rp.return_value = (30, 100), (0, 5)
        self.events, self.waits, self.recover = [], [], Mock()
        def factory(key, settings, state):
            return TaskContext(key, settings, self.engine, None, self.ledger)
        self.runner = SchedulerRunner(self.store, factory, self.ledger, [], hard_recovery_fn=self.recover,
                                      on_event=lambda k, v: self.events.append(k))

    def recover_now(self, *args, **kwargs):
        return perform_hard_recovery(*args, **kwargs, sleep_fn=self.waits.append, monotonic_fn=lambda: sum(self.waits))

    def check_first_business(self, *, start, at_home):
        cfg = self.store.load()
        cfg.tasks[self.safe.id]['enabled'] = False
        if not start:
            cfg.task_states[self.p.id].last_status = S.NEEDS_REVIEW
        self.store.save(cfg)
        order, done = [], Event()
        self.engine.match.return_value = COMMON_HOME if at_home else None

        def run(ctx):
            order.append(ctx.task_id)
            if ctx.task_id == self.safe.id:
                self.engine.match.return_value = COMMON_HOME
            else:
                done.set()
            return TaskResult(S.SUCCESS)

        self.safe.run.side_effect = self.p.run.side_effect = run
        if start:
            self.runner.start()
            try:
                self.assertTrue(done.wait(timeout=5))
            finally:
                self.runner.stop(timeout_s=5)
            self.assertFalse(self.runner.is_running)
        else:
            self.runner.reset_task_on_enable(self.p.id)
            self.assertEqual(self.runner.run_task_now(self.p.id).status, S.SUCCESS)
        self.assertEqual(order, [self.p.id] if at_home else [self.safe.id, self.p.id])
        self.assertEqual(self.engine.match.call_count, 1 if at_home else 2)
        for match in self.engine.match.call_args_list:
            self.assertEqual(match.args[1], (COMMON_HOME,))
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.recover.assert_not_called()

    def test_start_recovers_before_first_business(self):
        self.check_first_business(start=True, at_home=False)

    def test_start_at_home_skips_baseline(self):
        self.check_first_business(start=True, at_home=True)

    def test_reenable_recovers_before_first_business(self):
        self.check_first_business(start=False, at_home=False)

    def test_cross_task_success_resets_to_home_before_next_plugin(self):
        target = DummyPlugin()
        target.id, target.tier = 'target', TaskTier.STANDARD
        target.recovery_mode = RecoveryMode.TRANSACTION_VERIFY
        self.p.recovery_mode = RecoveryMode.SESSION_REENTER
        store = SchedulerStore([self.p, target, self.safe], runtime_root=self.store.runtime_root)
        order = []

        def run(ctx):
            order.append(ctx.task_id)
            if ctx.task_id == self.safe.id:
                self.engine.match.return_value = COMMON_HOME
            return TaskResult(S.SUCCESS)

        self.p.run = target.run = self.safe.run = run
        for initial in (None, COMMON_HOME):
            with self.subTest(at_home=initial is not None):
                order.clear()
                self.engine.reset_mock()
                self.engine.match.return_value = initial
                runner = SchedulerRunner(store, self.runner.context_factory, self.ledger, [],
                                         hard_recovery_fn=self.recover)
                self.assertEqual(runner.run_task_now(self.p.id).status, S.SUCCESS)
                self.engine.capture.assert_not_called()
                self.assertEqual(runner.run_task_now(target.id).status, S.SUCCESS)
                expected = [self.p.id, self.safe.id, target.id] if initial is None else [self.p.id, target.id]
                self.assertEqual(order, expected)
                checks = 2 if initial is None else 1
                self.assertEqual(self.engine.capture.call_count, checks)
                self.assertEqual(self.engine.match.call_count, checks)
                for match in self.engine.match.call_args_list:
                    self.assertEqual(match.args[1], (COMMON_HOME,))
                self.engine.fullscreen_ocr_fallback.assert_not_called()
                self.recover.assert_not_called()
                self.assertFalse(hasattr(store.load(), 'recovery_timestamps'))

    def test_only_home_declares_baseline_in_registry(self):
        flags = {p.id: is_home_baseline(p) for p in list_plugins()}
        self.assertEqual({key for key, flag in flags.items() if flag}, {'home'})
        self.assertFalse(flags['daily_gifts'])
        self.assertFalse(flags['story'])

    def test_read_only_core_safe_business_plugin_still_triggers_home_isolation(self):
        home, story, train = DummyPlugin(), DummyPlugin(), DummyPlugin()
        home.id, home.tier, home.is_baseline = 'home_stub', TaskTier.CORE_SAFE, True
        home.default_settings = lambda: {'enabled': False, 'max_steps': 30}
        story.id, story.tier = 'story_stub', TaskTier.CORE_SAFE
        train.id, train.tier, train.risk_level = 'train_stub', TaskTier.STANDARD, RiskLevel.FREE_ENERGY
        store = SchedulerStore([story, home, train], runtime_root=self.store.runtime_root)
        cfg = store.load()
        cfg.tasks[home.id]['sync_resources'] = False
        store.save(cfg)
        order = []

        def run(ctx):
            order.append(ctx.task_id)
            if ctx.task_id == story.id:
                self.engine.match.return_value = None
                return TaskResult(S.SKIPPED)
            if ctx.task_id == home.id:
                self.assertEqual(ctx.settings, dict(enabled=True, max_steps=60, sync_resources=False))
                self.engine.match.return_value = COMMON_HOME
            self.assertEqual(self.engine.match.return_value, COMMON_HOME)
            return TaskResult(S.SUCCESS)

        home.run = story.run = train.run = run
        runner = SchedulerRunner(store, self.runner.context_factory, self.ledger, [], hard_recovery_fn=self.recover)
        self.assertEqual(runner.run_task_now(story.id).status, S.SKIPPED)
        self.assertEqual(runner.run_task_now(train.id).status, S.SUCCESS)
        self.assertEqual(order, [story.id, home.id, train.id])
        self.assertEqual(store.load().tasks[home.id], cfg.tasks[home.id])
        self.recover.assert_not_called()

    def test_isolation_does_not_settle_unstarted_task(self):
        self.safe.tier = TaskTier.STANDARD
        self.p.run.return_value = TaskResult(S.SUCCESS)
        self.runner.run_task_now(self.p.id)
        self.engine.match.return_value = None
        self.recover.side_effect = [HardRecoveryResult(False, '未归位'), RuntimeError('清场异常')]
        for failures, status in ((0, S.SKIPPED), (1, S.WAITING)):
            cfg = self.store.load()
            state = cfg.task_states[self.safe.id].for_day(self.now)
            state.daily_runs, state.consecutive_failures, state.payload = 2, failures, {'stage': 3}
            cfg.task_states[self.safe.id] = state
            self.store.save(cfg)
            self.assertEqual(self.runner.run_task_now(self.safe.id).status, status)
            state.next_run = self.now + timedelta(seconds=30)
            self.assertEqual(self.store.load().task_states[self.safe.id], state)
            self.safe.run.assert_not_called()

    def test_isolation_restarts_before_next_task(self):
        self.safe.tier = TaskTier.STANDARD
        self.p.run.return_value = TaskResult(S.NEEDS_REVIEW)
        self.engine.match.return_value = None

        def reset(engine, ledger, *, cancel_event):
            engine.match.return_value = COMMON_HOME
            return HardRecoveryResult(True, 'ok')

        self.recover.side_effect = reset
        self.safe.run.side_effect = lambda ctx: TaskResult(
            S.SUCCESS if ctx.engine.match.return_value == COMMON_HOME else S.NEEDS_REVIEW)
        self.assertEqual(self.runner.tick_once().status, S.NEEDS_REVIEW)
        self.assertEqual(self.runner.tick_once().status, S.SUCCESS)
        self.recover.assert_called_once()
        self.safe.run.assert_called_once()
        self.assertEqual(self.engine.capture.call_count, 2)
        cfg = self.store.load()
        self.assertFalse(hasattr(cfg, 'recovery_timestamps'))
        self.assertEqual(cfg.task_states[self.safe.id].consecutive_failures, 0)

    def test_isolation_already_at_home(self):
        self.safe.tier = TaskTier.STANDARD
        self.p.run.return_value = TaskResult(S.NEEDS_REVIEW)
        self.assertEqual(self.runner.tick_once().status, S.NEEDS_REVIEW)
        self.assertEqual(self.runner.tick_once().status, S.SUCCESS)
        self.engine.capture.assert_called_once_with(tag='scheduler.isolation')
        self.safe.run.assert_called_once()
        self.recover.assert_not_called()

    def test_baseline_recovers_directly_and_clears_isolation(self):
        self.safe.tier = TaskTier.CORE_SAFE
        self.engine.match.return_value = None
        self.p.run.side_effect = [TaskResult(S.NEEDS_REVIEW), TaskResult(S.SUCCESS)]
        self.assertEqual(self.runner.run_task_now(self.p.id).status, S.NEEDS_REVIEW)
        self.assertEqual(self.runner.run_task_now(self.safe.id).status, S.SUCCESS)
        self.assertEqual(self.runner.run_task_now(self.p.id).status, S.SUCCESS)
        self.safe.run.assert_called_once()
        self.assertEqual(self.p.run.call_count, 2)
        self.engine.capture.assert_not_called()
        self.recover.assert_not_called()

    def test_isolation_baseline(self):
        self.safe.run.return_value = TaskResult(S.NEEDS_REVIEW)
        self.runner.run_task_now(self.safe.id)
        self.safe.run.reset_mock()
        self.safe.run.return_value = TaskResult(S.SUCCESS)
        self.engine.match.side_effect = [None, COMMON_HOME]
        self.p.run.return_value = TaskResult(S.SUCCESS)
        self.assertEqual(self.runner.run_task_now(self.p.id).status, S.SUCCESS)
        self.safe.run.assert_called_once()
        self.assertEqual(self.safe.run.call_args.args[0].task_id, self.safe.id)
        self.recover.assert_not_called()

    def test_isolation_unconfirmed_then_redline(self):
        self.safe.tier = TaskTier.STANDARD
        self.p.run.return_value = TaskResult(S.NEEDS_REVIEW)
        self.runner.run_task_now(self.p.id)
        self.engine.match.return_value = None
        self.recover.return_value = HardRecoveryResult(False, 'timeout')
        self.assertEqual(self.runner.run_task_now(self.safe.id).status, S.SKIPPED)
        self.engine.match.return_value = COMMON_REFILL_PANEL
        self.assertEqual(self.runner.run_task_now(self.safe.id).status, S.BLOCKED_REDLINE)
        self.safe.run.assert_not_called()
        self.recover.assert_called_once()
        self.engine.tap.assert_not_called()

    def test_loading_comic_waits_for_home_without_tapping(self):
        self.engine.capture.side_effect = lambda: sum(self.waits)
        self.engine.match.side_effect = lambda frame, *a, **kw: COMMON_HOME if frame >= 2 else None
        self.engine.fullscreen_ocr_fallback.return_value = [
            Mock(text='寶石 補充糖分 使用道具 TAP TO START', score=.99),
            Mock(text='Loading', score=.999, box=(460, 1222, 147, 28)),
        ]
        result = self.recover_now(self.engine, self.ledger, restart_pause_s=0)
        self.assertTrue(result.ok)
        self.assertEqual(sum(self.waits), 2)
        self.engine.fullscreen_ocr_fallback.assert_called_once()
        self.engine.tap.assert_not_called()

    def test_refill_without_reliable_loading_marker_stops_immediately(self):
        self.engine.match.return_value = None
        for marker in ([], [Mock(text='Loading', score=.89, box=(460, 1222, 147, 28))],
                       [Mock(text='Loading', score=.999, box=(460, 1179, 147, 28))]):
            self.waits.clear()
            self.engine.fullscreen_ocr_fallback.return_value = [Mock(text='使用道具', score=.99), *marker]
            with self.assertRaises(RedlineViolationError):
                self.recover_now(self.engine, self.ledger, restart_pause_s=0)
            self.assertEqual(sum(self.waits), 1.5)
            self.engine.tap.assert_not_called()

    def test_title_loading_cooldown(self):
        taps = []
        self.engine.capture.side_effect = lambda: sum(self.waits)
        self.engine.match.side_effect = lambda frame, *a, **kw: COMMON_HOME if frame >= 11 else None
        self.engine.fullscreen_ocr_fallback.return_value = [Mock(text='TAP TO START', score=.99)]
        self.engine.tap.side_effect = lambda *a, **kw: taps.append(sum(self.waits))
        result = self.recover_now(self.engine, self.ledger, restart_pause_s=0)
        self.assertTrue(result.ok)
        self.assertEqual(taps, [1.5, 10.5])
        self.engine.tap.assert_called_with(360, 640, asserted_screen='common.title', allow_danger_band=False)

    def test_slow_title_and_bounded_timeout(self):
        title = Mock(text='TAP TO START', score=.99)
        for title_at, home_at, end in ((50, 65, 65), (50, None, 96), (88, None, 120)):
            with self.subTest(title_at=title_at, home_at=home_at):
                self.waits.clear()
                self.engine.reset_mock()
                self.engine.capture.side_effect = lambda: sum(self.waits)
                self.engine.match.side_effect = lambda frame, *a, home_at=home_at, **kw: COMMON_HOME if frame == home_at else None
                self.engine.fullscreen_ocr_fallback.side_effect = lambda frame, title_at=title_at, home_at=home_at, **kw: (
                    [title] if frame >= title_at and (not home_at or not self.engine.tap.called) else [])
                result = self.recover_now(self.engine, self.ledger, restart_pause_s=0)
                self.assertEqual(result.ok, home_at is not None)
                self.assertEqual(sum(self.waits), end)
                self.engine.tap.assert_called_with(360, 640, asserted_screen='common.title', allow_danger_band=False)
                if not result.ok:
                    self.assertIn('超时', result.reason)

    def test_manual_reentry(self):
        self.recover.side_effect = self.recover_now
        self.engine.stop_app.side_effect = lambda: self.assertFalse(self.waits)
        self.engine.start_app.side_effect = lambda: self.assertEqual(self.waits, [0.25] * 8)
        self.p.run.side_effect = [TaskResult(S.RECOVERABLE), TaskResult(S.SUCCESS)]
        self.assertEqual(self.runner.run_task_now(self.p.id).status, S.SUCCESS)
        self.assertEqual([c[0] for c in self.engine.method_calls][:3], ['stop_app', 'start_app', 'capture'])
        self.assertEqual((self.ledger.load().tp, self.ledger.load().rp), (30, 0))

    def test_deferred_reentry_after_healthy(self):
        self.safe.tier = TaskTier.STANDARD
        self.recover.side_effect = self.recover_now
        self.p.run.side_effect = [TaskResult(S.RECOVERABLE)] * 3 + [TaskResult(S.SUCCESS)]
        self.assertEqual(self.runner.tick_once().status, S.RECOVERABLE)
        self.assertEqual((self.p.run.call_count, self.recover.call_count), (3, 2))
        self.assertEqual(self.runner.tick_once().status, S.SUCCESS)
        self.safe.run.assert_called_once()
        self.assertIsNone(self.runner.tick_once(self.now + timedelta(seconds=299)))
        self.engine.match.side_effect = [None, COMMON_HOME, COMMON_HOME]
        self.assertEqual(self.runner.tick_once(self.now + timedelta(seconds=300)).status, S.SUCCESS)
        self.assertEqual(self.recover.call_count, 3)
        self.assertEqual(self.engine.stop_app.call_count, 3)
        self.assertEqual(self.engine.start_app.call_count, 3)
        self.assertEqual((self.ledger.load().tp, self.ledger.load().rp), (30, 0))
        self.assertEqual(self.store.load().task_states[self.p.id].consecutive_failures, 0)

    def test_independent_limit(self):
        self.p.run.side_effect = JobTimeoutError('timeout')
        self.recover.return_value = HardRecoveryResult(False, 'timeout')
        self.assertEqual(self.runner.run_task_now(self.p.id).status, S.RECOVERABLE)
        self.assertEqual(self.recover.call_count, 2)
        self.p.run.assert_called_once()
        self.assertTrue(self.store.load().enabled)
        self.assertEqual(self.runner.tick_once().status, S.SUCCESS)

    def test_breaker(self):
        from maaura.core.paths import runtime_paths
        self.safe.tier = TaskTier.STANDARD
        cfg = self.store.load()
        cfg.notify_enabled = True
        self.store.save(cfg)
        dump = runtime_paths(self.store.runtime_root).tmp / 'dumps' / 'fresh'
        def fail(ctx):
            if self.p.run.call_count == 9:
                dump.mkdir(parents=True)
            return TaskResult(S.RECOVERABLE, '网络异常')
        self.p.run.side_effect = fail
        self.recover.return_value = HardRecoveryResult(True, 'ok')
        logs = []
        self.runner.on_event = lambda k, v: logs.append(v) if k == 'log' else None
        self.runner.notifier = Mock()
        for attempt in (1, 2):
            at = self.now + timedelta(minutes=5 * (attempt - 1))
            self.assertEqual(self.runner.tick_once(at).status, S.RECOVERABLE)
            cfg = self.store.load()
            state = cfg.task_states[self.p.id]
            self.assertEqual((state.consecutive_failures, state.next_run), (attempt, at + timedelta(minutes=5)))
            self.assertFalse(cfg.alerts)
            self.runner.notifier.assert_not_called()
            if attempt == 1:
                self.assertEqual(self.runner.tick_once(at).status, S.SUCCESS)
                self.safe.run.assert_called_once()
                self.runner.notifier.reset_mock()
        self.assertEqual(self.runner.tick_once(self.now + timedelta(minutes=10)).status, S.NEEDS_REVIEW)
        cfg = SchedulerStore([self.p, self.safe], runtime_root=self.store.runtime_root).load()
        self.assertTrue(cfg.enabled)
        self.assertEqual((self.p.run.call_count, self.recover.call_count, cfg.alerts[0]['level']), (9, 6, 'error'))
        retries = ['INFO', 'WARNING', 'WARNING']
        self.assertEqual([e['level'] for e in logs], retries + ['WARNING', 'INFO', 'INFO'] + retries + ['WARNING'] + retries + ['ERROR'])
        self.assertIn('网络异常', logs[-1]['message'])
        self.assertIn(str(dump), logs[-1]['message'])
        self.runner.notifier.assert_called_once_with('error', cfg.alerts[0])
        self.runner.reset_task_on_enable(self.safe.id)
        self.assertEqual(pick_next_due_task([self.p, self.safe], self.store.load(), self.now).plugin_id, 'probe')
        self.assertEqual(self.runner.tick_once().status, S.SUCCESS)
        self.runner.reset_task(self.p.id)
        self.assertFalse(self.store.load().alerts)
        self.assertEqual(pick_next_due_task([self.p, self.safe], self.store.load(), self.now).plugin_id, self.p.id)

    def test_result_settings_and_alert(self):
        def validate(raw):
            settings = DummyPlugin.validate_settings(self.p, raw)
            return settings | {'mode': settings['mode'].strip()} if 'mode' in settings else settings

        self.p.validate_settings = validate
        alert = {'level': 'warning', 'message': '配置已调整'}
        self.p.run.return_value = TaskResult(S.SUCCESS, payload={'persist_settings': {'mode': ' safe '}, 'alert': alert})
        self.runner.on_event = Mock()
        for _ in range(2):
            self.runner.run_task_now(self.p.id)
            saved = self.store.load()
            self.assertEqual(saved.tasks[self.p.id], {'enabled': True, 'mode': 'safe'})
            self.assertEqual(len(saved.alerts), 1)
        event = saved.alerts[0]
        self.assertEqual((event['task_id'], event['level'], event['message']), (self.p.id, 'warning', alert['message']))
        warnings = [c.args for c in self.runner.on_event.call_args_list if c.args[0] == 'warning']
        self.assertEqual(len(warnings), 2)
        self.assertNotEqual(warnings[0][1]['id'], event['id'])
        self.assertEqual(warnings[-1], ('warning', event))

    def test_guards(self):
        self.p.run.return_value = TaskResult(S.BLOCKED_REDLINE)
        self.assertEqual(self.runner.tick_once().status, S.BLOCKED_REDLINE)
        self.p.recovery_mode = RecoveryMode.TRANSACTION_VERIFY
        self.p.run.side_effect = JobTimeoutError('timeout')
        self.assertEqual(self.runner.run_task_now(self.p.id).status, S.NEEDS_REVIEW)
        self.recover.assert_not_called()
        self.engine.match.return_value = COMMON_REFILL_PANEL
        with self.assertRaises(RedlineViolationError):
            self.recover_now(self.engine, self.ledger)
        self.engine.match.return_value = None
        self.engine.fullscreen_ocr_fallback.return_value = [Mock(text='中斷的競賽 刪除資料 取消 TAP TO START')]
        self.assertIn('接管', self.recover_now(self.engine, self.ledger).reason)
        self.engine.tap.assert_not_called()

    def test_cancel(self):
        def cancel(ctx):
            self.assertEqual(self.runner.current_task_id, ctx.task_id)
            self.assertTrue(self.runner.cancel_current())
            ctx.check_cancelled()
        self.p.run.side_effect = cancel
        self.assertEqual(self.runner.tick_once().reason, '任务已取消')
        self.assertFalse(self.runner.cancel_current())
        self.recover.assert_not_called()
