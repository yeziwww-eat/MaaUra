from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
from PIL import Image

from maaura.core.clock import now_local
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import ResourceLedger
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.train import TrainPlugin
from maaura.tasks.train import screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REFILL_PANEL
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
from tests.unit.test_task_train import FINAL, ISLAND, PURCHASE, Replay, TrainReplayCase, item

CLOSE = OcrItem('關閉', .99, (310, 810, 100, 44))
NEWS = [item('周年活動公告', 200, 380), CLOSE]


class ReplayWithFallback(Replay):
    def capture(self, *, tag):
        frame = super().capture(tag=tag)
        if isinstance(self.screen, list) and any(i.text == '繼續培育' for i in self.screen):
            frame[895:945, 80:325] = 245
            frame[895:945, 390:640] = (0, 210, 80)
        return frame

    def fullscreen_ocr_fallback(self, frame, *, reason):
        self.perf.fullscreen_ocr_calls += 1
        return self.screen

    def ocr_roi(self, frame, roi, *, only_rec):
        if isinstance(self.screen, tuple) and self.screen[0] == COMMON_HOME:
            return (item(self.screen[1]),) if roi[1] == 925 else ()
        if roi == s.TP_LINE and isinstance(self.screen, list):
            return ()
        return super().ocr_roi(frame, roi, only_rec=only_rec)


def render(spec, shift=0):
    frame = np.full((1280, 720, 3), 120, np.uint8)
    for anchor in spec.anchors:
        x, y, w, h = anchor.roi
        with Image.open(Path(__file__).parents[2] / 'assets' / 'templates' / anchor.template) as image:
            frame[y:y+h, x+shift:x+w+shift] = np.asarray(image.convert('RGB'))[:, :, ::-1]
    return frame


class ColorReplay(ReplayWithFallback):
    def dump_failure_frames(self, reason, *, runtime_root):
        super().dump_failure_frames(reason, runtime_root=runtime_root)
        return ()

    def capture(self, *, tag):
        frame = super().capture(tag=tag)
        if tag == 'ui_loop':
            self.loop_frames += 1
        if self.screen in s.COLOR_SCREENS:
            return render(self.screen)
        if isinstance(self.screen, list) and CLOSE in self.screen:
            # 有正文和关闭钮的弹窗不能用纯色加载帧模拟。
            frame[300:900, 60:660] = 235
            frame[810:854, 310:410] = 120
        return frame

    def match(self, frame, specs, *, redline_specs):
        colors = [spec for spec in specs if spec in s.COLOR_SCREENS]
        if colors and (hit := self.matcher.match_candidates(frame, colors)):
            return hit
        return super().match(frame, specs, redline_specs=redline_specs)


