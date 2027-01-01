from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from maaura.core.clock import now_local
from maaura.runtime.context import TaskContext
from maaura.tasks._base import TaskPlugin, TaskStatus
from maaura.tasks.daily_gifts import DailyGiftsPlugin
from maaura.tasks.daily_gifts.screens import (
    GIFT_CLAIM_ALL,
    GIFT_CLOSE,
    GIFT_ICON,
    GIFT_RESULT_CLOSE,
    MISSION_BACK,
    MISSION_ICON,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import MatchResult, TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem

GIFTS = [COMMON_HOME, GIFT_ICON, GIFT_CLAIM_ALL, GIFT_RESULT_CLOSE, GIFT_CLOSE, COMMON_HOME]
MISSIONS = [MISSION_ICON, MISSION_BACK] + [MISSION_BACK, GIFT_RESULT_CLOSE, MISSION_BACK] * 4 + [COMMON_HOME]


class DailyGiftsTests(TestCase):
    def test_masked_buttons(self):
        matcher = TemplateMatcher()
        tile = np.random.default_rng(1).integers(90, 255, (20, 70, 3), dtype=np.uint8)
        for spec in (GIFT_CLAIM_ALL, GIFT_CLOSE, GIFT_RESULT_CLOSE, MISSION_BACK):
            anchor, = spec.anchors
            matcher.register_template_array(anchor.template, tile)
            frame = np.zeros((1280, 720, 3), np.uint8)
            x, y, _, _ = anchor.roi
            frame[y:y+20, x:x+70] = tile
            self.assertGreater(matcher.match_screen(frame, spec).score, .99)
            self.assertIsNone(matcher.match_screen(frame // 2, spec))

    def setUp(self):
        self.plugin = DailyGiftsPlugin()
        self.settings = self.plugin.default_settings()
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def play(self, frames, popup=None, *, frozen=False, captures=None):
        engine = self.engine = Mock()
        engine.perf.configure_mock(captures=0, template_hits=0, roi_ocr_calls=0, fullscreen_ocr_calls=0)
        images = [np.full((1280, 720, 3), c, np.uint8) for c in (90, 190)]
        engine.capture.side_effect = captures if captures is not None else (
            lambda **kw: images[0 if frozen else engine.capture.call_count % 2])
        delays = []
        nav = Navigator(engine, sleep_fn=delays.append, monotonic_fn=lambda: sum(delays))

        def match(frame, candidates, *, redline_specs):
            frame = frames[engine.capture.call_count - 1]
            targets = (*redline_specs, *candidates)
            self.assertEqual(targets[:len(COMMON_REDLINE_SPECS)], COMMON_REDLINE_SPECS)
            engine.perf.captures += 1
            if frame in targets:
                engine.perf.template_hits += 1
                return MatchResult(frame.screen_id, 1, frame.anchors[0].roi, 1, frame.is_redline)

        engine.match.side_effect = match
        if popup:
            def ocr(frame, *, reason):
                engine.perf.fullscreen_ocr_calls += 1
                if popup == '返回':
                    return [OcrItem(popup, .99, (30, 1040, 100, 40))]
                return [OcrItem(popup, .99, (200, 450, 100, 30)), OcrItem('關閉', .99, (310, 840, 100, 40))]
            engine.fullscreen_ocr_fallback.side_effect = ocr
        ctx = TaskContext(self.plugin.id, self.settings, engine, nav, Mock(), runtime_root=self.root)
        with patch('time.sleep', side_effect=delays.append), patch('time.monotonic', side_effect=lambda: sum(delays)):
            result = self.plugin.run(ctx)
        self.assertLess(max(delays, default=0), 1)
        if not popup:
            engine.fullscreen_ocr_fallback.assert_not_called()
        self.assertEqual(engine.capture.call_count, len(frames))
        return result

    def test_mission_fade_does_not_back_out(self):
        self.settings.update(claim_gifts=False)
        for misses, calls in ((13, 0), (28, 1)):
            with self.subTest(misses=misses):
                result = self.play([COMMON_HOME, MISSION_ICON] + [None] * misses + MISSIONS[1:], '返回')
                self.assertEqual((result.status, result.perf.fullscreen_ocr_calls), (TaskStatus.SUCCESS, calls))
                self.assertEqual(result.payload['missions_checked'], 4)
                self.assertEqual(self.engine.tap.call_count, 14)
                self.assertEqual(self.engine.tap.call_args_list[1].args, (100, 485))

    def test_new_popup(self):
        self.settings.update(claim_missions=False)
        result = self.play(GIFTS[:3] + [None]*29 + GIFTS[3:], '新活動公告')
        self.assertEqual((result.status, result.perf.fullscreen_ocr_calls), (TaskStatus.SUCCESS, 1))
        self.assertEqual(self.engine.tap.call_args_list[2].args, (360, 860))
        self.assertTrue(list((self.root / 'tmp/fallback_hits').glob('*.png')))

    def test_spend_popup(self):
        for text in ('消耗寶石', '抽轉蛋', '恢復藥水'):
            with self.subTest(text=text):
                result = self.play([COMMON_HOME] + [None]*28, text)
                self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
                self.engine.tap.assert_not_called()
        for text in ('使用金幣', '消費100'):
            with self.subTest(text=text):
                # 普通消费词只禁点，等待导航预算耗尽后让位。
                result = self.play([COMMON_HOME] + [None] * 54, text)
                self.assertEqual(result.status, TaskStatus.RECOVERABLE)
                self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
                self.engine.tap.assert_not_called()

    def test_swallowed_entry_timeout(self):
        result = self.play([COMMON_HOME] + [GIFT_ICON]*55)
        self.assertEqual(result.status, TaskStatus.RECOVERABLE)
        self.assertEqual(self.engine.tap.call_count, 2)
        self.engine.dump_failure_frames.assert_called_once()

    def test_selected_daily_claims_before_switching_to_main(self):
        self.settings.update(claim_gifts=False, mission_tabs=['每日', '主要'])
        daily = np.full((1280, 720, 3), 240, np.uint8)
        main = daily.copy()
        daily[470:501, 25:182] = main[470:501, 195:352] = (8, 207, 133)
        frames = [COMMON_HOME, MISSION_ICON] + [MISSION_BACK]*7 + [GIFT_RESULT_CLOSE, MISSION_BACK, COMMON_HOME]
        result = self.play(frames, captures=[daily]*8 + [main]*4)
        self.assertEqual((result.status, result.payload['missions_checked']), (TaskStatus.SUCCESS, 2))
        taps = [c.args for c in self.engine.tap.call_args_list]
        self.assertNotIn((100, 485), taps)
        self.assertEqual(taps[1:4], [(360, 1105), (265, 485), (360, 1105)])

    def test_tab_retry_also_swallowed(self):
        self.settings.update(claim_gifts=False, mission_tabs=['限定'])
        result = self.play([COMMON_HOME, MISSION_ICON] + [MISSION_BACK]*55, frozen=True)
        self.assertEqual(result.status, TaskStatus.RECOVERABLE)
        self.assertNotIn('missions_checked', result.payload)
        taps = [c.args for c in self.engine.tap.call_args_list]
        self.assertEqual(len(taps), 3)
        self.assertEqual(taps[1], taps[2])
        self.assertNotIn((360, 1105), taps)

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

    def test_reward_during_grace_window(self):
        self.settings.update(claim_missions=False)
        result = self.play(GIFTS[:3] + [GIFT_CLOSE, GIFT_CLOSE] + GIFTS[3:])
        self.assertEqual((result.status, result.payload['gifts_claimed']), (TaskStatus.SUCCESS, True))
        self.assertEqual([c.kwargs['asserted_screen'] for c in self.engine.tap.call_args_list[-3:]],
                         [GIFT_CLAIM_ALL.screen_id, GIFT_RESULT_CLOSE.screen_id, GIFT_CLOSE.screen_id])

    def test_late_gift_result_on_close(self):
        self.settings.update(claim_missions=False)
        result = self.play(GIFTS[:3] + [GIFT_CLOSE]*5 + GIFTS[3:])
        self.assertEqual((result.status, result.payload['gifts_claimed']), (TaskStatus.SUCCESS, True))
        self.assertEqual([c.kwargs['asserted_screen'] for c in self.engine.tap.call_args_list[-3:]],
                         [GIFT_CLOSE.screen_id, GIFT_RESULT_CLOSE.screen_id, GIFT_CLOSE.screen_id])

    def test_empty_gifts(self):
        result = self.play([COMMON_HOME, GIFT_ICON, GIFT_CLOSE, COMMON_HOME] + MISSIONS)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.payload, dict(gifts_claimed=False, missions_checked=4))

    def test_empty_mission(self):
        self.settings.update(claim_gifts=False, mission_tabs=['限定'], cooldown_hours=2)
        result = self.play([COMMON_HOME, MISSION_ICON] + [MISSION_BACK] * 7 + [COMMON_HOME])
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
                result = self.play(frames[:i] + [COMMON_REDLINE_SPECS[i % len(COMMON_REDLINE_SPECS)]])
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
