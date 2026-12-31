import unittest
from unittest.mock import Mock, call

import numpy as np

from maaura.runtime import race_selector as rs
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.redline import RedlineViolationError


def frame(*checked):
    image = np.zeros((1280, 720, 3), np.uint8)
    for name, (x, y) in rs.FILTER_CHECKBOXES.items():
        for dx in range(-12, 13):
            row = y + 8 - abs(dx + 4)
            image[row-2:row+3, x+dx] = (50, 210, 75) if name in checked else (180, 180, 180)
    return image


class RaceSelectorTests(unittest.TestCase):
    def setUp(self):
        self.ctx = Mock()
        self.engine = self.ctx.engine
        self.engine.match.return_value = None
        self.cards = frame()
        self.frames = [frame(), frame(), frame('草地'), frame('沙地', '一哩'),
                       frame('草地', '沙地', '一哩'), frame('草地', '一哩'), frame(), self.cards, self.cards]
        selected = frame()
        selected[730:750, 30:689] = (40, 210, 90)
        self.frames.append(selected)
        self.engine.capture.side_effect = self.frames
        delay = unittest.mock.patch.object(rs, 'sleep')
        self.engine.attach_mock(delay.start(), 'delay')
        self.addCleanup(delay.stop)
        self.text = {rs.RACE_INFO_ROI: '草地 一哩', rs.FILTER_OPEN_ROI: '評價',
                     rs.TITLE_ROI: '顯示設定', rs.RATING_ROI: '評價', rs.TAB_ROI: '篩選',
                     rs.GROUND_ROI: '場地資質', rs.FILTER_RESET_ROI: '重置篩選項目', rs.SORT_ROI: '降序',
                     rs.LIST_NOTICE_ROI: '', rs.FIRST_CARD_SCORE_ROI: '18,420'}
        self.engine.ocr_roi_text.side_effect = self.read_roi

    def read_roi(self, image, roi, *, only_rec=True):
        self.assertTrue(only_rec)
        if roi == rs.FILTER_OK_ROI:
            return 'OK' if 3 <= self.engine.tap.call_count < 6 else ''
        if roi == rs.SORT_ROI and self.engine.tap.call_count < 7:
            return '升序'
        if roi == rs.FILTER_OPEN_ROI and not self.engine.tap.call_count:
            return '場地資質'
        return self.text[roi]

    def tearDown(self):
        self.assertEqual(self.engine.fullscreen_ocr_fallback.call_count, 0)
        self.assertEqual(self.engine.match.call_count, self.engine.capture.call_count)
        for check in self.engine.match.call_args_list:
            self.assertEqual(check.kwargs['redline_specs'], COMMON_REDLINE_SPECS)

    def test_tracks(self):
        for ground in ('草地', '沙地'):
            for distance in ('短距離', '一哩', '中距離', '長距離'):
                for d in (distance, distance.replace('離', '离').replace('長', '长')):
                    self.assertEqual(rs.parse_track_condition(ground + d), rs.TrackCondition(ground, distance))
        for text in ('', '草地', '一哩', '草地沙地一哩', '沙地短距离長距離'):
            self.assertIsNone(rs.parse_track_condition(text))

    def test_colors_and_toggles(self):
        image = frame('沙地', '一哩')
        self.assertTrue(rs.is_checkbox_checked(image, (295, 276)))
        self.assertFalse(rs.is_checkbox_checked(image, (71, 276)))
        target = rs.TrackCondition('草地', '一哩')
        self.assertEqual(rs.compute_checkbox_toggles(image, target), (('草地', (71, 276)), ('沙地', (295, 276))))
        self.assertEqual(rs.compute_checkbox_toggles(frame('草地', '一哩'), target), ())

    def test_selected(self):
        result = rs.select_best_runner(self.ctx)
        self.assertEqual((result.status, result.first_card_score), (rs.SelectorStatus.SELECTED, 18420))
        self.assertEqual(self.engine.tap.call_args_list, [call(492, 990, asserted_screen='race.select'),
            call(70, 274, asserted_screen='race.sort'), call(530, 134, asserted_screen='race.sort'),
            call(71, 276, asserted_screen='race.filter'), call(295, 276, asserted_screen='race.filter'),
            call(518, 1182, asserted_screen='race.filter', allow_danger_band=True),
            call(641, 992, asserted_screen='race.select'), call(120, 750, asserted_screen='race.select')])

        self.assertEqual(self.engine.mock_calls[-4:-1], [call.tap(120, 750, asserted_screen='race.select'),
                         call.delay(.1), call.capture(tag='race.select')])

    def test_waits_for_stable_row_before_reading_score(self):
        moving = frame()
        moving[730:750, 30:689] = 255
        self.frames.insert(7, moving)
        self.engine.capture.side_effect = self.frames
        self.assertEqual(rs.select_best_runner(self.ctx).status, rs.SelectorStatus.SELECTED)
        self.assertEqual(self.engine.capture.call_count, 11)
        reads = [c.args[0] for c in self.engine.ocr_roi_text.call_args_list if c.args[1] == rs.FIRST_CARD_SCORE_ROI]
        self.assertEqual(len(reads), 1)
        self.assertIs(reads[0], self.cards)

    def test_unstable_row_and_swallowed_tap(self):
        moving = self.frames[-1]
        self.engine.capture.side_effect = self.frames[:8] + [moving, self.cards] * 4
        self.assertEqual(rs.select_best_runner(self.ctx).status, rs.SelectorStatus.FILTER_FAILED)
        self.assertEqual(self.engine.tap.call_count, 7)
        self.assertNotIn(rs.FIRST_CARD_SCORE_ROI, [c.args[1] for c in self.engine.ocr_roi_text.call_args_list])

    def test_swallowed_tap(self):
        self.engine.capture.side_effect = self.frames[:9] + [self.cards] * 8
        self.assertEqual(rs.select_best_runner(self.ctx).status, rs.SelectorStatus.FILTER_FAILED)
        self.assertEqual(self.engine.tap.call_count, 8)

    def select_after_gray(self, count, expected_reads):
        for i, x in enumerate((30, 166, 302, 438, 574)):
            self.cards[788:812, x:x+115] = 174 if i < count else 255
        result = rs.select_best_runner(self.ctx)
        reads = [c.args[1] for c in self.engine.ocr_roi_text.call_args_list if c.args[1][1] == 788]
        self.assertEqual(reads, expected_reads)
        return result

    def test_skip_gray_first_card(self):
        second = (166, 788, 115, 24)
        self.text[second] = '50,526'
        result = self.select_after_gray(1, [second])
        self.assertEqual((result.status, result.first_card_score), (rs.SelectorStatus.SELECTED, 50526))
        self.assertEqual(self.engine.tap.call_args_list[7:], [call(224, 750, asserted_screen='race.select')])

    def test_skip_two_gray_cards(self):
        third = (302, 788, 115, 24)
        self.text[third] = '49,123'
        result = self.select_after_gray(2, [third])
        self.assertEqual((result.status, result.first_card_score), (rs.SelectorStatus.SELECTED, 49123))
        self.assertEqual(self.engine.tap.call_args_list[7:], [call(360, 750, asserted_screen='race.select')])

    def test_all_gray(self):
        result = self.select_after_gray(5, [])
        self.assertEqual(result.status, rs.SelectorStatus.NO_QUALIFIED_RUNNER)
        self.assertEqual(result.reason, '首行候选赛马娘均不可出赛（灰卡禁用）')
        self.assertEqual(self.engine.tap.call_count, 7)

    def test_unreadable_score_after_gray(self):
        second = (166, 788, 115, 24)
        self.text[second] = ''
        result = self.select_after_gray(1, [second])
        self.assertEqual(result.status, rs.SelectorStatus.FILTER_FAILED)
        self.assertEqual(result.reason, '首卡评价不可读')
        self.assertEqual(self.engine.tap.call_count, 7)

    def test_gray_requires_neutral_wings_and_low_white_ratio(self):
        pill = self.cards[788:812, 30:145]
        for color in (0, 255, (150, 180, 174)):
            pill[:] = color
            self.assertFalse(rs.is_card_grayed(self.cards, rs.FIRST_CARD_SCORE_ROI))
        pill[:] = 174
        pill[:, 30:53] = 255
        self.assertFalse(rs.is_card_grayed(self.cards, rs.FIRST_CARD_SCORE_ROI))

    def test_redline_after_selection(self):
        self.engine.match.side_effect = [None] * 9 + [COMMON_REDLINE_SPECS[1]]
        with self.assertRaises(RedlineViolationError):
            rs.select_best_runner(self.ctx)
        self.assertEqual(self.engine.tap.call_count, 8)

    def test_empty(self):
        self.text[rs.LIST_NOTICE_ROI] = '沒有符合條件的賽馬娘'
        self.assertEqual(rs.select_best_runner(self.ctx).status, rs.SelectorStatus.NO_QUALIFIED_RUNNER)
        self.assertEqual(self.engine.tap.call_count, 7)

    def test_no_score(self):
        self.text[rs.FIRST_CARD_SCORE_ROI] = '999'
        self.assertEqual(rs.select_best_runner(self.ctx).status, rs.SelectorStatus.FILTER_FAILED)
        self.assertEqual(self.engine.tap.call_count, 7)

    def test_stuck(self):
        self.engine.capture.side_effect = [frame()] * 10
        self.assertEqual(rs.select_best_runner(self.ctx).status, rs.SelectorStatus.FILTER_FAILED)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_redline(self):
        self.engine.match.side_effect = [None, COMMON_REDLINE_SPECS[1]]
        with self.assertRaises(RedlineViolationError):
            rs.select_best_runner(self.ctx)
        self.assertEqual(self.engine.tap.call_count, 1)