class TestColorNavigation(TestCase):
    def test_color_screens(self):
        matcher = TemplateMatcher()
        for spec in s.COLOR_SCREENS:
            with self.subTest(screen=spec.screen_id):
                frame = render(spec, shift=5)
                self.assertGreaterEqual(matcher.match_screen(frame, spec).score, .90)
                negative = s.GRADE if spec != s.GRADE and spec != s.GRADE_TITLE else s.SUPPORT_READY
                self.assertIsNone(matcher.match_screen(render(negative), spec))
                for anchor in spec.anchors:
                    self.assertEqual((anchor.offset, anchor.color_tolerance), ((6, 6), 40.))
                    single = replace(spec, anchors=(anchor,))
                    self.assertIsNone(matcher.match_screen(render(negative), single))
                    if anchor.template.endswith('_btn.png') and 'cancel' not in anchor.template:
                        gray = np.repeat(frame.mean(axis=2, keepdims=True).astype(np.uint8), 3, axis=2)
                        plain = replace(single, anchors=(replace(anchor, color_tolerance=None),))
                        self.assertIsNotNone(matcher.match_screen(gray, plain))
                        self.assertIsNone(matcher.match_screen(gray, spec))

    def run_frames(self, *frames, dry_run=False):
        root = Path(self.enterContext(TemporaryDirectory()))
        ledger = ResourceLedger(runtime_root=root)
        ledger.observe_tp(50, now=now_local())
        self.engine = ColorReplay(frames)
        self.engine.loop_frames = 0
        now = 0.

        def advance(seconds):
            nonlocal now
            now += seconds + .95

        nav = Navigator(self.engine, sleep_fn=advance, monotonic_fn=lambda: now)
        ctx = TaskContext('train', {'enabled': True, 'dry_run': dry_run}, self.engine, nav, ledger, root)
        with patch('maaura.tasks.train.runner.monotonic', side_effect=lambda: now), \
                patch('maaura.tasks.train.runner.sleep', side_effect=advance):
            return TrainPlugin().run(ctx)

    def test_inherit_retry_popup_and_support(self):
        character = {0: ['選擇培育賽馬娘'], 270: [], 925: ['繼續']}
        result = self.run_frames(ISLAND, character, *([s.INHERIT] * 5), s.PASS_NOTICE,
                                 s.SUPPORT_READY, FINAL, FINAL, FINAL, dry_run=True)
        self.assertEqual((result.status, result.payload['tp_after']), (Status.SKIPPED, 35))
        self.assertEqual(self.engine.loop_frames, 6)
        self.assertEqual(self.engine.clicks, [(360, 955)] * 2 + [(360, 1078)] * 2 + [(201, 833), (390, 1078)])

    def test_grade_fallback(self):
        result = self.run_frames(s.GRADE, s.GRADE, *([NEWS] * 4), COMMON_HOME)
        self.assertEqual((result.status, result.payload['score']), (Status.SUCCESS, 12345))
        self.assertEqual((self.engine.loop_frames, result.perf.fullscreen_ocr_calls), (6, 1))
        self.assertEqual(self.engine.clicks, [(360, 1178), (360, 832)])

    def test_timeout_and_redline(self):
        result = self.run_frames(*([s.GRADE] * 22))
        self.assertEqual(result.status, Status.RECOVERABLE)
        self.assertIn('ui_loop_stuck', self.engine.dumps)
        result = self.run_frames(s.GRADE, COMMON_REFILL_PANEL)
        self.assertEqual((result.status, self.engine.clicks), (Status.BLOCKED_REDLINE, []))

    def test_no_fallback_on_protected_transition(self):
        for word in ('最後確認', '技能Pt', '再次獲得因子', '轉籍', '放棄', '培育結束'):
            with self.subTest(word=word):
                result = self.run_frames(s.GRADE, *([[item(word, 180, 400), CLOSE]] * 4), COMMON_HOME)
                self.assertEqual((result.status, self.engine.clicks, result.perf.fullscreen_ocr_calls),
                                 (Status.SUCCESS, [], 1))

    def test_grade_after_evolution_uses_only_score_ocr(self):
        for grade in (s.GRADE, s.GRADE_TITLE):
            result = self.run_frames(s.TRAIN_EVO, grade, COMMON_HOME)
            self.assertEqual((result.status, result.payload['score'], result.perf.roi_ocr_calls),
                             (Status.SUCCESS, 12345, 1))
            self.assertEqual(self.engine.clicks, [])


class TestTrainGuards(TrainReplayCase):
    dry_run = False

    def test_unauthorized_gold(self):
        fee = {0: ['最後確認'], 270: [], 925: ['消耗金幣', FINAL[4:]]}
        character = {0: ['選擇培育賽馬娘'], 270: [], 925: ['繼續']}
        inherit = [item('選擇繼承賽馬娘', 20, 160), item('重置', 122, 945), item('繼續', 350, 1060)]
        for mode in ('keep', 'clear'):
            start = (ISLAND, character, inherit, inherit) if mode == 'clear' else ()
            result = self.play(*start, fee, enabled=True, inherit_mode=mode)
            self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '未授权租借却出现消耗金币行'))
            self.assertEqual((result.spent_tp, result.payload['confirm_clicked']), (0, False))
            self.assertEqual(self.engine.clicks, [(360, 955)] * 2 + [s.RESET, (360, 1070)] if start else [])

    def test_skill_confirmation_requires_both_anchors(self):
        plus = (s.SKILL_PAGE, 0, 80, (615,), '', '')
        low = (s.SKILL_PAGE, 0, 20, (), '', '')
        for dialog in (PURCHASE[2:], PURCHASE[1:], PURCHASE[::2]):
            with patch('maaura.tasks.train.skill_buy.sleep'):
                result = self.play(s.TRAIN_END, plus, plus, low, *([dialog] * 16))
            self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '技能获得确认未识别'))
            self.assertEqual(self.engine.clicks, [(207, 1063), (652, 615), s.DECIDE])

    def test_panel_rechecks_and_skill_timeout(self):
        self.menu_clock(capture_time=.95)
        dim = (s.TRAIN_PANEL, '?')
        self.assertEqual(self.play(dim, [], dim, (s.TRAIN_PANEL, '0:01:00')).status, Status.WAITING)
        self.assertEqual(self.play(*([dim] * 4)).status, Status.RECOVERABLE)
        self.assertEqual(self.engine.clicks, [])
        self.assertEqual(self.play(*([(s.TRAIN_END,)] * 10)).status, Status.RECOVERABLE)
        self.assertEqual(self.engine.clicks, [])


