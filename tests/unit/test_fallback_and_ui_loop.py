import json
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import numpy as np
from PIL import Image

from maaura.runtime.trace_log import TraceLogger
from maaura.tasks._base import ScreenSpec
from maaura.vision import FrameRingBuffer, MatchResult, Navigator, OcrItem, RedlineViolationError
from maaura.vision.fallback import FallbackCategory as Category, classify_unknown_screen
from maaura.vision.maintenance import is_title_screen
from maaura.vision.common_screens import COMMON_CLAIM_DONE_TALL, COMMON_SAFE_POPUPS, COMMON_STORY_UNLOCK_TALL
from tests.unit.test_common_screens import PATROL, popup_matcher, story_frame
from maaura.vision.redline import RedlineKind, check_spend_guard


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

    def changed_frame(self):
        changed = self.frame.copy()
        changed[1111, 357, 2] += 1
        return changed

    def test_transition(self):
        for frame in (self.frame.transpose(1, 0, 2), self.frame[:, :, 0], np.zeros_like(self.frame)):
            decision = classify_unknown_screen(frame, engine=self.engine, runtime_root=self.root)
            self.assertEqual((decision.category, decision.action), (Category.LOADING_OR_TRANSITION, 'wait'))
        self.engine.match.assert_not_called()
        self.ocr.assert_not_called()
        for text in ('', 'Now Loading', 'CONNECTING', '遊戲啟動中', '資料下載中'):
            self.assertEqual(self.classify(item(text)).action, 'wait')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_redline_templates_and_extra(self):
        for match in (hit(RED), hit(POP, True)):
            self.engine.match.return_value = match
            result = self.classify(extra_templates=[POP])
            self.assertEqual(result.action, 'abort_redline')
            self.assertTrue(result.redline_verdict.blocked)
        self.engine.match.return_value = hit(POP)
        result = self.classify(extra_templates=[POP])
        self.assertEqual((result.action, result.target_pos), ('tap_dismiss', (250, 720)))
        self.ocr.assert_not_called()
        self.engine.tap.assert_not_called()

    def test_danger(self):
        for word in ('寶石', '恢復藥', '使用寶石', '抽卡', '轉蛋確認', '消耗彩虹結晶', '使用道具',
                     '恢復道具', '回復道具', '獲得寶石後購買', '補充TP', '補充RP', '回復TP', '回復RP',
                     'TP恢復藥水', 'RP回復藥水'):
            with self.subTest(word=word):
                result = self.classify(item(word, .4), item('取消'), item('OK'), expected_semantics=['OK'])
                self.assertEqual((result.category, result.action, result.target_pos),
                                 (Category.REDLINE_SPEND, 'abort_redline', None))
                self.assertTrue(result.redline_verdict.blocked)
                self.assertEqual(self.classify(item('OK'), expected_semantics=[word, 'OK'],
                                               save_sample=False).action, 'unknown_stop')
        self.engine.tap.assert_not_called()
        self.assertFalse(list(self.root.rglob('*.png')))

    def test_non_fallback_pages(self):
        for word in ('購買', '交換', '兌換', '刪除', '放棄', '轉籍', '重置', '消耗',
                     '確定要繼續', '確認要繼續', '花費', '付費', '支付', '再次獲得因子', '再次培育',
                     '一起縮短時間', '轉蛋', '彩虹結晶', '獲得寶石後需要', '再次參賽', '使用TP',
                     '使用RP', '使用票券', '使用金幣', '培育結束'):
            with self.subTest(word=word):
                result = self.classify(item(word, .4), item('取消'), item('OK'), expected_semantics=['OK'],
                                       save_sample=False)
                self.assertEqual((result.category, result.action, result.target_pos),
                                 (Category.UNKNOWN_UNSAFE, 'unknown_stop', None))
                self.assertIsNone(result.redline_verdict)
                self.assertTrue(result.reason.startswith('不可兜底页面：'))
                self.assertEqual(self.classify(item('OK'), expected_semantics=[word, 'OK'],
                                               save_sample=False).action, 'unknown_stop')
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
        self.assertEqual(list(self.root.iterdir()), [])

    def test_evidence_io_failure_keeps_decision(self):
        (self.root / 'tmp').touch()
        with self.assertLogs(level='WARNING'):
            result = self.classify(item('刪除'))
        self.assertEqual((result.action, result.sample_path), ('unknown_stop', None))

    def test_samples_and_cancel_priority(self):
        popup = self.classify(item('獲得 寶石×50'), item('轉蛋', y=1230), item('OK'), item('取消', y=800))
        target = self.classify(item('領取'), expected_semantics=['领取'])
        self.assertEqual((popup.category, popup.action, popup.target_pos), (Category.SAFE_POPUP, 'tap_dismiss', (250, 820)))
        self.assertEqual((target.category, target.action, target.target_pos),
                         (Category.RESKINNED_TARGET, 'tap_target', (250, 720)))
        for decision in (popup, target):
            data = json.loads(decision.sample_path.with_suffix('.json').read_text(encoding='utf-8'))
            self.assertEqual(data['decision']['action'], decision.action)
            self.assertEqual(data['decision']['target_pos'], list(decision.target_pos))
            self.assertEqual(decision.sample_path.parent, self.root / 'tmp' / 'fallback_hits')
            with Image.open(decision.sample_path) as image:
                self.assertEqual(image.format, 'PNG')
                image.verify()

    def test_unknown_trace_and_opt_out(self):
        for label in ('未知', '關閉', '刪除'):
            self.assertIsNone(self.classify(item(label), save_sample=False).sample_path)
        self.assertEqual(list(self.root.iterdir()), [])
        logger = TraceLogger(runtime_root=self.root)
        for n in range(30):
            logger.record(task_id='test', module='nav', action=f'step{n}', outcome='ok', detail='token=private')
        result = self.classify(*[item('未知', .91234)] * 41, task_id='demo')
        self.assertEqual(result.action, 'unknown_stop')
        self.assertTrue(result.sample_path.is_file())
        data = json.loads(result.sample_path.with_suffix('.json').read_text(encoding='utf-8'))
        self.assertEqual((data['task_id'], data['trigger_reason']), ('demo', 'fallback_classify'))
        self.assertEqual(data['decision']['category'], 'unknown_unsafe')
        self.assertEqual(data['ocr_summary'], [dict(text='未知', score=.9123, box=[200, 700, 100, 40])] * 40)
        self.assertEqual(data['recent_trace'], logger.recent_lines(limit=20))
        self.assertEqual(len(data['recent_trace']), 20)
        self.assertIn('step10', data['recent_trace'][0])
        self.assertNotIn('private', str(data))

    def test_uncertain_buttons(self):
        for items in ([item('未知')], [item('OK', .87)], [item('取消', .5), item('OK')],
                      [item('OK', y=280)], [item('確定', y=1230)], [item('關閉', y=1120)],
                      [item('领取', w=561)], [item('领取', .84)], [item('领取'), item('领取', y=800)]):
            with self.subTest(items=items):
                result = self.classify(*items, expected_semantics=['领取'])
                self.assertEqual((result.category, result.action, result.target_pos),
                                 (Category.UNKNOWN_UNSAFE, 'unknown_stop', None))
        self.frame[1130:1140, 225:275] = 255
        self.assertEqual(self.classify(item('關閉', y=1120)).action, 'unknown_stop')
        self.assertIsNone(self.classify(item('返回', y=1120)).target_pos)
        self.engine.tap.assert_not_called()

    def test_danger_band_partial_ocr(self):
        for cy in (1090, 1140, 1224):
            self.frame[cy-5:cy+5, 225:275] = 255
            for word in ('OK', '继续'):
                with self.subTest(cy=cy, word=word):
                    button = item(word, y=cy-20)
                    decision = self.classify(button, expected_semantics=[word])
                    self.assertEqual((decision.category, decision.action, decision.target_pos, decision.allow_danger_band),
                                     (Category.UNKNOWN_UNSAFE, 'unknown_stop', None, False))
                    self.assertEqual(self.probe(allow_danger_band=True).action, 'unknown')
                    self.engine.capture.side_effect = [self.frame, self.frame, self.changed_frame()]
                    self.engine.match.side_effect = [None, None, None, None, hit(DONE)]
                    self.ocr.reset_mock()
                    result = self.loop(fallback_after_frames=1, fallback_after_s=0)
                    self.ocr.assert_called_once()
                    self.engine.capture.side_effect = None
                    self.engine.match.side_effect = None
                    self.assertEqual((result.status, result.steps, result.fallback_hits, self.nav.steps),
                                     ('matched', 0, 0, 0))
                    self.engine.tap.assert_not_called()

    def test_balance_and_consumption(self):
        decision = self.classify(item('寶石 1234'), item('OK'))
        self.assertEqual((decision.category, decision.action), (Category.UNKNOWN_UNSAFE, 'unknown_stop'))
        self.assertEqual(self.probe().action, 'unknown')
        for text in ('使用能量飲料回復30TP', '花費彩虹結晶'):
            self.assertEqual(self.classify(item(text), item('OK')).action, 'abort_redline')
        self.engine.tap.assert_not_called()
        self.assertEqual(self.nav.steps, 0)

    def test_launch_excludes_title(self):
        prompt = [item('Tap to start')]
        self.assertTrue(is_title_screen(prompt, 'Tap to start'))
        for text in ('遊戲啟動中', '游戏启动中'):
            self.assertFalse(is_title_screen(prompt, text))

    def test_loop_redline(self):
        for match in (hit(DONE, True), hit(RED), None):
            self.engine.match.return_value = match
            self.ocr.return_value = [item('補充RP'), item('OK')]
            with self.assertRaises(RedlineViolationError) as caught:
                self.loop(fallback_after_frames=1, fallback_after_s=0)
            if match is None:
                self.assertEqual(caught.exception.verdict, check_spend_guard('補充RP'))
        self.assertEqual(self.engine.dump_failure_frames.call_count, 3)
        self.engine.tap.assert_not_called()

    def test_loop_waits_out_unsafe_page(self):
        self.engine.capture.side_effect = [self.frame, self.frame, self.changed_frame()]
        self.engine.match.side_effect = [None, None, None, None, hit(DONE)]
        self.ocr.return_value = [item('刪除'), item('OK')]
        self.assertEqual(self.loop(fallback_after_frames=1, fallback_after_s=0).status, 'matched')
        self.ocr.assert_called_once()
        self.engine.tap.assert_not_called()
        self.engine.dump_failure_frames.assert_not_called()
        path, = (self.root / 'tmp/fallback_hits').glob('*.json')
        self.assertTrue(path.with_suffix('.png').is_file())
        data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual((data['trigger_reason'], data['decision']['action']), ('ui_loop_unknown', 'unknown_stop'))

    def probe(self, **kwargs):
        return self.nav.probe_unknown(self.frame, asserted_prefix='test', runtime_root=self.root, **kwargs)

    def test_probe_reuses_items(self):
        self.assertEqual(self.probe(items=[]).action, 'wait')
        notice = self.probe(items=[item('連線錯誤'), item('OK')])
        self.assertEqual((notice.action, notice.service_kind), ('service_notice', 'common.connection_error'))
        for word in ('再次參賽', '轉籍', '刪除資料'):
            self.assertEqual(self.probe(items=[item(word), item('OK')]).action, 'unknown')
        result = self.probe(items=[item('領取')], expected_semantics=['领取'])
        self.assertEqual((result.action, result.matched_label, self.nav.steps), ('dismissed', '领取', 1))
        self.assertTrue(result.sample_path.is_file())
        self.engine.tap.assert_called_once_with(250, 720, asserted_screen='test.fallback', allow_danger_band=False)
        self.ocr.assert_not_called()

    def test_probe_vetoes(self):
        cancel = Event()
        cancel.set()
        for options in (dict(forbid_labels=['取消']), dict(forbid_words=['公告']),
                        dict(forbid_cancel_with_confirm=True), dict(cancel_event=cancel)):
            result = self.probe(items=[item('公告'), item('取消'), item('OK')], save_sample=False, **options)
            self.assertEqual(result.action, 'unknown')
        self.frame[1130:1140, 225:275] = 255
        items = [item('關閉', y=1120)]
        self.assertEqual(self.probe(items=items).action, 'unknown')
        self.engine.tap.assert_not_called()
        self.assertEqual(self.nav.steps, 0)
        self.assertEqual(self.probe(items=items, allow_danger_band=True).action, 'unknown')
        self.engine.match.return_value = MatchResult(POP.screen_id, .98, items[0].box, 1.)
        self.assertEqual(self.probe(extra_templates=[POP]).action, 'unknown')
        self.assertEqual(self.probe(extra_templates=[POP], allow_danger_band=True).action, 'dismissed')
        self.engine.tap.assert_called_once_with(250, 1140, asserted_screen='test.fallback', allow_danger_band=True)
        self.ocr.assert_not_called()

    def test_probe_forbid_boxes(self):
        boxes = ((534, 459, 136, 63), (352, 1042, 167, 80))

        def probe(x, y):
            button = OcrItem('OK', .99, (x-15, y-10, 30, 20))
            return self.probe(items=[button], forbid_boxes=boxes, save_sample=False)

        for x, y, w, h in boxes:
            for pos in ((x, y), (x+w-1, min(y+h-1, 1089))):
                result = probe(*pos)
                self.assertEqual((result.action, result.reason), ('unknown', '命中禁点区域'))
        self.engine.tap.assert_not_called()
        self.assertEqual(self.nav.steps, 0)
        for pos in ((670, 459), (534, 522), (519, 1042), (351, 1042)):
            self.assertEqual(probe(*pos).action, 'dismissed')
            self.engine.tap.assert_called_with(*pos, asserted_screen='test.fallback', allow_danger_band=False)
        self.assertEqual(self.nav.steps, 4)

    def test_ocr_cancellation(self):
        cancel = Event()
        self.ocr.side_effect = lambda *a, **kw: cancel.set() or [item('OK')]
        self.assertEqual(self.probe(cancel_event=cancel).action, 'unknown')
        cancel.clear()
        result = self.loop(cancel_event=cancel, fallback_after_frames=1, fallback_after_s=0)
        self.assertEqual((result.status, result.steps, self.nav.steps), ('stopped', 0, 0))
        self.assertEqual(self.ocr.call_count, 2)
        self.engine.tap.assert_not_called()

    def test_probe_template_before_guards(self):
        self.engine.match.return_value = hit(RED)
        guard = Mock()
        with self.assertRaises(RedlineViolationError):
            self.probe(forbid_words=['公告'], extra_guard=guard)
        specs = tuple(spec for spec, _ in COMMON_SAFE_POPUPS)
        self.engine.match.assert_called_once_with(self.frame, specs, redline_specs=(RED,))
        self.ocr.assert_not_called()
        guard.assert_not_called()
        self.engine.tap.assert_not_called()
        self.assertEqual(self.nav.steps, 0)

    def test_probe_redlines(self):
        verdict = check_spend_guard('補充RP')
        guard = Mock(return_value=verdict)
        self.ocr.return_value = [item('OK')]
        with self.assertRaises(RedlineViolationError) as caught:
            self.probe(extra_guard=guard)
        self.assertIs(caught.exception.verdict, verdict)
        guard.assert_called_once_with('ok', self.ocr.return_value)
        self.ocr.assert_called_once()
        for match, word, kind in ((None, '轉蛋確認', RedlineKind.GACHA_FORBIDDEN),
                                  (hit(RED), 'OK', RedlineKind.REFILL_ASK_USER),
                                  (hit(POP), '使用寶石', RedlineKind.GEM_SPEND_FORBIDDEN)):
            self.engine.match.return_value = match
            with self.assertRaises(RedlineViolationError) as caught:
                self.probe(items=[item(word)], extra_templates=[POP])
            self.assertEqual(caught.exception.verdict.kind, kind)
        self.assertEqual(self.engine.dump_failure_frames.call_count, 4)
        self.engine.tap.assert_not_called()

    def test_probe_single_ocr(self):
        self.ocr.return_value = [item('關閉')]
        result = self.probe(extra_guard=lambda text, items: None, forbid_words=['公告'], save_sample=False)
        self.assertEqual((result.action, result.sample_path), ('dismissed', None))
        self.ocr.assert_called_once_with(self.frame, reason='fallback_classify')

    def test_common_popup_before_handler_with_retry_and_opt_out(self):
        spec = COMMON_STORY_UNLOCK_TALL
        frame = story_frame()
        matcher = popup_matcher()
        handler = Mock(return_value=False)
        self.engine.capture.side_effect = [frame, frame, self.frame]
        self.engine.match.side_effect = lambda f, candidates, **kw: (
            hit(DONE) if f is self.frame else matcher.match_candidates(f, candidates, **kw))
        result = self.loop(handlers=[(spec, handler)], fallback_after_frames=1, fallback_after_s=0)
        self.assertEqual((result.status, result.steps, result.fallback_hits), ('matched', 1, 0))
        handler.assert_not_called()
        self.engine.tap.assert_called_once_with(360, 1182, asserted_screen=spec.screen_id, allow_danger_band=True)
        self.engine.capture.side_effect = [frame, self.frame]
        self.assertEqual(self.loop(handlers=[(spec, handler)], use_common_safe_popups=False).steps, 0)
        handler.assert_called_once()
        self.ocr.assert_not_called()
        self.engine.ocr_roi.assert_not_called()

    def test_claim_done_probe_and_loop_without_ocr(self):
        spec = COMMON_CLAIM_DONE_TALL
        frame = story_frame(spec)
        matcher = popup_matcher()
        self.engine.match.side_effect = lambda f, candidates, **kw: (
            hit(DONE) if f is self.frame else matcher.match_candidates(f, candidates, **kw))
        probe = self.nav.probe_unknown(frame, asserted_prefix='test', runtime_root=self.root)
        self.assertEqual((probe.action, probe.matched_label), ('dismissed', spec.screen_id))
        self.engine.tap.assert_called_once_with(360, 1182, asserted_screen=spec.screen_id, allow_danger_band=True)
        self.engine.tap.reset_mock()
        self.engine.capture.side_effect = [frame, self.frame]
        result = self.loop(fallback_after_frames=1, fallback_after_s=0)
        self.assertEqual((result.status, result.steps, result.fallback_hits), ('matched', 1, 0))
        self.engine.tap.assert_called_once_with(360, 1182, asserted_screen=spec.screen_id, allow_danger_band=True)
        self.engine.ocr_roi.assert_not_called()
        self.ocr.assert_not_called()

    def test_patrol_loop_and_probe_promote_without_ocr(self):
        matcher = popup_matcher()
        self.engine.match.side_effect = lambda f, candidates, **kw: (
            hit(DONE) if f is self.frame else matcher.match_candidates(f, candidates, **kw))
        for loop in (True, False):
            for spec, point in PATROL:
                with self.subTest(screen=spec.screen_id, loop=loop):
                    frame = story_frame(spec)
                    self.engine.tap.reset_mock()
                    self.assertNotEqual(self.nav.diagnoser.order()[0], spec.screen_id)
                    if loop:
                        self.engine.capture.side_effect = [frame, self.frame]
                        result = self.loop(fallback_after_frames=1, fallback_after_s=0)
                        self.assertEqual((result.status, result.steps, result.fallback_hits), ('matched', 1, 0))
                    else:
                        probe = self.nav.probe_unknown(frame, asserted_prefix='test', runtime_root=self.root)
                        self.assertEqual((probe.action, probe.matched_label), ('dismissed', spec.screen_id))
                    self.assertEqual(self.nav.diagnoser.order()[0], spec.screen_id)
                    self.assertEqual(self.nav.diagnoser.order().count(spec.screen_id), 1)
                    self.engine.tap.assert_called_once_with(*point, asserted_screen=spec.screen_id,
                                                            allow_danger_band=1090 <= point[1] <= 1265)
                    self.engine.ocr_roi.assert_not_called()
                    self.ocr.assert_not_called()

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

    def test_identical_misses_then_single_pixel_redline(self):
        changed = self.changed_frame()
        self.engine.capture.side_effect = [*(self.frame.copy() for _ in range(5)), changed]
        self.engine.match.side_effect = [None, hit(RED)]
        with self.assertRaises(RedlineViolationError):
            self.loop(use_common_safe_popups=False)
        self.assertEqual(self.engine.capture.call_count, 6)
        self.assertEqual(self.engine.match.call_count, 2)
        self.engine.match.assert_called_with(changed, (DONE,), redline_specs=(RED,))
        self.ocr.assert_not_called()
        self.engine.tap.assert_not_called()

    def test_landscape_clears_miss(self):
        self.engine.capture.side_effect = [self.frame, self.frame.transpose(1, 0, 2), self.frame]
        self.engine.match.side_effect = [None, hit(DONE)]
        self.assertEqual(self.loop().status, 'matched')
        self.assertEqual(self.engine.capture.call_count, 3)
        self.assertIs(self.engine.match.call_args.args[0], self.frame)

    def test_gentle_before_fallback(self):
        events = []
        self.nav.trace_logger = Mock()
        self.nav.trace_logger.recent_lines.side_effect = lambda limit: list(map(str, range(30)))[-limit:]
        self.engine.match.side_effect = lambda *a, **kw: hit(DONE) if self.engine.tap.called else None
        self.ocr.side_effect = lambda *a, **kw: events.append(('ocr', self.clock)) or [item('關閉')]
        result = self.loop(gentle_recover=lambda f: events.append(('gentle', self.clock)) or True,
                           fallback_after_frames=3, fallback_after_s=1.5)
        self.assertEqual(events, [('gentle', 1.5), ('ocr', 3.5)])
        files = sorted((self.root / 'tmp/fallback_hits').glob('*.json'))
        self.assertEqual(len(files), 2)
        for path, trigger in zip(files, ('ui_loop_gentle_recover', 'ui_loop_unknown')):
            self.assertTrue(path.with_suffix('.png').is_file())
            data = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual((data['task_id'], data['trigger_reason']), ('navigator', trigger))
            self.assertEqual(data['recent_trace'], list(map(str, range(10, 30))))
            if trigger == 'ui_loop_gentle_recover':
                self.assertEqual(data['decision']['attempt'], 1)
                self.assertEqual(data['ocr_summary'], [])
        scans = [c for c in self.engine.match.call_args_list if DONE in c.args[1]]
        self.assertEqual(len(scans), 3)
        self.assertEqual(self.engine.capture.call_count, 9)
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
