import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from maaura.core.atomic_io import write_json_atomic
from maaura.runtime import HardRecoveryResult, ResourceLedger, TaskContext
from maaura.runtime.trace_log import TraceLogger
from maaura.scheduler import SchedulerRunner, SchedulerStore
from maaura.tasks._base import RecoveryMode, ScreenSpec, TaskResult, TaskTier
from maaura.tasks._base import TaskStatus as S
from maaura.vision import MatchResult, Navigator, OcrItem
from maaura.vision.common_screens import COMMON_GACHA, COMMON_HOME
from maaura.vision.diagnose import PopupDiagnoser
from maaura.vision.redline import RedlineViolationError
from tests.contract.test_scheduler_contract import DummyPlugin


class M13Integration(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.engine, self.delays = Mock(), []
        self.ready = np.full((1280, 720, 3), 140, np.uint8)
        self.engine.capture.return_value = self.ready
        self.engine.dump_failure_frames.return_value = ()
        self.options = dict(sleep_fn=self.delays.append, monotonic_fn=lambda: sum(self.delays))

    def migrate(self, bad, good):
        store = SchedulerStore([bad, good], runtime_root=self.root)
        settings = {p.id: p.default_settings() for p in (bad, good)}
        write_json_atomic(store.path, dict(enabled=True, daily_reset_restart=False, tasks=settings,
                                          task_states={good.id: dict(daily_runs=7, last_reason='legacy')}))
        self.assertEqual(store.load().task_states[good.id].daily_runs, 7)
        static = json.loads((self.root / 'config/scheduler.json').read_text(encoding='utf-8'))
        runtime = json.loads((self.root / 'state/task_state.json').read_text(encoding='utf-8'))
        self.assertNotIn('task_states', static)
        self.assertEqual(static['tasks'], settings)
        self.assertEqual(runtime['task_states'][good.id]['last_reason'], 'legacy')
        self.assertEqual(store.load().task_states[good.id].daily_runs, 7)
        return store

    def navigation(self):
        popup = ScreenSpec('test.popup', ())
        diag = PopupDiagnoser([(ScreenSpec('other', ()), None), (popup, (120, 300))])
        frames = iter([np.full_like(self.ready, 250), self.ready, self.ready])
        self.engine.capture.side_effect = lambda *, tag: next(frames, self.ready) if tag == 'ui_loop' else self.ready
        self.scans = []

        def match(frame, specs, **kwargs):
            if popup in specs:
                self.scans.append(frame)
                if len(self.scans) == 2:
                    return MatchResult(popup.screen_id, 1., (110, 290, 20, 20), 1.)
            elif self.engine.tap.called or not self.delays and frame is self.ready:
                return COMMON_HOME
            return None

        self.engine.match.side_effect = match
        return Navigator(self.engine, diagnoser=diag, **self.options)

    def test_migration_navigation_escalation_and_trace(self):
        bad, good = DummyPlugin(), DummyPlugin()
        good.id = 'healthy'
        bad.tier = good.tier = TaskTier.STANDARD
        bad.recovery_mode = RecoveryMode.SESSION_REENTER
        store = self.migrate(bad, good)
        ledger, nav = ResourceLedger(runtime_root=self.root), self.navigation()
        recover = Mock(return_value=HardRecoveryResult(True, 'ok'))
        def factory(key, settings, state):
            return TaskContext(key, settings, self.engine, nav, ledger, self.root)
        runner = SchedulerRunner(store, factory, ledger, [], hard_recovery_fn=recover)
        step = timedelta(minutes=5)
        start = datetime.fromisoformat('2026-12-01T12:00:00+08:00')

        def fail(ctx):
            ctx.trace('plugin', 'probe', 'failed', detail='token=private_value')
            if not self.engine.tap.called:
                self.outcome = ctx.navigator.ui_loop([COMMON_HOME], poll_ms=250, fallback_after_frames=1,
                                                     fallback_after_s=0, runtime_root=self.root)
            return TaskResult(S.RECOVERABLE, 'private_failure')

        bad.run, good.run = Mock(side_effect=fail), Mock()
        for i in range(3):
            at = start + step * i
            good.run.return_value = TaskResult(S.SUCCESS, next_run=at + step)
            if i:
                self.assertEqual(runner.tick_once(at).status, S.SUCCESS)
            result = runner.tick_once(at)
            self.assertEqual(result.status, S.RECOVERABLE if i < 2 else S.NEEDS_REVIEW)
            self.assertEqual((bad.run.call_count, recover.call_count), (3 * (i + 1), 2 * (i + 1)))
            if not i:
                self.assertEqual(runner.tick_once(at).status, S.SUCCESS)
        self.assertEqual(runner.tick_once(start + 3 * step).status, S.SUCCESS)
        self.assertEqual((bad.run.call_count, good.run.call_count), (9, 4))
        self.assertIsNone(store.load().task_states[bad.id].next_run)
        self.assertTrue(store.load().enabled)
        self.assertEqual((self.outcome.status, self.outcome.steps), ('matched', 1))
        self.assertEqual((self.delays, len(self.scans), nav.diagnoser.order()[0]), ([.4, .25, .25], 2, 'test.popup'))
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        good.run.return_value = TaskResult(S.BLOCKED_REDLINE)
        self.assertEqual(runner.tick_once(start + 4 * step).status, S.BLOCKED_REDLINE)
        self.check_trace()

    def check_trace(self):
        logs = sorted((self.root / 'logs').glob('trace-????-??-??.log'))
        text = ''.join(p.read_text(encoding='utf-8') for p in logs)
        self.assertNotIn('private_', text)
        self.assertNotIn(str(self.root), text)
        self.assertIn('dummy | plugin | probe | failed', text)
        self.assertIn('dummy | navigator | loading_guard | wait', text)
        self.assertIn('dummy | navigator | popup_lru | tap_dismiss', text)
        for action, count in dict(task_start=8, task_finish=8, action_return_home=8, action_retry_now=6,
                                  action_diagnose_recover=6, action_defer_task=2, action_remove_from_queue=1,
                                  action_pause_scheduler=1).items():
            self.assertEqual(text.count(f' | scheduler | {action} | '), count, action)
        for line in text.splitlines():
            self.assertRegex(line.split(' | ')[5], r'^\d+ms$')

    def test_wait_transition_and_ocr_trace(self):
        logger = TraceLogger(runtime_root=self.root)
        nav = Navigator(self.engine, trace_logger=logger, **self.options)
        self.engine.capture.side_effect = [np.full_like(self.ready, 250), self.ready]
        self.engine.match.side_effect = [None, COMMON_HOME]
        self.assertEqual(nav.wait_for_screen([COMMON_HOME], runtime_root=self.root).attempts, 2)
        self.assertEqual(self.delays, [.4])
        self.engine.match.side_effect = None
        self.engine.match.return_value = None
        self.engine.fullscreen_ocr_fallback.return_value = [OcrItem('關閉', .98, (180, 700, 140, 40))]
        self.ready[700:740, 180:320] = (20, 180, 40)
        result = nav.probe_unknown(self.ready, asserted_prefix='test', runtime_root=self.root)
        self.assertEqual(result.action, 'dismissed')
        self.assertIn('navigator | ocr_fallback | tap_dismiss', logger.recent_lines()[-1])

    def test_explicit_back_once_and_confirmation_block(self):
        nav = Navigator(self.engine, gacha_back_pos=(40, 80), **self.options)
        self.engine.match.side_effect = [COMMON_GACHA, COMMON_HOME, COMMON_GACHA, COMMON_GACHA]
        self.engine.fullscreen_ocr_fallback.return_value = [OcrItem('轉蛋', .98, (1, 1, 20, 20))]
        self.assertEqual(nav.ui_loop([COMMON_HOME], runtime_root=self.root).status, 'matched')
        with self.assertRaises(RedlineViolationError):
            nav.wait_for_screen([COMMON_HOME], runtime_root=self.root)
        self.engine.fullscreen_ocr_fallback.return_value = [OcrItem('轉蛋確認', .98, (1, 1, 20, 20))]
        with self.assertRaises(RedlineViolationError):
            Navigator(self.engine, gacha_back_pos=(40, 80), **self.options).ui_loop([COMMON_HOME], runtime_root=self.root)
        self.engine.tap.assert_called_once_with(40, 80, asserted_screen=COMMON_GACHA.screen_id, allow_danger_band=False)
