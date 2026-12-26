import unittest

import numpy as np

from maauma.vision.common_screens import (
    COMMON_GACHA, COMMON_HOME, COMMON_REDLINE_SPECS, COMMON_REFILL_CONFIRM, COMMON_REFILL_PANEL,
)
from maauma.vision.matcher import TemplateMatcher


class CommonScreensTest(unittest.TestCase):
    def test_redline_order_and_flags(self):
        self.assertEqual(COMMON_REDLINE_SPECS, (COMMON_GACHA, COMMON_REFILL_PANEL, COMMON_REFILL_CONFIRM))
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
