from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from maaura.core.clock import now_local
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import ResourceLedger
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.train import TrainPlugin, screens as s
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
from tests.unit.test_task_train import FINAL, ISLAND, Replay, item


CLOSE = OcrItem('關閉', .99, (310, 810, 100, 44))
NEWS = [item('周年活動公告', 200, 380), CLOSE]


class ReplayWithFallback(Replay):
    def fullscreen_ocr_fallback(self, frame, *, reason):
        self.perf.fullscreen_ocr_calls += 1
        return self.screen

    def ocr_roi(self, frame, roi, *, only_rec):
        if roi == s.TP_LINE and isinstance(self.screen, list):
            return ()
        return super().ocr_roi(frame, roi, only_rec=only_rec)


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

    def test_opening_popup(self):
        result = self.play(ISLAND, NEWS, NEWS, NEWS, FINAL)
        self.assertEqual((result.status, result.spent_tp, result.payload['tp_after']), (Status.SKIPPED, 0, 35))
        self.assertEqual(self.engine.clicks, [(360, 955), (360, 832)])
        self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
        self.assertEqual(len(list((self.root / 'tmp' / 'fallback_hits').glob('*.png'))), 1)

    def test_reward_after_factor(self):
        factor = [item('因子獲得', 180, 10), item('再次獲得因子', 118, 1145), item('確定因子', 452, 1160)]
        confirm = [item('確定要獲得此因子', 120, 550), item('確認', 517, 773)]
        reward = [item('周年稱號解鎖', 200, 390), CLOSE]
        result = self.play(factor, confirm, reward, reward, reward, COMMON_HOME)
        self.assertEqual((result.status, result.perf.fullscreen_ocr_calls), (Status.SUCCESS, 1))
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
