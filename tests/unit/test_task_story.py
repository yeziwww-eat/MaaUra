import unittest
from unittest.mock import Mock, patch

import numpy as np

from maaura.core.clock import next_game_day_reset, now_local
from maaura.runtime.context import TaskContext
from maaura.runtime.race_selector import SelectionOutcome, SelectorStatus
from maaura.tasks._base import TaskPlugin
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.story import StoryPlugin
from maaura.tasks.story import screens as s
from maaura.vision.common_screens import COMMON_GACHA, COMMON_RACE_SKIP, COMMON_REDLINE_SPECS
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem

LIST = (s.EPISODES_LIST, 'NEW')
PLAY = (s.PLAY_DIALOG, '故事播放確認 無語音 取消')
PLAYER = (None, '拍攝 AUTO')
MENU = (None, '履歷 跳過')
REWARD = (None, '領取完畢 獲得 寶石×50 關閉')
REGIONS = {(520, 1215, 80, 45): ('拍摄',), (450, 1227, 47, 20): ('拍攝',), (515, 1195, 95, 48): ('AUTO',),
           (620, 1125, 65, 32): ('履歷',), (620, 830, 65, 30): ('跳過', '跳調', '跳通'),
           (245, 385, 235, 65): ('領取完畢', '確認播放'), (310, 805, 100, 55): ('關閉',),
           (140, 800, 170, 65): ('取消',), (425, 665, 105, 50): ('無語音',)}


