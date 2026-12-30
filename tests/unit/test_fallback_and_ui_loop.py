import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import numpy as np
from PIL import Image

from maaura.tasks._base import ScreenSpec
from maaura.vision import FrameRingBuffer, MatchResult, Navigator, OcrItem, RedlineViolationError
from maaura.vision.fallback import FallbackCategory as Category, classify_unknown_screen


DONE = ScreenSpec('test.done', ())
POP = ScreenSpec('test.popup', ())
STEP = ScreenSpec('test.step', ())
RED = ScreenSpec('common.refill_panel', ())


def hit(spec, red=False):
    return MatchResult(spec.screen_id, .95, (200, 700, 100, 40), 1., red)


def item(text, score=.95, y=700, w=100):
    return OcrItem(text, score, (200, y, w, 40))


class FallbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.frame = np.full((1280, 720, 3), 160, dtype=np.uint8)
        self.engine = Mock()
        self.engine.match.return_value = None
        self.ocr = self.engine.fullscreen_ocr_fallback
        self.engine.capture.return_value = self.frame
        buffer = FrameRingBuffer()
        buffer.push(self.frame)
        self.engine.dump_failure_frames.side_effect = lambda reason, runtime_root: buffer.dump_to_dir(
            reason, runtime_root=runtime_root)
        self.clock = 0.
        self.nav = Navigator(self.engine, redline_specs=(RED,), sleep_fn=self.advance, monotonic_fn=lambda: self.clock)

    def advance(self, delay):
        self.clock += delay

    def classify(self, *items, **kwargs):
        self.ocr.return_value = items
        return classify_unknown_screen(self.frame, engine=self.engine, runtime_root=self.root, **kwargs)

    def loop(self, **kwargs):
        return self.nav.ui_loop([DONE], runtime_root=self.root, poll_ms=500, **kwargs)

    def test_transition(self):
        for frame in (self.frame.transpose(1, 0, 2), self.frame[:, :, 0], np.zeros_like(self.frame)):
            decision = classify_unknown_screen(frame, engine=self.engine, runtime_root=self.root)
            self.assertEqual((decision.category, decision.action), (Category.LOADING_OR_TRANSITION, 'wait'))
        self.engine.match.assert_not_called()
        self.ocr.assert_not_called()
        for text in ('', 'Now Loading', 'CONNECTING', '遊戲啟動中', '資料下載中'):
            self.assertEqual(self.classify(item(text)).action, 'wait')

    def test_redline_templates_and_extra(self):
        for match in (hit(RED), hit(POP, True)):
            self.engine.match.return_value = match
            self.assertEqual(self.classify(extra_templates=[POP]).action, 'abort_redline')
        self.engine.match.return_value = hit(POP)
        result = self.classify(extra_templates=[POP])
        self.assertEqual((result.action, result.target_pos), ('tap_dismiss', (250, 720)))
        self.ocr.assert_not_called()
        self.engine.tap.assert_not_called()

    def test_danger(self):
        for word in ('寶石', '恢復藥', '購買', '交換', '兌換', '刪除', '放棄', '轉籍', '重置', '消耗',
                     '確定要繼續', '確認要繼續', '花費', '付費', '支付', '再次獲得因子', '再次培育',
                     '一起縮短時間', '轉蛋', '抽卡', '恢復道具', '回復道具', '彩虹結晶', '使用道具',
                     '獲得寶石後購買', '再次參賽', '使用TP', '使用RP', '使用票券', '使用金幣', '培育結束'):
            with self.subTest(word=word):
                result = self.classify(item(word, .4), item('取消'), item('OK'), expected_semantics=['OK'])
                self.assertEqual((result.category, result.action, result.target_pos),
                                 (Category.REDLINE_SPEND, 'abort_redline', None))
                self.assertEqual(self.classify(item('OK'), expected_semantics=[word, 'OK']).action, 'unknown_stop')
        self.engine.tap.assert_not_called()
        self.assertFalse(list(self.root.rglob('*.png')))

    def test_notices(self):
        for text, kind in [('日期已變更', 'date_changed'), ('維護中請耐心等候', 'maintenance'),
                           ('新版本前往商店', 'app_update'), ('資料下載 10MB', 'data_download'),
                           ('連線錯誤', 'connection_error'), ('通訊錯誤', 'connection_error')]:
            with self.subTest(text=text):
                result = self.classify(item(text), item('OK'))
                self.assertEqual((result.category, result.action, result.service_kind),
                                 (Category.SERVICE_NOTICE, 'service_notice', 'common.' + kind))

    def test_samples_and_cancel_priority(self):
        popup = self.classify(item('獲得 寶石×50'), item('轉蛋', y=1230), item('OK'), item('取消', y=800))
        target = self.classify(item('領取'), expected_semantics=['领取'])
        self.assertEqual((popup.category, popup.action, popup.target_pos), (Category.SAFE_POPUP, 'tap_dismiss', (250, 820)))
        self.assertEqual((target.category, target.action, target.target_pos),
                         (Category.RESKINNED_TARGET, 'tap_target', (250, 720)))
        for decision in (popup, target):
            self.assertEqual(decision.sample_path.parent, self.root / 'tmp' / 'fallback_hits')
            with Image.open(decision.sample_path) as image:
                self.assertEqual(image.format, 'PNG')
                image.verify()

    def test_uncertain_buttons(self):
        for items in ([item('未知')], [item('OK', .87)], [item('取消', .5), item('OK')],
                      [item('OK', y=280)], [item('確定', y=1230)], [item('關閉', y=1120)],
                      [item('领取', w=561)], [item('领取', .84)], [item('领取'), item('领取', y=800)]):
            with self.subTest(items=items):
                result = self.classify(*items, expected_semantics=['领取'])
                self.assertEqual((result.category, result.action, result.target_pos),
                                 (Category.UNKNOWN_UNSAFE, 'unknown_stop', None))
        self.frame[1130:1140, 225:275] = 255
        self.assertTrue(self.classify(item('關閉', y=1120)).allow_danger_band)
        self.assertIsNone(self.classify(item('返回', y=1120)).target_pos)
        self.engine.tap.assert_not_called()

    def test_loop_redline(self):
        for match in (hit(DONE, True), hit(RED), None):
            self.engine.match.return_value = match
            self.ocr.return_value = [item('刪除'), item('OK')]
            with self.assertRaises(RedlineViolationError):
                self.loop(fallback_after_frames=1, fallback_after_s=0)
        self.assertEqual(self.engine.dump_failure_frames.call_count, 3)
        self.engine.tap.assert_not_called()

    def test_popup_and_retry(self):
        self.engine.match.side_effect = [hit(POP), *[hit(STEP)]*5, hit(DONE)]
        taps = []
        self.engine.tap.side_effect = lambda x, y, **kw: taps.append((x, y, self.clock))
        ignored = Mock()
        result = self.loop(safe_popups=[(POP, None)], handlers=[(POP, ignored), (STEP, lambda m, f: (18, 42))])
        self.assertEqual(taps, [(250, 720, 0), (18, 42, .5), (18, 42, 2.5)])
        self.assertEqual((result.status, result.steps, result.match.screen_id), ('matched', 3, DONE.screen_id))
        ignored.assert_not_called()
        self.ocr.assert_not_called()

    def test_gentle_before_fallback(self):
        events = []
        self.engine.match.side_effect = lambda *a, **kw: hit(DONE) if self.engine.tap.called else None
        self.ocr.side_effect = lambda *a, **kw: events.append(('ocr', self.clock)) or [item('關閉')]
        result = self.loop(gentle_recover=lambda f: events.append(('gentle', self.clock)) or True,
                           fallback_after_frames=3, fallback_after_s=1.5)
        self.assertEqual(events, [('gentle', 1.5), ('ocr', 3.5)])
        self.assertEqual((result.status, result.fallback_hits), ('matched', 1))
        self.engine.tap.assert_called_once_with(250, 720, asserted_screen='fallback.关闭', allow_danger_band=False)

    def test_timeout(self):
        self.ocr.return_value = [item('未知')]
        result = self.loop(stuck_timeout_s=4)
        self.assertEqual((result.status, result.elapsed_s, result.steps), ('timeout', 4, 0))
        self.assertTrue(result.dumped_paths[0].is_file())
        self.engine.dump_failure_frames.assert_called_once_with('ui_loop_stuck', runtime_root=self.root)
        self.ocr.assert_called_once_with(self.frame, reason='fallback_classify')
        self.engine.tap.assert_not_called()

    def test_stop_and_service(self):
        cancel = Event()
        cancel.set()
        self.assertEqual(self.loop(cancel_event=cancel).status, 'stopped')
        self.engine.capture.assert_not_called()
        self.ocr.return_value = [item('連線錯誤'), item('確定')]
        result = self.loop()
        self.assertEqual((result.status, result.service_kind), ('service_notice', 'common.connection_error'))
        self.engine.tap.assert_not_called()
