from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, call, patch

import numpy as np
from PIL import Image

from maaura.runtime.context import TaskContext
from maaura.tasks._base import RecoveryMode, TaskStatus as S, TaskTier
from maaura.tasks.nationwide_tour import NationwideTourPlugin as Plugin, screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import MatchResult, TemplateMatcher
from maaura.vision.engine import PerfCounter
from maaura.vision.navigator import Navigator, ProbeOutcome
from maaura.vision.ocr import OcrItem

banner, blank, clock = s.SLOTS[0]
BUSY = {s.HEADER: s.HUB, clock: '10:00:00', s.SLOTS[1][2]: '0:01:20', s.SLOTS[2][2]: '1:00:00'}
DUE = {**BUSY, banner: '巡演完成！', clock: '0:00:00'}
EMPTY = {**BUSY, clock: '', blank: '請選擇巡演'}
NAME = '【札幌賽場】迷你慶典'
PATH = [EMPTY, {s.HEADER: s.MAP, s.CARDS[0]: '札幌賽場', (675, 305): (255,)*3},
        {s.HEADER: s.MAP, s.DETAIL: '札幌', s.NEXT: '繼續'},
        {s.HEADER: s.OPTIONS, s.OPTION: NAME, s.DURATION: '10小時', s.PICK: '前往選擇賽馬娘'}]
TEAM = {s.HEADER: s.TEAM, s.SELECTED: '5', s.CAPACITY: '5', s.NEXT: '繼續'}
CONFIRM = {s.HEADER: s.CONFIRM, s.NAME: NAME, s.QUESTION: '要以此內容開始巡演嗎？', s.START: '開始'}


class Frame(dict):
    ndim = 3
    shape = (1280, 720, 3)

    def __array__(self, dtype=None, copy=None):
        # 字典只描述业务锚点，像素层提供非黑屏、非加载的普通底色。
        return np.full(self.shape, 180, dtype=dtype or np.uint8)


