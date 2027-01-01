import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from maaura.core.device import DEFAULT_PACKAGE_NAME, DeviceConnectionError, JobTimeoutError
from maaura.core.device_config import DeviceConfig
from maaura.runtime.context import TaskContext
from maaura.tasks._base import PerfMetrics
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.engine import VisionEngine
from maaura.vision.matcher import MatchResult
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import DangerZoneClickError, RedlineViolationError


class VisionTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((1280, 720, 3), dtype=np.uint8)
        self.controller = Mock(cached_image=self.frame)
        self.resource, self.tasker = Mock(), Mock()
        self.engine = VisionEngine(controller=self.controller, resource=self.resource, tasker=self.tasker,
                                   matcher=Mock())
        self.post = self.tasker.post_recognition
        self.post.return_value.done, self.post.return_value.succeeded = True, False
        self.result = self.post.return_value.get

    def refill_dialog(self, body='', title='繼續培育', right='繼續', score=.99):
        self.frame[895:945, 80:325] = 255
        self.frame[895:945, 395:640] = (25, 210, 135)
        self.result.side_effect = [
            SimpleNamespace(all_results=[OcrItem(title, .99, (271, 33, 126, 34)),
                                         OcrItem(body, .95, (200, 200, 140, 32))]),
            SimpleNamespace(all_results=[OcrItem('取消', .99, (124, 40, 75, 34)),
                                         OcrItem(right, score, (440, 40, 77, 34))]),
        ]
        hit = MatchResult('common.refill_confirm', .983, (55, 858, 615, 82), 6, True)
        self.engine.matcher.match_candidates.return_value = hit
        return hit

    def test_match_preserves_hit_without_business_ocr(self):
        self.engine.connect()
        hit = self.refill_dialog()
        match = self.engine.matcher.match_candidates
        original = self.frame.copy()
        self.assertIs(self.engine.match(self.frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS), hit)
        match.assert_called_once_with(self.frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
        self.post.assert_not_called()
        self.assertEqual(self.engine.perf.template_hits, 1)
        self.assertEqual(self.engine.perf.roi_ocr_calls, 0)
        np.testing.assert_array_equal(self.frame, original)
        self.assertEqual(self.engine.perf.fullscreen_ocr_calls, 0)

    def assert_refill_blocked(self, hit):
        match = self.engine.matcher.match_candidates
        match.reset_mock()
        actual = self.engine.match(self.frame, (), redline_specs=COMMON_REDLINE_SPECS)
        self.assertIs(actual, hit)
        self.assertTrue(actual.is_redline)
        match.assert_called_once()
        self.post.assert_not_called()
        self.assertEqual(self.engine.perf.fullscreen_ocr_calls, 0)

    def test_refill_unsafe_or_ambiguous(self):
        self.engine.connect()
        for body in ('回復TP', '補充RP', '使用寶石', '獲得寶石', '購買', '消費', '消耗', '藥水', '药', '道具',
                     '恢復', '彩虹結晶', '轉蛋', '抽10次', '兌換', '支付'):
            with self.subTest(body=body):
                self.assert_refill_blocked(self.refill_dialog(body))
        for title, right in (('回復RP', 'OK'), ('', 'OK'), ('', '繼續'), ('繼續培育', 'OK')):
            self.assert_refill_blocked(self.refill_dialog(title=title, right=right))
        self.assert_refill_blocked(self.refill_dialog(score=.89))
        for left in (80, 395):
            hit = self.refill_dialog()
            self.frame[895:945, left:left+245] = 120
            self.assert_refill_blocked(hit)

    def test_refill_missing_or_failed_ocr(self):
        hit = self.refill_dialog()
        self.assert_refill_blocked(hit)
        self.tasker.bind.assert_not_called()
        self.engine.connect()
        empty = SimpleNamespace(all_results=[])
        for results in ([empty, empty], [RuntimeError('OCR')], [empty, TimeoutError()]):
            self.result.side_effect = results
            self.assert_refill_blocked(hit)

    def test_crop_and_fallback(self):
        self.result.return_value.all_results = [OcrItem(t, .9, (1, 2, 3, 4)) for t in ('票', ' ')]
        self.frame[20, 10] = 99
        self.assertEqual(self.engine.ocr_roi(self.frame, (10, 20, 30, 40)), (OcrItem('票', .9, (11, 22, 3, 4)),))
        _, params, crop = self.post.call_args.args
        self.assertTrue(params.only_rec and crop.flags.c_contiguous)
        np.testing.assert_array_equal(crop, self.frame[20:60, 10:40])
        self.result.assert_called_once_with(wait=False)
        self.post.return_value.wait.assert_not_called()
        self.assertRaises(ValueError, self.engine.ocr_roi, self.frame, (0, 0, 720, 1280))
        with self.assertRaises(ValueError):
            self.engine.ocr_roi(self.frame, (710, 20, 30, 40))
        with self.assertRaises(ValueError):
            self.engine.fullscreen_ocr_fallback(self.frame, reason=' ')
        self.engine.fullscreen_ocr_fallback(self.frame, reason='未知弹窗')
        self.assertFalse(self.post.call_args.args[1].only_rec)
        self.assertIs(self.post.call_args.args[2], self.frame)
        self.assertEqual(self.engine.perf.to_metrics(1, 2), PerfMetrics(1, 2, 0, 0, 1, 1))

    def test_task_detail_first_recognition(self):
        nodes = [SimpleNamespace(recognition=None)]
        for text in ('26/100', '99/100'):
            recognition = SimpleNamespace(all_results=[OcrItem(text, .9, (1, 2, 3, 4))])
            nodes.append(SimpleNamespace(recognition=recognition))
        self.result.return_value = SimpleNamespace(nodes=nodes)
        self.assertEqual(self.engine.read_tp(self.frame), (26, 100))
        self.result.assert_called_once_with(wait=False)
        self.post.return_value.wait.assert_not_called()

    def test_empty_task_detail(self):
        empty = SimpleNamespace(all_results=[])
        for nodes in ([], [SimpleNamespace(recognition=None)], [SimpleNamespace(recognition=empty)]):
            with self.subTest(nodes=nodes):
                self.result.return_value = SimpleNamespace(nodes=nodes)
                self.assertEqual(self.engine.ocr_roi(self.frame, (1, 1, 10, 10)), ())

    def test_ratio_requires_confidence_and_agreement(self):
        def rows(*texts, score=.85):
            return SimpleNamespace(all_results=[OcrItem(t, score, (0, 0, 32, 16)) for t in texts])

        for unreliable in (rows('5/5', score=.2), rows('5/5', '1/5'), rows('5/5 1/5')):
            self.result.side_effect = [unreliable, unreliable]
            self.assertIsNone(self.engine.read_rp(self.frame))
            self.result.side_effect = [unreliable, rows('2/5')]
            self.assertEqual(self.engine.read_rp(self.frame), (2, 5))
            self.assertFalse(self.post.call_args.args[1].only_rec)

    def test_gold_gems(self):
        def read(*boxes):
            self.result.return_value.all_results = [OcrItem(t, .99, (x, 5, 50, 20)) for t, x in boxes]
            return self.engine.read_gold_gems(self.frame)

        self.assertEqual(read(('1,000', 300), ('2,345,678', 60)), (2345678, 1000))
        _, params, crop = self.post.call_args.args
        self.assertFalse(params.only_rec)
        self.assertEqual(crop.shape, (45, 480, 3))
        self.assertEqual(read(('123', 170), ('0', 250)), (123, 0))
        for boxes in ((('1', 171), ('2', 250)), (('1', 15), ('2', 160)), (('1', 50),),
                      (('1', 15), ('2', 160), ('3', 310)), (('1,23', 40), ('4', 310)),
                      (('1', 50), ('-2', 300)), (('1', 50), ('5/5', 300))):
            self.assertIsNone(read(*boxes))

    def test_gold_separator_requires_narrow_confirmation(self):
        wide = SimpleNamespace(all_results=[OcrItem('38.955.280', .96, (44, 16, 104, 20)),
                                            OcrItem('77,316', .97, (255, 15, 66, 25))])
        for text, score, expected in [('38,955,280', .97, (38955280, 77316)), ('38,955,280', .84, None),
                                      ('38,955,260', .97, None), ('38.955.280', .97, None)]:
            narrow = SimpleNamespace(all_results=[OcrItem(text, score, (0, 0, 116, 26))])
            self.result.side_effect = [wide, narrow]
            self.assertEqual(self.engine.read_gold_gems(self.frame), expected)
            _, params, crop = self.post.call_args.args
            self.assertTrue(params.only_rec)
            self.assertEqual(crop.shape, (26, 116, 3))

    def test_gold_mixed_separators_require_exact_confirmation(self):
        wide = SimpleNamespace(all_results=[OcrItem('39.098,680', .914, (44, 16, 104, 20)),
                                            OcrItem('77,361', .981, (255, 15, 66, 25))])
        for text, expected in [('39,098,680', (39098680, 77361)), ('39,098,660', None)]:
            with self.subTest(text=text):
                narrow = SimpleNamespace(all_results=[OcrItem(text, .9782, (0, 0, 116, 26))])
                self.result.side_effect = [wide, narrow]
                self.assertEqual(self.engine.read_gold_gems(self.frame), expected)
                _, params, crop = self.post.call_args.args
                self.assertTrue(params.only_rec)
                self.assertEqual(crop.shape, (26, 116, 3))

    def test_gold_icon_noise_and_low_confidence(self):
        icon = OcrItem('0', .18, (0, 16, 10, 24))
        gems = OcrItem('76,986', .99, (255, 5, 80, 20))
        for score, expected in ((.94, (26637360, 76986)), (.85, (26637360, 76986)), (.84, None)):
            gold = OcrItem('26,637,360', score, (44, 5, 120, 20))
            self.result.return_value.all_results = [icon, gold, gems]
            self.assertEqual(self.engine.read_gold_gems(self.frame), expected)

    def test_resources(self):
        self.result.side_effect = [Mock(all_results=[OcrItem(t, 1, (0, 0, 1, 1))])
                                   for t in ('量利05:1826/100', '11/100', '3/5', '', '', '', '')] + [None, object()]
        self.assertEqual(self.engine.read_tp(self.frame), (26, 100))
        self.assertEqual(self.engine.read_rp(self.frame), (3, 5))
        self.assertFalse(self.post.call_args.args[1].only_rec)
        self.assertIsNone(self.engine.read_tp(self.frame))
        self.assertIsNone(self.engine.read_rp(self.frame))
        self.assertEqual(self.engine.perf.roi_ocr_calls, 7)
        self.assertEqual(self.engine.perf.fullscreen_ocr_calls, 0)
        self.assertEqual(self.engine.ocr_roi(self.frame, (1, 1, 10, 10)), ())
        self.assertEqual(self.engine.fullscreen_ocr_fallback(self.frame, reason='未知弹窗'), ())

    def test_resource_upscale_and_retry(self):
        for read, ratio, bad, narrow, wide in (
            (self.engine.read_tp, (42, 100), '42/10', (52, 162), (132, 256)),
            (self.engine.read_rp, (2, 5), '還剩0:14:56275', (38, 74), (128, 420)),
        ):
            good = f'{ratio[0]}/{ratio[1]}'
            for texts, expected in [([good], ratio), ([bad, good], ratio), ([bad, bad], None)]:
                with self.subTest(texts=texts):
                    self.post.reset_mock()
                    self.result.side_effect = [SimpleNamespace(all_results=[OcrItem(t, 1, (0, 0, 4, 6))])
                                               for t in texts]
                    self.assertEqual(read(self.frame), expected)
                    self.assertEqual(self.post.call_count, len(texts))
                    for i, call in enumerate(self.post.call_args_list):
                        _, params, crop = call.args
                        self.assertIs(params.only_rec, i == 0)
                        self.assertEqual(crop.shape, (narrow, wide)[i] + (3,))
                        self.assertTrue(crop.flags.c_contiguous)
        self.assertEqual(self.engine.perf.roi_ocr_calls, 10)
        self.assertEqual(self.engine.perf.fullscreen_ocr_calls, 0)

    def test_reuse_and_dump(self):
        e = self.engine
        self.assertIs(e.connect(), e.connect())
        e.match(e.capture(tag='a'), [])
        self.resource.post_bundle.assert_called_once()
        self.tasker.bind.assert_called_once_with(self.resource, self.controller)
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(e.dump_failure_frames('失败', runtime_root=root)[0].is_file())
        self.assertEqual(e.perf.to_metrics(1, 2), PerfMetrics(1, 2, 1, 1, 0, 0))
        e.close()
        self.assertFalse(e.is_connected)
        self.tasker.bind.return_value = False
        self.assertRaises(DeviceConnectionError, e.connect)

    def test_app_lifecycle(self):
        for action in (self.engine.start_app, self.engine.stop_app):
            for bad in (None, 0, '', ' \t'):
                with self.assertRaisesRegex(ValueError, 'package'):
                    action(bad)
        self.assertFalse(self.engine.is_connected)
        self.engine.start_app()
        self.controller.post_start_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)
        self.controller.post_start_app.return_value.wait.assert_not_called()
        self.controller.post_stop_app.return_value.succeeded = False
        with self.assertRaisesRegex(RuntimeError, 'stop_app'):
            self.engine.stop_app('test.app')
        self.controller.post_stop_app.assert_called_once_with('test.app')
        self.controller.post_stop_app.return_value.wait.assert_not_called()
        engine = VisionEngine(controller=self.controller, resource=self.resource, tasker=self.tasker,
                              matcher=Mock(), job_timeout_s=.001)
        self.controller.post_start_app.return_value.done = False
        self.assertRaises(JobTimeoutError, engine.start_app)

    def test_jp_package_and_ocr_model(self):
        config = DeviceConfig(Path('adb'), None, 0, None, region='jp')
        self.result.return_value.all_results = []
        with tempfile.TemporaryDirectory() as root:
            for model in ('', 'jp'):
                if model:
                    (Path(root) / 'model/ocr/jp').mkdir(parents=True)
                engine = VisionEngine(config, resource_dir=Path(root), controller=self.controller,
                                      resource=self.resource, tasker=self.tasker)
                self.assertEqual(engine.matcher.region, 'jp')
                engine.ocr_roi(self.frame, (1, 1, 10, 10))
                self.assertEqual(self.post.call_args.args[1].model, model)
            package = 'jp.co.cygames.umamusume'
            self.assertEqual(engine.package_name, package)
            self.assertEqual(TaskContext('test', {}, engine, Mock(), Mock()).package_name, package)
            engine.start_app()
            engine.stop_app()
            self.controller.post_start_app.assert_called_once_with(package)
            self.controller.post_stop_app.assert_called_once_with(package)

    @patch('maaura.vision.engine.connect_controller')
    @patch('maaura.vision.engine.load_device_config')
    def test_lazy_cn_templates(self, load, connect):
        load.return_value = DeviceConfig(Path('adb'), None, 0, None, region='cn')
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'cn').mkdir()
            engine = VisionEngine(templates_root=Path(root), resource=self.resource, tasker=self.tasker)
            for name, width in [('a.png', 2), ('cn/a.png', 3)]:
                Image.fromarray(np.arange(width * 2, dtype=np.uint8).reshape(2, width)).save(Path(root) / name)
            self.assertEqual(engine.matcher.load_template('a.png')[2], (2, 2))
            engine.connect()
            self.assertEqual(engine.matcher.region, 'cn')
            self.assertEqual(engine.matcher.load_template('a.png')[2], (3, 2))

    def test_actions(self):
        e = self.engine
        self.assertRaises(RedlineViolationError, e.tap, 10, 10, asserted_screen='common.gacha')
        self.assertRaises(DangerZoneClickError, e.tap, 10, 1090, asserted_screen=None)
        self.assertRaises(DangerZoneClickError, e.swipe, 10, 10, 20, 1265)
        self.assertRaises(DangerZoneClickError, e.swipe, 10, 1090, 20, 20)
        self.assertFalse(self.controller.method_calls)
        e.tap(10, 1100, asserted_screen='home', allow_danger_band=True)
        e.swipe(10, 10, 20, 20)
        e.press_key(4)
        self.controller.post_click.assert_called_once_with(10, 1100)
        self.controller.post_swipe.assert_called_once_with(10, 10, 20, 20, 300)
        self.controller.post_click_key.assert_called_once_with(4)
