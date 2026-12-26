import unittest
from unittest.mock import Mock, patch

import numpy as np

from maauma.core.clock import next_game_day_reset, now_local
from maauma.runtime.context import TaskContext
from maauma.tasks._base import TaskPlugin, TaskStatus as Status
from maauma.tasks.story import StoryPlugin, screens as s
from maauma.vision.common_screens import COMMON_GACHA, COMMON_REDLINE_SPECS
from maauma.vision.engine import PerfCounter
from maauma.vision.navigator import Navigator
from maauma.vision.ocr import OcrItem

LIST = (s.EPISODES_LIST, 'NEW')
PLAY = (s.PLAY_DIALOG, '故事播放確認 無語音 取消')


class StoryTests(unittest.TestCase):
    def setUp(self):
        self.plugin = StoryPlugin()
        self.cfg = self.plugin.default_settings()
        self.engine = Mock(perf=PerfCounter())
        self.taps = []
        self.engine.tap.side_effect = lambda x, y, **kw: self.taps.append((x, y))

    def replay(self, *frames, live=False):
        queue = iter(frames)
        def capture(*, tag):
            self.page, self.text = next(queue)
            self.engine.perf.captures += 1
            return np.full((1280, 720, 3), 150 if '灰' in self.text else 255, np.uint8)

        def match(frame, candidates, *, redline_specs):
            self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
            return self.page if self.page in (*redline_specs, *candidates) else None

        def read(frame, roi, *, only_rec):
            self.engine.perf.count_ocr(False)
            boxes = {'選單': (550, 40), '取消': (145, 819), '無語音': (440, 630), '關閉': (310, 820)}
            x, y, w, h = roi
            return tuple(OcrItem(t, .99, (a, b, 60, 30)) for t in self.text.split()
                         for a, b in [boxes.get(t, (120, 400))] if x <= a < x+w and y <= b < y+h)

        self.engine.capture.side_effect = capture
        self.engine.match.side_effect = match
        self.engine.ocr_roi.side_effect = read
        ctx = TaskContext('story', self.cfg, self.engine, Navigator(self.engine), None)
        with patch.object(StoryPlugin, 'verified', live), patch('maauma.tasks.story.runner.sleep'):
            return self.plugin.run(ctx)

    def test_dry_run(self):
        result = self.replay((s.STORY_CATEGORIES, ''), (s.MAIN_PARTS, ''), (s.MAIN_CHAPTERS, ''), LIST, PLAY)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(result.reason, 'dry_run 拦截：已核验免费未读话数，开播前停手')
        self.assertEqual(self.taps, [(212, 923), (109, 563), (561, 461), (360, 415), (175, 834)])

    def test_character(self):
        self.cfg.update(category='character')
        self.engine.ocr_roi_text.return_value = '賽馬娘故事'
        result = self.replay((s.STORY_CATEGORIES, ''), (None, 'NEW'), (s.CHARACTER_LIST, 'NEW'), PLAY)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps, [(508, 923), (360, 415), (360, 415), (175, 834)])

    def test_locked_or_read(self):
        for text in ('鎖定', '已讀', '灰 NEW'):
            result = self.replay((s.EPISODES_LIST, text))
            self.assertEqual(result.status, Status.SKIPPED)
            self.assertEqual(result.next_run, next_game_day_reset(now_local()))
        self.assertFalse(self.taps)

    def test_once(self):
        self.cfg.update(enabled=True, dry_run=False, max_episodes=1)
        self.assertEqual(self.replay().status, Status.SKIPPED)
        result = self.replay(LIST, PLAY, PLAY, PLAY, (None, ''), (None, '選單'), (None, '跳過'),
                             (None, '已領取 寶石×50 關閉'), (None, '連續播放 取消'), LIST, live=True)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps.count((518, 834)), 1)
        self.assertEqual(self.taps, [(360, 415), (470, 645), (518, 834), (580, 55), (150, 415), (340, 835), (175, 834)])
        self.assertEqual((result.spent_tp, result.perf.fullscreen_ocr_calls), (0, 0))
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.assertFalse(self.plugin.verified)

    def test_stale_new_after_reward(self):
        self.cfg.update(enabled=False, dry_run=False, mute_voice=False)
        self.assertEqual(self.replay(live=True).status, Status.SKIPPED)
        self.cfg.update(enabled=True)
        result = self.replay(LIST, PLAY, (None, '選單'), (None, '跳過'),
                             (None, '獲得 寶石×50 關閉'), LIST, live=True)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps, [(360, 415), (518, 834), (580, 55), (150, 415), (340, 835)])

    def test_block(self):
        for text in ('消耗寶石', '購買寶石', '解鎖故事解放道具'):
            result = self.replay(LIST, (s.PLAY_DIALOG, '故事播放確認 取消 '+text))
            self.assertEqual(result.status, Status.BLOCKED_REDLINE)
        self.assertEqual(self.replay((COMMON_GACHA, '')).status, Status.BLOCKED_REDLINE)
        self.assertEqual(self.replay((s.CONNECTION_LOST, '')).status, Status.NEEDS_REVIEW)
        self.engine.dump_failure_frames.assert_called_once()
        self.assertEqual(self.taps, [(360, 415)]*3)

    def test_schema(self):
        self.assertIsInstance(self.plugin, TaskPlugin)
        fields = {f['key']: f for f in self.plugin.settings_schema()}
        self.assertEqual(fields.keys(), self.cfg.keys())
        self.assertEqual([f['type'] for f in fields.values()], ['bool', 'bool', 'select', 'int', 'bool'])
        self.assertEqual([o['value'] for o in fields['category']['options']], ['main', 'character'])
        self.assertEqual((fields['max_episodes']['min'], fields['max_episodes']['max']), (1, 10))
        self.assertEqual(self.cfg, dict(enabled=False, dry_run=True, category='main', max_episodes=3, mute_voice=True))
        self.assertEqual(self.plugin.validate_settings(self.cfg), self.cfg)
        for k, v in [('enabled', 1), ('dry_run', 'false'), ('mute_voice', None), ('category', 'bad'),
                     ('max_episodes', True), ('max_episodes', 0), ('max_episodes', 11), ('extra', 1)]:
            with self.assertRaisesRegex(ValueError, k):
                self.plugin.validate_settings({**self.cfg, k: v})