class TourTests(TestCase):
    def setUp(self):
        self.enterContext(patch('maaura.vision.navigator.is_black_frame', return_value=False))

    def play(self, *frames, hit=None, icon=None, manual=False, popup_stop=False, **settings):
        plugin = Plugin()
        self.probe_scans = 0
        engine = Mock(spec=['capture', 'match', 'tap', 'ocr_roi', 'dump_failure_frames'], perf=PerfCounter())
        engine.capture.side_effect = map(Frame, frames)
        engine.match.return_value = hit
        if hit == COMMON_HOME:
            engine.match.side_effect = [hit, icon] + [None]*(len(frames)-1)
        engine.ocr_roi.side_effect = lambda f, r, only_rec: (OcrItem(f[r], .99, r),) if r in f else ()
        cfg = plugin.default_settings() | {'enabled': True} | settings
        ctx = TaskContext(plugin.id, cfg, engine, Navigator(engine), None, allow_unverified=manual)
        result = plugin.run(ctx)
        if hit in COMMON_REDLINE_SPECS:
            self.assertEqual(engine.dump_failure_frames.call_args_list, [
                call('redline_' + hit.screen_id, runtime_root=ctx.runtime_root),
                call('tour_stop', runtime_root=ctx.runtime_root)])
        elif self.probe_scans and result.status == S.BLOCKED_REDLINE:
            self.assertEqual(engine.dump_failure_frames.call_args_list, [
                call('redline_fallback', runtime_root=ctx.runtime_root), call('tour_stop', runtime_root=ctx.runtime_root)])
        elif result.status in (S.NEEDS_REVIEW, S.RECOVERABLE, S.BLOCKED_REDLINE):
            engine.dump_failure_frames.assert_called_once_with('tour_stop', runtime_root=ctx.runtime_root)
        else:
            engine.dump_failure_frames.assert_not_called()
        check_icon = hit == COMMON_HOME and not popup_stop
        self.assertEqual(len(frames) + int(check_icon) + self.probe_scans, engine.match.call_count)
        if check_icon:
            self.assertEqual(engine.match.call_args_list[1].args[1], (s.TOUR_HOME_ENTRY,))
        for invocation in engine.match.call_args_list:
            self.assertEqual(invocation.kwargs['redline_specs'], COMMON_REDLINE_SPECS)
        self.taps = [c.args for c in engine.tap.call_args_list]
        return result

    def test_home_icon(self):
        icon = MatchResult(s.TOUR_HOME_ENTRY.screen_id, 1, (312, 1067, 39, 49), 1, False)
        self.assertEqual(self.play({}, BUSY, hit=COMMON_HOME, icon=icon).status, S.WAITING)
        self.assertEqual(self.taps, [(331, 1091)])
        self.assertEqual(self.play({}, hit=COMMON_HOME).status, S.RECOVERABLE)
        self.assertFalse(self.taps)

    def test_color_templates(self):
        matcher = TemplateMatcher()
        files = set()
        for spec in s.TEMPLATES[1:]:
            for anchor in spec.anchors:
                self.assertEqual(anchor.offset, (6, 6))
                tolerance = 12. if spec in (s.BOND_ORDER, s.TEAM_RESET) else 38.
                self.assertEqual(anchor.color_tolerance, 28. if spec == s.TOUR_RESULT_CONTINUE else tolerance)
                files.update((anchor.template, *anchor.alternates))
            for variant in (0, 1) if spec == s.TOUR_STORY_TALL else (0,):
                with self.subTest(spec=spec.screen_id, variant=variant):
                    frame = self.frame_for(matcher, spec, variant)
                    self.assertGreaterEqual(matcher.match_screen(frame, spec).score, .94)
                    self.assertIsNone(matcher.match_screen(frame // 2, spec))
                    other = s.TOUR_OPTIONS if spec in (s.TOUR_MAP, s.TOUR_HUB) else s.TOUR_MAP
                    self.assertIsNone(matcher.match_screen(self.frame_for(matcher, other), spec))
        self.assertEqual({p.name for p in (matcher.templates_root / 'nationwide_tour').glob('*.png')},
                         {key.split('/')[-1] for key in files} | {'home_tour_icon.png'})

    @staticmethod
    def frame_for(matcher, spec, variant=0, *, synthetic=None):
        frame = np.zeros((1280, 720, 3), dtype=np.uint8)
        for anchor in spec.anchors:
            x, y, w, h = anchor.roi
            key = anchor.alternates[0] if variant and anchor.alternates else anchor.template
            if synthetic and key in synthetic:
                frame[y:y+h, x:x+w] = synthetic[key]
                continue
            with Image.open(matcher.templates_root / key) as image:
                frame[y:y+h, x:x+w] = np.asarray(image)[:, :, ::-1]
        return frame

    def test_auxiliary_templates_reject_gray(self):
        matcher = TemplateMatcher()
        for spec in (s.REWARD_BANNER, s.BOND_ORDER, s.TEAM_RESET):
            frame = self.frame_for(matcher, spec)
            gray = np.repeat(frame.mean(axis=2, keepdims=True).astype(np.uint8), 3, axis=2)
            for anchor in spec.anchors:
                self.assertIsNone(matcher.match_screen(gray, s.screen('single', anchor)))

    def test_color_navigation(self):
        matcher = TemplateMatcher()
        plugin = Plugin()
        engine = Mock(perf=PerfCounter())
        engine.matcher = Mock(spec=TemplateMatcher)
        engine.matcher.match_screen.side_effect = matcher.match_screen
        engine.match.side_effect = matcher.match_candidates
        engine.capture.side_effect = [self.frame_for(matcher, spec) for spec in
                                      (s.REWARD_BANNER, s.REWARD_BANNER, s.REWARD_BANNER,
                                       s.TOUR_RESULT, s.TOUR_LOADING, s.TOUR_HUB)]

        def read(frame, roi, only_rec):
            engine.perf.roi_ocr_calls += 1
            self.assertIn(roi, [slot[2] for slot in s.SLOTS])
            return (OcrItem(BUSY[roi], .99, roi),) if roi in BUSY else ()

        engine.ocr_roi.side_effect = read
        nav = Navigator(engine, sleep_fn=lambda delay: None)
        nav.ui_loop = Mock(wraps=nav.ui_loop)
        ctx = TaskContext(plugin.id, plugin.default_settings() | {'enabled': True}, engine, nav, None,
                          allow_unverified=True)
        result = plugin.run(ctx)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(nav.ui_loop.call_count, 2)
        self.assertEqual(result.perf.roi_ocr_calls, 3)
        self.assertEqual(engine.match.call_count, 6)
        calls = engine.matcher.match_screen.call_args_list
        self.assertEqual([c.args[1] for c in calls], [spec for pair in zip(s.DONE, s.EMPTY) for spec in pair])
        self.assertTrue(all(len(c.args) == 2 and not c.kwargs for c in calls))
        self.assertEqual([c.args for c in engine.tap.call_args_list], [(192, 1170)])

    def continue_frames(self):
        matcher = TemplateMatcher()
        synthetic = {}
        rng = np.random.default_rng(265)
        for screen in (*s.TEMPLATES, COMMON_HOME, *COMMON_REDLINE_SPECS):
            for anchor in screen.anchors:
                for key in (anchor.template, *anchor.alternates):
                    if not (matcher.templates_root / key).is_file() and key not in synthetic:
                        w, h = anchor.roi[2:]
                        synthetic[key] = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
                        matcher.register_template_array(key, synthetic[key])
        dumps = Path('.runtime/tmp/dumps')
        paths = (dumps / '20270101_234146_799702_tour_stop/000265.png',
                 dumps / '20270102_165341_950908_tour_stop/000133.png')
        frames = []
        for index, path in enumerate(paths):
            if path.is_file() and not any(a.template in synthetic for a in s.TOUR_RESULT_CONTINUE.anchors):
                with Image.open(path) as image:
                    frame = np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
            else:
                frame = self.frame_for(matcher, s.TOUR_RESULT_CONTINUE, synthetic=synthetic)
                frame[500:900, 80:640] = 50 + index * 150
            frames.append(frame)
        return matcher, synthetic, *frames

    def test_result_continue_without_ocr(self):
        matcher, synthetic, frame, _ = self.continue_frames()
        hit = matcher.match_screen(frame, s.TOUR_RESULT_CONTINUE)
        self.assertGreaterEqual(hit.score, .96)
        self.assertIsNone(matcher.match_screen((frame * .63).astype(np.uint8), s.TOUR_RESULT_CONTINUE))
        dual = self.frame_for(matcher, s.TOUR_RESULT, synthetic=synthetic)
        self.assertIsNone(matcher.match_screen(dual, s.TOUR_RESULT_CONTINUE))
        hub = self.frame_for(matcher, s.TOUR_HUB, synthetic=synthetic)
        engine = Mock(perf=PerfCounter(), matcher=matcher)
        engine.capture.side_effect = [frame, hub]
        engine.match.side_effect = matcher.match_candidates

        def read_timer(current, roi, only_rec):
            self.assertIs(current, hub)
            engine.tap.assert_called_once()
            return (OcrItem(BUSY[roi], .99, roi),)

        engine.ocr_roi.side_effect = read_timer
        plugin = Plugin()
        ctx = TaskContext(plugin.id, plugin.default_settings() | {'enabled': True}, engine,
                          Navigator(engine, sleep_fn=lambda delay: None), None, allow_unverified=True)
        result = plugin.run(ctx)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(engine.capture.call_count, 2)
        self.assertEqual(engine.ocr_roi.call_count, 3)
        engine.fullscreen_ocr_fallback.assert_not_called()
        engine.tap.assert_called_once_with(360, 1170, asserted_screen='nationwide_tour.繼續', allow_danger_band=True)

    def test_continue_event_points_without_ocr(self):
        self.matcher, synthetic, items, points = self.continue_frames()
        hub = self.frame_for(self.matcher, s.TOUR_HUB, synthetic=synthetic)
        result, taps = self.replay_slots((items, {}), (points, {}), (hub, BUSY))
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(taps, [(1, 360, 1170), (2, 360, 1170)])

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_continue_same_page_and_four_page_limit(self, timer):
        self.matcher, _, items, points = self.continue_frames()
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * 30
        for pages in ((points, points), (items, points, items, points, items)):
            with self.subTest(pages=len(pages)):
                timer.sleep.reset_mock()
                result, taps = self.replay_slots(*[(page, {}) for page in pages])
                self.assertEqual((result.status, result.reason), (S.RECOVERABLE, '巡演结算动画或按钮等待超时，不重放输入'))
                self.assertEqual(taps, [(i, 360, 1170) for i in range(1, len(pages))])

    def test_connection_popup_stops_before_tap(self):
        for hit in (None, COMMON_HOME):
            result = self.play({s.POPUP[0]: '連線錯誤'}, hit=hit, popup_stop=True)
            self.assertEqual(result.status, S.RECOVERABLE)
            self.assertFalse(self.taps)

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_swallowed_home_entry_retries_once(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .15
        plugin = Plugin()
        engine = Mock(perf=PerfCounter())
        engine.capture.side_effect = lambda **kw: Frame() if timer.monotonic() < 9 else Frame(BUSY)
        icon = MatchResult(s.TOUR_HOME_ENTRY.screen_id, 1, (311, 1065, 39, 49), 1, False)

        def match(frame, specs, *, redline_specs):
            self.assertEqual(redline_specs, COMMON_REDLINE_SPECS)
            if frame == BUSY:
                return None
            if COMMON_HOME in specs:
                self.assertIn(s.TOUR_HUB, specs)
                return COMMON_HOME
            self.assertEqual(specs, (s.TOUR_HOME_ENTRY,))
            return icon

        engine.match.side_effect = match
        engine.ocr_roi.side_effect = lambda f, r, only_rec: (OcrItem(f[r], .99, r),) if r in f else ()
        taps = []
        engine.tap.side_effect = lambda x, y, **kw: taps.append((timer.monotonic(), x, y, kw['asserted_screen']))
        nav = Navigator(engine, sleep_fn=timer.sleep, monotonic_fn=timer.monotonic)
        ctx = TaskContext(plugin.id, plugin.default_settings() | {'enabled': True}, engine, nav, None)
        self.assertEqual(plugin.run(ctx).status, S.WAITING)
        self.assertEqual(taps, [(0, 330, 1089, COMMON_HOME.screen_id), (4.05, 330, 1089, COMMON_HOME.screen_id)])

    def probe_clock(self, text='', pos=(360, 850)):
        timer = self.enterContext(patch('maaura.tasks.nationwide_tour.runner.time'))
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .5
        original = Navigator.probe_unknown
        self.popup = text, pos
        def probe(nav, frame, **kwargs):
            label, (x, y) = self.popup
            if not label:
                return ProbeOutcome('unknown', '未知')
            pixels = np.full((1280, 720, 3), 240, np.uint8)
            self.probe_scans += 1
            items = [OcrItem(label, .99, (120, 400, 250, 40)), OcrItem('關閉', .99, (x-40, y-20, 80, 40))]
            return original(nav, pixels, items=items, save_sample=False, **kwargs)
        return self.enterContext(patch.object(Navigator, 'probe_unknown', autospec=True, side_effect=probe))

    def test_unknown_entry(self):
        fallback = self.probe_clock()
        result = self.play(*([{}]*50))
        self.assertTrue(fallback.called)
        self.assertEqual((result.status, result.reason), (S.RECOVERABLE, '缺少巡演目录上下文'))
        self.assertFalse(self.taps)

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_slow_loading(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .15
        self.enterContext(patch.object(Navigator, 'probe_unknown', return_value=ProbeOutcome('wait', '加载')))
        icon = MatchResult(s.TOUR_HOME_ENTRY.screen_id, 1, (312, 1067, 39, 49), 1, False)
        result = self.play({}, *([{}]*60), BUSY, hit=COMMON_HOME, icon=icon)
        self.assertEqual((result.status, timer.monotonic()), (S.WAITING, 9))
        timer.sleep.assert_called_with(.15)
        self.assertEqual(self.taps, [(331, 1091)])

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_hub_fade(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .2
        icon = MatchResult(s.TOUR_HOME_ENTRY.screen_id, 1, (312, 1067, 39, 49), 1, False)
        result = self.play({}, {s.HEADER: s.HUB}, BUSY | {clock: ''}, BUSY, hit=COMMON_HOME, icon=icon)
        self.assertEqual((result.status, timer.monotonic()), (S.WAITING, .4))
        self.assertEqual([c.args for c in timer.sleep.call_args_list], [(.2,), (.2,)])
        self.assertEqual(self.taps, [(331, 1091)])

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_hub_fade_timeout(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .2
        result = self.play(*([{s.HEADER: s.HUB}] * 25))
        self.assertEqual((result.status, result.reason, timer.monotonic()), (S.RECOVERABLE, '槽位或倒计时无法核实', 5))
        self.assertFalse(self.taps)

    def replay_slots(self, *frames):
        plugin = Plugin()
        engine = Mock(perf=PerfCounter(), matcher=self.matcher)
        engine.match.side_effect = self.matcher.match_candidates
        engine.capture.side_effect = [frame for frame, _ in frames]
        taps = []
        engine.tap.side_effect = lambda x, y, **kw: taps.append((engine.capture.call_count, x, y))

        def read(frame, roi, only_rec):
            clocks = frames[engine.capture.call_count - 1][1]
            return (OcrItem(clocks[roi], .99, roi),)

        engine.ocr_roi.side_effect = read
        cfg = plugin.default_settings() | {'enabled': True, 'dry_run': False}
        result = plugin.run(TaskContext(plugin.id, cfg, engine, Navigator(engine), None, allow_unverified=True))
        self.assertEqual(engine.capture.call_count, len(frames))
        engine.fullscreen_ocr_fallback.assert_not_called()
        return result, taps

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_comic_fade_then_claim(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .2
        self.matcher = TemplateMatcher()
        hub = self.frame_for(self.matcher, s.TOUR_HUB)
        due = hub | self.frame_for(self.matcher, s.DONE[0])
        path = Path(__file__).resolve().parents[2] / '.runtime/tmp/dumps/20270102_153256_735214_tour_stop/001133.png'
        if path.is_file():
            with Image.open(path) as image:
                fade = np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
        else:
            fade = hub.copy()
            for spec in s.DONE:
                x, y, w, h = spec.anchors[0].roi
                badge = self.frame_for(self.matcher, spec)[y:y+h, x:x+w]
                fade[y:y+h, x:x+w] = badge // 2 + 127
        self.assertIsNotNone(self.matcher.match_screen(fade, s.TOUR_HUB))
        for spec in (*s.DONE, *s.EMPTY):
            self.assertIsNone(self.matcher.match_screen(fade, spec))
        zeros = {roi: '還有 0:00:00' for _, _, roi in s.SLOTS}
        reward = self.frame_for(self.matcher, s.TOUR_RESULT)
        result, taps = self.replay_slots((fade, zeros), (due, DUE), (reward, {}), (hub, BUSY))
        timer.sleep.assert_called_once_with(.2)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(taps, [(2, 132, 609), (3, 192, 1170)])

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_missing_badge_timeout(self, timer):
        self.matcher = TemplateMatcher()
        hub = self.frame_for(self.matcher, s.TOUR_HUB)
        claim = [(hub | self.frame_for(self.matcher, s.DONE[0]), DUE), (self.frame_for(self.matcher, s.TOUR_RESULT), {})]
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .2
        for prefix, status, expected in [([], S.RECOVERABLE, []), (claim, S.NEEDS_REVIEW, [(1, 132, 609), (2, 192, 1170)])]:
            timer.sleep.reset_mock()
            result, taps = self.replay_slots(*prefix, *([(hub, DUE)] * 25))
            self.assertEqual((result.status, result.reason, timer.monotonic()), (status, '槽位或倒计时无法核实', 5))
            self.assertEqual(taps, expected)

    @patch('maaura.tasks.nationwide_tour.runner.time')
    def test_later_slot_conflict_during_fade(self, timer):
        timer.monotonic.return_value = 0
        self.matcher = TemplateMatcher()
        hub = self.frame_for(self.matcher, s.TOUR_HUB)
        for spec, seconds in [(s.DONE[1], '0:01:00'), (s.EMPTY[1], '0:00:00')]:
            frame = hub | self.frame_for(self.matcher, spec)
            result, taps = self.replay_slots((frame, DUE | {s.SLOTS[1][2]: seconds}))
            self.assertEqual((result.status, result.reason), (S.NEEDS_REVIEW, '槽位或倒计时无法核实'))
            self.assertFalse(taps)
            timer.sleep.assert_not_called()

    def test_popup_dismiss_navigation_and_reward(self):
        fallback = self.probe_clock('活動公告')
        popup = [{}]*4
        result = self.play(EMPTY, *popup, *PATH[1:], TEAM, CONFIRM, BUSY)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(self.taps[1], (360, 850))
        reward = {s.RESULT: '巡演完成', s.CLOSE: '關閉'}
        result = self.play(DUE, reward, *popup, EMPTY, auto_start=False)
        self.assertEqual(result.status, S.SUCCESS)
        self.assertEqual(self.taps, [(132, 609), (360, 1170), (360, 850)])
        self.assertEqual(fallback.call_count, 2)

    def test_unknown_redline(self):
        fallback = self.probe_clock('使用寶石')
        self.assertEqual(self.play(*([{}]*4)).status, S.BLOCKED_REDLINE)
        fallback.assert_called_once()
        self.assertFalse(self.taps)
        for word in ('使用寶石', '回復TP'):
            self.assertEqual(self.play({s.POPUP[0]: word}).status, S.BLOCKED_REDLINE)
            self.assertFalse(self.taps)

    def test_no_fallback_confirmation_or_commit(self):
        fallback = self.probe_clock()
        for tail, count in (([CONFIRM | {s.NAME: '错误场地'}], 5), ([CONFIRM] + [{}]*50, 6),
                            ([{s.QUESTION: CONFIRM[s.QUESTION]}]*4, 5),
                            ([{s.HEADER: s.CONFIRM}] + [{}]*6, 5)):
            self.assertEqual(self.play(*PATH, TEAM, *tail).status, S.NEEDS_REVIEW)
            self.assertEqual(len(self.taps), count)
        fallback.assert_not_called()

    def test_service_and_forbidden_dismiss(self):
        self.probe_clock()
        for kind, status in [('伺服器維護', S.MAINTENANCE), ('新版本前往商店', S.APP_UPDATE_REQUIRED),
                             ('日期已變更', S.RECOVERABLE)]:
            self.popup = kind, (360, 850)
            self.assertEqual(self.play(*([{}]*4)).status, status)
            self.assertFalse(self.taps)
        for pos in ((352, 1042), (410, 1060), (518, 1089), (360, 1170)):
            self.popup = '活動公告', pos
            self.assertEqual(self.play(*([{}]*50)).status, S.RECOVERABLE)
            self.assertFalse(self.taps)

    def test_navigation_timeout_and_retry(self):
        fallback = self.probe_clock()
        self.assertEqual(self.play(EMPTY, *([{}]*50)).status, S.RECOVERABLE)
        self.assertEqual(self.taps, [(360, 644)])
        self.assertTrue(fallback.called)
        fallback.reset_mock()
        self.assertEqual(self.play(*PATH, TEAM, *([TEAM]*50)).status, S.RECOVERABLE)
        self.assertEqual(self.taps[4:], [(365, 1080)]*2)
        fallback.assert_not_called()

    def test_reward_animation_twenty_seconds_per_stage(self):
        self.probe_clock()
        reward = {s.RESULT: '巡演完成', s.CLOSE: '關閉'}
        result = self.play(DUE, *([{}]*40), reward, *([reward]*40), BUSY)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(self.taps, [(132, 609), (360, 1170)])

    def test_reward_timeout_boundary(self):
        fallback = self.probe_clock()
        self.assertEqual(self.play(DUE, *([DUE]*60)).status, S.NEEDS_REVIEW)
        self.assertEqual(self.taps, [(132, 609)])
        reward = {s.RESULT: '巡演完成', s.CLOSE: '關閉'}
        fallback.side_effect = lambda *a, **kw: ProbeOutcome('wait', '加载')
        self.assertEqual(self.play(DUE, reward, *([{}]*60)).status, S.RECOVERABLE)
        self.assertEqual(self.taps, [(132, 609), (360, 1170)])

    def test_success_without_dump(self):
        reward = {s.RESULT: '巡演完成', s.CLOSE: '關閉'}
        self.assertEqual(self.play(DUE, reward, EMPTY, auto_start=False, dry_run=False).status, S.SUCCESS)

    def test_wait(self):
        now = datetime.now().astimezone()
        with patch('maaura.tasks.nationwide_tour.runner.now_local', return_value=now):
            result = self.play(BUSY)
        self.assertEqual((result.status, result.next_run), (S.WAITING, now + timedelta(seconds=110)))
        self.assertEqual(self.play(BUSY | {clock: '', (480, 601, 100, 34): '9:57:41'}).status, S.WAITING)
        self.assertEqual(self.play({**BUSY, clock: '0:00:00'}).status, S.NEEDS_REVIEW)
        self.assertFalse(self.taps)

    def test_dry_run(self):
        for frame in (DUE, CONFIRM):
            self.assertEqual(self.play(frame, dry_run=True).status, S.SKIPPED)
            self.assertFalse(self.taps)
        self.assertEqual(self.play(*PATH, TEAM, CONFIRM, dry_run=True).status, S.SKIPPED)
        self.assertEqual(len(self.taps), 5)

    @patch.object(Plugin, 'verified', False)
    def test_unverified_blocks_auto_claim(self):
        self.assertEqual(self.play(DUE, dry_run=False).status, S.SKIPPED)
        self.assertFalse(self.taps)

    def test_live5_claim(self):
        hub = {s.HEADER:s.HUB, banner:'巡演完成！', clock:'還有 0:00:00',
               (285,768,150,40):'請選擇巡演', (285,912,150,40):'請選擇巡演'}
        self.assertEqual(self.play(hub, manual=True, enabled=False, dry_run=False).status, S.SKIPPED)
        self.assertFalse(self.taps)
        reward = {s.RESULT:'巡演完成', s.CLOSE:'關閉'}
        self.assertEqual(self.play(hub, reward, BUSY, manual=True, dry_run=False).status, S.WAITING)
        self.assertEqual(self.taps, [(132, 609), (360, 1170)])

    def test_three_finished_slots_claim_first(self):
        hub = {s.HEADER: s.HUB}
        for d in (0, 144, 288):
            hub[60, 588+d, 145, 42] = '巡演完成'
            hub[418, 600+d, 166, 36] = '0:00:00'
        reward = {s.RESULT: '巡演完成', s.CLOSE: '關閉'}
        result = self.play(hub, reward, BUSY, manual=True, dry_run=False)
        self.assertEqual((result.status, result.perf.fullscreen_ocr_calls), (S.WAITING, 0))
        self.assertEqual(self.taps, [(132, 609), (360, 1170)])

    def test_live_a2(self):
        hub = {s.HEADER: s.HUB, banner: '巡演完成！', blank: '剩餘時間', clock: '①還有0：00:00',
               s.SLOTS[1][1]: '請選擇巡演', s.SLOTS[2][1]: '請選擇巡演'}
        for change in ({banner: ''}, {blank: '請選擇巡演'}, {clock: '1還有0：00:00'}):
            self.assertEqual(self.play(hub | change, manual=True, dry_run=False).status, S.NEEDS_REVIEW)
            self.assertFalse(self.taps)
        reward = {s.RESULT: '巡演完成', s.CLOSE: '關閉'}
        self.assertEqual(self.play(hub, reward, BUSY, manual=True, dry_run=False).status, S.WAITING)
        self.assertEqual(self.taps, [(132, 609), (360, 1170)])

    def test_story_notice(self):
        notice = {s.STORY_TITLE: '開放賽馬娘故事', s.STORY_BODY: '已可開放賽馬娘故事',
                  s.STORY_CLOSE: '關 閉', (410, 190): (0, 200, 110), (830, 260): (245,)*3}
        reward = {s.RESULT: '巡演完成！'}
        back = reward | {s.RETURN: '全國巡演首頁'}
        result = self.play(DUE, reward, notice, notice, back, BUSY, manual=True, dry_run=False)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(self.taps, [(132, 609), (360, 835), (192, 1170)])
        for change in ({s.STORY_BODY: ''}, {s.STORY_CLOSE: '前往'}, {(830, 260): (0,)*3}):
            self.assertEqual(self.play(notice | change, manual=True, dry_run=False).status, S.NEEDS_REVIEW)
            self.assertFalse(self.taps)
        result = self.play(DUE, reward, {s.POPUP[0]: '使用寶石'}, manual=True, dry_run=False)
        self.assertEqual(result.status, S.BLOCKED_REDLINE)
        self.assertEqual(self.taps, [(132, 609)])

    def test_tall_story_notice(self):
        notice = {s.STORY_TALL_TITLE: '開放賽馬娘故事', s.STORY_TALL_BODY: '已開放賽馬娘故事',
                  s.CLOSE: '關閉', (65, 190): (13, 204, 126), (1180, 260): (246, 243, 245)}
        back = {s.RESULT: '巡演完成！', s.RETURN: '全國巡演首頁'}
        for body in ('已開放賽馬娘故事', '已可開放多個故事內容', '已開放多個故事內容'):
            with self.subTest(body=body):
                result = self.play(notice | {s.STORY_TALL_BODY: body}, back, BUSY, manual=True, dry_run=False)
                self.assertEqual(result.status, S.WAITING)
                self.assertEqual(self.taps, [(360, 1170), (192, 1170)])
        for change in ({s.STORY_TALL_BODY: ''}, {s.CLOSE: '前往'}, {(65, 190): (0,)*3}, {(1180, 260): (0,)*3}):
            self.assertEqual(self.play(notice | change, manual=True, dry_run=False).status, S.NEEDS_REVIEW)
            self.assertFalse(self.taps)

    def test_map_info_icon(self):
        frames = [EMPTY, {s.MAP_HEADER: s.MAP, s.CARDS[0]: '函館賽場', (675, 305): (165,)*3,
                          s.CARDS[1]: '札幌賽場', (675, 640): (255,)*3},
                  {s.MAP_HEADER: s.MAP, (325, 167, 70, 42): '札幌', s.NEXT: '繼續'}]
        result = self.play(*frames, PATH[-1], TEAM, {s.HEADER: s.CONFIRM}, CONFIRM | {s.START: '開始！'},
                           {s.HEADER: s.HUB}, BUSY,
                           manual=True, dry_run=False)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(self.taps[1], (585, 693))
        self.assertEqual(self.taps[-1], (350, 1080))

    def test_counts(self):
        for change in ({s.SELECTED: '515'}, {s.CAPACITY: ''}, {s.SELECTED: '4'}, {s.TUTORIAL: '繼續'}):
            self.assertEqual(self.play(*PATH, TEAM | change).status, S.NEEDS_REVIEW)
            self.assertEqual(len(self.taps), 4)

    def test_block(self):
        for word, status in [('消耗 TP', S.NEEDS_REVIEW), ('使用寶石', S.BLOCKED_REDLINE)]:
            self.assertEqual(self.play(DUE | {s.POPUP[1]: word}).status, status)
            self.assertFalse(self.taps)
        self.assertEqual(self.play(DUE, hit=COMMON_REDLINE_SPECS[0]).status, S.BLOCKED_REDLINE)
        self.assertFalse(self.taps)

    def test_cycle(self):
        reward = {s.RESULT: '巡演完成', s.CLOSE: '繼續', s.ITEMS: '獲得道具'}
        back = {s.RESULT: '巡演完成', s.RETURN: '全國巡演首頁'}
        result = self.play(DUE, reward, back, *PATH, TEAM, CONFIRM, BUSY, dry_run=False)
        self.assertEqual((result.status, result.spent_tp, result.perf.fullscreen_ocr_calls), (S.WAITING, 0, 0))
        self.assertEqual(self.taps, [(132, 609), (360, 1170), (192, 1170), (360, 644), (250, 693),
                                    (365, 1080), (370, 1080), (365, 1080), (350, 1080)])

    def dispatch(self, indices, *, grey=(), **settings):
        frames = []
        for n, index in enumerate(indices):
            hub = BUSY.copy()
            for _, slot, timer in s.SLOTS[n:len(indices)]:
                hub[slot], hub[timer] = '請選擇巡演', ''
            mapping = {s.HEADER: s.MAP}
            for i, (card, venue) in enumerate(zip(s.CARDS, s.VENUES)):
                x, y, _, _ = card
                mapping[y+5, x+130] = (165 if i in grey or i in indices[:n] else 255,)*3
                mapping[card] = venue + '賽場'
            venue = s.VENUES[index]
            name = NAME.replace('札幌', venue)
            frames.extend([hub, mapping, PATH[2] | {s.DETAIL: venue}, PATH[3] | {s.OPTION: name},
                           TEAM, CONFIRM | {s.NAME: name}])
        result = self.play(*frames, BUSY, **settings)
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(self.taps[1::6], [(250 + 335*(i % 2), 693 + 145*(i // 2)) for i in indices])
        return result.payload

    def test_sequence(self):
        first = self.dispatch([0, 1, 2], venue_mode='sequence')
        self.assertEqual(first, {'venue_seq_index': 3, 'persist_settings': {'venue_seq_index': 3}})
        second = self.dispatch([3, 4, 5], venue_mode='sequence', **first['persist_settings'])
        self.assertEqual(second['persist_settings'], {'venue_seq_index': 0})
        wrapped = self.dispatch([5, 0, 1], venue_mode='sequence', venue_seq_index=5)
        self.assertEqual(wrapped['venue_seq_index'], 2)
        skipped = self.dispatch([1, 3, 4], venue_mode='sequence', grey=(0, 2))
        self.assertEqual(skipped['venue_seq_index'], 5)

    def test_sequence_no_commit(self):
        for tail, opts in [([], {'dry_run': True}), ([EMPTY], {})]:
            result = self.play(*PATH, TEAM, CONFIRM, *tail, venue_mode='sequence', **opts)
            self.assertEqual(result.payload, {'venue_seq_index': 0})

    def test_shortcut_label_is_not_a_spend(self):
        self.assertEqual(self.play(BUSY | {s.POPUP[1]: '一起縮短時間'}).status, S.WAITING)
        self.assertFalse(self.taps)

    def test_specific_occupied(self):
        mapping = {s.HEADER: s.MAP}
        for i, (card, venue) in enumerate(zip(s.CARDS, s.VENUES)):
            x, y, _, _ = card
            mapping[y+5, x+130] = (165 if i < 2 else 255,)*3
            mapping[card] = venue + '賽場'
        now = datetime.now().astimezone()
        with patch('maaura.tasks.nationwide_tour.runner.now_local', return_value=now):
            result = self.play(EMPTY, mapping, venue_mode='specific', venues=['札幌', '函館'])
        self.assertEqual((result.status, result.next_run), (S.WAITING, now + timedelta(seconds=110)))
        self.assertEqual(self.taps, [(360, 644)])

    def test_specific_and_legacy(self):
        self.dispatch([1, 4], venue_mode='specific', venues=['函館', '福島'])
        self.dispatch([3], venue_mode='specific', venues=['新潟'])
        self.dispatch([0], venue_mode='auto', venue='新潟')
        self.dispatch([1], venue_mode='specific', venues=['函館', '札幌'], grey=(0,))
        old = dict(enabled=True, dry_run=False, venue='函館', auto_claim=True, auto_start=True)
        cfg = Plugin().default_settings() | {'enabled': True}
        self.assertEqual(Plugin().validate_settings(old), cfg | {'venue_mode': 'specific', 'venues': ['函館']})
        self.assertEqual(Plugin().validate_settings(old | {'venue': 'auto'}), cfg)

    def test_member_modes(self):
        self.dispatch([0], member_mode='random')
        team = TEAM | {(414, 889, 78, 34): '親密度', (603, 889, 51, 34): '升序',
                       (168, 969, 68, 39): '重 置', (490, 697): (140, 121, 123)}
        for i in range(6):
            team[620 + 157*(i // 5), 36 + 134*(i % 5)] = (88, 74, 162) if not i else (136, 119, 255)
        changes = [team | {s.SELECTED: str(i)} for i in range(6)]
        result = self.play(*PATH, team, *changes, CONFIRM, BUSY, member_mode='lowest_bond')
        self.assertEqual(result.status, S.WAITING)
        self.assertEqual(self.taps[4:10], [(202, 988), (220, 560), (354, 560), (488, 560), (622, 560), (86, 717)])
        for change in ({(603, 889, 51, 34): '降序'}, {(414, 889, 78, 34): ''}, {(490, 697): (210,)*3}):
            self.assertEqual(self.play(*PATH, team | change, member_mode='lowest_bond').status, S.NEEDS_REVIEW)
            self.assertEqual(len(self.taps), 4)

    def test_settings(self):
        self.assertIs(Plugin.tier, TaskTier.STANDARD)
        self.assertIs(Plugin.recovery_mode, RecoveryMode.SESSION_REENTER)
        cfg = Plugin().default_settings()
        self.assertIs(cfg['enabled'], False)
        self.assertIs(cfg['dry_run'], False)
        schema = {f['key']: f['type'] for f in Plugin().settings_schema()}
        self.assertEqual(schema, dict(enabled='bool', dry_run='bool', auto_claim='bool', auto_start='bool',
                                      venue_mode='select', member_mode='select', venues='multi_select', venue_seq_index='int'))
        for venues in ('函館', ['函館']*2, ['东京'], [None]):
            with self.assertRaisesRegex(ValueError, 'venues'):
                Plugin().validate_settings(cfg | {'venue_mode': 'specific', 'venues': venues})
        for raw in ({}, cfg | {'x': 1}, cfg | {'dry_run': 1}, cfg | {'venue': '东京'},
                    cfg | {'venue_mode': 'specific'}, cfg | {'member_mode': 'bad'}, cfg | {'venue_mode': 'bad'},
                    cfg | {'venue_seq_index': True}, cfg | {'venue_seq_index': 6}, cfg | {'sapporo': 1}):
            with self.assertRaises(ValueError):
                Plugin().validate_settings(raw)
