import unittest
from dataclasses import replace

import numpy as np

from maaura.vision.common_screens import (
    COMMON_GACHA, COMMON_HOME, COMMON_REDLINE_SPECS, COMMON_REFILL_CONFIRM, COMMON_REFILL_PANEL,
)
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.redline import RedlineKind, check_redline_screen


class CommonScreensTest(unittest.TestCase):
    def test_refill_rejects_similar_gray_buttons(self):
        anchor, = COMMON_REFILL_CONFIRM.anchors
        self.assertGreaterEqual(anchor.threshold, .95)
        x, y, w, h = anchor.roi
        tile = np.zeros((h, w), np.uint8)
        tile[15:95, 20:290] = tile[15:95, 360:630] = 200
        matcher = TemplateMatcher()
        matcher.register_template_array(anchor.template, tile)
        frame = np.zeros((1280, 720), np.uint8)
        frame[y:y+h, x:x+w] = tile
        hit = matcher.match_screen(frame, COMMON_REFILL_CONFIRM)
        self.assertAlmostEqual(hit.score, 1., places=5)
        self.assertTrue(hit.is_redline)
        # 上下对称的模板与交替行噪声正交，按目标相关系数构造双钮负例。
        noise = tile.std() * (1/.899**2 - 1)**.5
        other = frame.astype(np.float32)
        other[y:y+h, x:x+w] += noise * np.where(np.arange(h)[:, None] % 2, 1, -1)
        probe = replace(COMMON_REFILL_CONFIRM, anchors=(replace(anchor, threshold=.8),))
        self.assertAlmostEqual(matcher.match_screen(other, probe).score, .899, places=3)
        self.assertIsNone(matcher.match_screen(other, COMMON_REFILL_CONFIRM))

    def test_redline_order_and_flags(self):
        self.assertEqual(COMMON_REDLINE_SPECS, (COMMON_GACHA, COMMON_REFILL_PANEL))
        self.assertNotIn(COMMON_REFILL_CONFIRM, COMMON_REDLINE_SPECS)
        self.assertEqual(check_redline_screen(COMMON_REFILL_CONFIRM.screen_id).kind, RedlineKind.REFILL_ASK_USER)
        for spec in COMMON_REDLINE_SPECS:
            self.assertTrue(spec.is_redline, spec.screen_id)
        self.assertFalse(COMMON_HOME.is_redline)

    def test_templates_and_rois(self):
        cases = (
            (COMMON_GACHA, "common.gacha", "common/gacha_banner.png", (0, 0, 260, 78)),
            (COMMON_REFILL_PANEL, "common.refill_panel", "common/refill_panel.png", (128, 126, 110, 96)),
            (COMMON_REFILL_CONFIRM, "common.refill_confirm", "common/refill_confirm.png", (40, 845, 650, 110)),
        )
        for spec, screen_id, template, roi in cases:
            with self.subTest(screen_id=screen_id):
                self.assertEqual(spec.screen_id, screen_id)
                self.assertEqual(len(spec.anchors), 1)
                anchor = spec.anchors[0]
                self.assertEqual(anchor.template, template)
                self.assertEqual(anchor.roi, roi)
                x, y, w, h = anchor.roi
                self.assertTrue(0 <= x < x + w <= 720)
                self.assertTrue(0 <= y < y + h <= 1280)

    def test_home_requires_both_anchors(self):
        self.assertEqual(COMMON_HOME.screen_id, 'common.home')
        self.assertEqual([(a.template, a.roi, a.threshold) for a in COMMON_HOME.anchors], [
            ('common/home_tab.png', (315, 1242, 80, 38), .90),
            ('common/home_gift_icon.png', (560, 840, 150, 140), .90),
        ])
        matcher = TemplateMatcher()
        rng = np.random.default_rng(42)
        layers = []
        for anchor in COMMON_HOME.anchors:
            x, y, w, h = anchor.roi
            self.assertTrue(0 <= x < x + w <= 720 and 0 <= y < y + h <= 1280)
            tile = rng.integers(0, 256, (16, 16), dtype=np.uint8)
            matcher.register_template_array(anchor.template, tile)
            frame = np.zeros((1280, 720), dtype=np.uint8)
            frame[y:y+16, x:x+16] = tile
            layers.append(frame)
        for frame in [np.zeros_like(layers[0]), *layers]:
            self.assertIsNone(matcher.match_screen(frame, COMMON_HOME))
        self.assertEqual(matcher.match_screen(layers[0] + layers[1], COMMON_HOME).screen_id, 'common.home')
