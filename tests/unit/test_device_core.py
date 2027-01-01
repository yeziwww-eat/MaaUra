import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import numpy as np
from maa.define import MaaAdbScreencapMethodEnum as Method

from maaura.core import (
    DeviceConfig,
    DeviceConnectionError,
    JobTimeoutError,
    capture_frame_bounded,
    check_frame_health,
    connect_controller,
    wait_job_bounded,
)
from maaura.core.device import screencap_method_plan


def fake_job(done=True, succeeded=True):
    job = Mock(done=done, succeeded=succeeded, status='success' if succeeded else 'failed')
    job.wait.side_effect = AssertionError('禁止阻塞等待')
    return job


def fake_controller(frame):
    controller = Mock(cached_image=frame)
    controller.post_connection.return_value = fake_job()
    controller.post_screencap.return_value = fake_job()
    return controller


class DeviceCoreTests(unittest.TestCase):
    config = DeviceConfig(Path('fake-adb'), None, 0, 'offline:1234')

    def test_wait_success_and_failure(self):
        job = fake_job()
        self.assertIs(wait_job_bounded(job), job)
        job.wait.assert_not_called()
        failed = fake_job(succeeded=False)
        with self.assertRaisesRegex(RuntimeError, 'capture.*failed'):
            wait_job_bounded(failed, label='capture')
        self.assertIs(wait_job_bounded(failed, require_succeeded=False), failed)
        failed.wait.assert_not_called()

    def test_wait_timeout_caps_last_sleep(self):
        job = fake_job(done=False)
        with patch('time.monotonic', side_effect=[0, 0, 0.25]), patch('time.sleep') as sleep:
            with self.assertRaisesRegex(JobTimeoutError, 'connection'):
                wait_job_bounded(job, label='connection', timeout_s=0.25, poll_interval_s=0.5)
            sleep.assert_called_once_with(0.25)
        job.wait.assert_not_called()

    def test_invalid_wait_limits(self):
        for field in ('timeout_s', 'poll_interval_s'):
            for value in (True, 0, -1, float('nan'), float('inf'), '1'):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    wait_job_bounded(fake_job(), **{field: value})

    def test_bright_frame_and_wrong_resolution(self):
        frame = np.zeros((1280, 720, 3), np.uint8)
        frame[:256] = 255
        health = check_frame_health(frame)
        self.assertTrue(health.ok)
        self.assertEqual((health.r_sat, health.g_sat, health.b_sat), (0.2, 0.2, 0.2))
        self.assertFalse(check_frame_health(frame.transpose(1, 0, 2)).ok)
        mismatch = check_frame_health(np.zeros((1920, 1080, 3), np.uint8))
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.reason, '分辨率为 (1080, 1920)，期望 (720, 1280)')

    def test_landscape_stops_before_screencap_fallback(self):
        for width, height in ((1280, 720), (1600, 900)):
            with self.subTest(width=width, height=height):
                frame = np.zeros((height, width, 3), np.uint8)
                health = check_frame_health(frame)
                self.assertIs(health.ok, False)
                self.assertRegex(health.reason, '横屏.*720×1280')
                self.assertEqual(check_frame_health(frame, expected_resolution=None), health)
                factory = Mock(return_value=fake_controller(frame))
                with self.assertRaisesRegex(DeviceConnectionError, '横屏.*720×1280'):
                    connect_controller(self.config, controller_factory=factory)
                factory.assert_called_once()

    def test_green_pollution_and_exact_limit(self):
        frame = np.zeros((1000, 1, 4), np.uint8)
        frame[:27, :, 0] = 255
        frame[:74, :, 1] = 255
        self.assertTrue(check_frame_health(frame, expected_resolution=None).ok)
        frame[74:106, :, 1] = 255
        health = check_frame_health(frame, expected_resolution=None)
        self.assertFalse(health.ok)
        self.assertEqual((health.r_sat, health.g_sat, health.b_sat), (0, 0.106, 0.027))

    def test_invalid_frames(self):
        for frame in (None, [], np.zeros((2, 2)), np.zeros((2, 2, 2)), np.zeros((0, 1, 3))):
            health = check_frame_health(frame, expected_resolution=None)
            self.assertFalse(health.ok)
            self.assertTrue(health.reason)
        for frame in (None, np.array([])):
            with self.assertRaises(DeviceConnectionError):
                capture_frame_bounded(fake_controller(frame))

    def test_plan_excludes_netcat(self):
        plan = screencap_method_plan()
        self.assertEqual(plan, (('RawWithGzip', int(Method.RawWithGzip)),
                                ('Default', int(Method.Default & ~Method.RawByNetcat))))
        self.assertFalse(any(bits & int(Method.RawByNetcat) for _, bits in plan))
        with self.assertRaisesRegex(ValueError, 'RawByNetcat'):
            connect_controller(self.config, controller_factory=Mock(), method_plan=(('bad', 8),))

    def test_unhealthy_primary_falls_back(self):
        bad = np.full((2, 3, 3), (0, 255, 0), np.uint8)
        good = fake_controller(np.zeros_like(bad))
        factory = Mock(side_effect=[fake_controller(bad), good])
        result = connect_controller(self.config, controller_factory=factory, expected_resolution=(3, 2))
        self.assertIs(result.controller, good)
        self.assertTrue(result.health.ok)
        self.assertEqual((result.address, result.screencap_method), ('offline:1234', 'Default'))
        self.assertEqual(factory.call_args_list, [
            call(adb_path=self.config.adb_executable, address='offline:1234', screencap_methods=bits)
            for _, bits in screencap_method_plan()])

    def test_all_failures_and_programming_error(self):
        factory = Mock(side_effect=[OSError('offline'), fake_controller(None)])
        with self.assertRaisesRegex(DeviceConnectionError, 'override.*RawWithGzip.*offline.*Default.*cached_image'):
            connect_controller(self.config, address='override', controller_factory=factory)
        with self.assertRaises(TypeError):
            connect_controller(self.config, controller_factory=Mock(side_effect=TypeError))
        with self.assertRaisesRegex(ValueError, 'address'):
            connect_controller(self.config, address=' ', controller_factory=Mock())
