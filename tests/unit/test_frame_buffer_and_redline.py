import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
from PIL import Image

from maaura.tasks._base import TaskStatus
from maaura.vision.frame_buffer import FrameRingBuffer
from maaura.vision.redline import (
    DangerZoneClickError, RedlineKind, RedlineViolationError, assert_safe_click,
    check_gem_screen, check_redline_screen, check_spend_guard, fail_closed_analyze,
)


class BufferTests(unittest.TestCase):
    def test_snapshot_ownership(self):
        ring = FrameRingBuffer()
        frame = np.zeros((2, 2, 3), dtype=np.uint8)
        saved = ring.push(frame).frame
        self.assertFalse(np.shares_memory(saved, frame))
        self.assertFalse(saved.flags.writeable)
        frame.fill(42)
        self.assertFalse(saved.any())
        self.assertIs(ring.push(frame, copy=False).frame, frame)
        self.assertTrue(frame.flags.writeable)
        frame.flags.writeable = False
        self.assertTrue(np.shares_memory(ring.push(frame).frame, frame))

    def test_validation(self):
        for capacity in (True, 0, -1, 1.5):
            with self.assertRaisesRegex(ValueError, 'capacity'):
                FrameRingBuffer(capacity)
        ring = FrameRingBuffer()
        for frame in (None, np.empty((0, 1, 3)), np.empty((2, 2)), np.empty((2, 2, 2))):
            with self.assertRaisesRegex(ValueError, 'frame'):
                ring.push(frame)
        with TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, 'reason'):
            ring.dump_to_dir('  ', runtime_root=tmp)

    def test_memory_then_dump(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, MAAURA_RUNTIME_DIR=tmp):
            ring = FrameRingBuffer(2)
            self.assertEqual(ring.dump_to_dir('timeout'), ())
            frame = np.array([[[1, 2, 3, 4]]], dtype=np.uint8)
            ring.push(frame)
            previous = ring.push(frame, tag='before')
            frame.fill(5)
            latest = ring.push(frame, tag='after')
            self.assertIs(ring.latest(), latest)
            self.assertEqual(len(ring), 2)
            self.assertEqual([f.tag for f in ring.snapshot()], ['before', 'after'])
            self.assertEqual(latest.index, previous.index + 1)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            first, second = ring.dump_to_dir('../timeout:异常')
            self.assertEqual(first.parent.parent, Path(tmp) / 'tmp' / 'dumps')
            self.assertTrue(second.is_file())
            with Image.open(first) as image:
                self.assertEqual(image.format, 'PNG')
                self.assertEqual(image.getpixel((0, 0)), (3, 2, 1))
            target = Path(tmp) / 'custom'
            self.assertEqual(ring.dump_to_dir('failed', output_dir=target)[0].parent, target)
            ring.clear()
            self.assertIsNone(ring.latest())
            self.assertEqual(ring.snapshot(), ())


