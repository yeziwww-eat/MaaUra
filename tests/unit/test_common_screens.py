import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np
from PIL import Image

from maaura.vision.common_screens import (
    COMMON_GACHA, COMMON_HOME, COMMON_REDLINE_SPECS, COMMON_REFILL_CONFIRM, COMMON_REFILL_PANEL,
    COMMON_CLAIM_DONE, COMMON_CLAIM_DONE_TALL, COMMON_SAFE_POPUPS, COMMON_STORY_UNLOCK, COMMON_STORY_UNLOCK_TALL,
    COMMON_EVENT_REWARD_BOX, COMMON_EVENT_PT_RESULT, COMMON_MAIN_STORY_UNLOCK, COMMON_LIMITED_SALE_OPEN,
)
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.redline import RedlineKind, check_redline_screen


TMP = Path(__file__).resolve().parents[2] / '.runtime/tmp'
PATROL = (
    (COMMON_EVENT_REWARD_BOX, (360, 1178)),
    (COMMON_EVENT_PT_RESULT, (360, 1178)),
    (COMMON_MAIN_STORY_UNLOCK, (360, 834)),
    (COMMON_LIMITED_SALE_OPEN, (200, 832)),
    (COMMON_CLAIM_DONE, (360, 834)),
)


def popup_tile(root, anchor):
    path = root / anchor.template
    if path.is_file():
        with Image.open(path) as image:
            return np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
    _, _, w, h = anchor.roi
    rng = np.random.default_rng(list(anchor.template.encode()))
    return rng.integers(60, 256, (h, w, 3), dtype=np.uint8)


def popup_matcher():
    matcher = TemplateMatcher()
    for spec, _ in COMMON_SAFE_POPUPS:
        for anchor in spec.anchors:
            if not (matcher.templates_root / anchor.template).is_file():
                matcher.register_template_array(anchor.template, popup_tile(matcher.templates_root, anchor))
    return matcher


def story_frame(spec=COMMON_STORY_UNLOCK_TALL, *, replay=True):
    dumps = TMP / 'dumps'
    hits = TMP / 'fallback_hits'
    short = '1798880125612065400_safe_popup.png'
    paths = {
        COMMON_CLAIM_DONE_TALL.screen_id: (dumps / '20270102_011846_861803_tour_stop/000206.png',),
        COMMON_STORY_UNLOCK_TALL.screen_id: (dumps / '20270101_032058_149974_arena_stop/000565.png',),
        COMMON_STORY_UNLOCK.screen_id: (TMP / 'live_b2_verify/notice.png',),
        COMMON_CLAIM_DONE.screen_id: (hits / 'processed' / short, hits / short),
    }
    root = TemplateMatcher().templates_root
    if (replay and spec.screen_id in paths
            and all((root / a.template).is_file() for a in spec.anchors)):
        for path in paths[spec.screen_id]:
            if path.is_file():
                with Image.open(path) as image:
                    return np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
    frame = np.full((1280, 720, 3), 160, np.uint8)
    for anchor in spec.anchors:
        x, y, w, h = anchor.roi
        frame[y:y+h, x:x+w] = popup_tile(root, anchor)
    return frame


