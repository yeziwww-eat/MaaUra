import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from maaura.runtime.context import TaskContext
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.legend_race import LegendRacePlugin
from maaura.tasks.legend_race import screens as legend
from maaura.tasks.story import StoryPlugin
from maaura.tasks.story import screens as story
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import MatchResult, TemplateMatcher, to_gray_f32
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # 弹窗四周有遮罩，纯白占位图会被中央守卫当作加载帧。
        self.frame = np.full((1280, 720, 3), 95, np.uint8)
        self.frame[320:980, 24:696] = 250
        self.enterContext(patch('maaura.tasks.story.runner.monotonic', self.clock))
        self.enterContext(patch('maaura.tasks.story.runner.sleep', lambda _: None))
        timer = self.enterContext(patch('maaura.tasks.legend_race.runner.time'))
        timer.perf_counter = timer.monotonic = self.clock

    def clock(self):
        return self.now

    def replay(self, plugin, pages, text='活動公告', *, dry=False, step=1, button=(310, 800, 100, 50)):
        self.now = 0
        self.engine = engine = Mock(perf=PerfCounter())
        queue = iter(pages)
        self.logs, self.scans = [], []

        def capture(*, tag):
            self.now += step
            self.page = next(queue)
            engine.perf.captures += 1
            if isinstance(self.page, np.ndarray):
                return self.page
            if self.page is None:
                return self.frame
            frame = self.frame.copy()
            frame[0, 0, 0] = engine.perf.captures % 250
            return frame

        def fullscreen(frame, *, reason):
            engine.perf.count_ocr(True)
            self.scans.append(self.now)
            return (OcrItem(text, .99, (120, 420, 220, 40)), OcrItem('關閉', .99, button))

        engine.capture.side_effect = capture
        def match(frame, candidates, **kw):
            if isinstance(self.page, np.ndarray):
                return matcher.match_candidates(frame, candidates, **kw)
            if self.page in candidates:
                if self.page == legend.DAILY_CARD:
                    return MatchResult(self.page.screen_id, 1, (122, 1064, 250, 32), 1, False)
                return self.page

        matcher = TemplateMatcher()
        engine.match.side_effect = match
        engine.fullscreen_ocr_fallback.side_effect = fullscreen
        engine.ocr_roi.side_effect = self.read
        engine.ocr_roi_text.side_effect = self.line
        engine.dump_failure_frames.return_value = ()
        settings = dict(plugin.default_settings(), enabled=True, dry_run=dry)
        if isinstance(plugin, StoryPlugin):
            settings.update(mute_voice=False, max_episodes=1)
        nav = Navigator(engine, sleep_fn=lambda _: None, monotonic_fn=self.clock)
        self.loop = self.enterContext(patch.object(nav, 'ui_loop', wraps=nav.ui_loop))
        ctx = TaskContext(plugin.id, settings, engine, nav, None, runtime_root=self.root,
                          log_sink=self.logs.append, allow_unverified=True)
        result = plugin.run(ctx)
        self.result = result
        self.taps = [call.args for call in engine.tap.call_args_list]
        self.assertEqual(result.perf.fullscreen_ocr_calls, len(self.scans))
        return result.status

    def read(self, frame, roi, *, only_rec):
        if self.page == legend.LEGEND_CHALLENGE_HUB:
            return (OcrItem('每日傳奇競賽', .99, (430, 988, 150, 30)),)
        if self.page == legend.LEGEND_LIST:
            return (OcrItem('NEW', .99, (80, 500, 60, 30)), OcrItem('小栗帽', .99, (170, 500, 90, 30)))
        if self.page == legend.LEGEND_ENTRY:
            return (OcrItem('出賽', .99, (300, 1020, 120, 40)),)
        if self.page == 'pre':
            labels = {(210, 65, 370, 48): '東京優駿HARD', (40, 77, 46, 25): 'EX',
                      (20, 1135, 130, 80): '返回', (310, 1155, 100, 40): '繼續'}
            return (OcrItem(labels[roi], .99, roi),)
        if self.page == story.EPISODES_LIST:
            return (OcrItem('NEW', .99, (120, 400, 60, 30)),)
        if self.page == story.PLAY_DIALOG:
            return (OcrItem('故事播放確認', .99, roi),)
        labels = {'player': {(450, 1227, 47, 20): '拍攝', (515, 1195, 95, 48): 'AUTO'},
                  'menu': {(620, 1125, 65, 32): '履歷', (620, 830, 65, 30): '跳過'},
                  'reward': {(245, 385, 235, 65): '領取完畢', (310, 805, 100, 55): '關閉'}}
        if self.page in labels and roi in labels[self.page]:
            return (OcrItem(labels[self.page][roi], .99, roi),)
        return ()

    def line(self, frame, roi, *, only_rec):
        if self.page in (legend.LEGEND_LIST, legend.LEGEND_ENTRY):
            return '1/1'
        if self.page == legend.LEGEND_RESULT:
            return 'WIN'
        if self.page == 'item':
            labels = {(250, 300, 220, 56): '選擇道具', (250, 415, 220, 48): '請選擇道具',
                      (120, 880, 170, 60): '取消', (440, 870, 140, 48): '參賽！', (455, 912, 115, 32): '消耗1',
                      (331, 829, 20, 34): '1', (366, 829, 20, 34): '1', (422, 829, 24, 34): '0',
                      (458, 829, 24, 34): '1'}
            return labels.get(roi, '')
        return ''

    def test_legend_daily_hub_finished_and_available(self):
        from datetime import datetime

        from PIL import Image

        def load(name):
            path = Path('.runtime/tmp/dumps') / name
            if not path.is_file():
                self.skipTest(f'缺少本地离线帧 {path.name}')
            with Image.open(path) as image:
                return np.asarray(image.convert('RGB'))[:, :, ::-1].copy()

        done = load('20270101_032528_132212_home_failed/001020.png')
        ready = load('20270101_032306_786111_home_failed/000800.png')
        with patch('maaura.tasks.legend_race.runner.now_local', return_value=datetime(2027, 1, 1, 12)):
            self.assertEqual(self.replay(LegendRacePlugin(), [done]), Status.SKIPPED)
        self.assertEqual(self.result.next_run, datetime(2027, 1, 2, 5))
        self.assertEqual(self.taps, [])
        self.engine.ocr_roi.assert_not_called()
        self.engine.ocr_roi_text.assert_not_called()
        self.assertEqual(self.scans, [])
        route = [ready, legend.LEGEND_LIST, legend.LEGEND_ENTRY]
        self.assertEqual(self.replay(LegendRacePlugin(), route, dry=True), Status.SKIPPED)
        self.assertEqual(self.taps, [(508, 1001), (110, 515)])
        self.assertIn('dry_run', self.result.reason)

    def test_legend_hubs_use_ui_loop(self):
        route = [COMMON_HOME, legend.LEGEND_RACE_HUB, legend.DAILY_CARD, legend.LEGEND_CHALLENGE_HUB,
                 legend.LEGEND_LIST, legend.LEGEND_ENTRY]
        self.assertEqual(self.replay(LegendRacePlugin(), route, dry=True), Status.SKIPPED)
        self.assertEqual([call.args[0][1] for call in self.loop.call_args_list[1:]],
                         [legend.LEGEND_RACE_HUB, legend.LEGEND_CHALLENGE_HUB, legend.LEGEND_LIST])
        self.assertEqual(self.taps, [(545, 1215), (201, 1083), (505, 1003), (110, 515)])
        self.assertFalse(self.scans)

    def test_legend_colors(self):
        matcher = TemplateMatcher()
        for spec in (legend.LEGEND_SELECT, legend.LEGEND_RESULT, legend.DATE_CHANGED, legend.DAILY_CARD):
            a = spec.anchors[-1]
            self.assertEqual(a.offset, (6, 6))
            x, y = a.roi[:2]
            with Image.open(matcher.templates_root / a.template) as image:
                bgr = np.asarray(image.convert('RGB'))[:, :, ::-1]
                gray = np.asarray(image.convert('L'))[:, :, None]
            h, w = bgr.shape[:2]
            for sample, accepted in ((bgr, True), (gray // 2, False), (bgr // 2, False)):
                self.frame[y:y+h, x-5:x-5+w] = sample
                score, _ = matcher.match_anchor(to_gray_f32(self.frame), a, frame_bgr=self.frame)
                self.assertEqual(score >= a.threshold, accepted, a.template)

    def test_legend_popup_and_sample(self):
        route = [legend.LEGEND_LIST, legend.LEGEND_ENTRY]
        self.assertEqual(self.replay(LegendRacePlugin(), [None]*3 + route, dry=True), Status.SKIPPED)
        self.assertEqual(self.scans, [3])
        self.assertEqual(self.taps, [(360, 825), (110, 515)])
        self.assertEqual(len(list((self.root/'tmp'/'fallback_hits').glob('*.png'))), 1)
        self.assertTrue(any('sample=' in log for log in self.logs))
        self.assertEqual(self.replay(LegendRacePlugin(), route, dry=True), Status.SKIPPED)
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_ticket_confirmation_and_paid_race_never_dismiss(self):
        self.frame[830:854, 186:222] = self.frame[912:944, 396:438] = (80, 80, 195)
        for prefix, taps in [(['pre'], [(360, 1173)]), (['pre', 'item'], [(360, 1173), (513, 910)]),
                             ([legend.LEGEND_LIST, legend.LEGEND_ENTRY], [(110, 515), (360, 1040)])]:
            with self.subTest(prefix=prefix):
                self.assertEqual(self.replay(LegendRacePlugin(), prefix+[None]*40, step=10), Status.NEEDS_REVIEW)
                self.assertEqual(self.taps, taps)
                self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_legend_reward_recovery_is_not_retryable(self):
        prefix = [legend.LEGEND_LIST, legend.LEGEND_ENTRY, legend.LEGEND_RESULT]
        self.assertEqual(self.replay(LegendRacePlugin(), prefix+[None]*3+[COMMON_HOME]), Status.SUCCESS)
        self.assertEqual(self.taps[-2:], [(361, 1182), (360, 825)])
        self.assertEqual(self.replay(LegendRacePlugin(), prefix+[None]*12, '連線錯誤'), Status.NEEDS_REVIEW)
        self.assertEqual(self.taps[-1], (361, 1182))

    def test_delete_area_even_if_misread_as_close(self):
        for x, y in ((534, 459), (601, 490), (669, 521)):
            self.assertEqual(self.replay(LegendRacePlugin(), [None]*3+[legend.LEGEND_LIST, legend.LEGEND_ENTRY],
                                         dry=True, button=(x-40, y-20, 80, 40)), Status.SKIPPED)
            self.assertEqual(self.scans, [3])
            self.assertEqual(self.taps, [(110, 515)])

    def test_redlines_no_taps(self):
        for word in ('刪除資料', '購買'):
            with self.subTest(word=word):
                self.assertEqual(self.replay(LegendRacePlugin(), [None]*15, word), Status.RECOVERABLE)
                self.assertEqual(self.now, 15)
                self.assertFalse(self.taps)
        for plugin, word in ((LegendRacePlugin(), '寶石'), (StoryPlugin(), '轉蛋')):
            with self.subTest(plugin=plugin.id, word=word):
                self.assertEqual(self.replay(plugin, [None]*15, word), Status.RECOVERABLE)
                self.assertEqual(self.now, 15)
                self.assertFalse(self.taps)
        for plugin, words in [(LegendRacePlugin(), ('消耗寶石', '使用寶石', '恢復藥', '恢復藥水')),
                              (StoryPlugin(), ('消耗寶石', '抽轉蛋', '恢復藥水'))]:
            for word in words:
                with self.subTest(plugin=plugin.id, word=word):
                    self.assertEqual(self.replay(plugin, [None]*3, word), Status.BLOCKED_REDLINE)
                    self.assertFalse(self.taps)

    def test_story_business_words_never_dismiss(self):
        for word in ('付費解鎖', '解放道具', '使用鑰匙', '消耗', '購買', '已解鎖', '解锁条件'):
            with self.subTest(word=word):
                self.assertEqual(self.replay(StoryPlugin(), [None]*15, word), Status.RECOVERABLE)
                self.assertEqual(self.now, 15)
                self.assertFalse(self.taps)

    def test_story_navigation_and_reward(self):
        route = [story.EPISODES_LIST, story.PLAY_DIALOG, 'player', 'menu']
        finish = ['reward', story.EPISODES_LIST]
        self.assertEqual(self.replay(StoryPlugin(), [None]*3+route+[None]*3+finish), Status.SUCCESS)
        self.assertEqual(self.scans, [3, 10])
        self.assertEqual(self.taps.count((360, 825)), 2)
        self.assertEqual(self.taps[-1], (360, 832))
        self.assertEqual(self.replay(StoryPlugin(), route+finish), Status.SUCCESS)
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_timeout_and_retry_only_once(self):
        for plugin, source, point in [(LegendRacePlugin(), COMMON_HOME, (545, 1215)),
                                      (StoryPlugin(), story.STORY_CATEGORIES, (212, 923))]:
            with self.subTest(plugin=plugin.id):
                self.assertEqual(self.replay(plugin, [source]*20), Status.RECOVERABLE)
                self.assertEqual(self.taps, [point, point])
                self.engine.dump_failure_frames.assert_called_once()
                self.engine.fullscreen_ocr_fallback.assert_not_called()
                self.assertEqual(self.replay(plugin, [None]*20, button=(320, 100, 100, 50)), Status.RECOVERABLE)
                self.assertFalse(self.taps)
                self.engine.dump_failure_frames.assert_called_once()

    def test_double_gate_and_service(self):
        for plugin in (LegendRacePlugin(), StoryPlugin()):
            for text, expected in [('伺服器維護', Status.MAINTENANCE), ('新版本前往商店', Status.APP_UPDATE_REQUIRED),
                                   ('連線錯誤', Status.RECOVERABLE)]:
                with self.subTest(plugin=plugin.id, text=text):
                    self.assertEqual(self.replay(plugin, [None]*4, text, step=.5), expected)
                    self.assertEqual(self.scans, [2])
                    self.assertFalse(self.taps)