class StoryTests(unittest.TestCase):
    def test_dim_controls(self):
        matcher = TemplateMatcher()
        rng = np.random.default_rng(2)
        for spec, index in ((s.PLAY_DIALOG, -1), (s.CONNECTION_LOST, -1), (s.EPISODES_LIST, 1)):
            frame = np.zeros((1280, 720, 3), np.uint8)
            for anchor in spec.anchors:
                x, y, w, h = anchor.roi
                tile = rng.integers(90, 255, (h, w, 3), dtype=np.uint8)
                matcher.register_template_array(anchor.template, tile)
                frame[y:y+h, x:x+w] = tile
            self.assertGreater(matcher.match_screen(frame, spec).score, .99)
            x, y, w, h = spec.anchors[index].roi
            frame[y:y+h, x:x+w] //= 2
            self.assertIsNone(matcher.match_screen(frame, spec))

    def setUp(self):
        self.plugin = StoryPlugin()
        self.cfg = self.plugin.default_settings()
        self.engine = Mock(perf=PerfCounter())
        self.taps = []
        self.engine.tap.side_effect = lambda x, y, **kw: self.taps.append((x, y))

    def replay(self, *frames, allow_unverified=False):
        queue = iter(frames)
        def capture(*, tag):
            self.page, self.text = next(queue)
            self.engine.perf.captures += 1
            frame = np.full((1280, 720, 3), 150 if '灰' in self.text else 255, np.uint8)
            if self.page == s.EPISODES_LIST and isinstance(self.text, dict):
                frame[414:543, 32:688] = 161
                frame[407:415, 26:76] = frame[554:562, 30:80] = (0, 220, 255)
            if '拍摄' in self.text:
                frame[1208:1241:15, 622:682] = (30, 75, 140)
            return frame.transpose(1, 0, 2) if self.text == '横屏' else frame

        def match(frame, candidates, *, redline_specs):
            self.assertEqual(frame.shape, (1280, 720, 3))
            self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
            return self.page if self.page in (*redline_specs, *candidates) else None

        def read(frame, roi, *, only_rec):
            self.engine.perf.count_ocr(False)
            if isinstance(self.text, dict):
                if (roi, only_rec) in self.text:
                    hits = self.text[roi, only_rec]
                    return hits if isinstance(hits, tuple) else (hits,)
                return (OcrItem(self.text[roi], .99, roi),) if roi in self.text else ()
            if only_rec:
                score = .64 if '低' in self.text else .65
                return tuple(OcrItem(t, score if t.startswith('跳') else .99, roi)
                             for t in self.text.split() if t in REGIONS[roi])
            boxes = {'取消': (145, 819), '無語音': (440, 675), '關閉': (310, 820)}
            boxes.update({'第二話': (250, 430), '鎖定': (400, 455)})
            x, y, w, h = roi
            return tuple(OcrItem(t, .99, (a, b, 60, 30)) for t in self.text.split()
                         for a, b in [boxes.get(t, (120, 400))] if x <= a < x+w and y <= b < y+h)

        self.engine.capture.side_effect = capture
        self.engine.match.side_effect = match
        self.engine.ocr_roi.side_effect = read
        ctx = TaskContext('story', self.cfg, self.engine, Navigator(self.engine), None, allow_unverified=allow_unverified)
        with patch('maaura.tasks.story.runner.sleep'):
            return self.plugin.run(ctx)

    def test_landscape(self):
        self.cfg.update(enabled=True, dry_run=False)
        frames = ((None, '拍摄'), MENU, (None, '横屏'), REWARD, (s.EPISODES_LIST, '已讀'))
        self.assertEqual(self.replay(*frames).status, Status.SUCCESS)
        with patch('maaura.tasks.story.runner.monotonic', side_effect=[0, 0, 10, 24, 25]):
            self.assertEqual(self.replay(*[(None, '横屏')] * 2).status, Status.RECOVERABLE)

    def test_cutscene_skip_after_first_skip(self):
        self.cfg.update(enabled=True, dry_run=False, mute_voice=False)
        menu = (None, {((585, 740, 130, 430), False): OcrItem('跳過', .8, (620, 950, 60, 30))})
        result = self.replay(LIST, PLAY, PLAYER, MENU, (None, '拍摄'), menu, REWARD, LIST)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps[-4:], [(651, 823), (652, 1224), (650, 965), (360, 832)])

    def test_resume_from_cutscene_player(self):
        self.cfg.update(enabled=True, dry_run=False)
        result = self.replay((None, '拍摄'), MENU, REWARD, (s.EPISODES_LIST, '已讀'))
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps, [(652, 1224), (651, 823), (360, 832)])

    def test_dry_run(self):
        self.cfg.update(enabled=True, dry_run=True)
        result = self.replay((s.STORY_CATEGORIES, ''), (s.MAIN_PARTS, ''), (s.MAIN_CHAPTERS, ''), LIST, PLAY)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(result.reason, 'dry_run 拦截：已核验免费未读话数，开播前停手')
        self.assertEqual(self.taps, [(212, 923), (109, 563), (561, 461), (360, 436), (175, 834)])

    @patch('maaura.tasks.story.runner.monotonic', side_effect=[0, 0, 0, 10, 18])
    def test_title_and_slow_play(self, timer):
        self.cfg.update(enabled=True, dry_run=True)
        result = self.replay((s.EPISODES_LIST, 'NEW 第二話'), (None, ''), PLAY)
        self.assertIn('dry_run', result.reason)
        self.assertEqual(self.taps, [(280, 445), (175, 834)])

    def test_all_shared_limit(self):
        self.cfg.update(category='all', enabled=True, max_episodes=2, mute_voice=False)
        result = self.replay(LIST, PLAY, PLAYER, MENU, REWARD, (s.EPISODES_LIST, '已讀'),
                             (s.MAIN_CHAPTERS, ''), (s.MAIN_PARTS, ''), (s.STORY_CATEGORIES, ''),
                             (s.CHARACTER_LIST, 'NEW'), PLAY, PLAYER, MENU, REWARD, (s.CHARACTER_LIST, 'NEW'))
        self.assertEqual((result.status, result.reason), (Status.SUCCESS, '已领取 2 话'))
        self.assertEqual(self.engine.press_key.call_count, 3)
        self.assertEqual(self.taps.count((508, 923)), 1)
        self.assertEqual(self.taps.count((518, 834)), 2)
        self.assertEqual(self.cfg['category'], 'all')

    def test_character(self):
        self.cfg.update(category='character', dry_run=True)
        self.engine.ocr_roi_text.return_value = '賽馬娘故事'
        result = self.replay((s.STORY_CATEGORIES, ''), (None, 'NEW'), (s.CHARACTER_LIST, 'NEW'), PLAY)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps, [(508, 923), (360, 436), (360, 436), (175, 834)])

    def test_unread_badge_without_new_text(self):
        self.cfg.update(enabled=True, dry_run=False, mute_voice=False)
        rows = tuple(OcrItem(f'第{n}話', .99, (262, y, 66, 30)) for n, y in ((8, 427), (7, 574), (6, 719)))
        listing = (s.EPISODES_LIST, {((12, 90, 696, 946), False): rows})
        result = self.replay(listing, PLAY, PLAYER, MENU, REWARD, listing, allow_unverified=True)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps, [(360, 589), (518, 834), (646, 1224), (651, 823), (360, 832)])

    def test_invalid_new_does_not_hide_badge(self):
        self.cfg.update(dry_run=True)
        rows = (OcrItem('NEW', .99, (35, 427, 60, 30)), OcrItem('第7話', .99, (262, 574, 66, 30)))
        listing = (s.EPISODES_LIST, {((12, 90, 696, 946), False): rows})
        result = self.replay((s.EPISODES_LIST, ''), listing, PLAY)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps, [(360, 589), (175, 834)])

    def test_locked_or_read(self):
        self.cfg['dry_run'] = True
        for text in ('鎖定', '已讀', '灰 NEW', 'NEW 第二話 鎖定'):
            result = self.replay((s.EPISODES_LIST, text))
            self.assertEqual(result.status, Status.SKIPPED)
            self.assertEqual(result.next_run, next_game_day_reset(now_local()))
        self.assertFalse(self.taps)

    def test_once(self):
        self.cfg.update(enabled=True, dry_run=False, max_episodes=1)
        with patch.object(StoryPlugin, 'verified', False):
            self.assertEqual(self.replay(allow_unverified=False).status, Status.SKIPPED)
        self.engine.capture.assert_not_called()
        result = self.replay(LIST, PLAY, PLAY, PLAY, (None, ''), PLAYER, MENU, REWARD,
                             (None, '確認播放 取消 播放'), LIST, allow_unverified=False)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps.count((518, 834)), 1)
        titles = [c for c in self.engine.ocr_roi.call_args_list if c.args[1] == (245, 385, 235, 65)]
        self.assertEqual(len(titles), 4)
        self.assertEqual(self.taps, [(360, 436), (477, 690), (518, 834), (646, 1224), (651, 823), (360, 832), (225, 832)])
        self.engine.tap.assert_any_call(646, 1224, asserted_screen='story.playing', allow_danger_band=True)
        self.assertEqual((result.spent_tp, result.perf.fullscreen_ocr_calls), (0, 0))
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.assertIs(self.plugin.verified, True)

    def test_stale_new_after_reward(self):
        self.cfg.update(enabled=False, dry_run=False, mute_voice=False)
        self.assertEqual(self.replay(allow_unverified=True).status, Status.SKIPPED)
        self.cfg.update(enabled=True)
        result = self.replay(LIST, PLAY, PLAYER, MENU, REWARD, LIST, allow_unverified=True)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps, [(360, 436), (518, 834), (646, 1224), (651, 823), (360, 832)])

    def test_incomplete_anchors_never_tap(self):
        self.cfg.update(enabled=True, dry_run=False, mute_voice=False)
        for prefix, invalid in [((), ('拍攝', 'AUTO')), ((PLAYER,), ('履歷', '跳過', '履歷 跳過 低')),
                                ((PLAYER, MENU), ('領取完畢', '獲得 寶石×50 關閉')),
                                ((PLAYER, MENU, REWARD), ('確認播放 播放', '取消'))]:
            self.taps.clear()
            result = self.replay(LIST, PLAY, *prefix, *((None, t) for t in invalid), (COMMON_GACHA, ''),
                                 allow_unverified=True)
            self.assertEqual(result.status, Status.BLOCKED_REDLINE)
            self.assertEqual(len(self.taps), 2 + len(prefix))

    def test_block(self):
        for manual in (True, False):
            self.cfg.update(enabled=manual, dry_run=not manual)
            for text in ('消耗寶石', '購買寶石', '解鎖故事解放道具'):
                result = self.replay(LIST, (s.PLAY_DIALOG, '故事播放確認 取消 '+text), allow_unverified=manual)
                self.assertEqual(result.status, Status.BLOCKED_REDLINE)
        self.assertEqual(self.replay((COMMON_GACHA, '')).status, Status.BLOCKED_REDLINE)
        self.assertEqual(self.replay((s.CONNECTION_LOST, '')).status, Status.RECOVERABLE)
        self.engine.dump_failure_frames.assert_called_once()
        self.assertEqual(self.taps, [(360, 436)]*6)

    def test_start_timeout(self):
        self.cfg['dry_run'] = True
        with patch('maaura.tasks.story.runner.monotonic', side_effect=[0, 0, 16]):
            result = self.replay((None, ''))
        self.assertEqual((result.status, result.reason), (Status.RECOVERABLE, '等待剧情 start 超时'))
        self.assertFalse(self.taps)

    @patch('maaura.tasks.story.runner.select_best_runner')
    def test_ex(self, select):
        detail = {s.EX_TITLE: '競賽詳情', s.EX_NAME: 'EX 練習賽', s.EX_TRACK: '草地 一哩',
                  s.EX_REQUIREMENT: '第2話開放條件：第1名', s.EX_ENTRY: '參賽'}
        choose = (None, {s.EX_SELECT: '選擇參賽賽馬娘', s.EX_DECIDE: '決定'})
        finish = {s.EX_TITLE: '競賽結果', s.EX_RESULT: '第2名', s.EX_CLOSE: '結束'}
        self.assertEqual(self.replay(LIST, (None, detail)).status, Status.SKIPPED)
        select.assert_not_called()
        detail[(45, 400, 399, 48)] = '京都草地3200m（長距離）順·外'
        self.cfg.update(enabled=True, dry_run=False, mute_voice=False)
        select.return_value = SelectionOutcome(SelectorStatus.NO_QUALIFIED_RUNNER, None)
        r = self.replay(LIST, (None, detail), choose, allow_unverified=True)
        self.assertEqual((r.status, r.payload['alert']['level']), (Status.NEEDS_REVIEW, 'error'))
        self.assertEqual(select.call_args.kwargs['condition'].distance, '長距離')
        select.return_value = SelectionOutcome(SelectorStatus.SELECTED, None)
        for threshold, rank in [('第1名', 1), ('前3名', 3), ('第3名以內', 3)]:
            detail[s.EX_REQUIREMENT] = '第2話開放條件：'+threshold
            r = self.replay(LIST, (None, detail), choose, choose, (None, {**finish, s.EX_RESULT: '第4名'}),
                            allow_unverified=True)
            self.assertEqual((r.status, r.payload['alert']['level']), (Status.NEEDS_REVIEW, 'error'))
            self.assertEqual((r.payload['required_rank'], r.payload['actual_rank']), (rank, 4))
        r = self.replay(LIST, (None, detail), choose, choose, (None, {s.EX_VIEW: '觀看結果'}), (None, finish),
                        (s.EPISODES_LIST, 'NEW 第二話'), PLAY, PLAYER, MENU, REWARD, LIST, allow_unverified=True)
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertIn((518, 834), self.taps)
        self.assertEqual(select.call_args.kwargs['asserted_screen'], 'story.ex_select')
        lineup = (None, {s.EX_LINEUP: '練習賽', s.EX_NEXT: '繼續'})
        paddock = (None, {s.EX_PADDOCK: '練習賽', s.EX_FORWARD: '前往競賽'})
        start = (None, {s.EX_LINEUP: '練習賽', s.EX_NEXT: '參賽！'})
        self.taps.clear()
        win = (None, {s.EX_WIN: '恭喜獲得勝利！', s.EX_RANK: '第1', s.EX_WIN_NEXT: '繼續'})
        r = self.replay(LIST, (None, detail), choose, choose, lineup, lineup, paddock, start,
                        win, REWARD, (s.EPISODES_LIST, 'NEW 第二話'), PLAY, PLAYER, MENU,
                        REWARD, LIST, allow_unverified=True)
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertEqual(self.taps[3:6], [(363, 1174), (359, 1173), (363, 1174)])
        self.assertEqual(r.payload['actual_rank'], 1)

    @patch('maaura.tasks.story.runner.select_best_runner')
    def test_main_story_gii_race_and_skip(self, select):
        self.cfg.update(enabled=True, dry_run=False, mute_voice=False)
        select.return_value = SelectionOutcome(SelectorStatus.SELECTED, None)
        detail = {s.EX_TITLE: '競賽詳情', s.EX_NAME: 'GII 阪神大賞典',
                  s.EX_TRACK: '阪神草地3000m（長距離）順·内', s.EX_REQUIREMENT: '第6話開放條件：第1名',
                  (s.EX_ENTRY, False): OcrItem('參赛', .57, s.EX_ENTRY),
                  (s.EX_ENTRY_TEXT, True): OcrItem('參賽', .994, s.EX_ENTRY_TEXT)}
        choose = (None, {s.EX_SELECT: '選擇參賽賽馬娘', s.EX_DECIDE: '決定'})
        lineup = (None, {s.EX_LINEUP: '阪神大賞典', s.EX_NEXT: '繼續'})
        paddock = (None, {s.EX_PADDOCK: '阪神大賞典', s.EX_FORWARD: '前往競賽'})
        start = (None, {s.EX_LINEUP: '阪神大賞典', s.EX_NEXT: '參賽！'})
        win = (None, {s.EX_WIN: '恭喜獲勝！', s.EX_RANK: '第1名', s.EX_WIN_NEXT: '繼續'})
        skip_frames = []
        def tap(x, y, **kw):
            self.taps.append((x, y))
            if (x, y) == (561, 1223):
                skip_frames.append((self.text, kw))
        self.engine.tap.side_effect = tap
        with patch('maaura.tasks.story.runner.monotonic', return_value=1):
            r = self.replay(LIST, (None, detail), choose, choose, lineup, paddock, start,
                            (COMMON_RACE_SKIP, '灰'), (COMMON_RACE_SKIP, '亮'), (COMMON_RACE_SKIP, '残帧'),
                            win, REWARD, (s.EPISODES_LIST, 'NEW 第六話'), PLAY, PLAYER, MENU, REWARD, LIST,
                            allow_unverified=True)
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertEqual(select.call_args.kwargs['condition'].distance, '長距離')
        self.assertEqual(self.taps[1], (520, 1180))
        self.assertEqual(skip_frames, [('亮', dict(asserted_screen='common.race_skip', allow_danger_band=True))])
        self.assertEqual((r.payload['required_rank'], r.payload['actual_rank']), (1, 1))
        self.assertIn((518, 834), self.taps)

    @patch('maaura.tasks.story.runner.monotonic', return_value=0)
    def test_slow_selection_refreshes_decide_budget(self, clock):
        self.cfg.update(enabled=True, dry_run=False)
        detail = {s.EX_TITLE: '競賽詳情', s.EX_NAME: 'EX 練習賽', s.EX_TRACK: '京都草地3200m（長距離）順·外',
                  s.EX_REQUIREMENT: '第2話開放條件：第1名', s.EX_ENTRY: '參賽'}
        choose = (None, {(18, 12, 152, 30): '選擇參賽賽馬娘', s.EX_DECIDE: '決定'})
        finish = (None, {s.EX_TITLE: '競賽結果', s.EX_RESULT: '第2名', s.EX_CLOSE: '結束'})

        def select(*args, **kwargs):
            clock.return_value += 18
            return SelectionOutcome(SelectorStatus.SELECTED, None)

        with patch('maaura.tasks.story.runner.select_best_runner', select):
            wrong = (None, {s.EX_LINEUP: '公告', s.EX_NEXT: '繼續'})
            unreadable = (None, {s.EX_TITLE: '競賽結果', s.EX_CLOSE: '結束'})
            result = self.replay(LIST, (None, {s.EX_TITLE: '競賽詳情'}), (None, detail), choose, choose,
                                 wrong, unreadable, finish, allow_unverified=True)
        self.assertNotIn((363, 1174), self.taps)
        self.assertEqual(self.taps.count((360, 1076)), 1)
        self.engine.capture.assert_called_with(tag='ex_result')
        self.assertEqual(result.payload['actual_rank'], 2)

    def test_main_story_entry_requires_unlock_and_no_spend(self):
        self.cfg.update(enabled=True, dry_run=False)
        detail = {s.EX_TITLE: '競賽詳情', s.EX_NAME: '阪神大賞典', s.EX_TRACK: '草地長距離',
                  s.EX_REQUIREMENT: '第6話開放條件：第1名', s.EX_ENTRY: '參賽'}
        for change, status in [({s.EX_REQUIREMENT: '第1名'}, Status.RECOVERABLE),
                               ({s.EX_NAME: '消耗寶石購買'}, Status.BLOCKED_REDLINE),
                               ({s.EX_ENTRY: '', (s.EX_ENTRY_TEXT, True): OcrItem('參賽', .89, s.EX_ENTRY_TEXT)},
                                 Status.RECOVERABLE)]:
            with self.subTest(change=change), patch('maaura.tasks.story.runner.monotonic', side_effect=[0, 0, 0, 0, 26]):
                self.taps.clear()
                result = self.replay(LIST, (None, {**detail, **change}), allow_unverified=True)
                self.assertEqual(result.status, status)
                self.assertEqual(self.taps, [(360, 436)])

    def test_schema(self):
        self.assertIsInstance(self.plugin, TaskPlugin)
        fields = {f['key']: f for f in self.plugin.settings_schema()}
        self.assertEqual(fields.keys(), self.cfg.keys())
        self.assertEqual([f['type'] for f in fields.values()], ['bool', 'bool', 'select', 'int', 'bool'])
        self.assertEqual([o['value'] for o in fields['category']['options']], ['main', 'character', 'all'])
        self.assertEqual((fields['max_episodes']['min'], fields['max_episodes']['max']), (1, 10))
        self.assertEqual(self.cfg, dict(enabled=False, dry_run=False, category='main', max_episodes=3, mute_voice=True))
        self.assertEqual(self.plugin.validate_settings(self.cfg), self.cfg)
        for k, v in [('enabled', 1), ('dry_run', 'false'), ('mute_voice', None), ('category', 'bad'),
                     ('max_episodes', True), ('max_episodes', 0), ('max_episodes', 11), ('extra', 1)]:
            with self.assertRaisesRegex(ValueError, k):
                self.plugin.validate_settings({**self.cfg, k: v})
