import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from maaura.runtime.context import TaskContext
from maaura.runtime.race_selector import SelectionOutcome, SelectorStatus
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.daily_race import DailyRacePlugin
from maaura.tasks.daily_race import screens as s
from maaura.tasks.daily_race.plugin import DIFFICULTIES, downgrade_difficulty
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import MatchResult, TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem

PATH = (COMMON_HOME, s.RACE_HUB, s.DAILY_HUB, s.DAILY_EVENTS, s.DAILY_DIFFICULTY,
        s.DAILY_ENTRY, s.DAILY_SELECT, s.DAILY_SELECT, s.DAILY_BATCH_CONFIRM)
RESET = datetime(2026, 12, 27, 5)


class DailyRaceTest(unittest.TestCase):
    def play(self, frames=PATH, tickets=('3', '3'), verified=False, entry='一併參賽', button=False,
             manual=False, result='WIN', selected=SelectorStatus.SELECTED, dialog=None, popup=(), row_misses=0,
             hub_count='6/6', top_count=None, **settings):
        plugin = DailyRacePlugin()
        engine = self.engine = Mock()
        engine.capture.side_effect = frames

        def ocr(frame, roi, *, only_rec):
            if roi == s.LOWER_ROWS and engine.ocr_roi.call_count <= row_misses:
                return ()
            if frame is None:
                return ()
            if isinstance(frame, np.ndarray):
                self.assertIs(only_rec, True)
                return dialog[roi] if dialog else ()
            text = result if roi == s.SUMMARY_RANKS else settings['difficulty'].upper()
            return (OcrItem(text, .99, (90, 1010, 100, 25)),)

        engine.ocr_roi.side_effect = ocr
        labels = entry if isinstance(entry, tuple) else (entry,)
        answers = iter((*tickets, '確認') if button else (*labels, *tickets, '確認'))
        def read(frame, roi, *, only_rec):
            self.assertTrue(only_rec)
            if roi == s.HUB_TICKETS:
                return hub_count
            if roi == s.DIFFICULTY_TICKETS:
                return top_count
            return next(answers)
        engine.ocr_roi_text.side_effect = read
        self.clicks = []
        engine.tap.side_effect = lambda x, y, **kw: self.clicks.append((x, y))

        def match(frame, candidates, *, redline_specs):
            self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
            if frame is None or isinstance(frame, np.ndarray) or (frame == s.DAILY_SELECT and frame not in candidates):
                return None
            if candidates == (s.ENTRY_RACE_BUTTON, s.ENTRY_BUTTON_LAYOUT):
                self.assertIs(frame, s.DAILY_ENTRY)
                if button == 'dim':
                    return MatchResult(candidates[1].screen_id, 1, (468, 1163, 100, 38), 1, False)
                return MatchResult(candidates[0].screen_id, 1, (468, 1163, 100, 38), 1, False) if button else None
            spec = next(t for t in (*redline_specs, *candidates) if t.screen_id == frame.screen_id)
            return MatchResult(spec.screen_id, 1, spec.anchors[0].roi, 1, spec.is_redline)

        engine.match.side_effect = match
        engine.perf.fullscreen_ocr_calls = 0
        engine.dump_failure_frames.return_value = ()
        engine.fullscreen_ocr_fallback.return_value = popup
        clock = Mock(return_value=0)
        def advance(_):
            clock.return_value += 1
        nav = Navigator(engine, redline_specs=COMMON_REDLINE_SPECS, sleep_fn=advance, monotonic_fn=clock)
        self.tap_and_wait = Mock(wraps=nav.tap_and_wait)
        nav.tap_and_wait = self.tap_and_wait
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctx = TaskContext(plugin.id, plugin.default_settings() | {'dry_run': True} | settings, engine, nav, None,
                          self.root, allow_unverified=manual)
        selector = patch('maaura.tasks.daily_race.runner.select_best_runner', return_value=SelectionOutcome(selected, None))
        with patch('maaura.tasks.daily_race.runner.time', monotonic=clock, sleep=advance), \
                selector as self.select, patch.object(DailyRacePlugin, 'verified', verified), patch('maaura.tasks.daily_race.runner.now_local',
                                                             return_value=datetime(2026, 12, 26, 12)):
            return plugin.run(ctx)

    def test_empty_tickets_before_tap(self):
        for frames, clicks in [((s.DAILY_HUB,), 0), ((s.DIFFICULTY_LAYOUT,), 0),
                               ((*PATH[:4], s.DIFFICULTY_LAYOUT), 4)]:
            result = self.play(frames, hub_count='0 / 6' if len(frames) == 1 else None, top_count='0／6')
            self.assertEqual((result.status, result.next_run), (Status.SKIPPED, RESET))
            self.assertFalse(result.payload['spend_attempted'])
            self.assertEqual(len(self.clicks), clicks)
            self.engine.fullscreen_ocr_fallback.assert_not_called()
            self.engine.dump_failure_frames.assert_not_called()
        for text in ('016', '10/6', '0/60', None):
            self.assertIn('dry_run', self.play((s.DIFFICULTY_LAYOUT, *PATH), top_count=text, hub_count=text).reason)

    def test_dim_after_summary_and_entry(self):
        result = self.play((*PATH, s.DAILY_SUMMARY, s.DIFFICULTY_LAYOUT, COMMON_HOME),
                           manual=True, enabled=True, dry_run=False)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.clicks[-1], (355, 1215))
        result = self.play((*PATH[:5], *([s.DAILY_ENTRY] * 20)), button='dim')
        self.assertEqual(result.status, Status.RECOVERABLE)
        self.assertEqual(len(self.clicks), 5)

    def test_batch_confirm_rejects_each_dim_anchor(self):
        matcher = TemplateMatcher()
        spec = s.DAILY_BATCH_CONFIRM
        frame = np.zeros((1280, 720, 3), np.uint8)
        rng = np.random.default_rng(12)
        for anchor in spec.anchors:
            x, y, w, h = anchor.roi
            tile = rng.integers(80, 255, (h-10, w-10, 3), dtype=np.uint8)
            matcher.register_template_array(anchor.template, tile)
            frame[y+5:y+h-5, x+5:x+w-5] = tile
        self.assertGreater(matcher.match_screen(frame, spec).score, .99)
        for anchor in spec.anchors:
            with self.subTest(template=anchor.template):
                x, y, w, h = anchor.roi
                dim = frame.copy()
                dim[y:y+h, x:x+w] = frame[y:y+h, x:x+w] * .63
                self.assertIsNone(matcher.match_screen(dim, spec))

    def test_dim_difficulty_is_layout_only(self):
        matcher = TemplateMatcher()
        spec = s.DAILY_DIFFICULTY
        rng = np.random.default_rng(12)
        for anchor in spec.anchors + spec.alternatives:
            frame = np.zeros((1280, 720, 3), np.uint8)
            x, y, w, h = anchor.roi
            tile = rng.integers(80, 255, (h-10, w-10, 3), dtype=np.uint8)
            matcher.register_template_array(anchor.template, tile)
            frame[y+5:y+h-5, x+5:x+w-5] = tile
            self.assertGreater(matcher.match_screen(frame, spec).score, .99)
            dim = (frame * .63).astype(np.uint8)
            self.assertIsNone(matcher.match_screen(dim, spec))
            self.assertGreater(matcher.match_screen(dim, s.DIFFICULTY_LAYOUT).score, .99)

    def test_fallback_sample_and_continue(self):
        frame = np.full((1280, 720, 3), 125, np.uint8)
        popup = [OcrItem('活動公告', .99, (200, 300, 120, 40)), OcrItem('關閉', .99, (300, 800, 100, 40))]
        for prefix, suffix in [(PATH[:2], (*PATH[2:], s.DAILY_SUMMARY, COMMON_HOME)),
                               ((*PATH, s.DAILY_SUMMARY), (COMMON_HOME,))]:
            result = self.play((*prefix, frame, frame, frame, *suffix), popup=popup, manual=True,
                               enabled=True, dry_run=False)
            self.assertEqual(result.status, Status.SUCCESS)
            self.assertEqual(self.clicks.count((350, 820)), 1)
            self.assertEqual(self.clicks.count((516, 819)), 1)
            self.assertEqual(len(list((self.root / 'tmp/fallback_hits').glob('*.png'))), 1)
            self.engine.fullscreen_ocr_fallback.assert_called_once()

    def test_fallback_stop_and_service(self):
        frame = np.full((1280, 720, 3), 125, np.uint8)
        for title, label, status in [('消耗寶石', 'OK', Status.BLOCKED_REDLINE), ('恢復藥', 'OK', Status.BLOCKED_REDLINE),
                                     ('抽轉蛋', 'OK', Status.BLOCKED_REDLINE),
                                     ('購買', 'OK', Status.RECOVERABLE), ('再次參賽', 'OK', Status.RECOVERABLE),
                                     ('取消', '確定', Status.RECOVERABLE), ('连接失败', 'OK', Status.RECOVERABLE),
                                     ('新版本', '前往商店', Status.APP_UPDATE_REQUIRED),
                                     ('服务器维护', '确定', Status.MAINTENANCE), ('公告', '未知', Status.RECOVERABLE)]:
            with self.subTest(title=title):
                popup = [OcrItem(title, .99, (100, 800, 100, 40)), OcrItem(label, .99, (470, 800, 100, 40))]
                frames = 8 if status == Status.RECOVERABLE and title != '连接失败' else 3
                self.assertEqual(self.play([frame]*frames, popup=popup).status, status)
                self.assertEqual(self.engine.capture.call_count, frames)
                self.assertFalse(self.clicks)
        frame[1150:1160, 300:400] = 255
        popup = [OcrItem('關閉', .99, (300, 1140, 100, 40))]
        self.assertEqual(self.play([frame]*8, popup=popup).status, Status.RECOVERABLE)
        self.assertFalse(self.clicks)

    def test_unknown_then_target(self):
        frame = np.full((1280, 720, 3), 236, np.uint8)
        popup = [OcrItem('購買', .99, (100, 800, 100, 40)), OcrItem('OK', .99, (470, 800, 100, 40))]
        self.play()
        expected = self.clicks
        self.assertIn('dry_run', self.play((frame,) * 6 + PATH, popup=popup).reason)
        self.assertEqual(self.clicks, expected)
        self.assertEqual(self.engine.fullscreen_ocr_fallback.call_count, 2)

    def test_wait_then_post_spend_connection_error(self):
        frame = np.full((1280, 720, 3), 125, np.uint8)
        label = OcrItem('Connecting', .99, (300, 800, 100, 40))
        self.assertIn('dry_run', self.play((frame, frame, frame, *PATH), popup=[label]).reason)
        label = OcrItem('连接失败', .99, (300, 800, 100, 40))
        result = self.play((*PATH, s.DAILY_SUMMARY, frame, frame, frame), popup=[label], manual=True,
                           enabled=True, dry_run=False)
        self.assertEqual(result.status, Status.NEEDS_REVIEW)
        self.assertEqual(self.clicks.count((516, 819)), 1)

    @patch.object(Navigator, 'probe_unknown')
    def test_strict_commit_and_sale(self, classify):
        self.assertIn('dry_run', self.play().reason)
        self.assertEqual(self.play_dialog().status, Status.SKIPPED)
        self.assertEqual(self.play_dialog(spent=True).status, Status.NEEDS_REVIEW)
        self.assertEqual(self.clicks.count((516, 819)), 1)
        classify.assert_not_called()

    def test_swallowed_navigation_once(self):
        result = self.play((*([COMMON_HOME]*8), *PATH[1:]))
        self.assertIn('dry_run', result.reason)
        self.assertEqual(self.clicks.count((545, 1215)), 2)
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_select_returns_to_entry(self):
        result = self.play((*PATH[:-1], s.DAILY_ENTRY, s.DAILY_BATCH_CONFIRM), button=True)
        self.assertIn('dry_run', result.reason)
        self.select.assert_called_once()
        self.assertEqual(self.clicks[-3:], [(518, 1182), (360, 1080), (518, 1182)])

    def test_select_retry_once(self):
        frames = (*PATH[:-1], *([s.DAILY_SELECT] * 4), s.DAILY_BATCH_CONFIRM)
        self.assertIn('dry_run', self.play(frames).reason)
        self.assertEqual(self.clicks.count((360, 1080)), 2)
        self.select.assert_called_once()

    def test_timeout_spend_boundary(self):
        black = np.zeros((1280, 720, 3), dtype=np.uint8)
        for prefix, status, taps in [((), Status.RECOVERABLE, 0), (PATH[:1], Status.RECOVERABLE, 0),
                                     (PATH, Status.NEEDS_REVIEW, 1)]:
            result = self.play((*prefix, *([black] * 22)), verified=True, enabled=True, dry_run=False)
            self.assertEqual(result.status, status)
            self.assertEqual(self.clicks.count((516, 819)), taps)

    def play_dialog(self, title='購買每日競賽券', body='每日競賽券不足。', cancel='取消',
                    color=(245, 245, 245), score=.99, copies=1, spent=False):
        frame = np.zeros((1280, 720, 3), dtype=np.uint8)
        frame[800:860, 80:320] = color
        rois = ((210, 385, 300, 60), (210, 585, 300, 45), (110, 800, 180, 65))
        dialog = {roi: (OcrItem(text, score, roi),) * copies for roi, text in zip(rois, (title, body, cancel), strict=True)}
        prefix = PATH if spent else PATH[:5]
        return self.play((*prefix, *([frame] * 22)), dialog=dialog, verified=True, enabled=True, dry_run=False)

    def test_sale_template_before_spending(self):
        frames = (*PATH[:5], s.DAILY_SALE_POPUP, s.DAILY_DIFFICULTY)
        result = self.play(frames, verified=True, enabled=True, dry_run=False)
        self.assertEqual((result.status, result.reason, result.next_run),
                         (Status.SKIPPED, '今日每日竞赛免费券已用完', RESET))
        self.assertFalse(result.payload['spend_attempted'])
        self.assertEqual(self.clicks[5:], [(199, 831)])
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.engine.dump_failure_frames.assert_not_called()

    def test_out_of_tickets_purchase_dialog_cancels_and_skips(self):
        result = self.play_dialog()
        self.assertEqual((result.status, result.reason, result.next_run),
                         (Status.SKIPPED, '今日每日竞赛免费券已用完', RESET))
        self.assertEqual(self.clicks[5:], [(200, 832)])
        self.engine.tap.assert_called_with(200, 832, asserted_screen='daily_race.no_tickets_cancel',
                                           allow_danger_band=False)
        self.assertEqual(self.engine.ocr_roi.call_count, 3)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_out_of_tickets_dialog_rejects_missing_anchor_or_gem(self):
        for invalid in (dict(title='購買票券'), dict(body='票券不足'), dict(cancel='OK'),
                        dict(color=(0, 245, 0)), dict(color=(0, 0, 0)), dict(score=.89),
                        dict(copies=0), dict(copies=2), dict(spent=True)):
            with self.subTest(invalid=invalid):
                result = self.play_dialog(**invalid)
                self.assertEqual(result.status, Status.NEEDS_REVIEW if 'spent' in invalid else Status.RECOVERABLE)
                self.assertNotIn((200, 832), self.clicks)
                self.engine.fullscreen_ocr_fallback.assert_called_once()
                if 'spent' in invalid:
                    self.engine.ocr_roi.assert_not_called()
        for word in ('寶石', '有償', '轉蛋', '彩虹結晶', '抽轉蛋', '恢復藥水'):
            with self.subTest(word=word):
                result = self.play_dialog(body='每日競賽券不足。' + word)
                status = Status.NEEDS_REVIEW if word in ('轉蛋', '彩虹結晶') else Status.BLOCKED_REDLINE
                self.assertEqual(result.status, status)
                self.assertEqual(self.clicks[5:], [])
                self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_dry_run(self):
        result = self.play(verified=True, enabled=True, dry_run=True)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(result.reason, 'dry_run 拦截：已核验每日免费票，参赛确认前停手')
        self.assertEqual(len(self.clicks), 7)
        self.assertEqual([c.args for c in self.engine.ocr_roi_text.call_args_list],
                         [(s.DAILY_HUB, s.HUB_TICKETS), (s.DAILY_ENTRY, (410, 1145, 220, 72)),
                          *((s.DAILY_BATCH_CONFIRM, roi) for roi in s.TICKET_ROIS)])

    def test_difficulty_resamples_without_tapping(self):
        result = self.play((*PATH[:5], *PATH[4:]), difficulty='hard', row_misses=1)
        self.assertIn('dry_run', result.reason)
        self.assertEqual(self.clicks.count((140, 1022)), 1)
        result = self.play((*PATH[:4], *([s.DAILY_DIFFICULTY]*20)), difficulty='hard', row_misses=20)
        self.assertEqual(result.status, Status.RECOVERABLE)
        self.assertEqual(len(self.clicks), 4)

    def test_entry_template(self):
        self.assertIn('dry_run', self.play(button=True).reason)
        self.engine.tap.assert_any_call(518, 1182, asserted_screen=s.DAILY_ENTRY.screen_id, allow_danger_band=True)
        self.assertEqual([c.args for c in self.engine.ocr_roi_text.call_args_list],
                         [(s.DAILY_HUB, s.HUB_TICKETS), *((s.DAILY_BATCH_CONFIRM, roi) for roi in s.TICKET_ROIS)])

    def test_entry_button(self):
        for label in ('參賽！', '选择赛马娘', '一併參賽!'):
            self.assertEqual(self.play(entry=label).status, Status.SKIPPED)
            self.engine.ocr_roi_text.assert_any_call(s.DAILY_ENTRY, (410, 1145, 220, 72), only_rec=True)
            self.engine.tap.assert_any_call(520, 1181, asserted_screen=s.DAILY_ENTRY.screen_id, allow_danger_band=True)
        for label in ('取消', '一併參賽:ON', ''):
            frames = (*PATH[:5], *([s.DAILY_ENTRY] * 20))
            self.assertEqual(self.play(frames, entry=(label,)*20).status, Status.RECOVERABLE)
            self.assertEqual(len(self.clicks), 5)
        result = self.play((*PATH[:6], *PATH[5:]), entry=('', '參賽'))
        self.assertIn('dry_run', result.reason)
        self.assertEqual(self.clicks.count((520, 1181)), 1)

    def test_live5_tickets(self):
        self.assertEqual(s.TICKET_ROIS, ((365, 701, 72, 32), (529, 840, 32, 24)))
        for held in ('6', '6/6', '6 / 6'):
            self.assertIn('dry_run', self.play(tickets=(held, '6')).reason)
        for cost in ('', '0', '7', '6/6'):
            self.assertIn('票数不可读', self.play(tickets=('6/6', cost)).reason)

    def test_ticket_gate(self):
        for tickets in [('0', '1'), (None, '1'), ('1', ''), ('2', '3'), ('3', '0'), ('1/3', '1')]:
            result = self.play(tickets=tickets, verified=True, enabled=True, dry_run=False)
            self.assertEqual((result.status, result.next_run), (Status.SKIPPED, RESET))
            self.assertEqual(len(self.clicks), 7)
        for verified, enabled in [(False, True), (True, False)]:
            self.assertEqual(self.play(verified=verified, enabled=enabled, dry_run=False).status, Status.SKIPPED)
            self.assertEqual(len(self.clicks), 7)

    def test_split_holdings(self):
        tickets = ('616', '6', '6', '6', '6／6', '消耗')
        self.assertIn('dry_run', self.play(tickets=tickets).reason)
        for i, invalid in [(2, '5'), (3, ''), (4, '616'), (5, '購入')]:
            bad = (*tickets[:i], invalid, *tickets[i+1:])
            self.assertIn('票数不可读', self.play(tickets=bad, manual=True, enabled=True, dry_run=False).reason)
            self.assertEqual(len(self.clicks), 7)
        self.play((*PATH, s.DAILY_SUMMARY, COMMON_HOME), tickets=tickets, manual=True, enabled=True,
                  difficulty='extreme', dry_run=False)
        self.assertEqual(self.clicks[7], (516, 819))

    def test_summary_sale_date_home(self):
        frames = (*PATH, s.DAILY_SUMMARY, s.DAILY_SALE_POPUP, s.DATE_CHANGED, s.DAILY_EVENTS, COMMON_HOME)
        result = self.play(frames, verified=True, enabled=True, dry_run=False, event='jupiter', difficulty='very_hard')
        self.assertEqual((result.status, result.next_run), (Status.SUCCESS, RESET))
        self.assertEqual(self.clicks[3:5], [(306, 801), (144, 882)])
        self.assertEqual(self.clicks[-4:], [(360, 1180), (199, 831), (360, 833), (355, 1215)])
        home = self.tap_and_wait.call_args
        self.assertEqual(home.args[0], (355, 1215))
        self.assertIn(COMMON_HOME, home.args[1])
        self.assertEqual(home.kwargs['timeout_s'], 20)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.assertIs(DailyRacePlugin.verified, True)

    def test_redline(self):
        for spec in COMMON_REDLINE_SPECS:
            self.assertEqual(self.play([spec]).status, Status.BLOCKED_REDLINE)
            self.assertFalse(self.clicks)
            self.engine.dump_failure_frames.assert_called_once()
        self.assertEqual(self.play(tickets=('3', '使用寶石購買競賽券')).status, Status.BLOCKED_REDLINE)
        self.engine.dump_failure_frames.assert_called_once()
        self.assertEqual(len(self.clicks), 7)

    def test_sale_returns_to_difficulty_without_reentry(self):
        frames = (*PATH, s.DAILY_SUMMARY, s.DAILY_SALE_POPUP, s.DAILY_DIFFICULTY, COMMON_HOME)
        result = self.play(frames, manual=True, enabled=True, dry_run=False, difficulty='extreme')
        self.assertEqual((result.status, result.next_run), (Status.SUCCESS, RESET))
        self.assertEqual(self.clicks[-4:], [(516, 819), (360, 1180), (199, 831), (355, 1215)])
        self.assertEqual(self.clicks.count((516, 819)), 1)

    def test_degrade(self):
        self.assertEqual(DIFFICULTIES, ('extreme', 'very_hard', 'hard', 'normal'))
        for d, lower in zip(DIFFICULTIES, (*DIFFICULTIES[1:], None), strict=True):
            self.assertEqual(downgrade_difficulty(d), lower)
            result = self.play((*PATH, s.DAILY_SUMMARY, COMMON_HOME), manual=True, enabled=True,
                               dry_run=False, difficulty=d, result='第2名')
            self.select.assert_called_once()
            self.assertEqual(result.status, Status.SUCCESS if lower else Status.NEEDS_REVIEW)
            self.assertEqual(result.payload['alert']['level'], 'warning' if lower else 'error')
            if lower:
                self.assertEqual(result.payload['persist_settings'], {'difficulty': lower})
        result = self.play(selected=SelectorStatus.NO_QUALIFIED_RUNNER)
        self.assertEqual((result.status, result.payload['alert']['level']), (Status.NEEDS_REVIEW, 'error'))

    def test_schema(self):
        plugin = DailyRacePlugin()
        raw = plugin.default_settings()
        self.assertEqual(plugin.validate_settings(raw), dict(enabled=False, dry_run=False, event='moon', difficulty='extreme'))
        self.assertEqual({f['key']: f['type'] for f in plugin.settings_schema()},
                         dict(enabled='bool', dry_run='bool', event='select', difficulty='select'))
        for bad in [None, {}, raw | dict(enabled=1), raw | dict(dry_run='false'), raw | dict(extra=True),
                    raw | dict(event='mars'), raw | dict(difficulty='easy')]:
            with self.assertRaises(ValueError):
                plugin.validate_settings(bad)
