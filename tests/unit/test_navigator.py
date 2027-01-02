import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call

import numpy as np

from maaura.tasks._base import ScreenSpec
from maaura.vision.common_screens import COMMON_REDLINE_SPECS, COMMON_SAFE_POPUPS
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.redline import DANGER_Y_MIN, DANGER_Y_MAX
from tests.unit.test_common_screens import story_frame
from maaura.vision import (
    FrameRingBuffer, MatchResult, NavigationTimeoutError, Navigator, PerfCounter, RedlineViolationError,
)

TARGET = ScreenSpec('test.done', ())
LOADING = ScreenSpec('common.loading', ())
RED = ScreenSpec('common.refill_panel', ())


def hit(spec, blocked=False):
    return MatchResult(spec.screen_id, 1.0, (0, 0, 1, 1), 1.0, blocked)


class NavigatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.frame = np.zeros((8, 8, 3), dtype=np.uint8)
        buffer = FrameRingBuffer()
        buffer.push(self.frame)
        self.engine = Mock(perf=PerfCounter())
        self.engine.capture.side_effect = self.capture
        self.engine.dump_failure_frames.side_effect = lambda reason, runtime_root: buffer.dump_to_dir(
            reason, runtime_root=runtime_root or self.root)
        self.sleeps = []
        self.nav = Navigator(self.engine, redline_specs=[RED], loading_specs=[LOADING],
                             sleep_fn=self.sleeps.append, monotonic_fn=lambda: sum(self.sleeps))

    def test_probe_common_popup_guards_and_no_ocr(self):
        self.engine.match.side_effect = TemplateMatcher().match_candidates
        for spec, point in COMMON_SAFE_POPUPS:
            frame = story_frame(spec)
            probe = lambda **kw: self.nav.probe_unknown(frame, asserted_prefix='test', **kw)
            self.assertEqual(probe(forbid_boxes=[(*point, 1, 1)]).action, 'unknown')
            cancel = Mock()
            cancel.is_set.side_effect = [False, True]
            self.assertEqual(probe(cancel_event=cancel).action, 'unknown')
            with self.assertRaises(RedlineViolationError):
                probe(redline_specs=(spec,))
            self.engine.tap.assert_not_called()
            result = probe()
            self.assertEqual((result.action, result.matched_label, result.sample_path), ('dismissed', spec.screen_id, None))
            self.engine.tap.assert_called_once_with(*point, asserted_screen=spec.screen_id, allow_danger_band=DANGER_Y_MIN <= point[1] <= DANGER_Y_MAX)
            self.engine.tap.reset_mock()
        self.assertEqual(self.nav.steps, len(COMMON_SAFE_POPUPS))
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.engine.ocr_roi.assert_not_called()

    def capture(self, *, tag):
        self.engine.perf.captures += 1
        return self.frame

    def test_immediate(self):
        self.engine.match.return_value = hit(TARGET)
        result = self.nav.wait_for_screen([TARGET])
        self.assertIs(result.frame, self.frame)
        self.assertEqual((result.attempts, result.elapsed_s, self.sleeps), (1, 0, []))
        self.engine.match.assert_called_once_with(self.frame, (TARGET, LOADING), redline_specs=(RED,))
        self.engine.dump_failure_frames.assert_not_called()

    def test_default_redlines(self):
        self.engine.match.return_value = hit(RED)
        with self.assertRaises(RedlineViolationError):
            Navigator(self.engine).wait_for_screen([TARGET], runtime_root=self.root)
        self.engine.match.assert_called_once_with(self.frame, (TARGET,), redline_specs=COMMON_REDLINE_SPECS)

    def test_loading(self):
        changed = self.frame.copy()
        changed[1, 1, 0] = 1
        self.engine.capture.side_effect = [self.frame, self.frame, changed]
        self.engine.match.side_effect = [hit(LOADING), None, hit(TARGET)]
        self.assertEqual(self.nav.wait_for_screen([TARGET]).attempts, 3)
        self.assertEqual(self.sleeps, [0.4, 0.15])

    def test_identical_misses_then_single_pixel_target(self):
        changed = self.frame.copy()
        changed[7, 7, 2] = 1
        self.engine.capture.side_effect = [*(self.frame.copy() for _ in range(5)), changed]
        self.engine.match.side_effect = [None, hit(TARGET)]
        result = self.nav.wait_for_screen([TARGET])
        self.assertEqual(result.attempts, 6)
        self.assertIs(result.frame, changed)
        self.assertEqual(self.engine.match.call_count, 2)
        self.engine.match.assert_called_with(changed, (TARGET, LOADING), redline_specs=(RED,))

    def test_redline_first(self):
        for spec, flagged in ((RED, False), (TARGET, True)):
            self.engine.match.return_value = hit(spec, flagged)
            with self.assertRaises(RedlineViolationError) as err:
                self.nav.wait_for_screen([spec], runtime_root=self.root)
            self.assertTrue(err.exception.verdict.blocked)
            self.engine.dump_failure_frames.assert_called_with('redline_' + spec.screen_id, runtime_root=self.root)
        self.assertTrue(list(self.root.rglob('*.png')))
        self.assertEqual(self.sleeps, [])

    def test_tap_and_perf(self):
        lines = []
        self.engine.match.return_value = hit(TARGET)
        self.nav.record_step()
        with self.nav.measure_perf('demo', lines.append):
            self.nav.tap_and_wait((5, 6), [TARGET], asserted_screen='test.start')
        self.assertEqual(self.engine.method_calls[0], call.tap(5, 6, asserted_screen='test.start', allow_danger_band=False))
        self.assertEqual(self.sleeps, [0.15])
        self.assertEqual(lines, ['[perf] task=demo total=0.15s steps=1 caps=1 tpl_hits=0 '
                                 'roi_ocr=0 full_ocr=0 avg_step=0.15s'])

    def test_timeout_without_implicit_ocr(self):
        self.engine.match.return_value = None
        with self.assertRaises(NavigationTimeoutError) as err:
            self.nav.wait_for_screen([TARGET], timeout_s=2, runtime_root=self.root)
        self.assertEqual(err.exception.expected, (TARGET.screen_id,))
        self.assertTrue(err.exception.dumped_paths[0].is_file())
        self.assertAlmostEqual(sum(self.sleeps), 2)
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_l3_gate(self):
        recover = self.nav.recover_unknown_with_l3
        self.assertIsNone(recover(self.frame, 2, 2))
        self.assertIsNone(recover(self.frame, 5, 1.49))
        ocr = self.engine.fullscreen_ocr_fallback
        ocr.assert_not_called()
        for text in ('使用寶石', '使用道具'):
            ocr.return_value = [Mock(text=text)]
            with self.assertRaises(RedlineViolationError):
                recover(self.frame, 3, 1.5, runtime_root=self.root)
        self.assertEqual(self.engine.dump_failure_frames.call_count, 2)
        ocr.return_value = [Mock(text='獲得 寶石×50')]
        self.assertFalse(recover(self.frame, 3, 1.5, runtime_root=self.root)[1].blocked)

    def test_validation_before_tap(self):
        for field, value in [('timeout_s', 0), ('poll_ms', 0), ('loading_poll_ms', 149), ('min_delay_ms', -1)]:
            with self.assertRaisesRegex(ValueError, field):
                self.nav.tap_and_wait((1, 2), [TARGET], asserted_screen=None, **{field: value})
        with self.assertRaisesRegex(ValueError, 'expected'):
            self.nav.wait_for_screen([])
        self.engine.tap.assert_not_called()