class TestTrainResilience(TestCase):
    def play(self, *frames, dry_run=True):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        ledger = ResourceLedger(runtime_root=self.root)
        ledger.observe_tp(50, now=now_local())
        self.engine = ReplayWithFallback(frames)
        ctx = TaskContext('train', {'enabled': True, 'dry_run': dry_run, 'confirm_grace_s': 1},
                          self.engine, Navigator(self.engine), ledger, self.root)
        with patch('maaura.tasks.train.runner.monotonic', return_value=0) as clock:
            def advance(seconds):
                clock.return_value += seconds + .9
            with patch('maaura.tasks.train.runner.sleep', side_effect=advance):
                return TrainPlugin().run(ctx)

    def test_continue_career_once_or_rehearse(self):
        dialog = [item('繼續培育', 350, 310), item('刪除資料', 530, 345),
                  item('取消', 190, 911), item('繼續', 510, 911)]
        result = self.play(dialog)
        self.assertEqual((result.status, result.reason), (Status.SKIPPED, '演练模式跳过继续培育弹窗'))
        self.assertEqual(self.engine.clicks, [])
        result = self.play(*([dialog] * 14), dry_run=False)
        self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '继续培育弹窗点击未生效'))
        self.assertEqual(self.engine.clicks, [(520, 920)])
        result = self.play(dialog[:-1], dialog, (s.TRAIN_PANEL, '0:01:00'), dry_run=False)
        self.assertEqual((result.status, self.engine.clicks), (Status.WAITING, [(520, 920)]))
        result = self.play(dialog + [dialog[-1]], dry_run=False)
        self.assertEqual((result.status, result.reason, self.engine.clicks), (Status.NEEDS_REVIEW, '继续培育按钮不唯一', []))
        for page in (dialog[1:], dialog + [item('放棄', 120, 500)]):
            result = self.play(page, dry_run=False)
            self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '疑似不可逆操作，停止培育'))
            self.assertEqual(self.engine.clicks, [])
        result = self.play(dialog + [item('使用道具', 300, 500)], dry_run=False)
        self.assertEqual(result.status, Status.BLOCKED_REDLINE)
        self.assertEqual(self.engine.clicks, [])

    def test_dry_run_resume_evolution(self):
        for page in ([item('確認技能進化', 267, 51)], [item('技能進化！', 320, 830)]):
            result = self.play(page)
            self.assertEqual((result.status, result.reason, self.engine.clicks),
                             (Status.SKIPPED, '演练模式跳过培育结算', []))

    def test_protection_expires_with_frame(self):
        result = self.play([item('技能Pt', 200, 400), CLOSE], NEWS, NEWS, NEWS, FINAL)
        self.assertEqual((result.status, self.engine.clicks), (Status.SKIPPED, [(360, 832)]))
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)

    def test_dry_run_preserves_pending_factor(self):
        factor = [item('因子獲得', 180, 10), item('再次獲得因子', 118, 1145), item('確定因子', 452, 1160)]
        for page in ((COMMON_HOME, '確定因子前'), (COMMON_HOME, '确定因子前'), factor, s.TRAIN_END):
            with self.subTest(page=page):
                result = self.play(page, dry_run=True)
                self.assertEqual((result.status, result.spent_tp, result.perf.fullscreen_ocr_calls), (Status.SKIPPED, 0, 0))
                self.assertEqual(self.engine.clicks, [])
                if isinstance(page, tuple):
                    self.assertIs(result.payload['confirm_clicked'], False)
                    self.assertEqual(result.reason, '演练模式跳过待确定因子结算')
                else:
                    self.assertEqual(result.reason, '演练模式跳过培育结算')

    def test_opening_popup(self):
        result = self.play(ISLAND, NEWS, NEWS, NEWS, FINAL)
        self.assertEqual((result.status, result.spent_tp, result.payload['tp_after']), (Status.SKIPPED, 0, 35))
        self.assertEqual(self.engine.clicks, [(360, 955), (360, 832)])
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.assertEqual(len(list((self.root / 'tmp' / 'fallback_hits').glob('*.png'))), 1)

    def test_reward_after_factor(self):
        factor = [item('因子獲得', 180, 10), item('再次獲得因子', 118, 1145), item('確定因子', 452, 1160)]
        confirm = [item('確定要獲得此因子', 120, 550), item('確認', 517, 773)]
        reward = [item('周年稱號解鎖', 200, 390), CLOSE]
        result = self.play(factor, [item('TP消耗30', 145, 1183)], [item('TP消耗0', 145, 1183)],
                           confirm, reward, reward, reward, COMMON_HOME, dry_run=False)
        self.assertEqual((result.status, result.perf.fullscreen_ocr_calls), (Status.SUCCESS, 0))
        self.assertEqual(self.engine.clicks, [(512, 1178), (527, 783), (360, 832)])

    def test_final_never_falls_back(self):
        header = item('最後確認', 300, 40)
        for extra in ([], [item('開始自主訓練培育！')], [item('使用寶石', 200, 500)]):
            with self.subTest(extra=extra):
                result = self.play(*([[header, CLOSE, *extra]] * 14), dry_run=False)
                self.assertIn(result.status, (Status.NEEDS_REVIEW, Status.BLOCKED_REDLINE))
                self.assertEqual((self.engine.clicks, result.perf.fullscreen_ocr_calls), ([], 0))

    def test_protected_pages(self):
        for word in ('再次獲得因子', '確定要再次獲得此因子？消耗TP', '放棄', '培育結束', '轉籍', '刪除', '再次培育'):
            with self.subTest(word=word):
                result = self.play(*([[item(word, 200, 500), CLOSE]] * 14))
                self.assertEqual((result.status, self.engine.clicks, result.perf.fullscreen_ocr_calls),
                                 (Status.NEEDS_REVIEW, [], 0))

    def test_redlines(self):
        for word in ('寶石', '恢復藥', '使用寶石'):
            with self.subTest(word=word):
                result = self.play(*([[item(word, 200, 500), CLOSE]] * 14))
                self.assertEqual((result.status, self.engine.clicks), (Status.BLOCKED_REDLINE, []))

    def test_loading_grace_bounded(self):
        loading = [item('Loading', 200, 600)]
        result = self.play(*([loading] * 15), FINAL)
        self.assertEqual((result.status, self.engine.clicks), (Status.SKIPPED, []))
        result = self.play(*([loading] * 40))
        self.assertEqual((result.status, self.engine.clicks), (Status.RECOVERABLE, []))

    def test_retry_only_before_commit(self):
        result = self.play(*([[item('新版介面', 200, 400)]] * 14))
        self.assertEqual((result.status, result.spent_tp, self.engine.clicks), (Status.RECOVERABLE, 0, []))
        self.assertEqual(self.engine.dumps, [Status.RECOVERABLE.value])
        result = self.play(FINAL, FINAL, dry_run=False)
        self.assertTrue(result.payload['confirm_clicked'])
        self.assertEqual((result.status, self.engine.clicks), (Status.NEEDS_REVIEW, [(510, 1180)]))

    def test_service_and_connection(self):
        for word, expected in [('伺服器維護中，請耐心等候', Status.MAINTENANCE),
                               ('連線錯誤', Status.RECOVERABLE)]:
            with self.subTest(word=word):
                result = self.play(*([[item(word, 200, 500), CLOSE]] * 14))
                self.assertEqual((result.status, self.engine.clicks), (expected, []))

    def test_connection_after_paid_panel_never_retries(self):
        error = [item('連線錯誤', 200, 500), CLOSE]
        result = self.play(FINAL, (s.TRAIN_PANEL, '0:00:00'), s.TRAIN_RANK, error, error, error, dry_run=False)
        self.assertEqual((result.status, result.spent_tp), (Status.NEEDS_REVIEW, 15))
        self.assertEqual(self.engine.clicks, [(510, 1180), (517, 832), (362, 1175)])
