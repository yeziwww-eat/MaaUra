from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from maauma.runtime.context import TaskContext
from maauma.runtime.ledger import ResourceLedger
from maauma.tasks._base import TaskStatus as Status
from maauma.tasks.arena import ArenaPlugin
from maauma.vision.common_screens import COMMON_REDLINE_SPECS
from maauma.vision.navigator import Navigator
from maauma.vision.ocr import OcrItem

START = ['common.home', 'arena.race', 'arena.lobby']
ROUND = ['arena.' + name for name in 'select entry item_select result win win_detail reward done race_end lobby'.split()]


class ArenaTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plugin = ArenaPlugin()
        engine = self.engine = Mock()
        engine.perf.captures = engine.perf.template_hits = engine.perf.roi_ocr_calls = 0
        engine.perf.fullscreen_ocr_calls = 0
        engine.read_rp.return_value = (4, 5)
        engine.ocr_roi.return_value = [OcrItem('隊伍競技場', 1., (50, 350, 200, 60))]
        engine.ocr_roi_text.side_effect = lambda frame, roi, **kw: {
            (460, 878, 100, 39): '參賽！', (448, 915, 130, 31): '消耗RP1'}[roi]
        self.ctx = TaskContext('arena', self.plugin.default_settings(), engine, Navigator(engine),
                               ResourceLedger(runtime_root=tmp.name), Path(tmp.name))
        self.ctx.settings.update(enabled=True, dry_run=False)

    def play(self, frames, **settings):
        self.ctx.settings.update(settings)
        screens = iter(frames)

        def capture(*, tag):
            self.current = next(screens)
            frame = np.zeros((1280, 720, 3), dtype=np.uint8)
            if self.current == 'arena.win_detail':
                frame[1225, 300] = (21, 195, 112)
            elif self.current == 'dual':
                frame[1225, 300], frame[1225, 580] = (165, 121, 247), (52, 208, 140)
            return frame

        self.engine.capture.side_effect = capture

        def match(frame, expected, *, redline_specs):
            self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
            if self.current == 'loading':
                return None
            sid = 'arena.win_detail' if self.current in ('early', 'dual') else self.current
            return next(p for p in (*redline_specs, *expected) if p.screen_id == sid)

        self.engine.match.side_effect = match
        result = self.plugin.run(self.ctx)
        self.taps = [call.args for call in self.engine.tap.call_args_list]
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        return result

    def test_count(self):
        result = self.play(START + ROUND, opponent_slot=2)
        self.assertEqual((result.status, result.spent_rp, result.perf.fullscreen_ocr_calls), (Status.SUCCESS, 1, 0))
        self.assertEqual(self.taps, [(545, 1215), (150, 380), (360, 843), (135, 670), (357, 1085),
                                    (505, 905), (360, 1180), (360, 640), (359, 1173), (360, 1179),
                                    (573, 1179), (79, 1163)])

    def test_drain(self):
        frames = ['arena.done_single' if p == 'arena.done' else p for p in ROUND]
        result = self.play(START + frames * 3, mode='drain', reserve_rp=1)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 3))
        self.assertEqual(result.payload, dict(planned=3, completed=3))
        self.assertEqual(result.next_run, self.ctx.ledger.load().rp_at + timedelta(hours=2))
        self.assertEqual(self.taps.count((360, 1188)), 3)
        self.assertNotIn((190, 1179), self.taps)

    def test_safe_defaults(self):
        defaults = self.plugin.default_settings()
        self.assertIs(defaults['enabled'], False)
        self.assertIs(defaults['dry_run'], True)
        result = self.play(START + ROUND[:3], **defaults)
        self.assertEqual((result.status, result.spent_rp), (Status.SKIPPED, 0))
        self.assertNotIn((505, 905), self.taps)

    @patch.object(ArenaPlugin, 'verified', False)
    def test_dry_run_and_unverified(self):
        self.assertIs(self.ctx.allow_unverified, False)
        for dry in (True, False):
            result = self.play(START + ROUND[:3], dry_run=dry)
            self.assertEqual((result.status, result.spent_rp), (Status.SKIPPED, 0))
            self.assertEqual('dry_run' in result.reason, dry)
            self.assertNotIn((505, 905), self.taps)

    @patch.object(ArenaPlugin, 'verified', False)
    def test_manual_approval(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        result = self.play(START + ROUND)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertIn((505, 905), self.taps)

    def test_race_title_precedes_card(self):
        self.engine.ocr_roi.side_effect = [[], self.engine.ocr_roi.return_value]
        result = self.play(START[:2] + START[1:] + ROUND[:3], dry_run=True)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps[:2], [(545, 1215), (150, 380)])

    @patch('maauma.tasks.arena.runner.time.sleep')
    def test_delayed_result_and_lose_dual(self, sleep):
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.engine.ocr_roi.side_effect = [self.engine.ocr_roi.return_value, [OcrItem('繼續', .98, (322, 1093, 76, 35))]]
        self.engine.ocr_roi_text.side_effect = ['參賽！', '消耗RP1', '再次参賽']
        frames = START + ROUND[1:3] + ['loading'] * 10 + ['arena.result', 'arena.summary', 'early',
                  'arena.win_detail', 'arena.reward', 'dual', 'arena.lobby']
        with patch('maauma.tasks.arena.runner.time.monotonic', side_effect=range(200)):
            result = self.play(frames)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps.count((505, 905)), 1)
        self.assertEqual(self.taps[-4:], [(360, 1110), (359, 1173), (360, 1179), (573, 1179)])
        self.assertNotIn((190, 1179), self.taps)

    def test_resume_locked_opponent(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        result = self.play(START + ROUND[1:], opponent_slot=3)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps[2:5], [(360, 843), (357, 1085), (505, 905)])
        self.assertEqual(self.taps.count((505, 905)), 1)

    def test_no_rp(self):
        self.engine.read_rp.return_value = None
        result = self.play(START[:1])
        self.assertEqual((result.status, result.reason), (Status.SKIPPED, '无法读取当前 RP，fail-closed 停手'))
        self.engine.read_rp.return_value = (0, 5)
        result = self.play(START[:1], reserve_rp=2)
        self.assertEqual(result.next_run, self.ctx.ledger.load().rp_at + timedelta(hours=6))
        self.assertFalse(self.taps)

    def test_redlines(self):
        for spec in COMMON_REDLINE_SPECS:
            self.engine.reset_mock()
            result = self.play(START + ROUND[:2] + [spec.screen_id])
            self.assertEqual(result.status, Status.BLOCKED_REDLINE)
            self.engine.dump_failure_frames.assert_called_once()
            self.assertEqual(self.taps[-1], (357, 1085))

    def test_spend_guard(self):
        self.engine.ocr_roi_text.side_effect = ['消耗寶石參賽', '消耗RP1']
        result = self.play(START + ROUND[:3])
        self.assertEqual(result.status, Status.BLOCKED_REDLINE)
        self.assertNotIn((505, 905), self.taps)

    def test_unconfirmed_price(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        for cost in ('', '消耗RP2'):
            self.engine.ocr_roi_text.side_effect = ['參賽！', cost]
            result = self.play(START + ROUND[:3])
            self.assertEqual((result.status, result.spent_rp), (Status.NEEDS_REVIEW, 0))
            self.assertNotIn((505, 905), self.taps)

    def test_settings(self):
        self.assertIs(self.plugin.verified, True)
        defaults = self.plugin.default_settings()
        self.assertEqual(set(defaults), {f['key'] for f in self.plugin.settings_schema()})
        for key, bad in [('mode', 'auto'), ('target_count', True), ('target_count', 6), ('reserve_rp', 5),
                         ('opponent_slot', 0), ('dry_run', 0), ('enabled', 1), ('unknown', 1)]:
            with self.assertRaisesRegex(ValueError, key):
                self.plugin.validate_settings({**defaults, key: bad})
