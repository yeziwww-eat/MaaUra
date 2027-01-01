"""核心视觉热路径：先锁定工作量，再用宽松墙钟预算拦截数量级退化。"""

import tracemalloc
import unittest
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from maaura.tasks._base import ColorPoint, ScreenAnchor, ScreenSpec
from maaura.vision import matcher
from maaura.vision.diagnose import PopupDiagnoser
from maaura.vision.frame_buffer import FrameRingBuffer
from maaura.vision.guards import LoadingGuard
from maaura.vision.navigator import NavigationTimeoutError, Navigator
from maaura.vision.redline import RedlineKind, check_spend_guard

SHAPE = (1280, 720, 3)


def make_scan():
    rng = np.random.default_rng(2026)
    frame = rng.integers(0, 160, SHAPE, dtype=np.uint8)
    scanner = matcher.TemplateMatcher()
    screens = []
    for i in range(10):
        key = f'budget.{i}'
        y = 50 + i * 110
        if i < 6:
            # 加常量保留结构峰，迫使颜色校验否决，不能靠随机低相关蒙混过关。
            template = frame[y:y+61, 100:281] + 80
            anchor = ScreenAnchor(key, (100, y, 181, 61), color_tolerance=20, offset=(6, 6))
        else:
            template = rng.integers(0, 160, (61, 181, 3), dtype=np.uint8)
            anchor = ScreenAnchor(key, (94, y-6, 193, 73))
        scanner.register_template_array(key, template)
        screens.append(ScreenSpec(key, (anchor,)))
    return scanner, frame, screens


class StaticEngine:
    def __init__(self):
        self.frames = (np.full(SHAPE, 127, np.uint8), np.full(SHAPE, 127, np.uint8))
        self.captures = self.matches = 0
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def capture(self, *, tag):
        # 每轮返回独立视图，避免只覆盖对象身份短路。
        self.captures += 1
        return self.frames[self.captures % 2].view()

    def match(self, frame, candidates, *, redline_specs):
        self.matches += 1
        return None

    def dump_failure_frames(self, reason, *, runtime_root):
        return ()


