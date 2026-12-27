from unittest import TestCase
from unittest.mock import Mock, patch

from maaura.core.clock import now_local
from maaura.runtime.context import TaskContext
from maaura.tasks._base import TaskPlugin, TaskStatus
from maaura.tasks.daily_gifts import DailyGiftsPlugin
from maaura.tasks.daily_gifts.screens import (
    GIFT_ICON, GIFT_CLAIM_ALL, GIFT_CLOSE, GIFT_RESULT_CLOSE, MISSION_ICON, MISSION_BACK,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import MatchResult
from maaura.vision.navigator import Navigator


GIFTS = [COMMON_HOME, GIFT_ICON, GIFT_CLAIM_ALL, GIFT_RESULT_CLOSE, GIFT_CLOSE, COMMON_HOME]
MISSIONS = [MISSION_ICON, MISSION_BACK] + [MISSION_BACK, GIFT_RESULT_CLOSE, MISSION_BACK] * 4 + [COMMON_HOME]


class DailyGiftsTests(TestCase):
    def setUp(self):
        self.plugin = DailyGiftsPlugin()
        self.settings = self.plugin.default_settings()

    def play(self, frames):
        engine = self.engine = Mock()
        engine.perf.configure_mock(captures=0, template_hits=0, roi_ocr_calls=0, fullscreen_ocr_calls=0)
        engine.capture.side_effect = frames
        delays = []
        nav = Navigator(engine, sleep_fn=delays.append, monotonic_fn=lambda: sum(delays))

        def match(frame, candidates, *, redline_specs):
            targets = (*redline_specs, *candidates)
            self.assertEqual(targets[:3], COMMON_REDLINE_SPECS)
            engine.perf.captures += 1
            if frame in targets:
                engine.perf.template_hits += 1
                return MatchResult(frame.screen_id, 1, frame.anchors[0].roi, 1, frame.is_redline)

        engine.match.side_effect = match
        ctx = TaskContext(self.plugin.id, self.settings, engine, nav, Mock())
        with patch('time.sleep', side_effect=delays.append):
            result = self.plugin.run(ctx)
        self.assertLess(max(delays, default=0), 1)
        engine.fullscreen_ocr_fallback.assert_not_called()
        self.assertEqual(engine.capture.call_count, len(frames))
        return result

    def test_home_icon_search_contains_live_bounds(self):
        for spec, bounds in ((GIFT_ICON, (626, 892, 36, 42)), (MISSION_ICON, (629, 802, 38, 43)),
                             (MISSION_BACK, (12, 1040, 140, 66)),
                             (GIFT_RESULT_CLOSE, (218, 1138, 282, 84))):
            with self.subTest(screen=spec.screen_id):
                x, y, w, h = spec.anchors[0].roi
                left, top, width, height = bounds
                self.assertTrue(x <= left and left + width <= x + w)
                self.assertTrue(y <= top and top + height <= y + h)

    def test_complete(self):
        result = self.play(GIFTS + MISSIONS)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.payload, dict(gifts_claimed=True, missions_checked=4))
        self.assertEqual((result.spent_tp, result.spent_rp, result.perf.fullscreen_ocr_calls), (0, 0, 0))
        self.assertEqual(result.next_run.hour, 5)
        taps = self.engine.tap.call_args_list
        self.assertEqual([c.args[0] for c in taps if c.args[1] == 485], [100, 265, 460, 645])
        claims = [c for c in taps if c.args == (360, 1105)]
        self.assertEqual(len(claims), 4)
        for call in claims:
            self.assertEqual(call.kwargs, dict(asserted_screen=MISSION_BACK.screen_id, allow_danger_band=True))
        self.engine.dump_failure_frames.assert_not_called()

    def test_late_gift_result_on_close(self):
        self.settings.update(claim_missions=False)
        result = self.play(GIFTS[:3] + [GIFT_CLOSE, GIFT_CLOSE] + GIFTS[3:])
        self.assertEqual((result.status, result.payload['gifts_claimed']), (TaskStatus.SUCCESS, True))
        self.assertEqual([c.kwargs['asserted_screen'] for c in self.engine.tap.call_args_list[-3:]],
                         [GIFT_CLOSE.screen_id, GIFT_RESULT_CLOSE.screen_id, GIFT_CLOSE.screen_id])

    def test_empty_gifts(self):
        result = self.play([COMMON_HOME, GIFT_ICON, GIFT_CLOSE, COMMON_HOME] + MISSIONS)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.payload, dict(gifts_claimed=False, missions_checked=4))

    def test_empty_mission(self):
        self.settings.update(claim_gifts=False, mission_tabs=['限定'], cooldown_hours=2)
        result = self.play([COMMON_HOME, MISSION_ICON] + [MISSION_BACK] * 4 + [COMMON_HOME])
        self.assertEqual(result.payload['missions_checked'], 1)
        self.assertAlmostEqual((result.next_run - now_local()).total_seconds(), 7200, delta=2)

    def test_not_home(self):
        result = self.play([None])
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertEqual(result.reason, '当前不在主页面，请先执行回主页')
        self.engine.tap.assert_not_called()

    def test_redline_at_every_step(self):
        frames = GIFTS + MISSIONS
        for i in range(len(frames)):
            with self.subTest(step=i):
                result = self.play(frames[:i] + [COMMON_REDLINE_SPECS[i % 3]])
                self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
                self.engine.dump_failure_frames.assert_called_once()
                if not i:
                    self.engine.tap.assert_not_called()

    def test_settings(self):
        self.assertIsInstance(self.plugin, TaskPlugin)
        self.assertIs(self.plugin.verified, True)
        self.settings.update(enabled=True, claim_gifts=False, claim_missions=False)
        self.assertFalse(self.plugin.can_schedule({}, self.settings, now_local()).allow)
        for key, value in [('enabled', 1), ('claim_gifts', 'true'), ('claim_missions', None),
                           ('cooldown_hours', -1), ('mission_tabs', ['其他']), ('unknown', True)]:
            with self.assertRaisesRegex(ValueError, key):
                self.plugin.validate_settings(self.settings | {key: value})
