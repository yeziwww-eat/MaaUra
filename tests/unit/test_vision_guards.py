import unittest
from unittest.mock import patch

import numpy as np

from maaura.vision.guards import LoadingGuard, ResourceGuard
from maaura.vision.matcher import to_gray_f32


class LoadingGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = LoadingGuard()

    def test_black_dim_and_bright_flat_frames_are_loading(self):
        for value in (0, 240):
            with self.subTest(value=value):
                state = self.guard.classify_frame(np.full((96, 96, 3), value, np.uint8))
                self.assertTrue(state.is_loading)
                self.assertTrue(state.reason)
                self.assertIsInstance(state.luma_mean, float)
                self.assertIsInstance(state.luma_std, float)

    def test_bright_frame_only_converts_sample_to_gray(self):
        frame = np.random.default_rng(7).integers(70, 220, (1280, 720, 3), dtype=np.uint8)
        with patch('maaura.vision.guards.to_gray_f32', wraps=to_gray_f32) as gray, \
                patch('maaura.vision.guards.is_black_frame') as black:
            self.assertEqual(self.guard.classify_frame(frame).reason, 'ready')
            black.assert_not_called()
            gray.assert_called_once()
            self.assertEqual(gray.call_args.args[0].shape, (160, 90, 3))

    def test_black_frame_even_when_sample_grid_is_bright(self):
        frame = np.zeros((160, 160, 3), np.uint8)
        for value in (0, 255):
            with self.subTest(value=value):
                frame[::8, ::8] = value
                self.assertEqual(self.guard.classify_frame(frame).reason, 'black_frame')

    def test_dark_stripes_are_loading_and_normal_bright_screen_is_ready(self):
        stripes = np.full((160, 160, 3), 72, np.uint8)
        stripes[::16] = 8
        self.assertTrue(self.guard.is_loading_frame(stripes))
        normal = np.random.default_rng(7).integers(70, 220, (160, 160, 3), dtype=np.uint8)
        self.assertFalse(self.guard.is_loading_frame(normal))

    def test_ready_initial_frame_needs_no_capture(self):
        frame = np.random.default_rng(8).integers(60, 220, (80, 80, 3), dtype=np.uint8)
        result, ready, waited = self.guard.wait_until_ready(lambda: self.fail('unexpected capture'), initial_frame=frame)
        self.assertIs(result, frame)
        self.assertTrue(ready)
        self.assertEqual(waited, 0)

    def test_loading_frame_recaptures_until_ready(self):
        frames = iter((np.full((64, 64, 3), 0, np.uint8), np.full((64, 64, 3), 90, np.uint8)))
        sleeps = []
        result, ready, waited = self.guard.wait_until_ready(lambda: next(frames), max_wait_s=1, poll_s=.1,
                                                              clock=iter((0, 0, 0, .1, .1, .1)).__next__,
                                                              sleep_fn=sleeps.append)
        self.assertTrue(ready)
        self.assertEqual(waited, 1)
        self.assertEqual(float(result.mean()), 90)
        self.assertEqual(len(sleeps), 1)

    def test_timeout_and_cancel_are_bounded(self):
        black = np.zeros((64, 64, 3), np.uint8)
        ticks = iter((0, 0, .2, .2, .4, .4, .6, .6))
        _, ready, waited = self.guard.wait_until_ready(lambda: black, initial_frame=black, max_wait_s=.5,
                                                        poll_s=.2, clock=ticks.__next__, sleep_fn=lambda _: None)
        self.assertFalse(ready)
        self.assertGreaterEqual(waited, 1)

        class Cancel:
            def is_set(self):
                return True

        result, ready, waited = self.guard.wait_until_ready(lambda: self.fail('unexpected capture'),
                                                             initial_frame=black, cancel_event=Cancel())
        self.assertIs(result, black)
        self.assertFalse(ready)
        self.assertEqual(waited, 0)


class ResourceGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = ResourceGuard()
        self.frame = np.zeros((20, 20, 3), np.uint8)

    def test_gacha_gets_one_safe_back_out_then_hard_block(self):
        first = self.guard.guard_frame(self.frame, matcher_hit='common.gacha', back_pos=(30, 40))
        second = self.guard.guard_frame(self.frame, matcher_hit='common.gacha', back_pos=(30, 40))
        self.assertEqual(first.action, 'back_out_once')
        self.assertEqual(first.back_pos, (30, 40))
        self.assertEqual(second.action, 'abort_redline')
        self.guard.reset()
        self.assertEqual(self.guard.guard_frame(self.frame, matcher_hit='common.gacha', back_pos=(1, 2)).action,
                         'back_out_once')

    def test_gacha_confirmation_and_refill_templates_hard_block(self):
        confirmed = self.guard.guard_frame(self.frame, matcher_hit='common.gacha',
                                           ocr_text='确认转蛋', back_pos=(30, 40))
        self.assertEqual(confirmed.action, 'abort_redline')
        for screen in ('common.refill_panel', 'common.refill_confirm'):
            with self.subTest(screen=screen):
                self.assertEqual(self.guard.guard_frame(self.frame, matcher_hit=screen).action, 'abort_redline')

    def test_spend_and_refill_words_block(self):
        for text in ('使用宝石进行购买', '使用道具回复TP'):
            with self.subTest(text=text):
                self.assertEqual(self.guard.guard_frame(self.frame, ocr_text=text).action, 'abort_redline')

    def test_rewards_balance_and_bottom_gacha_label_are_allowed(self):
        for text in ('獲得 寶石×50', '寶石 38,961', '轉蛋'):
            with self.subTest(text=text):
                self.assertEqual(self.guard.guard_frame(self.frame, ocr_text=text).action, 'allow')
        self.assertEqual(self.guard.guard_frame(self.frame).action, 'allow')


if __name__ == '__main__':
    unittest.main()
