import unittest
from datetime import date, datetime, timedelta, timezone

from maaura.core import clock
from maaura.core import text_norm as ocr


class TextNormTests(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(ocr.normalize_text(' ＴＰ\t\u200b１１／１００\ufeff：'), 'TP11/100:')
        self.assertEqual(ocr.normalize_for_match('將購買 有償寶石 轉蛋確認 補充ＴＰ'),
                         '将购买有偿宝石转蛋确认补充tp')
        self.assertEqual(ocr.normalize_for_match('獲得 寶石×50'), '获得宝石×50')
        with self.assertRaises(TypeError):
            ocr.normalize_text(None)

    def test_countdown_and_ratio(self):
        self.assertEqual(ocr.strip_countdown('量利05:1826/100'), '量利 26/100')
        self.assertEqual(ocr.parse_ratio('量利05:1826/100'), (26, 100))
        self.assertEqual(ocr.parse_ratio('ＴＰ０１：０５：１８１１ ／ １００'), (11, 100))
        self.assertEqual(ocr.parse_ratio('11/100'), (11, 100))
        self.assertEqual(ocr.parse_ratio('3/0 2/4 11/100 3/5', min_denominator=5,
                                         max_denominator=5), (3, 5))
        self.assertIsNone(ocr.parse_ratio('5/0 11/100', max_denominator=5))
        self.assertIsNone(ocr.parse_ratio('還剩05:18'))

    def test_numbers(self):
        self.assertEqual(ocr.parse_grouped_ints('１，２３４，５６７ 89,012'), (1234567, 89012))
        self.assertEqual(ocr.parse_grouped_ints('1234 12,34'), ())
        self.assertEqual(ocr.parse_int('寶石×１，２３４'), 1234)
        self.assertEqual(ocr.parse_int('剩餘０次'), 0)
        for text in ('', '未知', '1 2', '3/5', '12,34', '1,234 56', '-2', '1.2'):
            self.assertIsNone(ocr.parse_int(text), text)

    def test_remaining_seconds(self):
        for text, seconds in [('剩餘時間：０１：２３：４５', 5025), ('1小時23分45秒', 5025),
                              ('1小时', 3600), ('49：12', 2952), ('49分12秒', 2952),
                              ('49分', 2940), ('00:00', 0)]:
            self.assertEqual(ocr.parse_remaining_seconds(text), seconds, text)
        for text in ('', '未知', '01:60:00', '49:61', '1:2', '1小時60分', '5'):
            self.assertIsNone(ocr.parse_remaining_seconds(text), text)


class ClockTests(unittest.TestCase):
    reset = datetime(2024, 1, 1, 5, tzinfo=timezone(timedelta(hours=8)))

    def test_reset(self):
        before = self.reset - timedelta(seconds=1)
        self.assertEqual(clock.GAME_DAY_RESET_HOUR, 5)
        self.assertEqual(clock.game_day_of(before), date(2023, 12, 31))
        self.assertEqual(clock.game_day_key(self.reset), '2024-01-01')
        self.assertEqual(clock.game_week_key(before), '2023-W52')
        self.assertEqual(clock.game_week_key(self.reset), '2024-W01')
        self.assertEqual(clock.game_week_key(datetime(2021, 1, 1, 6)), '2020-W53')
        self.assertEqual(clock.game_month_key(before), '2023-12')
        self.assertEqual(clock.game_month_key(self.reset), '2024-01')
        self.assertEqual(clock.next_game_day_reset(before), self.reset)
        self.assertEqual(clock.next_game_day_reset(self.reset), self.reset.replace(day=2))
        self.assertEqual(clock.next_game_month_reset(before), self.reset)
        self.assertEqual(clock.next_game_month_reset(self.reset), self.reset.replace(month=2))
        self.assertIs(clock.next_game_month_reset(before).tzinfo, self.reset.tzinfo)

    def test_iso(self):
        self.assertIsNotNone(clock.now_local().utcoffset())
        for dt in (self.reset, self.reset.replace(tzinfo=None, microsecond=1)):
            self.assertEqual(clock.parse_iso(clock.format_iso(dt)), dt)
        for raw in (None, '', '2024-01-01', '2024-02-30T00:00:00', '2024-01-01X05:00:00'):
            with self.assertRaises(ValueError):
                clock.parse_iso(raw)
        with self.assertRaises(ValueError):
            clock.format_iso('2024')

    def test_recovery(self):
        self.assertEqual((clock.TP_MAX, clock.TP_RECOVERY_SECONDS), (100, 600))
        self.assertEqual((clock.RP_MAX, clock.RP_RECOVERY_SECONDS), (5, 7200))
        start = self.reset
        for cap, step in ((100, 600), (5, 7200)):
            opts = dict(maximum=cap, interval_seconds=step)
            elapsed = timedelta(seconds=step * 2)
            now = start + elapsed + timedelta(seconds=17)
            self.assertEqual(clock.advance_recovery(1, start, now, **opts), (3, start + elapsed))
            self.assertEqual(clock.advance_recovery(cap - 1, start, now, **opts), (cap, now))
            self.assertEqual(clock.advance_recovery(cap + 1, start, now, **opts), (cap + 1, now))
            self.assertEqual(clock.advance_recovery(2, now, start, **opts), (2, now))
            self.assertEqual(clock.advance_recovery(cap, now, start, **opts), (cap, now))
            early = start + timedelta(seconds=step, microseconds=-1)
            self.assertEqual(clock.advance_recovery(1, start, early, **opts), (1, start))

    def test_invalid_recovery(self):
        args = dict(value=0, anchor=self.reset, now=self.reset, maximum=5, interval_seconds=7200)
        for bad in (dict(value=-1), dict(value=True), dict(maximum=0), dict(interval_seconds=0),
                    dict(now=self.reset.replace(tzinfo=None)), dict(anchor=None)):
            with self.assertRaises(ValueError):
                clock.advance_recovery(**(args | bad))