class PerfBudgets(unittest.TestCase):
    def test_loading_guard(self):
        guard = LoadingGuard()
        frame = np.random.default_rng(13).integers(0, 256, SHAPE, dtype=np.uint8)
        self.assertTrue(guard.is_loading_frame(np.zeros_like(frame)))
        start = perf_counter()
        results = [guard.is_loading_frame(frame) for _ in range(100)]
        mean_ms = (perf_counter() - start) * 1000 / 100
        self.assertEqual(results, [False] * 100)
        print(f'[budget] loading100={mean_ms:.4f} ms/frame')
        self.assertLess(mean_ms, 10)

    def test_popup_promotion(self):
        frame = np.full(SHAPE, 140, np.uint8)
        specs = [ScreenSpec(key, (ScreenAnchor(key, (10, 20, 40, 20)),)) for key in 'abcd']
        diagnoser = PopupDiagnoser([(spec, (30, 30)) for spec in specs])
        hit = SimpleNamespace(screen_id='d', is_redline=False)
        visits = []

        def match(image, candidates, *, redline_specs):
            for spec in candidates:
                visits.append(spec.screen_id)
                if spec.screen_id == hit.screen_id:
                    return hit

        engine = SimpleNamespace(match=match)
        self.assertEqual(diagnoser.match_lru(frame, engine=engine).action, 'tap_dismiss')
        self.assertEqual(visits, list('abcd'))
        self.assertEqual(diagnoser.order(), tuple('dabc'))
        visits.clear()
        start = perf_counter()
        hits = [diagnoser.match_lru(frame, engine=engine).screen_id for _ in range(200)]
        elapsed_ms = (perf_counter() - start) * 1000
        self.assertEqual(hits, ['d'] * 200)
        self.assertEqual(visits, hits)
        self.assertEqual(diagnoser.order()[0], 'd')
        print(f'[budget] popup_lru200={elapsed_ms:.3f} ms')
        self.assertLess(elapsed_ms, 50)

    def test_template_scan(self):
        scanner, frame, screens = make_scan()
        # 从公开 FFT 调用区分模板和搜索区，不依赖缓存内部键或淘汰顺序。
        with patch.object(matcher, 'to_gray_f32', wraps=matcher.to_gray_f32) as gray, \
                patch.object(np.fft, 'rfft2', wraps=np.fft.rfft2) as fft:
            for expected_templates in (10, 0):
                self.assertIsNone(scanner.match_candidates(frame, screens))
                self.assertEqual([c.args[0].shape for c in gray.call_args_list], [(73, 193, 3)] * 10)
                shapes = [c.args[0].shape for c in fft.call_args_list]
                self.assertEqual(shapes.count((61, 181)), expected_templates)
                self.assertEqual(shapes.count((73, 193)), 10)
                self.assertEqual(len(shapes), 10 + expected_templates)
                self.assertEqual({c.kwargs['s'] for c in fft.call_args_list}, {(75, 200)})
                gray.reset_mock()
                fft.reset_mock()

        start = perf_counter()
        for _ in range(20):
            self.assertIsNone(scanner.match_candidates(frame, screens))
        mean_ms = (perf_counter() - start) * 1000 / 20
        print(f'[budget] scan10={mean_ms:.3f} ms/round')
        self.assertLess(mean_ms, 150)

    def test_color_points(self):
        frame = np.zeros(SHAPE, np.uint8)
        points = [ColorPoint(i * 80, i * 150, (200, 90, 10), tolerance=0) for i in range(8)]
        for point in points:
            frame[point.y, point.x] = point.rgb[::-1]
        start = perf_counter()
        hits = sum(matcher.match_color_points(frame, points) for _ in range(1000))
        mean_ms = (perf_counter() - start) * 1000 / 1000
        self.assertEqual(hits, 1000)
        frame[points[-1].y, points[-1].x, 0] += 1
        self.assertFalse(matcher.match_color_points(frame, points))
        print(f'[budget] points8={mean_ms:.4f} ms/call')
        self.assertLess(mean_ms, .5)

    def test_static_navigation(self):
        expected = (ScreenSpec('budget.miss', (ScreenAnchor('miss', (0, 0, 50, 50)),)),)
        for api in ('wait_for_screen', 'ui_loop'):
            with self.subTest(api=api):
                engine = StaticEngine()
                nav = Navigator(engine, sleep_fn=engine.sleep, monotonic_fn=lambda engine=engine: engine.now)
                # 125 ms 可用二进制精确表示，20 轮恰好超时且不触发默认 L3。
                start = perf_counter()
                if api == 'wait_for_screen':
                    with self.assertRaises(NavigationTimeoutError):
                        nav.wait_for_screen(expected, timeout_s=2.5, poll_ms=125, dump_on_timeout=False)
                else:
                    outcome = nav.ui_loop(expected, stuck_timeout_s=2.5, poll_ms=125)
                    self.assertEqual(outcome.status, 'timeout')
                elapsed_ms = (perf_counter() - start) * 1000
                self.assertEqual((engine.captures, engine.matches), (20, 1))
                print(f'[budget] {api}={elapsed_ms:.3f} ms/20 frames')
                self.assertLess(elapsed_ms, 150)

    def test_readonly_ring(self):
        frame = np.zeros(SHAPE, np.uint8)
        frame.flags.writeable = False
        ring = FrameRingBuffer()
        tracing = tracemalloc.is_tracing()
        if not tracing:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            baseline = tracemalloc.get_traced_memory()[0]
            for _ in range(100):
                self.assertTrue(np.shares_memory(ring.push(frame).frame, frame))
            peak = tracemalloc.get_traced_memory()[1] - baseline
        finally:
            if not tracing:
                tracemalloc.stop()
        self.assertEqual(len(ring), 8)
        print(f'[budget] ring100={peak} bytes peak')
        self.assertLess(peak, 1024**2)

    def test_redline_batch(self):
        cases = (
            ('獲得 寶石×50', RedlineKind.NONE),
            ('消・耗：寶／石', RedlineKind.GEM_SPEND_FORBIDDEN),
            ('确-认 转蛋', RedlineKind.GACHA_FORBIDDEN),
            ('TP・藥／水', RedlineKind.REFILL_ASK_USER),
            ('轉蛋' + '噪' * 500, RedlineKind.NONE),
            ('恢复' + '9' * 500 + 'tX', RedlineKind.NONE),
            ('补充' + '8' * 500 + 'RP', RedlineKind.REFILL_ASK_USER),
            ('花' + '：' * 500 + '费彩虹结晶', RedlineKind.GEM_SPEND_FORBIDDEN),
        ) * 250
        start = perf_counter()
        verdicts = [check_spend_guard(text) for text, _ in cases]
        elapsed = perf_counter() - start
        for verdict, (_, expected) in zip(verdicts, cases, strict=True):
            self.assertEqual(verdict.kind, expected)
            self.assertEqual(verdict.blocked, expected != RedlineKind.NONE)
        print(f'[budget] redline2000={elapsed:.4f} s')
        self.assertLess(elapsed, 1.5)
