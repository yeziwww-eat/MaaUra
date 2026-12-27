import io
import zipfile
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
from maa.controller import CustomController
from maa.resource import Resource
from maa.tasker import Tasker
from PIL import Image

from maaura.core.clock import now_local
from maaura.core.device import wait_job_bounded
from maaura.core.paths import resource_dir
from maaura.core.region import get_region
from maaura.runtime import (ApkUpdateError, TaskCancelledError, TaskContext, capture_official_apk_url,
                            download_official_apk, extract_official_apk_url, perform_official_apk_update,
                            stop_foreground_browser, validate_official_apk_url, verify_apk_archive)
from maaura.scheduler import SchedulerRunner, SchedulerStore
from maaura.scheduler.notify import classify_notification
from maaura.tasks._base import TaskStatus
from maaura.tasks.home import HomePlugin
from maaura.vision.engine import VisionEngine, PerfCounter
from maaura.vision.maintenance import ACTION_ROI, find_dialog_action_button
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem, OcrRunner

HOST = 'pkg-uma.komoejoy.com'
URL = f'https://{HOST}/komoe_official-2305.apk'
PREVIOUS = f'https://{HOST}/old.apk'
INTENT = f'Intent {{ act=android.intent.action.VIEW dat={URL} }}'
GAME = get_region().package_name
BROWSER = 'com.android.chromium'


def archive(skip=''):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as apk:
        for name in ('AndroidManifest.xml', 'META-INF/CERT.SF', 'META-INF/CERT.RSA', 'classes.dex'):
            if name != skip:
                apk.writestr(name, b'x' * (300000 if name == 'classes.dex' else 20))
    return buf.getvalue()


class Response(io.BytesIO):
    def __init__(self, data, size='auto', url=URL):
        super().__init__(data)
        self.headers = {} if size is None else {'Content-Length': str(len(data) if size == 'auto' else size)}
        self.url = url

    def geturl(self):
        return self.url


