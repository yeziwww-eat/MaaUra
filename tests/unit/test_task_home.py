import unittest
from unittest.mock import ANY, Mock, call

from maauma.runtime.context import TaskContext
from maauma.tasks._base import TaskPlugin, TaskStatus
from maauma.tasks.home import HomePlugin
from maauma.tasks.home.runner import run_home
from maauma.vision.common_screens import COMMON_REDLINE_SPECS
from maauma.vision.engine import PerfCounter
from maauma.vision.matcher import MatchResult
from maauma.vision.navigator import Navigator
from maauma.vision.ocr import OcrItem

HOME = 'common.home'


class HomeTests(unittest.TestCase):
    def simulate(self, frames, texts=(), tp=(26, 100), **settings):
        plugin = HomePlugin()
        engine = self.engine = Mock(perf=PerfCounter())
        self.ledger = Mock()
        self.ms = 0

        def sleep(seconds):
            self.ms += round(seconds * 1000)

        def capture(*, tag):
            engine.perf.captures += 1
            return frames[engine.perf.captures - 1]

        def match(frame, candidates, *, redline_specs):
            self.assertCountEqual(redline_specs, COMMON_REDLINE_SPECS)
            for spec in (*redline_specs, *candidates):
                if frame == spec.screen_id:
                    engine.perf.template_hits += 1
                    return MatchResult(frame, .99, (200, 1100, 282, 84), 1, spec.is_redline)

        def fallback(frame, *, reason):
            self.assertGreaterEqual(self.ms, 1500)
            self.assertGreaterEqual(engine.perf.captures, 3)
            engine.perf.fullscreen_ocr_calls += 1
            return [OcrItem(t, .99, (300, 800, 120, 60)) for t in texts]

        engine.capture.side_effect = capture
        engine.match.side_effect = match
        engine.fullscreen_ocr_fallback.side_effect = fallback
        engine.read_tp.return_value = tp
        engine.read_rp.return_value = (3, 5)
        nav = Navigator(engine, sleep_fn=sleep, monotonic_fn=lambda: self.ms / 1000)
        ctx = TaskContext('home', plugin.default_settings() | settings, engine, nav, self.ledger)
        return run_home(ctx, sleep_fn=sleep, monotonic_fn=lambda: self.ms / 1000)

    def test_home(self):
        result = self.simulate([HOME])
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual((result.perf.captures, result.perf.fullscreen_ocr_calls), (1, 0))
        self.ledger.observe_tp.assert_called_once_with(26, maximum=100, now=ANY)
        self.ledger.observe_rp.assert_called_once_with(3, maximum=5, now=ANY)
        self.simulate([HOME], tp=None)
        self.ledger.observe_tp.assert_not_called()
        self.ledger.observe_rp.assert_called_once()

    def test_buttons(self):
        ids = ['home.close_white', 'home.back']
        result = self.simulate(ids + [HOME], sync_resources=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.read_tp.assert_not_called()
        self.assertEqual(self.engine.tap.call_args_list, [
            call(341, 1142, asserted_screen=s, allow_danger_band=True) for s in ids])

    def test_stop(self):
        for frames, texts in [(['common.refill_panel'], ()), (['common.refill_confirm'], ()),
                              ([None] * 11, ('將使用寶石', '關閉')), ([None] * 11, ('使用道具',))]:
            result = self.simulate(frames, texts)
            self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
            self.engine.tap.assert_not_called()
            self.engine.press_key.assert_not_called()
            self.engine.dump_failure_frames.assert_called_once()

    def test_gacha(self):
        for tail, status in [([HOME], TaskStatus.SUCCESS), (['common.gacha'] * 2, TaskStatus.BLOCKED_REDLINE)]:
            self.assertEqual(self.simulate(['common.gacha'] + tail, max_steps=3).status, status)
            self.engine.press_key.assert_called_once_with(4)
            self.engine.tap.assert_not_called()

    def test_l3(self):
        result = self.simulate([None] * 13 + [HOME], ('獲得 寶石×50', '關閉'))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
        self.engine.tap.assert_called_once_with(360, 830, asserted_screen='home.close_ocr', allow_danger_band=False)
        self.simulate([None] * 11 + [HOME], ('確定', '確認'))
        self.engine.tap.assert_not_called()
        self.engine.press_key.assert_called_once_with(4)

    def test_loading_timeout(self):
        result = self.simulate([None] * 20, ('Connecting', '關閉'))
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
        self.engine.dump_failure_frames.assert_called_once()
        self.engine.tap.assert_not_called()
        self.engine.press_key.assert_not_called()

    def test_settings(self):
        plugin = HomePlugin()
        self.assertIsInstance(plugin, TaskPlugin)
        self.assertIs(plugin.verified, False)
        defaults = plugin.default_settings()
        self.assertEqual(plugin.validate_settings(defaults), defaults)
        for key, value in [('extra', 1), ('max_steps', 2), ('max_steps', 31), ('max_steps', 3.0),
                           ('enabled', 1), ('sync_resources', 'false')]:
            with self.assertRaisesRegex(ValueError, key):
                plugin.validate_settings(defaults | {key: value})