class RedlineTests(unittest.TestCase):
    def test_event_reward_refill_preview(self):
        preview = '獲得報酬 獲得活動Pt 目前進度 活動Pt報酬 下一個報酬 還剩 4,000pt 能量飲料30 活動故事'
        self.assertFalse(check_spend_guard(preview).blocked)
        self.assertFalse(check_spend_guard('任務獎勵 體力藥').blocked)
        for text in ('能量飲料30', '使用能量飲料30', '確定 能量飲料30', '能量飲料30 確定',
                     '獲得報酬 確定使用能量飲料30', '補充30TP', '能量飲料30 回復30TP',
                     '獲得 體力藥 確認', '獲得報酬 回復TP', '獲得報酬 補充30RP', '獲得報償並使用能量飲料30'):
            verdict = check_spend_guard(text)
            self.assertTrue(verdict.blocked, text)
            self.assertIs(verdict.kind, RedlineKind.REFILL_ASK_USER, text)

    def test_currency_modes_and_refill(self):
        self.assertTrue(check_spend_guard('寶石 1234').blocked)
        self.assertFalse(check_spend_guard('寶石 1234', strict_currency=False).blocked)
        for strict in (True, False):
            for text in ('使用能量飲料回復30TP', '補充 2 RP', '恢复30TP', '體力藥', '能量飲料'):
                self.assertIs(check_spend_guard(text, strict_currency=strict).kind, RedlineKind.REFILL_ASK_USER)
            for text in ('花費彩虹結晶', '消耗寶石', '抽卡'):
                self.assertTrue(check_spend_guard(text, strict_currency=strict).blocked)

    def test_screen(self):
        self.assertFalse(check_redline_screen('common.home').blocked)
        for screen in ('common.gacha', 'common.refill_panel', 'common.refill_confirm'):
            verdict = check_redline_screen(screen)
            kind = RedlineKind.GACHA_FORBIDDEN if screen == 'common.gacha' else RedlineKind.REFILL_ASK_USER
            self.assertIs(verdict.kind, kind)
            self.assertIs(verdict.task_status, TaskStatus.BLOCKED_REDLINE)
            with self.assertRaises(RedlineViolationError) as error:
                assert_safe_click(0, 0, asserted_screen=screen, allow_danger_band=True)
            self.assertEqual(error.exception.verdict, verdict)

    def test_text(self):
        for guard in (check_gem_screen, check_spend_guard):
            for text in ('主頁面 競賽 轉蛋', '獲得 寶石×50', '已領取 寶石×50', '已领取 宝石×50',
                         '購買 彩虹結晶片', '兌換彩虹結晶'):
                self.assertIsNone(guard(text).task_status, text)
            for text in ('轉蛋確認', '抽轉蛋', '抽 １ 次', '抽10次'):
                self.assertIs(guard(text).kind, RedlineKind.GACHA_FORBIDDEN, text)
            for text in ('將使用寶石', '花費有償', '購買宝石', '消耗寶石獲得報酬',
                         '使用彩虹結晶', '消耗彩虹结晶片'):
                self.assertIs(guard(text).kind, RedlineKind.GEM_SPEND_FORBIDDEN, text)

    def test_confirmation(self):
        self.assertFalse(check_spend_guard('補充糖分用的汽水糖').blocked)
        for text in ('補充TP', '補充 RP', 'TP補充', 'RP補充', '補充體力', '體力補充', '補充道具',
                     '道具補充', '恢復 RP', '使用道具', '回復道具', '道具回復', '消耗道具'):
            verdict = check_spend_guard(text)
            self.assertIs(verdict.kind, RedlineKind.REFILL_ASK_USER)
            self.assertIs(verdict.task_status, TaskStatus.BLOCKED_REDLINE)
        text = '寶石 1500→1450'
        self.assertFalse(check_gem_screen(text).blocked)
        self.assertIs(check_spend_guard(text).kind, RedlineKind.GEM_SPEND_FORBIDDEN)

    def test_click(self):
        for x, y in ((True, 0), (1, False), (-1, 0), (720, 0), (0, -1), (0, 1280)):
            with self.assertRaises(ValueError):
                assert_safe_click(x, y, asserted_screen=None)
        for y in (1089, 1266, 1279):
            assert_safe_click(719, y, asserted_screen=None)
        for y in (1090, 1215, 1265):
            for screen in (None, ' ', 'unknown'):
                with self.assertRaises(DangerZoneClickError):
                    assert_safe_click(1, y, asserted_screen=screen, allow_danger_band=True)
            with self.assertRaises(DangerZoneClickError):
                assert_safe_click(1, y, asserted_screen='common.home')
            assert_safe_click(1, y, asserted_screen='common.home', allow_danger_band=True)

    def test_callback(self):
        analyze = fail_closed_analyze(lambda n: 1 / n)
        self.assertEqual(analyze(n=2), 0.5)
        with self.assertLogs('maaura.vision.redline', level='WARNING'):
            self.assertIsNone(analyze(0))