class ApkContract(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.engine = Mock(region=get_region(), perf=PerfCounter())
        self.engine.adb_connection_info.return_value = ('offline', 'serial')
        self.engine.fullscreen_ocr_fallback.return_value = [OcrItem('更新應用程式', .99, ACTION_ROI)]
        self.engine.ocr_roi.return_value = [OcrItem('前往商店', .98, ACTION_ROI)]
        self.commands, self.waits = [], []
        self.versions = iter([10260, 10620])
        self.install, self.intent = 'Success', INTENT
        self.http = Mock(side_effect=lambda req, timeout: Response(archive()))

    def test_urls(self):
        self.assertEqual(validate_official_apk_url(URL, 'tw'), URL)
        self.assertEqual(validate_official_apk_url(f'https://{HOST}:443/A.APK?v=1', get_region()),
                         f'https://{HOST}/A.APK?v=1')
        for bad in ('http://', 'https://evil.example/', 'https://play.google.com/', 'https://127.0.0.1/',
                    'https://[::1]/', f'https://user:pwd@{HOST}/', f'https://{HOST}:444/',
                    f'https://{HOST}.evil.example/', f'https://{HOST}/../', f'https://{HOST}/%2E%2e/'):
            with self.assertRaises(ValueError, msg=bad):
                validate_official_apk_url(bad + 'a.apk', 'tw')
        for bad in (URL + '.html', URL + '\n', URL + ' ', f'https://{HOST}/.apk', URL + '/a\0.apk'):
            self.assertRaises(ValueError, validate_official_apk_url, bad, 'tw')
        for region in ('cn', 'jp'):
            self.assertRaises(ValueError, validate_official_apk_url, URL, region)

    def test_latest_and_baseline(self):
        noise = f'ACTION_VIEW https://play.google.com/store\nACTION_VIEW https://bad.example/a.apk\n{PREVIOUS}'
        text = f'ACTION_VIEW {PREVIOUS}\n{INTENT}\nACTION_VIEW "{URL}]);"\n{noise}'
        self.assertEqual(extract_official_apk_url(text, 'tw'), URL)
        self.assertIsNone(extract_official_apk_url(noise, 'tw'))
        fake = Mock(side_effect=[CompletedProcess([], 0, INTENT), CompletedProcess([], 0, f'ACTION_VIEW {PREVIOUS}')])
        self.assertEqual(capture_official_apk_url('offline', 'serial', 'tw', baseline_count=1, run_cmd=fake), PREVIOUS)
        self.assertEqual(fake.call_args.args[0][3:], ['shell', 'dumpsys', 'activity', 'activities'])

    def test_stream(self):
        logs = []
        path = download_official_apk(URL, 'tw', self.root, http_open=self.http, log_fn=logs.append)
        verify_apk_archive(path, expected_size=len(archive()))
        self.assertEqual([line.split('：')[-1] for line in logs], [f'{v}%' for v in range(10, 101, 10)])
        self.assertEqual(self.http.call_args.args[0].get_header('User-agent'), 'MaaUra-Updater')
        self.assertEqual(self.http.call_args.kwargs['timeout'], 30)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_bad_downloads(self):
        data = archive()
        for response in (Response(data[:-1], len(data)), Response(b'damaged'), Response(data, 2**31 + 1),
                         Response(data, 0), Response(data, 'NaN'), Response(data.replace(b'x' * 20, b'y' * 20, 1)),
                         Response(archive('AndroidManifest.xml')), Response(archive('META-INF/CERT.RSA')),
                         Response(archive('META-INF/CERT.SF'))):
            with self.assertRaises(ApkUpdateError):
                download_official_apk(URL, 'tw', self.root, http_open=Mock(return_value=response))
            self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(ValueError):
            download_official_apk(URL, 'tw', self.root, http_open=Mock(return_value=Response(data, url='https://bad.example/x.apk')))
        with self.assertRaises(ApkUpdateError):
            download_official_apk(URL, 'tw', self.root, max_bytes=100, http_open=Mock(return_value=Response(data, None)))
        with self.assertRaises(TaskCancelledError):
            download_official_apk(URL, 'tw', self.root, http_open=self.http,
                                  check_cancelled=Mock(side_effect=[None, TaskCancelledError('取消')]))
        self.assertEqual(list(self.root.iterdir()), [])

    def adb(self, cmd, **kwargs):
        self.assertGreater(kwargs['timeout'], 0)
        self.assertEqual(kwargs['encoding'], 'utf-8')
        self.assertIn('creationflags', kwargs)
        self.assertEqual(cmd[:3], ['offline', '-s', 'serial'])
        args = cmd[3:]
        self.commands.append(args)
        if args == ['shell', 'dumpsys', 'package', GAME]:
            output = f'versionCode={next(self.versions)} minSdk=24'
        elif args == ['logcat', '-d', '-s', 'ActivityTaskManager:I', 'ActivityManager:I']:
            output = f'ACTION_VIEW {PREVIOUS}\n' + (self.intent if self.engine.tap.called else '')
        elif args == ['shell', 'dumpsys', 'activity', 'activities']:
            output = ''
        elif args == ['shell', 'dumpsys', 'window']:
            output = f'mCurrentFocus=Window{{abc u0 {BROWSER}/.Main}}'
        elif args == ['shell', 'am', 'force-stop', BROWSER]:
            output = ''
        else:
            self.assertEqual(args[:2], ['install', '-r'])
            self.assertEqual(len(args), 3)
            self.assertTrue(Path(args[2]).is_file())
            output = self.install
        return CompletedProcess(cmd, 0, output, '')

    def update(self, **kwargs):
        result = perform_official_apk_update(self.engine, 'dialog', runtime_root=self.root, run_cmd=self.adb,
                                             http_open=self.http, sleep_fn=self.waits.append, capture_timeout_s=2,
                                             monotonic_fn=lambda: sum(self.waits), **kwargs)
        self.assertFalse(list(self.root.rglob('*.apk*')))
        self.assertFalse(any('-d' in a or 'uninstall' in a for a in self.commands if a[0] != 'logcat'))
        return result

    def test_success(self):
        result = self.update()
        self.assertTrue(result.ok, result.reason)
        self.assertEqual((result.old_version, result.new_version, result.url), (10260, 10620, URL))
        self.assertIn(['shell', 'am', 'force-stop', BROWSER], self.commands)
        self.assertEqual(self.commands[-2][:2], ['install', '-r'])
        self.engine.tap.assert_called_once_with(360, 830, asserted_screen='common.app_update', allow_danger_band=False)
        self.engine.stop_app.assert_called_once_with(GAME)
        self.engine.start_app.assert_called_once_with(GAME)
        self.assertEqual(self.waits, [.25] * 8)

    def test_no_link(self):
        self.intent = ''
        self.assertIn('未捕获', self.update().reason)
        self.assertEqual(sum(self.waits), 2)
        self.http.assert_not_called()
        self.engine.stop_app.assert_not_called()

    def test_install_failure(self):
        self.install = 'Failure [INSTALL_FAILED_VERSION_DOWNGRADE]'
        result = self.update()
        self.assertFalse(result.ok)
        self.assertIn('覆盖安装失败', result.reason)
        self.engine.start_app.assert_not_called()

    def test_version_not_increased(self):
        self.versions = iter([10260, 10260])
        result = self.update()
        self.assertFalse(result.ok)
        self.assertIn('未增长', result.reason)
        self.engine.start_app.assert_not_called()

    def test_fail_closed(self):
        self.assertFalse(self.update(region='jp').ok)
        self.assertFalse(self.update(adb_info=()).ok)
        self.assertEqual(self.commands, [])
        self.engine.ocr_roi.return_value = []
        self.assertIn('前往商店', self.update().reason)
        self.engine.tap.assert_not_called()
        self.assertIsNone(VisionEngine().adb_connection_info())
        self.assertIsNone(stop_foreground_browser('offline', 'serial', game_package=BROWSER, run_cmd=self.adb))
        self.assertEqual(self.commands[-1], ['shell', 'dumpsys', 'window'])

    def test_guard_before_tap(self):
        self.engine.fullscreen_ocr_fallback.return_value = [OcrItem('消耗寶石50', .99, ACTION_ROI)]
        self.assertFalse(self.update().ok)
        self.engine.tap.assert_not_called()
        self.http.assert_not_called()
        self.versions = iter(['unknown'])
        self.assertIn('无法读取', self.update().reason)
        self.engine.tap.assert_not_called()

    def test_redirect_before_request(self):
        from urllib.request import Request

        with patch('maaura.runtime.apk_updater.build_opener') as build:
            build.return_value.open.return_value = Response(archive())
            download_official_apk(URL, 'tw', self.root)
            handler = build.call_args.args[0]
            with self.assertRaises(ValueError):
                handler.redirect_request(Request(URL), None, 302, 'Found', {}, 'https://evil.example/a.apk')

    def test_error_and_cancel(self):
        self.engine.stop_app.side_effect = OSError('设备断开')
        result = self.update()
        self.assertFalse(result.ok)
        self.assertIn('设备断开', result.reason)
        with self.assertRaises(TaskCancelledError):
            self.update(check_cancelled=Mock(side_effect=TaskCancelledError('取消')))

    def test_scheduler(self):
        store = SchedulerStore([HomePlugin()], runtime_root=self.root)
        cfg, at = store.load(), now_local()
        cfg.enabled = cfg.notify_enabled = True
        cfg.tasks['home'].update(enabled=True, auto_official_apk_update=True)
        cfg.task_states['home'].next_run = at
        store.save(cfg)
        engine, ledger, notices = self.engine, Mock(), []
        engine.match.return_value = engine.adb_connection_info.return_value = None
        nav = Navigator(engine)
        runner = SchedulerRunner(store, lambda key, settings, state: TaskContext(key, settings, engine, nav, ledger, self.root),
                                 ledger, [], notifier=lambda *args: notices.append(classify_notification(*args)))
        with patch.object(nav, 'should_trigger_l3', return_value=True), patch(
                'maaura.tasks.home.runner.detect_maintenance_or_update', return_value='common.app_update'):
            result = runner.tick_once(at)
        self.assertEqual(result.status, TaskStatus.APP_UPDATE_REQUIRED)
        self.assertIn('ADB', result.reason)
        self.assertFalse(store.load().enabled)
        self.assertEqual([n[:2] for n in notices if n], [('app_update', 'error')])
        engine.tap.assert_not_called()

    def test_offline_frame(self):
        path = Path(__file__).resolve().parents[2] / '.runtime/tmp/live_update/02_update_dialog.png'
        if not path.is_file():
            self.skipTest('未提供强更现场截图')

        class OfflineController(CustomController):
            def request_uuid(self):
                return 'offline-update'

        resource, controller, tasker = Resource(), OfflineController(), Tasker()
        wait_job_bounded(resource.post_bundle(resource_dir()), timeout_s=15, label='bundle')
        self.assertTrue(tasker.bind(resource, controller))
        with Image.open(path) as image:
            frame = np.ascontiguousarray(np.asarray(image.convert('RGB'))[:, :, ::-1])
        point = find_dialog_action_button(OcrRunner(tasker), frame, ('前往商店',))
        self.assertIsNotNone(point)
        self.assertTrue(340 <= point[0] <= 380 and 810 <= point[1] <= 850, point)