class CommonScreensTest(unittest.TestCase):
    def test_safe_popups_require_two_bright_anchors(self):
        matcher = popup_matcher()
        self.assertEqual(COMMON_SAFE_POPUPS, ((COMMON_STORY_UNLOCK_TALL, (360, 1182)),
                                              (COMMON_STORY_UNLOCK, (360, 834)),
                                              (COMMON_CLAIM_DONE_TALL, (360, 1182)), *PATROL))
        for spec, point in COMMON_SAFE_POPUPS:
            frame = story_frame(spec, replay=False)
            self.assertGreaterEqual(matcher.match_screen(frame, spec).score, .96)
            self.assertEqual(len(spec.anchors), 2)
            for anchor in spec.anchors:
                self.assertEqual(matcher.load_template(anchor.template)[2], anchor.roi[2:])
                self.assertEqual((anchor.threshold, anchor.offset, anchor.color_tolerance), (.90, (6, 6), 28.0))
                x, y, w, h = anchor.roi
                for factor in (0, .5, .63):
                    masked = frame.copy()
                    masked[y:y+h, x:x+w] = frame[y:y+h, x:x+w] * factor
                    self.assertIsNone(matcher.match_screen(masked, spec))
            self.assertEqual(point, (x+w//2, y+h//2))

    def test_patrol_replays_and_buttonless_animations(self):
        matcher = popup_matcher()
        specs = [s for s, _ in PATROL]
        self.assertEqual([s.screen_id for s in specs], [
            'common.event_reward_box', 'common.event_pt_result', 'common.main_story_unlock',
            'common.limited_sale_open', 'common.claim_done'])
        samples = [('1798843644429', 0), ('1798843638941', 1), ('1798843647896', 1),
                   ('1798839219355', 2), ('1798843641995', None), ('179884365', None), ('1798875151288', 3),
                   ('1798838873300', 3), ('1798843651249', None), ('1798846010333', None)]
        hits = TMP / 'fallback_hits'
        paths = [(path, index) for prefix, index in samples for folder in (hits / 'processed', hits)
                 for path in folder.glob(prefix + '*.png')]
        paths.extend([(TMP / 'dumps/20270102_074257_349367_needs_review/000779.png', 0),
                      (TMP / 'dumps/20270101_012929_415697_home_blocked_redline/000122.png', None),
                      (TMP / 'dumps/20270102_061759_729728_blocked_redline/001381.png', None)])

        def matches(frame):
            return [i for i, spec in enumerate(specs) if matcher.match_screen(frame, spec)]

        for i, spec in enumerate(specs):
            frame = story_frame(spec)
            self.assertEqual(matches(frame), [i])
            self.assertEqual(matches((frame * .63).astype(np.uint8)), [])
            x, y, w, h = spec.anchors[-1].roi
            frame[y:y+h, x:x+w] = 160
            self.assertEqual(matches(frame), [])
        for spec, _ in COMMON_SAFE_POPUPS:
            frame = story_frame(spec)
            self.assertEqual([s for s, _ in COMMON_SAFE_POPUPS if matcher.match_screen(frame, s)], [spec])
            if spec != COMMON_LIMITED_SALE_OPEN:
                self.assertIsNone(matcher.match_screen(frame, COMMON_LIMITED_SALE_OPEN))
        for path, index in paths:
            if path.is_file():
                with self.subTest(sample=path.name), Image.open(path) as image:
                    frame = np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
                    if index is not None and specs[index] == COMMON_LIMITED_SALE_OPEN:
                        self.assertGreaterEqual(matcher.match_screen(frame, COMMON_LIMITED_SALE_OPEN).score, .96)
                        self.assertEqual([s for s, _ in COMMON_SAFE_POPUPS if matcher.match_screen(frame, s)],
                                         [COMMON_LIMITED_SALE_OPEN])
                    self.assertEqual(matches(frame), [] if index is None else [index])
                    self.assertEqual(matches((frame * .63).astype(np.uint8)), [])

    def test_claim_done_replay(self):
        matcher = popup_matcher()
        spec = COMMON_CLAIM_DONE_TALL
        frame = story_frame(spec)
        self.assertEqual(spec.screen_id, 'common.claim_done_tall')
        self.assertGreaterEqual(matcher.match_screen(frame, spec).score, .96)
        self.assertIsNone(matcher.match_screen((frame * .63).astype(np.uint8), spec))
        self.assertIsNone(matcher.match_screen(story_frame(), spec))
        self.assertIsNone(matcher.match_screen(frame, COMMON_STORY_UNLOCK_TALL))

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
            tile = np.repeat(tile[:, :, None], 3, axis=2)
            matcher.register_template_array(anchor.template, tile)
            frame = np.zeros((1280, 720, 3), dtype=np.uint8)
            frame[y:y+16, x:x+16] = tile
            layers.append(frame)
        for frame in [np.zeros_like(layers[0]), *layers]:
            self.assertIsNone(matcher.match_screen(frame, COMMON_HOME))
        self.assertEqual(matcher.match_screen(layers[0] + layers[1], COMMON_HOME).screen_id, 'common.home')
        for i in range(2):
            dim = (layers[i] * .63).astype(np.uint8)
            self.assertIsNone(matcher.match_screen(dim + layers[1-i], COMMON_HOME))
