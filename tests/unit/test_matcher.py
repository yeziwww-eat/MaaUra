import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from maaura.tasks._base import ColorPoint, ScreenAnchor, ScreenSpec
from maaura.vision import matcher as m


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

    def test_gray_peak_does_not_hide_green(self):
        gray = np.repeat(self.tpl[:, :, None], 3, axis=2)
        green = gray.copy()
        green[:, :, 1] += 110
        self.matcher.register_template_array('green', green)
        frame = np.hstack((gray, green))
        frame[0, 3] += 12
        anchor = ScreenAnchor('green', (0, 0, 6, 2), .85, color_tolerance=10)
        mono = m.to_gray_f32(frame)
        self.assertEqual(self.matcher.match_anchor(mono, replace(anchor, color_tolerance=None))[1], (0, 0, 3, 2))
        score, roi = self.matcher.match_anchor(mono, anchor, frame_bgr=frame)
        self.assertGreaterEqual(score, .85)
        self.assertEqual(roi, (3, 0, 3, 2))
        strict = replace(anchor, threshold=1.)
        self.assertIsNone(self.matcher.match_screen(frame, ScreenSpec('strict', (strict,))))

    def test_prime_roi_against_sliding_windows(self):
        rng = np.random.default_rng(917)
        frame = rng.integers(256, size=(197, 251, 3), dtype=np.uint8)
        mono = m.to_gray_f32(frame).astype(np.float64)
        windows = np.lib.stride_tricks.sliding_window_view
        for h, w in ((3, 5), (8, 7), (11, 13)):
            with self.subTest(shape=(h, w)):
                template = rng.normal(size=(h, w))
                template -= template.mean()
                norm = np.linalg.norm(template)
                tiles = windows(mono, (h, w))
                centered = tiles - tiles.mean(axis=(-2, -1), keepdims=True)
                scores = np.einsum('ijhw,hw->ij', centered, template)
                scores /= np.linalg.norm(centered, axis=(-2, -1)) * norm
                y, x = np.unravel_index(scores.argmax(), scores.shape)
                actual = m.match_template_zncc(mono, template, norm)
                self.assertEqual(actual[1:], (x, y))
                self.assertLess(abs(actual[0] - scores[y, x]), 1e-6)
                mean = (135., 122., 129.)
                rgb = windows(frame, (h, w), axis=(0, 1)).mean(axis=(-2, -1))[:, :, ::-1]
                dists = np.linalg.norm(rgb - mean, axis=2)
                valid = np.where(dists <= 15, scores, -np.inf)
                y, x = np.unravel_index(valid.argmax(), scores.shape)
                score, u, v, dist = m.match_template_color(
                    frame, mono, template, norm, mean, color_tolerance=15, threshold=0)
                self.assertEqual((u, v), (x, y))
                self.assertLess(abs(score - scores[y, x]), 1e-6)
                self.assertLess(abs(dist - dists[y, x]), 1e-6)

    def test_six_gray_peaks_cannot_hide_green(self):
        gray = np.repeat(self.tpl[:, :, None], 3, axis=2)
        green = gray.copy()
        green[:, :, 1] += 110
        self.matcher.register_template_array('green', green)
        frame = np.hstack([gray] * 6 + [green])
        frame[0, 18] += 12
        anchor = ScreenAnchor('green', (0, 0, 21, 2), .85, color_tolerance=10)
        result = self.matcher.match_screen(frame, ScreenSpec('green', (anchor,)))
        self.assertEqual(result.matched_roi, (18, 0, 3, 2))
        self.assertGreaterEqual(result.score, .85)

    def test_lazy_gray_shared_clipped_roi_and_explicit_gray(self):
        frame = np.zeros((1280, 720, 3), dtype=np.uint8)
        frame[:2, :3] = self.tpl[:, :, None]
        self.matcher.register_template_array('inverse', -self.tpl)
        miss = ScreenAnchor('inverse', (0, 0, 2, 1), offset=(1, 1))
        expected = ScreenSpec('icon', (self.hit,))
        with patch.object(m, 'to_gray_f32', wraps=m.to_gray_f32) as gray:
            result = self.matcher.match_candidates(frame, [ScreenSpec('miss', (miss,)), expected])
            self.assertEqual(result.screen_id, 'icon')
            self.assertEqual(gray.call_count, 1)
            self.assertEqual(gray.call_args.args[0].shape, (2, 3, 3))
            mono = np.zeros(frame.shape[:2], dtype=np.float32)
            self.assertIsNone(self.matcher.match_screen(frame, expected, frame_gray=mono))
            self.assertEqual(gray.call_count, 1)
            frame.fill(0)
            self.assertIsNone(self.matcher.match_candidates(frame, [expected]))

    def test_reregister_invalidates_all_spectrum_sizes(self):
        for width in (7, 11):
            frame = np.pad(self.tpl, ((0, 0), (0, width - 3)))
            anchor = replace(self.hit, roi=(0, 0, width, 2))
            self.assertAlmostEqual(self.matcher.match_anchor(frame, anchor)[0], 1)
        self.matcher.register_template_array('icon', -self.tpl)
        for width in (7, 11):
            frame = np.pad(-self.tpl, ((0, 0), (width - 3, 0)))
            anchor = replace(self.hit, roi=(0, 0, width, 2))
            score, roi = self.matcher.match_anchor(frame, anchor)
            self.assertAlmostEqual(score, 1)
            self.assertEqual(roi, (width - 3, 0, 3, 2))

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

    def test_alternate_skin_and_short_circuit(self):
        self.matcher.register_template_array('inverse', -self.tpl)
        frame = np.pad(self.tpl, ((2, 0), (4, 0)))
        anchor = ScreenAnchor('inverse', (4, 2, 3, 2), alternates=('icon', 'missing.png'))
        result = self.matcher.match_screen(frame, ScreenSpec('skin', (anchor,)))
        self.assertEqual((result.screen_id, result.matched_roi), ('skin', anchor.roi))
        self.assertAlmostEqual(result.score, 1)
        frame[2, 4] += 30
        difficult = replace(anchor, threshold=0.999, alternates=('icon',))
        score, roi = self.matcher.match_anchor(frame, difficult)
        self.assertEqual(roi, anchor.roi)
        self.assertAlmostEqual(score, np.corrcoef(self.tpl.ravel(), frame[2:, 4:].ravel())[0, 1])

    def test_color_veto_and_alternate(self):
        dark = np.repeat(self.tpl[:, :, None], 3, axis=2).astype(np.uint8)
        green = dark + np.array([0, 150, 30], dtype=np.uint8)
        self.matcher.register_template_array('green', green)
        self.matcher.register_template_array('dark', dark)
        anchor = ScreenAnchor('green', self.hit.roi)
        self.assertAlmostEqual(self.matcher.match_anchor(m.to_gray_f32(dark), anchor)[0], 1)
        checked = replace(anchor, color_tolerance=0)
        spec = ScreenSpec('button', (checked,))
        self.assertAlmostEqual(self.matcher.match_screen(green, spec).score, 1)
        self.assertIsNone(self.matcher.match_screen(dark, spec))
        zero = replace(checked, threshold=0)
        self.assertIsNone(self.matcher.match_screen(dark, ScreenSpec('zero', (zero,))))
        alternate = replace(checked, alternates=('dark',))
        self.assertAlmostEqual(self.matcher.match_screen(dark, ScreenSpec('alt', (alternate,))).score, 1)

    def test_rgb_distance_at_peak_and_invalid_inputs(self):
        image = np.stack((self.tpl, self.tpl + 10, self.tpl + 40), axis=2)
        frame = np.pad(image, ((1, 0), (2, 0), (0, 0)))
        gray = m.to_gray_f32(frame)
        tpl, norm, _ = self.matcher.load_template('icon')
        b, g, r = image.mean(axis=(0, 1), dtype=np.float64)
        args = frame, gray, tpl, norm, (r + 3, g + 4, b)
        score, x, y, dist = m.match_template_color(*args, color_tolerance=5)
        self.assertAlmostEqual(score, 1)
        self.assertEqual((x, y, dist), (2, 1, 5))
        for invalid in (-1, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                m.match_template_color(*args, color_tolerance=invalid)
        anchor = replace(self.hit, color_tolerance=20)
        for bgr in (None, gray, frame[:, :, :2], frame):
            with self.assertRaises(ValueError):
                self.matcher.match_anchor(gray, anchor, frame_bgr=bgr)

    def test_offset_clips_all_edges(self):
        frame = np.pad(self.tpl, ((6, 0), (6, 0)))
        self.assertIsNone(self.matcher.match_screen(frame, ScreenSpec('fixed', (self.hit,))))
        moved = replace(self.hit, offset=(10, 10))
        result = self.matcher.match_screen(frame, ScreenSpec('moved', (moved,)))
        self.assertEqual(result.matched_roi, (6, 6, 3, 2))
        for offset in ((-1, 0), (0, -1)):
            with self.assertRaises(ValueError):
                self.matcher.match_anchor(frame, replace(self.hit, offset=offset))

    def test_color_point_boundaries(self):
        frame = np.array([[[5, 100, 240]]], dtype=np.uint8)
        point = ColorPoint(0, 0, (220, 120, 25))
        self.assertTrue(m.match_color_points(frame, [point]))
        miss = replace(point, tolerance=19)
        self.assertFalse(m.match_color_points(frame, [miss]))
        for image, points in [(frame, []), (self.tpl, [point]), (frame[:, :, :2], [point])]:
            with self.assertRaises(ValueError):
                m.match_color_points(image, points)
        for bad in (replace(point, x=-1), replace(point, y=1), replace(point, tolerance=-1)):
            with self.assertRaises(ValueError):
                m.match_color_points(frame, [miss, bad])

    def test_points_only_and_combined(self):
        frame = np.zeros((5, 6, 3), dtype=np.uint8)
        frame[3, 5] = (5, 100, 240)
        points = (ColorPoint(5, 3, (240, 100, 5), 0), ColorPoint(1, 4, (0, 0, 0)))
        spec = ScreenSpec('points', (), color_points=points)
        result = self.matcher.match_screen(frame, spec)
        self.assertEqual((result.score, result.matched_roi), (1.0, (1, 3, 5, 2)))
        both = replace(spec, anchors=(self.hit,))
        self.assertIsNone(self.matcher.match_screen(frame, both))
        frame[:2, :3] = self.tpl[:, :, None]
        self.assertEqual(self.matcher.match_screen(frame, both).matched_roi, self.hit.roi)
        frame[4, 1] = 255
        self.assertIsNone(self.matcher.match_screen(frame, both))
        self.assertIsNone(self.matcher.match_screen(frame, spec))

    def test_landscape_clipped_portrait_anchor(self):
        frame = np.zeros((720, 1280), dtype=np.float32)
        for y in (719, 720, 1100):
            for threshold, miss in ((.85, 0.), (0., -float('inf'))):
                anchor = ScreenAnchor('icon', (0, y, 3, 2), threshold)
                self.assertEqual(self.matcher.match_anchor(frame, anchor), (miss, anchor.roi))
        for roi in ((0, 0, 2, 2), (0, 719, 2, 2), (0, -1, 3, 2)):
            with self.assertRaises(ValueError):
                self.matcher.match_anchor(frame, ScreenAnchor('icon', roi))

    def test_invalid_roi(self):
        for roi in [(-1, 0, 3, 2), (0, 0, 0, 1), (1, 0, 3, 2), (0, 1, 3, 2)]:
            with self.assertRaises(ValueError):
                self.matcher.match_anchor(self.tpl, ScreenAnchor('icon', roi))
            with self.assertRaises(ValueError):
                m.frame_diff_score(self.tpl, self.tpl, roi=roi)
