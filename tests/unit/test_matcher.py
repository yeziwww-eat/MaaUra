import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from maauma.tasks._base import ScreenAnchor, ScreenSpec
from maauma.vision import matcher as m


class MatcherTests(unittest.TestCase):
    def setUp(self):
        self.matcher = m.TemplateMatcher()
        self.tpl = np.array([[10, 60, 25], [45, 90, 12]], dtype=np.float32)
        self.matcher.register_template_array('icon', self.tpl)
        self.hit = ScreenAnchor('icon', (0, 0, 3, 2))

    def test_diff_black_and_gray(self):
        dark = np.zeros((4, 4, 3), dtype=np.uint8)
        frame = dark.copy()
        frame[:2] = 255
        self.assertEqual(m.frame_diff_score(dark, frame), 0.5)
        self.assertEqual(m.frame_diff_score(dark, frame, roi=(0, 0, 4, 2)), 1)
        self.assertFalse(m.is_black_frame(frame))
        self.assertTrue(m.is_black_frame(frame, roi=(0, 2, 4, 2)))
        gray = m.to_gray_f32(np.array([[[100, 0, 0]]]))
        self.assertEqual(gray.dtype, np.float32)
        self.assertAlmostEqual(gray.item(), 11.4, places=5)
        with self.assertRaises(ValueError):
            m.to_gray_f32(frame[:, :, :2])
        with self.assertRaises(ValueError):
            m.frame_diff_score(dark, frame[:2])

    def test_skill_green(self):
        frame = np.zeros((4, 4, 3), dtype=np.uint8)
        frame[1] = (20, 200, 40)
        frame[2] = (230, 180, 220)
        ratio = m.color_ratio_in_roi(frame, (1, 1, 2, 2),
                                     lambda b, g, r: (g > 150) & (g-r > 45) & (g-b > 55))
        self.assertEqual(ratio, 0.5)

    def test_offset_and_brightness(self):
        frame = np.zeros((11, 12), dtype=np.float32)
        for scale, bias in [(1, 0), (2, 31)]:
            frame[9:, 9:] = self.tpl * scale + bias
            score, roi = self.matcher.match_anchor(frame, ScreenAnchor('icon', (3, 2, 9, 9)))
            self.assertAlmostEqual(score, 1)
            self.assertEqual(roi, (9, 9, 3, 2))

    def test_constant_and_invalid_templates(self):
        flat = np.full((15, 21), 126.33, dtype=np.float32)
        t, norm, _ = self.matcher.load_template('icon')
        self.assertEqual(m.match_template_zncc(flat, t, norm), (0, 0, 0))
        with self.assertRaises(ValueError):
            self.matcher.register_template_array('flat', flat)
        with self.assertRaises(ValueError):
            m.match_template_zncc(flat, t, 0)
        with self.assertRaises(ValueError):
            m.match_template_zncc(flat[:1], t, norm)

    def test_minimum_and_fallback(self):
        frame = np.vstack([self.tpl, self.tpl])
        frame[2, 0] += 30
        second = ScreenAnchor('icon', (0, 2, 3, 2), 0.8)
        expected = np.corrcoef(self.tpl.ravel(), frame[2:].ravel())[0, 1]
        spec = ScreenSpec('multi', (self.hit, second))
        self.assertAlmostEqual(self.matcher.match_screen(frame, spec).score, expected)
        frame[2:] = 0
        self.assertIsNone(self.matcher.match_screen(frame, spec))
        fallback = ScreenSpec('alt', spec.anchors, (second, self.hit))
        self.assertAlmostEqual(self.matcher.match_screen(frame, fallback).score, 1)

    def test_redline_priority_short_circuit_and_gray_reuse(self):
        ordinary = ScreenSpec('ordinary', (self.hit,))
        missing = ScreenSpec('missing', (ScreenAnchor('missing.png', self.hit.roi),))
        danger = ScreenSpec('danger', (self.hit,), is_redline=True)
        early = ScreenSpec('early', (self.hit,))
        miss = ScreenSpec('miss', (ScreenAnchor('icon', (0, 2, 3, 2)),), is_redline=True)
        frame = np.vstack([self.tpl, self.tpl * 0])
        with patch.object(m, 'to_gray_f32', wraps=m.to_gray_f32) as gray:
            result = self.matcher.match_candidates(frame, [ordinary, missing, miss, danger])
            self.assertEqual(gray.call_count, 1)
        self.assertEqual(result.screen_id, 'danger')
        self.assertTrue(result.is_redline)
        result = self.matcher.match_candidates(frame, [danger], redline_specs=[early])
        self.assertEqual(result.screen_id, 'early')
        self.assertTrue(result.is_redline)

    def test_disk_cache_and_missing(self):
        with tempfile.TemporaryDirectory() as root:
            matcher = m.TemplateMatcher(Path(root))
            rgb = np.random.default_rng(4).integers(256, size=(2, 3, 3), dtype=np.uint8)
            Image.fromarray(rgb).save(Path(root) / 'a.png')
            with patch.object(Image, 'open', wraps=Image.open) as opened:
                matcher.load_template('a.png')
                anchor = ScreenAnchor('a.png', self.hit.roi)
                score, _ = matcher.match_anchor(m.to_gray_f32(rgb[:, :, ::-1]), anchor)
                self.assertAlmostEqual(score, 1)
                self.assertEqual(opened.call_count, 1)
            with self.assertRaises(FileNotFoundError):
                matcher.load_template('absent.png')

    def test_invalid_roi(self):
        for roi in [(-1, 0, 3, 2), (0, 0, 0, 1), (1, 0, 3, 2), (0, 1, 3, 2)]:
            with self.assertRaises(ValueError):
                self.matcher.match_anchor(self.tpl, ScreenAnchor('icon', roi))
            with self.assertRaises(ValueError):
                m.frame_diff_score(self.tpl, self.tpl, roi=roi)
