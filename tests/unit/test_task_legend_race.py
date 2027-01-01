import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from maaura.runtime.context import TaskContext
from maaura.runtime.race_selector import SelectionOutcome, SelectorStatus
from maaura.tasks._base import TaskPlugin, TaskStatus
from maaura.tasks.legend_race import LegendRacePlugin
from maaura.tasks.legend_race import screens as s
from maaura.tasks.legend_race.screens import (
    DAILY_CARD,
    LEGEND_CHALLENGE_HUB,
    LEGEND_ENTRY,
    LEGEND_LIST,
    LEGEND_RACE_HUB,
    LEGEND_RESULT,
    LEGEND_SELECT,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS, COMMON_REFILL_PANEL
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import MatchResult, TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem


class LegendRaceTests(unittest.TestCase):
    def setUp(self):
        self.plugin = LegendRacePlugin()
        self.matcher = TemplateMatcher()
        self.engine = Mock(perf=PerfCounter())
        self.select = self.enterContext(patch('maaura.tasks.legend_race.runner.select_best_runner',
                                             return_value=SelectionOutcome(SelectorStatus.SELECTED, None)))
        self.watch = np.full((1280, 720, 3), 50, np.uint8)
        self.navigation = np.full_like(self.watch, 120)
        self._nav_frame = self.navigation
        self.engine.match.side_effect = self.match
        self.engine.ocr_roi_text.return_value = '剩餘 1/1'
        self.engine.ocr_roi.side_effect = [
            (OcrItem('可挑戰', .99, (100, 300, 120, 30)), OcrItem('NEW', .99, (80, 500, 60, 30)),
             OcrItem('小栗帽', .99, (170, 500, 90, 30))),
            (OcrItem('出賽', .99, (300, 1020, 120, 40)),)]
        self.ctx = TaskContext(self.plugin.id, self.plugin.default_settings(), self.engine,
                               Navigator(self.engine, sleep_fn=lambda _: None), None)

    def match(self, frame, candidates, *, redline_specs):
        if isinstance(frame, np.ndarray) and frame is not self._nav_frame and frame is not self.watch:
            return self.matcher.match_candidates(frame, candidates, redline_specs=redline_specs)
        if frame is self._nav_frame:
            frame = self.current
        self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
        if candidates[0] in (s.HUB_FINISHED, s.SUMMARY_BUTTONS, s.VICTORY, s.TROPHY, s.PAID_LINEUP,
                             s.PADDOCK, s.OPPONENT_BACK, s.SALE, s.WIN_REWARD, s.REWARD):
            return None
        if candidates == (DAILY_CARD,) and frame not in redline_specs:
            self.assertIs(frame, LEGEND_RACE_HUB)
            return self.card
        if frame is self.watch or frame in ('resume', 'watch'):
            return None
        self.assertIn(frame, (*redline_specs, *candidates))
        return MatchResult(frame.screen_id, 1, frame.anchors[0].roi, 1, frame.is_redline)

    def visual(self, *specs):
        frame = self.watch.copy()
        if s.PADDOCK in specs:
            frame[1145:1200, 380:550] = (30, 220, 130)
        if s.PAID_LINEUP in specs:
            frame[1145:1200, 230:490] = (30, 220, 130)
        for spec in specs:
            for anchor in spec.anchors:
                x, y, w, h = anchor.roi
                with Image.open(self.matcher.templates_root / anchor.template) as image:
                    frame[y:y+h, x:x+w] = np.asarray(image.convert('RGB'))[:, :, ::-1]
        return frame

    def play(self, *pages, **settings):
        self.ctx.settings.update(settings)
        queue = enumerate(pages)
        def capture(*, tag):
            step, self.current = next(queue)
            if isinstance(self.current, str) and self.current == 'watch':
                return self.watch
            if tag == 'ui_loop' and not isinstance(self.current, np.ndarray):
                # 续赛复核须保留原帧身份，切到其他页面时则需要可见的像素变化。
                self._nav_frame = self.navigation
                if self.current != 'resume':
                    self._nav_frame = self.navigation.copy()
                    self._nav_frame[0, 0, 0] = step % 120
                return self._nav_frame
            return self.current
        self.engine.capture.side_effect = capture
        with patch('maaura.tasks.legend_race.runner.now_local', return_value=datetime(2026, 12, 26, 12)):
            result = self.plugin.run(self.ctx)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        if result.status in (TaskStatus.SUCCESS, TaskStatus.SKIPPED):
            self.assertEqual(result.next_run, datetime(2026, 12, 27, 5))
        return result

    def resume(self, *pages, dry=False, result='WIN', hub=False):
        self.ctx = replace(self.ctx, allow_unverified=True)
        items = [(OcrItem('繼續', .99, (475, 810, 80, 40)),)]
        if hub:
            items.insert(0, (OcrItem('每日傳奇競賽', .99, (430, 988, 150, 30)),))
        if 'watch' in pages:
            items.append((OcrItem('觀看結果', .99, (300, 1150, 120, 40)),))
        self.engine.ocr_roi.side_effect = [*items, *self.engine.ocr_roi.side_effect]
        tickets = ['剩餘 1/1']*4 + ['WIN'] if pages.count(LEGEND_RESULT) == 2 else ['剩餘 0/1', '0 / 1']
        spent = ['剩餘 0/1']*2 if pages[0:1] == (LEGEND_SELECT,) else []
        self.engine.ocr_roi_text.side_effect = ['繼續競賽', '東京優駿 HARD', *spent, result, *tickets]
        start = (LEGEND_CHALLENGE_HUB, 'resume') if hub else ('resume',)
        r = self.play(*start, *pages, enabled=True, dry_run=dry)
        self.assertEqual(r.payload['resumed_race'], '東京優駿 HARD')
        self.assertEqual(r.status, TaskStatus.SKIPPED if dry else TaskStatus.SUCCESS)
        return r

    def test_resume_dry(self):
        self.assertEqual(self.resume(dry=True).reason, 'dry_run 拦截：检测到传奇竞赛中断存档，续赛前停手')
        self.engine.tap.assert_not_called()

    def test_resume_no_ticket(self):
        r = self.resume('watch', LEGEND_RESULT, LEGEND_LIST, hub=True)
        self.assertEqual(r.reason, '已接管完成传奇竞赛中断存档')
        calls = self.engine.tap.call_args_list
        self.assertEqual([c.args for c in calls], [(505, 1003), (518, 834), (360, 1170), (361, 1182)])
        self.assertEqual(calls[1].kwargs['asserted_screen'], 'legend_race.resume')

    def test_resume_recheck_rejected(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        for title in ('繼續競賽', '取消繼續競賽'):
            with self.subTest(title=title), patch('maaura.tasks.legend_race.runner.time.sleep'):
                self.engine.ocr_roi_text.return_value = title
                reads = [(OcrItem('繼續', s, (475, 810, 80, 40)),) for s in (.8688, .899)]
                self.engine.ocr_roi.side_effect = [*reads, ()] if title == '繼續競賽' else [()]
                result = self.play('resume', COMMON_REFILL_PANEL, enabled=True, dry_run=False)
                self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
                self.engine.tap.assert_not_called()

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_resume_recheck_direct_paddock(self, sleep):
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.watch[1145:1200, 380:550] = (50, 214, 154)
        title = '天皇賞（春）HARD'
        roi = (377, 797, 282, 74)
        self.engine.ocr_roi.side_effect = [
            (OcrItem('繼續', .8688, (475, 810, 80, 40)),), (OcrItem('繼續', .9722, roi),),
            (OcrItem(title, .96, (170, 20, 380, 50)),)]
        self.engine.ocr_roi_text.side_effect = ['繼續競賽', title, '0/1', '0/1']
        result = self.play('resume', self.visual(s.PADDOCK), self.visual(s.SUMMARY_BUTTONS, s.VICTORY),
                           self.visual(s.WIN_REWARD), LEGEND_CHALLENGE_HUB, enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertTrue(result.payload['resumed_win'])
        self.assertNotIn('item_confirmed', result.payload)
        self.assertEqual([(c.args, c.kwargs) for c in self.engine.ocr_roi.call_args_list[:2]],
                         [((self.navigation, roi), {'only_rec': mode}) for mode in (False, True)])
        self.assertEqual([c.args for c in self.engine.tap.call_args_list],
                         [(518, 834), (464, 1174), (515, 1177), (360, 1178)])

    def test_resume_lineup(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.engine.ocr_roi.side_effect = [(OcrItem('繼續', .99, (475, 810, 80, 40)),)]
        title = '東京優駿（日本打比）HARD'
        self.engine.ocr_roi_text.side_effect = ['繼續競賽', '[', title, '', title, '自主訓練賽馬娘',
            '傳奇競賽VS勝利獎券', '剩餘 0/1', '0 / 1']
        with patch('maaura.tasks.legend_race.runner.time.sleep'):
            result = self.play('resume', self.visual(s.PAID_LINEUP), self.visual(s.PAID_LINEUP), 'watch',
                               self.visual(s.TROPHY), self.visual(s.SUMMARY_BUTTONS, s.VICTORY),
                               self.visual(s.WIN_REWARD), self.visual(s.OPPONENT_BACK), LEGEND_LIST,
                               enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.payload['resumed_race'], title)
        self.assertTrue(result.payload['resumed_win'])
        self.assertEqual([c.args for c in self.engine.tap.call_args_list],
                         [(518, 834), (360, 1170), (360, 918), (515, 1177), (360, 1178), (75, 1078)])
        self.assertEqual(self.engine.tap.call_args_list[1].kwargs['asserted_screen'], 'legend_race.resumed_lineup')

    def test_resume_then_daily(self):
        self.resume(LEGEND_RESULT, LEGEND_LIST, LEGEND_ENTRY, LEGEND_SELECT, LEGEND_SELECT, LEGEND_RESULT, LEGEND_LIST)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list],
                         [(518, 834), (361, 1182), (110, 515), (360, 1040), (360, 1080), (361, 1182)])

    def test_resume_loss(self):
        r = self.resume(LEGEND_SELECT, LEGEND_SELECT, LEGEND_RESULT, LEGEND_LIST, result='敗北')
        self.select.assert_called_once()
        self.assertEqual(r.payload['persist_settings']['failed_skip'], '東京優駿 HARD')
        self.assertEqual(r.payload['alert']['level'], 'warning')

    def test_dry_run(self):
        result = self.play(LEGEND_LIST, LEGEND_ENTRY, dry_run=True)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertEqual(result.reason, 'dry_run 拦截：已核验免费传奇券，出赛确认前停手')
        self.assertEqual(self.engine.tap.call_count, 1)
        self.assertEqual(self.engine.ocr_roi_text.call_count, 2)

    @patch('maaura.tasks.legend_race.runner.time')
    def test_challenge_hub(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .15
        self.card = None
        self.engine.ocr_roi.side_effect = [
            (),
            (OcrItem('每日挑戰內容', .99, (120, 1068, 160, 28)),),
            (OcrItem('每日傳奇競賽', .99, (430, 988, 150, 30)),), *self.engine.ocr_roi.side_effect]
        result = self.play(*([LEGEND_RACE_HUB]*17), LEGEND_CHALLENGE_HUB, LEGEND_LIST, LEGEND_ENTRY, dry_run=True)
        self.assertIn('dry_run', result.reason)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list[:2]], [(200, 1082), (505, 1003)])

    @patch('maaura.tasks.legend_race.runner.time')
    def test_mixed_card(self, timer):
        timer.monotonic.side_effect = [0, 0, 2.5, 2.5]
        self.card = None
        self.engine.ocr_roi.side_effect = [(), (OcrItem('每日挑戰内容', .913, (120, 1068, 160, 28)),),
            (OcrItem('每日传奇竞赛', .99, (430, 988, 150, 30)),), *self.engine.ocr_roi.side_effect]
        result = self.play(LEGEND_RACE_HUB, LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB, LEGEND_LIST, LEGEND_ENTRY, dry_run=True)
        self.assertIn('dry_run', result.reason)
        self.assertEqual(self.engine.tap.call_args_list[0].args, (200, 1082))

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_card_slides_in(self, sleep):
        cards = iter([None, None, MatchResult(DAILY_CARD.screen_id, .999, (122, 1064, 250, 32), 1, False)])
        def match(frame, candidates, *, redline_specs):
            if candidates == (DAILY_CARD,):
                self.card = next(cards)
            return self.match(frame, candidates, redline_specs=redline_specs)
        self.engine.match.side_effect = match
        self.engine.ocr_roi.side_effect = [(), (OcrItem('傳奇競賽', .99, (430, 988, 150, 30)),),
                                           *self.engine.ocr_roi.side_effect]
        result = self.play(*([LEGEND_RACE_HUB]*3), LEGEND_CHALLENGE_HUB, LEGEND_LIST, LEGEND_ENTRY, dry_run=True)
        self.assertIn('dry_run', result.reason)
        self.assertEqual([c.args for c in sleep.call_args_list], [(.15,), (.15,)])
        self.assertEqual(self.engine.tap.call_args_list[0].args, (201, 1083))

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_card_transition_redline(self, sleep):
        self.card = None
        self.engine.ocr_roi.side_effect = [()]
        result = self.play(LEGEND_RACE_HUB, COMMON_REFILL_PANEL)
        self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
        self.engine.tap.assert_not_called()

    def test_card_offsets(self):
        matcher = TemplateMatcher()
        anchor = DAILY_CARD.anchors[0]
        self.assertGreaterEqual(anchor.threshold, .90)
        with Image.open(matcher.templates_root / anchor.template) as image:
            template = np.asarray(image.convert('RGB'))[:, :, ::-1]
        h, w = template.shape[:2]
        for y in (1020, 1040, 1064):
            frame = np.zeros((1280, 720, 3), np.uint8)
            frame[y:y+h, 122:122+w] = template
            self.assertEqual(matcher.match_screen(frame, DAILY_CARD).matched_roi, (122, y, w, h))

    def test_card_without_ocr(self):
        self.card = MatchResult(DAILY_CARD.screen_id, .999, (122, 1064, 250, 32), 1, False)
        self.engine.ocr_roi.side_effect = [(), (OcrItem('傳奇競賽', .99, (430, 988, 150, 30)),),
                                           *self.engine.ocr_roi.side_effect]
        result = self.play(LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB, LEGEND_LIST, LEGEND_ENTRY, dry_run=True)
        self.assertIn('dry_run', result.reason)
        self.assertEqual(self.engine.tap.call_args_list[0].args, (201, 1083))

    def test_direct_legend(self):
        self.engine.ocr_roi.side_effect = [
            (OcrItem('每日挑战内容', .99, (120, 1068, 160, 28)), OcrItem('傳奇競賽', .99, (400, 900, 120, 30))),
            *self.engine.ocr_roi.side_effect]
        self.assertIn('dry_run', self.play(LEGEND_RACE_HUB, LEGEND_LIST, LEGEND_ENTRY, dry_run=True).reason)
        self.assertEqual(self.engine.tap.call_args_list[0].args, (460, 915))

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_grid_playback(self, sleep):
        self.ctx = replace(self.ctx, allow_unverified=True)
        cards = tuple(OcrItem('NEW', .99, (x, 837, 64, 33)) for x in (465, 240, 30)) + (
            OcrItem('重砲', .99, (259, 859, 106, 47)), OcrItem('目白麥昆', .99, (495, 857, 120, 40)),
            OcrItem('距離開放還剩', .99, (59, 924, 151, 20)), OcrItem('升序', .99, (600, 950, 60, 15)))
        for failed, title, x, name in [('', '第18名', 135, '日本打比'), ('日本打比', '敗北', 360, '重砲'),
                                       ('日本打比,重砲', '恭喜獲勝！', 585, '目白麥昆'),
                                       ('日本打比,重砲,目白麥昆', '恭喜獲勝！', 135, '日本打比')]:
            self.engine.tap.reset_mock()
            self.engine.ocr_roi.side_effect = [cards, (OcrItem('日本打比', .99, (91, 952, 92, 32)),),
                (OcrItem('參賽！', .99, (300, 1020, 120, 40)),)]
            win = title.startswith('恭喜')
            summary = self.visual(s.SUMMARY_BUTTONS, s.VICTORY) if win else self.visual(s.SUMMARY_BUTTONS)
            if title == '第18名':
                summary = self.visual(s.LOSS_CONTINUE)
                self.engine.ocr_roi.side_effect = [*self.engine.ocr_roi.side_effect, ()]
            self.engine.ocr_roi_text.side_effect = ['其他文字', '1 / 1', '', '1 / 1', '剩餘 1/1',
                '剩餘 1/1', '', '東京優駿HARD', '自主訓練賽馬娘', '傳奇競賽VS勝利獎券' if win else title]
            r = self.play(LEGEND_LIST, LEGEND_ENTRY, LEGEND_SELECT, LEGEND_SELECT, self.visual(s.PAID_LINEUP),
                          *([self.visual(s.TROPHY)] if win else []), summary,
                          self.visual(s.WIN_REWARD if win else s.REWARD), self.visual(s.OPPONENT_BACK),
                          LEGEND_LIST, enabled=True, dry_run=False, failed_skip=failed)
            self.assertEqual(r.status, TaskStatus.SUCCESS)
            self.assertEqual([c.args for c in self.engine.tap.call_args_list], [(x, 892), (360, 1040),
                (360, 1080), (360, 1170), *([(360, 918)] if win else []), (515, 1177), (360, 1178), (75, 1078)])
            if not win:
                self.assertEqual(r.payload['lost_target'], name)
                self.assertEqual(r.payload['persist_settings']['failed_skip'], (failed+','+name).strip(','))
                self.assertEqual(r.payload['alert']['level'], 'warning')
            elif x == 135:
                self.assertEqual(r.payload['persist_settings']['failed_skip'], '')

    @patch('maaura.tasks.legend_race.stages.time')
    def test_grid_poll_timeout(self, timer):
        timer.monotonic.side_effect = [0, .1, 2.26]
        self.engine.ocr_roi.side_effect = [(), ()]
        result = self.play(LEGEND_LIST, LEGEND_LIST)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertIn('未找到明确', result.reason)
        timer.sleep.assert_called_once_with(.25)
        self.engine.tap.assert_not_called()

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_grid_badges_arrive_after_list(self, sleep):
        self.engine.ocr_roi.side_effect = [(), (), (), (
            OcrItem('NEW', .994, (248, 668, 65, 30)), OcrItem('NEW', .991, (30, 670, 56, 26)),
            OcrItem('日本打比', .999, (102, 785, 68, 21)))]
        result = self.play(*([LEGEND_LIST] * 4), LEGEND_SELECT, dry_run=True)
        self.assertEqual([c.args for c in sleep.call_args_list], [(.25,)] * 3)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertIn('dry_run', result.reason)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list], [(135, 725)])

    def test_grid_refresh_rechecks_ticket(self):
        self.engine.ocr_roi.side_effect = [()]
        self.engine.ocr_roi_text.side_effect = ['剩餘 1/1', '剩餘 0/1', '0/1']
        result = self.play(LEGEND_LIST, LEGEND_LIST, enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertIn('免费传奇券不足', result.reason)
        self.engine.tap.assert_not_called()

    def test_grid_ambiguous_new(self):
        self.engine.ocr_roi_text.side_effect = ['', '1/1']
        self.engine.ocr_roi.side_effect = [(OcrItem('NEW', .93, (30, 837, 64, 33)),
                                            OcrItem('NEW', .99, (240, 837, 78, 33)),
                                            OcrItem('重砲', .99, (259, 859, 106, 47))), ()]
        result = self.play(LEGEND_LIST)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertIn('同排多个', result.reason)
        self.engine.tap.assert_not_called()

    def test_ticket_closed(self):
        for text in ('剩餘 0/1', '', '剩餘 1', '剩餘 11/1', '今日剩餘次數 0'):
            self.engine.ocr_roi_text.return_value = text
            self.assertEqual(self.play(LEGEND_LIST).status, TaskStatus.SKIPPED)
        self.engine.tap.assert_not_called()

    def finish(self, target, **settings):
        with patch.object(self.plugin, 'verified', True):
            self.engine.ocr_roi_text.side_effect = ['今日剩餘次數 1']*4 + ['WIN']
            result = self.play(LEGEND_LIST, LEGEND_ENTRY, LEGEND_SELECT, LEGEND_SELECT, LEGEND_RESULT, LEGEND_LIST,
                               enabled=True, dry_run=False, **settings)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list],
                         [target, (360, 1040), (360, 1080), (361, 1182)])
        self.assertTrue(self.engine.tap.call_args.kwargs['allow_danger_band'])
        self.assertEqual(result.perf.steps, 4)

    def opponent(self, *tickets):
        frame = self.visual(s.OPPONENT_TITLE)
        frame[630:741, 42:248] = (90, 90, 230)
        card = 'NEW 日本打比 HARD 主要報酬 EX 東京草地2400m（中距離）逆'
        reads = [text for ticket in tickets for text in (card, ticket)]
        self.engine.ocr_roi_text.side_effect = ['剩餘 1/1', *reads, '剩餘 1/1', '剩餘 1/1', '剩餘 1/1', 'WIN']
        self.ctx = replace(self.ctx, allow_unverified=True)
        return self.play(LEGEND_LIST, *([frame] * len(tickets)), LEGEND_ENTRY, LEGEND_SELECT, LEGEND_SELECT,
                         LEGEND_RESULT, LEGEND_LIST, enabled=True, dry_run=False)

    def modal(self, *, entry='', select=('', ''), extra=(), green=True, score=.99):
        card = self.visual(s.OPPONENT_TITLE)
        card[630:741, 42:248] = (90, 90, 230)
        modal = np.zeros_like(card)
        modal[1145:1218, 375:658] = (20, 210, 140) if green else (230, 230, 230)
        def match(frame, *args, **kwargs):
            return self.match(LEGEND_ENTRY if frame is modal else frame, *args, **kwargs)
        self.engine.match.side_effect = match
        self.engine.ocr_roi_text.side_effect = ['剩餘1/1', '日本打比 HARD 主要報酬 草地2400m',
                                                '1/1', entry, *select, 'WIN']
        self.engine.ocr_roi.side_effect = [next(self.engine.ocr_roi.side_effect),
            (OcrItem('取消', .99, (165, 1165, 72, 33)), OcrItem('参赛！', .75, (471, 1165, 83, 33)), *extra),
            (OcrItem('參賽！', score, (470, 1164, 87, 35)),)]
        self.ctx = replace(self.ctx, allow_unverified=True)
        return self.play(LEGEND_LIST, card, modal, LEGEND_SELECT, LEGEND_SELECT, LEGEND_RESULT, LEGEND_LIST,
                         enabled=True, dry_run=False)

    def test_modal_blank(self):
        self.assertEqual(self.modal().status, TaskStatus.SKIPPED)
        self.select.assert_not_called()
        self.assertEqual([c.args[1] for c in self.engine.ocr_roi_text.call_args_list if c.args[0] is LEGEND_SELECT],
                         [(604, 9, 82, 30)])
        self.assertEqual([c.args for c in self.engine.tap.call_args_list],
                         [(110, 515), (145, 686), (513, 1181)])
        self.assertTrue(self.engine.tap.call_args_list[2].kwargs['allow_danger_band'])

    def test_modal_track_details(self):
        result = self.modal(select=('賽道詳情', '赛道詳情'))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(self.engine.tap.call_args_list[3].args, (360, 1080))

    def test_track_details_without_opponent(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.engine.ocr_roi_text.side_effect = ['剩餘1/1', '', '賽道詳情']
        result = self.play(LEGEND_LIST, LEGEND_SELECT, enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.select.assert_not_called()

    def test_modal_track_details_expired(self):
        result = self.modal(select=('赛道详情', '賽道詳情0/1'))
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 3)

    def test_modal_track_details_unknown(self):
        self.assertEqual(self.modal(select=('賽道詳情未知', '')).status, TaskStatus.SKIPPED)
        self.select.assert_not_called()

    def test_modal_border_noise(self):
        result = self.modal(entry='[', select=('[', ']'))
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.select.assert_not_called()
        self.assertEqual(self.engine.tap.call_args_list[2].args, (513, 1181))

    def test_modal_unknown_entry(self):
        self.assertEqual(self.modal(entry='未知').status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_modal_select_body_not_ticket_proof(self):
        self.assertEqual(self.modal(select=('0/1', '')).status, TaskStatus.SKIPPED)
        self.select.assert_not_called()

    def test_modal_top_spend(self):
        self.assertEqual(self.modal(select=('消耗寶石', '')).status, TaskStatus.BLOCKED_REDLINE)
        self.select.assert_not_called()

    def test_modal_expired(self):
        self.assertEqual(self.modal(entry='0/1').status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_modal_green_required(self):
        self.assertEqual(self.modal(green=False).status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_modal_low_score(self):
        self.assertEqual(self.modal(score=.89).status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_modal_spend(self):
        extra = (OcrItem('消耗寶石', .95, (200, 1160, 100, 30)),)
        self.assertEqual(self.modal(extra=extra).status, TaskStatus.BLOCKED_REDLINE)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_modal_select_recheck(self):
        self.assertEqual(self.modal(select=('1/1', '0/1')).status, TaskStatus.SKIPPED)
        self.select.assert_called_once()
        self.assertEqual(self.engine.tap.call_count, 3)

    def test_modal_select_noise(self):
        self.assertEqual(self.modal(select=('未知', '')).status, TaskStatus.SKIPPED)
        self.select.assert_not_called()

    def test_opponent_hard(self):
        self.assertEqual(self.opponent('1/1').status, TaskStatus.SUCCESS)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list],
                         [(110, 515), (145, 686), (360, 1040), (360, 1080), (361, 1182)])

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_opponent_fade(self, sleep):
        self.assertEqual(self.opponent('111', '1/1').status, TaskStatus.SUCCESS)
        sleep.assert_called_once_with(.15)
        self.assertEqual(self.engine.tap.call_args_list[1].args, (145, 686))
        self.select.assert_called_once()

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_opponent_no_ticket(self, sleep):
        self.assertEqual(self.opponent('0/1').status, TaskStatus.SKIPPED)
        sleep.assert_not_called()
        self.assertEqual([c.args for c in self.engine.tap.call_args_list], [(110, 515)])
        self.select.assert_not_called()

    def pre_anchors(self):
        return [(OcrItem(text, .96, roi),) for text, roi in (
            ('東京優駿(日本打比)HARD', (210, 65, 370, 48)), ('EX', (40, 77, 46, 25)),
            ('返回', (20, 1135, 130, 80)), ('繼續', (310, 1155, 100, 40)))]

    def test_pre_lineup_dry(self):
        self.engine.ocr_roi.side_effect = self.pre_anchors()
        result = self.play('watch', dry_run=True)
        self.assertEqual([c.args[1] for c in self.engine.ocr_roi.call_args_list],
                         [items[0].box for items in self.pre_anchors()])
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertEqual(result.reason, 'dry_run 拦截：检测到传奇竞赛未扣券出赛名单，确认前停手')
        self.engine.tap.assert_not_called()

    def test_pre_lineup_confirm(self):
        for args in (dict(selected=248), dict(selected=380), dict(before='0'), {}):
            with self.subTest(args=args):
                self.engine.tap.reset_mock()
                result = self.item_race(pre=True, **args)
                calls = self.engine.tap.call_args_list
                expected = [(505, 1003), (360, 1173)]
                self.assertEqual(calls[1].kwargs, dict(asserted_screen='legend_race.pre_lineup', allow_danger_band=True))
                if args:
                    self.assertEqual(result.status, TaskStatus.SKIPPED)
                else:
                    self.assertEqual(result.status, TaskStatus.SUCCESS)
                    self.assertEqual(result.payload['outcome'], 'WIN')
                    expected.extend([(513, 910), (360, 918), (515, 1177), (360, 1178), (75, 1078)])
                self.assertEqual([c.args for c in calls], expected)

    def test_paddock_once(self):
        result = self.item_race(pre=True, paddock=True)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.payload['outcome'], 'WIN')
        calls = self.engine.tap.call_args_list
        self.assertEqual([c.args for c in calls], [(505, 1003), (360, 1173), (513, 910),
                         (464, 1174), (355, 1170), (360, 918), (515, 1177), (360, 1178), (200, 834), (360, 1178)])
        self.assertEqual(self.engine.ocr_roi.call_args.args[1], (170, 20, 380, 50))
        self.assertNotIn((80, 1140, 560, 70), [c.args[1] for c in self.engine.ocr_roi.call_args_list])
        self.assertEqual(self.engine.ocr_roi_text.call_args.args[1], (575, 830, 55, 30))
        for call, screen in zip(calls[3:5], ('paddock', 'paid_lineup'), strict=True):
            self.assertEqual(call.kwargs, dict(asserted_screen='legend_race.' + screen, allow_danger_band=True))

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    def test_summary(self, sleep):
        self.ctx = replace(self.ctx, allow_unverified=True)
        summary = self.visual(s.SUMMARY_BUTTONS, s.VICTORY)
        self.assertEqual(self.play(summary, enabled=True, dry_run=True).status, TaskStatus.SKIPPED)
        self.engine.tap.assert_not_called()
        result = self.play(summary, self.visual(s.WIN_REWARD), self.visual(s.SALE), COMMON_HOME,
                           enabled=True, dry_run=False)
        self.engine.ocr_roi.assert_not_called()
        self.engine.ocr_roi_text.assert_not_called()
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list], [(515, 1177), (360, 1178), (200, 834)])

    @patch('maaura.tasks.legend_race.runner.time.perf_counter')
    def test_long_race_275s(self, clock):
        clock.side_effect = lambda: 275 if self.engine.tap.call_count >= 5 else 0
        result = self.item_race(pre=True, paddock=True, title='天皇賞（春）HARD')
        self.assertEqual((result.status, result.payload['outcome']), (TaskStatus.SUCCESS, 'WIN'))

    def test_paddock_spring_title(self):
        result = self.item_race(pre=True, paddock=True, title='天皇賞（春）HARD')
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertIn((170, 20, 380, 50), [c.args[1] for c in self.engine.ocr_roi.call_args_list])
        taps = [c for c in self.engine.tap.call_args_list if c.args == (464, 1174)]
        self.assertEqual(len(taps), 1)
        self.assertEqual(taps[0].kwargs, dict(asserted_screen='legend_race.paddock', allow_danger_band=True))

    def item_race(self, *, selected=None, missing=None, before='1', row='消耗1', pre=False, paddock=False,
                  title=None, skip_frames=(), mismatch=False):
        frame = np.full((1280, 720, 3), 250, np.uint8)
        for x, y in ((186, 830), (396, 912)):
            if missing != x:
                frame[y:y+20, x:x+20] = (80, 80, 195)
        if selected is not None:
            frame[730:770, selected:selected+40] = 0
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.engine.match.side_effect = lambda f, *a, **kw: None if f is frame else self.match(f, *a, **kw)
        prefix = [] if pre else ['1/1']*3
        transition = [title or '東京優駿（日本打比）HARD'] if paddock else []
        tail = ['0/1'] if paddock else []
        self.engine.ocr_roi_text.side_effect = prefix + ['', '選擇道具', '請選擇道具', row,
            '取消', '參賽！', '消耗1', before, '1', '0', '1', *transition, '傳奇競賽VS東海帝皇', *tail]
        start = (LEGEND_LIST, LEGEND_SELECT, LEGEND_SELECT)
        items = [(OcrItem('東海帝皇', .99, (100, 500, 100, 30)),), (OcrItem('繼續', .99, (320, 1150, 80, 40)),)]
        if pre:
            start = (LEGEND_CHALLENGE_HUB,)
            items = [(OcrItem('每日傳奇競賽', .99, (430, 988, 150, 30)),), *self.pre_anchors()]
            if title:
                items[1] = (OcrItem(title, .96, items[1][0].box),)
        if paddock:
            shown = '其他競賽HARD' if mismatch else title or '東京優駿（日本打比)HARD'
            items.append((OcrItem(shown, .979 if title else .96, (170, 20, 380, 50)),))
        self.engine.ocr_roi.side_effect = items
        entry = [self.visual(s.PADDOCK), self.visual(s.PAID_LINEUP), 'watch'] if paddock else []
        end = ([self.visual(s.SALE), self.visual(s.WIN_REWARD), LEGEND_CHALLENGE_HUB] if paddock
               else [self.visual(s.OPPONENT_BACK), LEGEND_LIST])
        with patch('maaura.tasks.legend_race.runner.time.sleep'):
            return self.play(*start, 'watch', frame, *entry, *skip_frames, 'watch', self.visual(s.TROPHY),
                              self.visual(s.SUMMARY_BUTTONS, s.VICTORY), self.visual(s.WIN_REWARD), *end,
                             enabled=True, dry_run=False,
                             mode='target_name', target_name='東海帝皇')

    def test_paid_paddock_mismatch(self):
        result = self.item_race(pre=True, paddock=True, mismatch=True)
        self.assertEqual(result.status, TaskStatus.NEEDS_REVIEW)
        self.assertTrue(result.payload['ticket_spent'])
        self.assertEqual(self.engine.tap.call_args.args, (513, 910))

    def test_placeholder_loss_and_duplicate_badges(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        cards = (OcrItem('NEW', .99, (35, 474, 60, 30)), OcrItem('未首通', .99, (55, 488, 70, 30)),
                 OcrItem('NEW', .99, (255, 480, 60, 30)), OcrItem('重砲', .99, (265, 540, 70, 30)))
        self.engine.ocr_roi.side_effect = [cards, (OcrItem('出賽', .99, (300, 1020, 120, 40)),)]
        self.engine.ocr_roi_text.side_effect = ['1/1', '1/1', '敗北']
        result = self.play(LEGEND_LIST, LEGEND_ENTRY, LEGEND_RESULT, LEGEND_LIST, mode='sequence',
                           sequence_cursor=2, enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(self.engine.tap.call_args_list[0].args, (135, 529))
        self.assertEqual(result.payload['persist_settings'], {'sequence_cursor': 1})
        self.assertNotIn('col0_', str(result.payload))

    def test_race_skip_brightness(self):
        match = self.match
        animation = self.watch.copy()

        def with_skip(frame, candidates, *, redline_specs):
            if frame is animation and candidates[0].screen_id == 'common.race_skip':
                self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
                return candidates[0]
            return match(frame, candidates, redline_specs=redline_specs)

        self.match = with_skip
        for value, count in ((110, 0), (250, 1)):
            with self.subTest(value=value):
                self.engine.reset_mock()
                animation[1192:1254, 532:592] = value
                result = self.item_race(pre=True, paddock=True, skip_frames=[animation]*2 if count else [animation])
                reads = [c for c in self.engine.ocr_roi_text.call_args_list if c.args[0] is animation]
                self.assertEqual(len(reads), 0)
                self.assertEqual((result.status, result.payload['outcome']), (TaskStatus.SUCCESS, 'WIN'))
                taps = [c for c in self.engine.tap.call_args_list if c.args == (561, 1223)]
                self.assertEqual(len(taps), count)
                if count:
                    self.assertEqual(taps[0].kwargs, dict(asserted_screen='common.race_skip', allow_danger_band=True))

    @patch('maaura.tasks.legend_race.runner.time.sleep')
    @patch('maaura.tasks.legend_race.runner.time.perf_counter')
    def test_summary_loading_20s(self, clock, sleep):
        self.ctx = replace(self.ctx, allow_unverified=True)
        clock.side_effect = lambda: 20 if self.engine.capture.call_count >= 3 else 0
        result = self.play(self.visual(s.SUMMARY_BUTTONS, s.VICTORY), self.visual(s.WIN_REWARD),
                           'watch', COMMON_HOME, enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual([c.args for c in self.engine.tap.call_args_list], [(515, 1177), (360, 1178)])

    def test_item_confirm_once(self):
        self.assertEqual(self.item_race().status, TaskStatus.SUCCESS)
        calls = self.engine.tap.call_args_list
        self.assertEqual([c.args for c in calls], [(150, 515), (360, 1080), (360, 1170), (513, 910),
                                                  (360, 918), (515, 1177), (360, 1178), (75, 1078)])
        self.assertEqual(calls[3].kwargs['asserted_screen'], 'legend_race.item_confirm')

    def test_item_selected(self):
        for x in (248, 380):
            result = self.item_race(selected=x)
            self.assertEqual(result.status, TaskStatus.SKIPPED)
            self.assertIn('已有道具', result.reason)
        self.assertNotIn((513, 910), [c.args for c in self.engine.tap.call_args_list])

    def test_item_ticket_invalid(self):
        for args in (dict(before='0'), dict(missing=186), dict(missing=396)):
            result = self.item_race(**args)
            self.assertEqual(result.status, TaskStatus.SKIPPED)
            self.assertIn('免费传奇券核验失败', result.reason)
        self.assertNotIn((513, 910), [c.args for c in self.engine.tap.call_args_list])

    def test_item_redline(self):
        self.assertEqual(self.item_race(row='消耗寶石').status, TaskStatus.BLOCKED_REDLINE)
        self.assertNotIn((513, 910), [c.args for c in self.engine.tap.call_args_list])

    def test_first_new(self):
        self.finish((110, 515))

    def test_named(self):
        self.finish((215, 515), mode='target_name', target_name='小栗帽')

    def test_first_new_excludes_challenge_only(self):
        self.engine.ocr_roi.side_effect = [(OcrItem('可挑戰', .99, (80, 300, 80, 30)),
                                            OcrItem('小栗帽', .99, (200, 300, 80, 30)))]
        self.assertEqual(self.play(LEGEND_LIST).status, TaskStatus.SKIPPED)
        self.engine.tap.assert_not_called()

    def test_preset_and_custom_name(self):
        for preset, x in [('重砲', 135), ('', 375)]:
            self.engine.tap.reset_mock()
            self.engine.ocr_roi.side_effect = [(OcrItem('重砲', .99, (90, 300, 90, 30)),
                                                OcrItem('新角色', .99, (330, 300, 90, 30)))]
            r = self.play(LEGEND_LIST, LEGEND_ENTRY, mode='target_name', target_preset=preset,
                          target_name=' 新角色 ', dry_run=True)
            self.assertIn('dry_run', r.reason)
            self.assertEqual(self.engine.tap.call_args.args, (x, 315))
            self.assertNotIn('persist_settings', r.payload)

    def test_sequence_round_trip(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        rows = tuple(OcrItem(t, .99, (x, y, 80, 30))
                     for y, badge, name in [(500, 'NEW', '美浦波旁'), (300, '可挑戰', '小栗帽')]
                     for x, t in [(80, badge), (200, name)])
        for y, outcome, cursor in [(315, 'WIN', 1), (515, 'LOSE', 0), (315, 'WIN', 1), (315, 'WIN', 1)]:
            self.engine.ocr_roi.side_effect = [rows]
            self.engine.ocr_roi_text.side_effect = ['1/1']*3 + [outcome]
            r = self.play(LEGEND_LIST, LEGEND_SELECT, LEGEND_SELECT, LEGEND_RESULT, LEGEND_LIST,
                          mode='sequence', enabled=True, dry_run=False)
            self.assertEqual(r.status, TaskStatus.SUCCESS)
            self.assertEqual(self.engine.tap.call_args_list[-3].args, (120, y))
            self.assertEqual(r.payload['sequence_cursor'], cursor)
            updates = r.payload['persist_settings']
            self.assertEqual(updates['sequence_cursor'], cursor)
            if outcome == 'LOSE':
                self.assertEqual(updates['failed_skip'], '美浦波旁')
            self.ctx = replace(self.ctx, settings=self.plugin.validate_settings(self.ctx.settings | updates))

    def test_sequence_no_advance_on_dry_run(self):
        self.engine.ocr_roi.side_effect = [(OcrItem('重砲', .99, (90, 300, 90, 30)),)]
        result = self.play(LEGEND_LIST, LEGEND_ENTRY, mode='sequence', sequence_cursor=4, dry_run=True)
        self.assertIn('dry_run', result.reason)
        self.assertNotIn('persist_settings', result.payload)

    def test_no_partial_match(self):
        result = self.play(LEGEND_LIST, mode='target_name', target_name='小栗')
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.engine.tap.assert_not_called()

    def test_redlines(self):
        self.assertEqual(self.play(COMMON_REFILL_PANEL).status, TaskStatus.BLOCKED_REDLINE)
        self.engine.ocr_roi_text.assert_not_called()
        self.engine.ocr_roi_text.return_value = '消耗寶石 50'
        self.assertEqual(self.play(LEGEND_LIST).status, TaskStatus.BLOCKED_REDLINE)
        self.assertEqual(self.engine.dump_failure_frames.call_count, 2)
        self.engine.tap.assert_not_called()

    def test_unverified(self):
        with patch.object(self.plugin, 'verified', False):
            result = self.play(LEGEND_LIST, LEGEND_ENTRY, enabled=True, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 1)

    def test_disabled(self):
        with patch.object(self.plugin, 'verified', True):
            result = self.play(LEGEND_LIST, LEGEND_ENTRY, dry_run=False)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 1)

    def test_entry_ticket_expired(self):
        self.engine.ocr_roi_text.side_effect = ['剩餘 1/1', '剩餘 0/1']
        result = self.play(LEGEND_LIST, LEGEND_ENTRY, dry_run=True)
        self.assertEqual(result.status, TaskStatus.SKIPPED)
        self.assertNotIn('dry_run', result.reason)
        self.assertEqual(self.engine.tap.call_count, 1)

    def test_spend_on_select(self):
        self.engine.ocr_roi_text.side_effect = ['剩餘 1/1', '使用寶石購買']
        result = self.play(LEGEND_LIST, LEGEND_SELECT)
        self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
        self.assertEqual(self.engine.tap.call_count, 1)
        self.engine.dump_failure_frames.assert_called_once()

    def test_rotation(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        rows = tuple(OcrItem(t, .99, (x, y, 80, 30)) for y, n in [(300, '皇帝'), (500, '美浦波旁')]
                     for x, t in [(80, 'NEW'), (200, n)])
        for failed, y, result in [('', 315, 'LOSE'), ('皇帝', 515, '第2名'), ('皇帝,美浦波旁', 315, '1着')]:
            self.engine.ocr_roi.side_effect = [rows]
            self.engine.ocr_roi_text.side_effect = ['剩餘 1/1']*3 + [result]
            r = self.play(LEGEND_LIST, LEGEND_SELECT, LEGEND_SELECT, LEGEND_RESULT, LEGEND_LIST,
                          enabled=True, dry_run=False, failed_skip=failed)
            self.assertEqual(self.engine.tap.call_args_list[-3].args, (120, y))
            self.assertEqual(r.status, TaskStatus.SUCCESS)
            if result == '1着':
                self.assertTrue(r.payload['cleared_failed_skip'])
                self.assertEqual(r.payload['persist_settings']['failed_skip'], '')
            else:
                self.assertEqual(r.payload['alert']['level'], 'warning')
                self.assertEqual(r.payload['persist_settings']['failed_skip'], '皇帝,美浦波旁' if failed else '皇帝')
        self.assertEqual(self.select.call_count, 3)

    def test_no_runner(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.select.return_value = SelectionOutcome(SelectorStatus.NO_QUALIFIED_RUNNER, None)
        r = self.play(LEGEND_LIST, LEGEND_SELECT, enabled=True, dry_run=False)
        self.assertEqual((r.status, r.payload['alert']['level']), (TaskStatus.NEEDS_REVIEW, 'error'))

    def test_settings(self):
        p = self.plugin
        self.assertIsInstance(p, TaskPlugin)
        self.assertIs(p.verified, True)
        defaults = p.default_settings()
        self.assertIs(defaults['dry_run'], False)
        old = dict(enabled=False, dry_run=True, mode='first_new', target_name='')
        self.assertEqual(defaults, old | dict(dry_run=False, failed_skip='', retry_skipped_on_cycle=True,
                                              target_preset='', sequence_cursor=0))
        self.assertEqual(p.validate_settings(old), defaults | {'dry_run': True})
        schema = p.settings_schema()
        self.assertEqual({f['key']: f['type'] for f in schema},
                         dict(enabled='bool', dry_run='bool', mode='select', target_name='str',
                              target_preset='select', sequence_cursor='int', failed_skip='str', retry_skipped_on_cycle='bool'))
        self.assertEqual([o['value'] for o in schema[2]['options']], ['first_new', 'sequence', 'target_name'])
        self.assertIn('重砲', [o['value'] for o in schema[3]['options']])
        self.assertTrue(next(f for f in schema if f['key'] == 'failed_skip')['advanced'])
        for bad in (dict(mode='target_name'), dict(mode='target_name', target_name=' '), dict(mode='x'),
                    dict(enabled=1), dict(dry_run=0), dict(target_name=None), dict(extra=True),
                    dict(target_preset='未知'), dict(sequence_cursor=-1), dict(sequence_cursor=True),
                    dict(failed_skip=[]), dict(retry_skipped_on_cycle=1)):
            with self.assertRaises(ValueError):
                p.validate_settings(p.default_settings() | bad)
