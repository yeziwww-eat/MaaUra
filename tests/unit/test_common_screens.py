import unittest

from maauma.vision.common_screens import (
    COMMON_GACHA, COMMON_HOME, COMMON_REDLINE_SPECS, COMMON_REFILL_CONFIRM, COMMON_REFILL_PANEL,
)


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
            (COMMON_HOME, "common.home", "common/home_tab.png", (240, 1160, 240, 120)),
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
