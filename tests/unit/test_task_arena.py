from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import ResourceLedger
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.arena import ArenaPlugin, screens as arena
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import MatchResult, TemplateMatcher, to_gray_f32
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem

START = ['common.home', 'arena.race', 'arena.lobby']
ROUND = ['arena.' + name for name in 'select entry item_select result win win_detail reward done race_end lobby'.split()]


class ArenaTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plugin = ArenaPlugin()
        engine = self.engine = Mock()
        engine.perf = PerfCounter()
        engine.dump_failure_frames.return_value = ()
        engine.read_rp.return_value = (4, 5)
        engine.ocr_roi.return_value = [OcrItem('隊伍競技場', 1., (50, 350, 200, 60))]
        engine.ocr_roi_text.side_effect = lambda frame, roi, **kw: {
            (460, 878, 100, 39): '參賽！', (448, 915, 130, 31): '消耗RP1'}[roi]
        self.ctx = TaskContext('arena', self.plugin.default_settings(), engine, Navigator(engine),
                               ResourceLedger(runtime_root=tmp.name), Path(tmp.name))
        self.ctx.settings.update(enabled=True, dry_run=False)

    def play(self, frames, *, fallback_calls=0, **settings):
        self.ctx.settings.update(settings)
        screens = iter(frames)

        def capture(*, tag):
            self.engine.perf.captures += 1
            self.current = next(screens)
            if isinstance(self.current, np.ndarray):
                return self.current
            frame = np.zeros((1280, 720, 3), dtype=np.uint8)
            if self.current == 'transition':
                frame.fill(236)
            if self.current == 'popup':
                frame.fill(125)
                frame[1150:1160, 300:400] = 255
            if self.current in ('common.race_skip', 'arena.item_select', 'arena.done'):
                frame[1192:1254, 532:592] = 255
            if self.current == 'reward_glitter':
                frame[1140:1210, 220:500] = (21, 195, 112)
            if self.current == 'arena.win_detail':
                frame[1225, 300] = (21, 195, 112)
            elif self.current == 'dual':
                frame[1225, 300], frame[1225, 580] = (165, 121, 247), (52, 208, 140)
            return frame

        self.engine.capture.side_effect = capture

        def match(frame, expected, *, redline_specs):
            self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
            if isinstance(self.current, np.ndarray):
                return matcher.match_candidates(frame, expected, redline_specs=redline_specs)
            if expected == (arena.ARENA_CARD,):
                if self.current == 'arena.race':
                    return MatchResult('arena.card', 1, (128, 902, 166, 40), 1, False)
                return None
            if expected == (arena.SUMMARY_CONTINUE,):
                return arena.SUMMARY_CONTINUE if self.current == 'arena.summary' else None
            if self.current == 'title_only':
                return arena.ARENA_RACE if arena.ARENA_RACE in expected else None
            if self.current in ('loading', 'reward_glitter', 'popup', 'transition'):
                return None
            sid = 'arena.win_detail' if self.current in ('early', 'dual') else self.current
            if sid in ('arena.race', 'arena.lobby', 'arena.select', 'arena.item_select') and all(p.screen_id != sid for p in expected):
                return None
            return next(p for p in (*redline_specs, *expected) if p.screen_id == sid)

        matcher = TemplateMatcher()
        self.engine.match.side_effect = match
        result = self.plugin.run(self.ctx)
        self.taps = [call.args for call in self.engine.tap.call_args_list]
        self.assertEqual(self.engine.fullscreen_ocr_fallback.call_count, fallback_calls)
        return result

    def delayed(self, frames, popups, step=4):
        self.engine.reset_mock()
        self.engine.fullscreen_ocr_fallback.side_effect = popups
        clock = Mock(return_value=0)
        def advance(_):
            clock.return_value += step
        self.ctx = replace(self.ctx, navigator=Navigator(self.engine, sleep_fn=advance, monotonic_fn=clock))
        with patch('maaura.tasks.arena.runner.time.monotonic', clock), \
                patch('maaura.tasks.arena.runner.time.sleep', advance):
            return self.play(frames, fallback_calls=len(popups))

    def test_fallback_sample_and_continue(self):
        popup = [OcrItem('活動公告', .99, (200, 300, 120, 40)), OcrItem('關閉', .99, (300, 800, 100, 40))]
        frames = START[:1] + ['popup'] * 3 + START[1:] + ROUND
        result = self.delayed(frames, [popup], step=2)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps[1], (350, 820))
        self.assertEqual(len(list((self.ctx.runtime_root / 'tmp/fallback_hits').glob('*.png'))), 1)
        self.assertEqual(self.delayed(START[:1] + ['popup'] * 3 + START[1:] + ROUND, [], step=.5).status,
                         Status.SUCCESS)

    def test_fallback_stop_and_service(self):
        for title, button, status in [('消耗寶石', 'OK', Status.BLOCKED_REDLINE), ('恢復藥', 'OK', Status.BLOCKED_REDLINE),
                                      ('抽轉蛋', 'OK', Status.BLOCKED_REDLINE),
                                      ('購買', 'OK', Status.RECOVERABLE), ('再次參賽', 'OK', Status.RECOVERABLE),
                                      ('取消', '確定', Status.RECOVERABLE), ('连接失败', 'OK', Status.RECOVERABLE),
                                      ('新版本', '前往商店', Status.APP_UPDATE_REQUIRED),
                                      ('服务器维护', '确定', Status.MAINTENANCE), ('公告', '未知', Status.RECOVERABLE)]:
            with self.subTest(title=title):
                items = [OcrItem(title, .99, (100, 800, 100, 40)), OcrItem(button, .99, (470, 800, 100, 40))]
                wait = status == Status.RECOVERABLE and title != '连接失败'
                result = self.delayed(['popup'] * (22 if wait else 3), [items] * (7 if wait else 1), step=2)
                self.assertEqual(result.status, status)
                self.assertFalse(self.taps)
        result = self.delayed(['popup'] * 22, [[OcrItem('關閉', .99, (300, 1140, 100, 40))]] * 7, step=2)
        self.assertEqual(result.status, Status.RECOVERABLE)
        self.assertFalse(self.taps)

    def test_unknown_transition_then_target(self):
        self.delayed(START + ROUND, [])
        expected = self.taps
        transition = [OcrItem('党賽', .779, (0, 0, 80, 30))]
        result = self.delayed(['transition'] * 9 + START + ROUND, [transition] * 3, step=2)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps, expected)

    def test_wait_then_post_spend_connection_error(self):
        frames = START + ROUND[:4] + ['popup'] * 39
        popups = [[OcrItem(label, .99, (300, 800, 100, 40))] for label in ('Connecting', '连接失败')]
        result = self.delayed(frames, popups, step=1)
        self.assertEqual((result.status, result.spent_rp), (Status.NEEDS_REVIEW, 1))
        self.assertEqual(self.taps.count((505, 905)), 1)

    @patch.object(Navigator, 'probe_unknown')
    def test_no_fallback_around_commit(self, classify):
        for n, status in [(2, Status.RECOVERABLE), (3, Status.NEEDS_REVIEW)]:
            result = self.delayed(START + ROUND[:n] + ['popup'] * 10, [[OcrItem('關閉', .99, (300, 800, 100, 40))]])
            self.assertEqual(result.status, status)
            self.assertEqual(self.taps.count((505, 905)), n-2)
            self.assertNotIn((350, 820), self.taps)
            classify.assert_not_called()

    def test_swallowed_opponent_tap_retries_once(self):
        self.ctx.settings.update(opponent_slot=3)
        attempts = []
        def record(x, y, **kwargs):
            if (x, y) == (135, 980):
                self.assertEqual(kwargs, dict(asserted_screen='arena.select', allow_danger_band=False))
                attempts.append(self.engine.capture.call_count)
        self.engine.tap.side_effect = record
        frames = START + ['arena.select'] * 5 + ROUND[1:2] + ['arena.item_select'] * 4 + ROUND[3:]
        result = self.delayed(frames, [])
        self.assertEqual(attempts, [4, 6])
        self.assertEqual(self.taps.count((505, 905)), 1)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))

    def test_vs_transition_never_taps_back(self):
        items = [OcrItem('返回', .99, (35, 1059, 80, 40)),
                 OcrItem('第1競賽 長距離', .99, (20, 320, 250, 40)),
                 OcrItem('RP 1/5', .99, (480, 140, 110, 40))]
        result = self.delayed(START + ROUND[:1] + ['popup'] * 3 + ROUND[1:], [items], step=2)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertNotIn((75, 1079), self.taps)

    def test_weekly_rewards(self):
        first = [OcrItem('CLASS 維持', .99, (150, 200, 220, 40)), OcrItem('獲得報酬', .99, (180, 450, 200, 40)),
                 OcrItem('繼續', .90, (310, 1160, 100, 40))]
        second = [OcrItem('領取完畢', .99, (210, 450, 200, 40)), OcrItem('關閉', .98, (300, 800, 90, 40))]
        result = self.delayed(START[:2] + ['popup'] * 6 + START[2:] + ROUND, [first, second])
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps[2:4], [(360, 1180), (345, 820)])

    def test_high_score_then_promotion(self):
        score = [OcrItem('更新高分紀錄！', .9488, (170, 400, 380, 68)),
                 OcrItem('第8,130名', .985, (180, 501, 356, 87)),
                 OcrItem('1,223,877 pt', .9945, (205, 621, 320, 63))]
        promotion = [OcrItem('CLASS 晉級', .99, (150, 200, 220, 40)),
                     OcrItem('首次晉級報酬', .99, (180, 450, 200, 40)),
                     OcrItem('繼續', .99, (310, 1160, 100, 40))]
        result = self.delayed(START + ROUND[:4] + ['loading'] * 19 + ROUND[4:], [score, promotion])
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps[7:9], [(360, 640), (360, 1179)])

    def test_high_score_guards(self):
        title = OcrItem('更新高分纪录！', .95, (170, 400, 380, 68))
        points = OcrItem('1,223,877 pt', .99, (205, 621, 320, 63))
        spend = OcrItem('消耗RP1', .99, (450, 910, 130, 30))
        for popup in ([title], [title, points, spend], [title, OcrItem('123 pt', .89, points.box)]):
            result = self.delayed(START + ROUND[:4] + ['loading'] * 11, [popup])
            self.assertEqual(result.status, Status.NEEDS_REVIEW)
            self.assertNotIn((360, 640), self.taps)
        self.delayed(START + ROUND[:2] + ['loading'] * 6, [[title, points]])
        self.assertNotIn((360, 640), self.taps)

    def test_unsafe_weekly_rewards(self):
        for word in ('再次參賽', '回復RP', '寶石', '關閉', '確認', '确认', '返回'):
            popup = [OcrItem('CLASS 維持', .99, (150, 200, 220, 40)), OcrItem(word, .99, (100, 800, 120, 40)),
                     OcrItem('繼續', .98, (310, 1160, 100, 40))]
            blocked = word in ('回復RP', '寶石')
            result = self.delayed(START[:2] + ['popup'] * 7, [popup] * (1 if blocked else 2))
            self.assertEqual(result.status, Status.BLOCKED_REDLINE if blocked else Status.RECOVERABLE)
            self.assertEqual(self.taps, [(545, 1215), (211, 852)])

    def test_promotion_two_buttons_never_tapped(self):
        popup = [OcrItem('CLASS 晉級', .99, (150, 200, 220, 40)),
                 OcrItem('首次晉級報酬', .99, (180, 450, 200, 40)),
                 OcrItem('確認', .99, (100, 800, 120, 40)), OcrItem('繼續', .99, (310, 1160, 100, 40))]
        result = self.delayed(START[:2] + ['popup'] * 7, [popup]*2)
        self.assertEqual(result.status, Status.RECOVERABLE)
        self.assertEqual(self.taps, [(545, 1215), (211, 852)])

    def test_retry_entrance_once(self):
        card = [OcrItem('降級區間內', .98, (153, 792, 140, 36)), OcrItem('隊伍競技場', .99, (134, 905, 154, 34))]
        self.engine.ocr_roi.return_value = card
        result = self.delayed(START[:2] + ['arena.race'] * 3 + START[2:] + ROUND, [])
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(self.taps.count((211, 852)), 2)

    def test_lobby_retry_once_before_spend(self):
        frames = START + ['arena.lobby'] * 4 + ROUND[:3] + ['arena.item_select'] * 3 + ROUND[3:]
        result = self.delayed(frames, [])
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps.count((360, 843)), 2)
        self.assertEqual(self.engine.tap.call_args_list[3].kwargs,
                         dict(asserted_screen='arena.lobby', allow_danger_band=False))
        self.assertEqual(self.taps.count((505, 905)), 1)

    def test_timeout_spend_boundary(self):
        for prefix, status, taps in [([], Status.RECOVERABLE, 0), (START + ROUND[:3], Status.NEEDS_REVIEW, 1)]:
            result = self.delayed(prefix + ['loading'] * 11, [[]])
            self.assertEqual((result.status, result.spent_rp), (status, 0))
            self.assertEqual(self.taps.count((505, 905)), taps)

    def test_color_anchors(self):
        matcher = TemplateMatcher()
        for spec in (arena.ARENA_RESULT, arena.ARENA_ENTRY, arena.ARENA_DONE, arena.ARENA_RACE_END, arena.ARENA_REWARD):
            a = spec.anchors[0]
            self.assertEqual(a.offset, (6, 6))
            x, y = a.roi[:2]
            with Image.open(matcher.templates_root / a.template) as image:
                bgr = np.asarray(image.convert('RGB'))[:, :, ::-1]
                gray = np.asarray(image.convert('L'))[:, :, None]
            h, w = bgr.shape[:2]
            frame = np.zeros((1280, 720, 3), np.uint8)
            for sample, accepted in ((bgr, True), (gray, False), (bgr // 2, False)):
                frame[y:y+h, x-5:x-5+w] = sample
                score, _ = matcher.match_anchor(to_gray_f32(frame), a, frame_bgr=frame)
                self.assertEqual(score >= a.threshold, accepted, a.template)

    def test_transition_budget(self):
        now = 0.
        def advance(seconds):
            nonlocal now
            now += seconds

        def frames():
            yield START[0]
            for page in START[1:] + ROUND[:4] + ['arena.summary'] + ROUND[5:]:
                end = now + (20 if page == 'arena.summary' else 2.5)
                while now < end:
                    yield 'popup'
                yield page

        nav = Navigator(self.engine, sleep_fn=advance, monotonic_fn=lambda: now)
        self.ctx = replace(self.ctx, navigator=nav)
        self.engine.ocr_roi.side_effect = lambda frame, roi, **kw: (
            [OcrItem('繼續', .99, roi)] if roi == (210, 1060, 300, 100) else self.engine.ocr_roi.return_value)
        with patch.object(nav, 'ui_loop', wraps=nav.ui_loop) as loop, patch('maaura.tasks.arena.runner.time') as timer:
            timer.monotonic.side_effect = lambda: now
            timer.sleep.side_effect = advance
            result = self.play(frames())
        self.assertEqual([c.args[0][0] for c in loop.call_args_list],
                         [arena.ARENA_RACE, arena.ARENA_LOBBY, arena.ARENA_ENTRY])
        self.assertEqual((result.status, result.spent_rp, result.perf.fullscreen_ocr_calls), (Status.SUCCESS, 1, 0))
        self.assertEqual(result.perf.captures, 257)
        self.assertEqual(self.taps.count((505, 905)), 1)
        self.assertNotIn((190, 1179), self.taps)

    def test_count(self):
        result = self.play(START + ROUND, opponent_slot=2)
        self.assertEqual((result.status, result.spent_rp, result.perf.fullscreen_ocr_calls), (Status.SUCCESS, 1, 0))
        self.assertEqual(self.taps, [(545, 1215), (211, 852), (360, 843), (135, 670), (357, 1085),
                                    (505, 905), (360, 1180), (360, 640), (359, 1173), (360, 1179),
                                    (573, 1179), (79, 1163)])

    @patch('maaura.tasks.arena.runner.time.sleep')
    def test_race_skip_only_after_result(self, sleep):
        result = self.play(START + ROUND[:4] + ['common.race_skip'] * 2 + ROUND[4:])
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps.count((561, 1223)), 1)
        index = self.taps.index((561, 1223))
        self.assertEqual(self.taps[index-1:index+2], [(360, 1180), (561, 1223), (360, 640)])
        self.assertEqual(self.engine.tap.call_args_list[index].kwargs,
                         dict(asserted_screen='common.race_skip', allow_danger_band=True))
        for call in self.engine.match.call_args_list:
            ids = [s.screen_id for s in call.args[1]]
            if 'arena.item_select' in ids:
                self.assertNotIn('common.race_skip', ids)
            if 'arena.done' in ids and 'common.race_skip' in ids:
                self.assertLess(ids.index('arena.done'), ids.index('common.race_skip'))

    def test_reward_glitter(self):
        title, button = (200, 80, 320, 95), (290, 1148, 140, 56)

        def read(frame, roi, *, only_rec):
            if roi == (10, 232, 700, 800):
                return self.engine.ocr_roi.return_value
            self.assertTrue(only_rec)
            text = {title: heading, button: label}[roi]
            return [OcrItem(text, score, roi)] if text else []

        self.engine.ocr_roi.side_effect = read
        for heading, label, score, green, accepted, blocked in (
            ('勝利報酬', '繼續', .99, True, True, False),
            ('胜利报酬', '继续', .90, True, True, False),
            ('', '繼續', .99, True, False, False),
            ('勝利報酬', '', .99, True, False, False),
            ('勝利報酬', '繼續', .99, False, False, False),
            ('勝利報酬', '繼續', .89, True, False, False),
            ('消耗寶石', '繼續', .99, True, False, True),
            ('勝利報酬', '消耗寶石', .99, True, False, True),
        ):
            with self.subTest(heading=heading, label=label, green=green, score=score):
                missed = 'reward_glitter' if green else 'loading'
                result = self.delayed(START + ROUND[:6] + [missed] * 2 + ROUND[7:], [], step=1.5)
                self.assertEqual(result.status, Status.BLOCKED_REDLINE if blocked else Status.SUCCESS)
                self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
                taps = [c.args for c in self.engine.tap.call_args_list if c.kwargs['asserted_screen'] == 'arena.reward']
                self.assertEqual(taps, [(360, 1175)] if accepted else [])

    def test_cloud_and_glitter(self):
        title, venue, result = (260, 185, 200, 50), (10, 155, 220, 55), (265, 1140, 225, 76)
        labels = {title: '選擇對戰對手', venue: '隊伍競技場', result: '觀看所有競賽結果'}

        def read(frame, roi, *, only_rec):
            if roi == (10, 232, 700, 800):
                return self.engine.ocr_roi.return_value
            self.assertEqual(only_rec, roi != venue)
            return [OcrItem(labels[roi], .90, roi)] if roi != missing else []

        self.engine.ocr_roi.side_effect = read
        for missing in (title, venue, None):
            frames = START + ['loading'] * 2 + (ROUND[1:] if missing else ROUND[1:3] + ['loading'] * 2 + ROUND[4:])
            outcome = self.delayed(frames, [], step=1.5)
            self.assertEqual((outcome.status, outcome.perf.fullscreen_ocr_calls), (Status.SUCCESS, 0))
            self.assertEqual(self.taps[3], (357, 1085) if missing else (135, 980))
            self.assertEqual(self.taps.count((360, 1180)), 1)
        labels[result] = '消耗寶石觀看所有競賽結果'
        outcome = self.delayed(START + ROUND[:3] + ['loading'] * 2, [], step=1.5)
        self.assertEqual(outcome.status, Status.BLOCKED_REDLINE)
        self.assertNotIn((360, 1180), self.taps)

    @patch('maaura.tasks.arena.runner.time')
    def test_skip_cooldown_and_limit(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .06
        times = []
        def tap(x, y, **kw):
            if (x, y) == (561, 1223):
                times.append(timer.monotonic())
        self.engine.tap.side_effect = tap
        result = self.play(START + ROUND[:4] + ['common.race_skip'] * 120 + ROUND[4:])
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual([c.args for c in timer.sleep.call_args_list], [(.15,)] * 94 + [(.25,)] * 26)
        self.assertEqual((times[:2], len(times)), ([0, .6], 10))
        self.assertTrue(all(b - a >= .6 for a, b in zip(times, times[1:])))

    def test_drain(self):
        frames = ['arena.done_single' if p == 'arena.done' else p for p in ROUND]
        result = self.play(START + frames * 3, mode='drain', reserve_rp=1)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 3))
        self.assertEqual(result.payload, dict(planned=3, completed=3))
        self.assertEqual(result.next_run, self.ctx.ledger.load().rp_at + timedelta(hours=2))
        self.assertEqual(self.taps.count((360, 1188)), 3)
        self.assertNotIn((190, 1179), self.taps)

    def test_safe_defaults(self):
        defaults = self.plugin.default_settings()
        self.assertIs(defaults['enabled'], False)
        self.assertIs(defaults['dry_run'], False)
        result = self.play(START + ROUND[:3], **defaults)
        self.assertEqual((result.status, result.spent_rp), (Status.SKIPPED, 0))
        self.assertNotIn((505, 905), self.taps)

    @patch.object(ArenaPlugin, 'verified', False)
    def test_dry_run_and_unverified(self):
        self.assertIs(self.ctx.allow_unverified, False)
        for dry in (True, False):
            result = self.play(START + ROUND[:3], dry_run=dry)
            self.assertEqual((result.status, result.spent_rp), (Status.SKIPPED, 0))
            self.assertEqual('dry_run' in result.reason, dry)
            self.assertNotIn((505, 905), self.taps)

    @patch.object(ArenaPlugin, 'verified', False)
    def test_manual_approval(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        result = self.play(START + ROUND)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertIn((505, 905), self.taps)

    def test_race_title_precedes_card(self):
        self.ctx.settings.update(dry_run=True)
        result = self.delayed([START[0]] + ['title_only'] * 4 + START[1:] + ROUND[:3], [], step=.25)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps[:2], [(545, 1215), (211, 852)])
        self.engine.ocr_roi.assert_not_called()

    def test_shifted_card_replay(self):
        folder = 'dumps/20270102_092836_068940_arena_stop/'
        frame = self.sample(folder + '000117.png')
        matcher = TemplateMatcher()
        hit = matcher.match_screen(frame, arena.ARENA_CARD)
        self.assertGreaterEqual(hit.score, .99)
        self.assertEqual(hit.matched_roi, (120, 902, 166, 40))
        self.assertIsNone(matcher.match_screen((frame * .63).astype(np.uint8), arena.ARENA_CARD))
        result = self.play([START[0], self.sample(folder + '000116.png'), frame, START[2], *ROUND[:3]], dry_run=True)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps[:2], [(545, 1215), (203, 852)])

    def test_lobby_is_not_card(self):
        lobby = self.sample('dumps/20270102_133019_652088_arena_stop/000753.png')
        self.assertIsNone(TemplateMatcher().match_screen(lobby, arena.ARENA_CARD))

    def sample(self, path):
        source = Path('.runtime/tmp') / path
        if source.parent.name == 'fallback_hits' and not source.is_file():
            source = source.parent / 'processed' / source.name
        if not source.is_file():
            self.skipTest(f'缺少本地离线帧 {source.name}')
        with Image.open(source) as image:
            return np.asarray(image.convert('RGB'))[:, :, ::-1].copy()

    def test_story_popup_and_card_without_ocr(self):
        from maaura.core.clock import now_local
        self.ctx.ledger.observe_rp(2, now=now_local())
        popup = self.sample('dumps/20270101_032058_149974_arena_stop/000565.png')
        card = self.sample('dumps/20270101_032130_660867_home_failed/000626.png')
        result = self.play([popup, card, 'arena.lobby', *ROUND[:3]], dry_run=True)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(self.taps[:3], [(360, 1182), (211, 852), (360, 843)])
        self.engine.ocr_roi.assert_not_called()
        self.engine.ocr_roi_text.assert_not_called()
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_summary_waits_for_green_then_lose_right(self):
        summary = self.sample('fallback_hits/1798738160134066300_safe_popup.png')
        lose = self.sample('dumps/20270101_012929_415697_home_blocked_redline/000122.png')
        early = summary.copy()
        early[1070:1155] //= 2
        result = self.play([early, summary, lose, 'arena.lobby'])
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 0))
        self.assertEqual(self.taps, [(360, 1110), (520, 1208)])
        self.engine.ocr_roi.assert_not_called()
        self.engine.ocr_roi_text.assert_not_called()

    @patch('maaura.tasks.arena.runner.time.sleep')
    def test_delayed_result_and_lose_dual(self, sleep):
        self.ctx = replace(self.ctx, allow_unverified=True)
        self.engine.ocr_roi.side_effect = lambda frame, roi, **kw: (
            [OcrItem('繼續', .98, (322, 1093, 76, 35))] if roi == (210, 1060, 300, 100)
            else self.engine.ocr_roi.return_value)
        self.engine.ocr_roi_text.side_effect = ['參賽！', '消耗RP1', '再次参賽']
        frames = START + ROUND[1:3] + ['loading'] * 10 + ['arena.result', 'arena.summary', 'early',
                  'arena.win_detail', 'arena.reward', 'dual', 'arena.lobby']
        with patch('maaura.tasks.arena.runner.time.monotonic', side_effect=range(200)):
            result = self.play(frames)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps.count((505, 905)), 1)
        self.assertEqual(self.taps[-4:], [(360, 1110), (359, 1173), (360, 1179), (573, 1179)])
        self.assertNotIn((190, 1179), self.taps)

    def test_summary_after_25_seconds(self):
        self.engine.ocr_roi.side_effect = [self.engine.ocr_roi.return_value, [OcrItem('繼續', .988, (322, 1093, 76, 35))]]
        frames = START + ROUND[:4] + ['loading'] * 5 + ['arena.summary'] + ROUND[5:]
        result = self.delayed(frames, [], step=5)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps[6:8], [(360, 1180), (360, 1110)])

    def test_resume_summary_without_rp(self):
        from maaura.core.clock import now_local
        self.ctx.ledger.observe_rp(0, now=now_local())
        self.engine.ocr_roi.return_value = [OcrItem('繼續', .988, (322, 1093, 76, 35))]
        result = self.play(['arena.summary', 'arena.reward', 'arena.done', 'arena.lobby'])
        self.assertEqual((result.status, result.spent_rp, result.payload['completed']), (Status.SUCCESS, 0, 1))
        self.assertEqual(self.taps, [(360, 1110), (360, 1179), (573, 1179)])

    def test_resume_locked_opponent(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        result = self.play(START + ROUND[1:], opponent_slot=3)
        self.assertEqual((result.status, result.spent_rp), (Status.SUCCESS, 1))
        self.assertEqual(self.taps[2:5], [(360, 843), (357, 1085), (505, 905)])
        self.assertEqual(self.taps.count((505, 905)), 1)

    def test_no_rp(self):
        self.engine.read_rp.return_value = None
        result = self.play(START[:1])
        self.assertEqual((result.status, result.reason), (Status.SKIPPED, '无法读取当前 RP，fail-closed 停手'))
        self.engine.read_rp.return_value = (0, 5)
        result = self.play(START[:1], reserve_rp=2)
        self.assertEqual(result.next_run, self.ctx.ledger.load().rp_at + timedelta(hours=6))
        self.assertFalse(self.taps)

    def test_redlines(self):
        for spec in COMMON_REDLINE_SPECS:
            self.engine.reset_mock()
            result = self.play(START + ROUND[:2] + [spec.screen_id])
            self.assertEqual(result.status, Status.BLOCKED_REDLINE)
            self.engine.dump_failure_frames.assert_called_once()
            self.assertEqual(self.taps[-1], (357, 1085))

    def test_spend_guard(self):
        self.engine.ocr_roi_text.side_effect = ['消耗寶石參賽', '消耗RP1']
        result = self.play(START + ROUND[:3])
        self.assertEqual(result.status, Status.BLOCKED_REDLINE)
        self.assertNotIn((505, 905), self.taps)

    def test_unconfirmed_price(self):
        self.ctx = replace(self.ctx, allow_unverified=True)
        for cost in ('', '消耗RP2'):
            self.engine.ocr_roi_text.side_effect = ['參賽！', cost]
            result = self.play(START + ROUND[:3])
            self.assertEqual((result.status, result.spent_rp), (Status.NEEDS_REVIEW, 0))
            self.assertNotIn((505, 905), self.taps)

    def test_settings(self):
        self.assertIs(self.plugin.verified, True)
        defaults = self.plugin.default_settings()
        self.assertEqual(set(defaults), {f['key'] for f in self.plugin.settings_schema()})
        for key, bad in [('mode', 'auto'), ('target_count', True), ('target_count', 6), ('reserve_rp', 5),
                         ('opponent_slot', 0), ('dry_run', 0), ('enabled', 1), ('unknown', 1)]:
            with self.assertRaisesRegex(ValueError, key):
                self.plugin.validate_settings({**defaults, key: bad})
