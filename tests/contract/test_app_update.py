import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from maaura.core.device import DEFAULT_PACKAGE_NAME
from maaura.runtime import TaskContext, attempt_store_app_update, classify_store_screen, read_package_version_code
from maaura.scheduler import SchedulerRunner, SchedulerStore
from maaura.scheduler.notify import classify_notification
from maaura.tasks._base import TaskStatus
from maaura.tasks.home import HomePlugin
from maaura.vision.engine import PerfCounter
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
from tests.unit import test_task_home


DIALOG = ['update_dialog'] * 11
JUMP = call(450, 830, asserted_screen='common.app_update', allow_danger_band=False)
UPDATE = call(360, 830, asserted_screen='common.store_update', allow_danger_band=False)


def item(text, score=.90, y=800):
    return OcrItem(text, score, (300, y, 120, 60))


class StoreContract(TestCase):
    def setUp(self):
        self.home = test_task_home.HomeTests()

    @patch('subprocess.run')
    def test_version(self, run):
        run.return_value.stdout = ' versionCode=10260 minSdk=24'
        self.assertEqual(read_package_version_code('adb', 'device', 'game', timeout_s=4), 10260)
        run.assert_called_once_with(['adb', '-s', 'device', 'shell', 'dumpsys', 'package', 'game'],
                                    timeout=4, encoding='utf-8', capture_output=True, check=True,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        run.return_value.stdout = 'unknown package'
        self.assertIsNone(read_package_version_code('adb', 'device', 'game'))
        run.side_effect = subprocess.TimeoutExpired('adb', 8)
        self.assertIsNone(read_package_version_code('adb', 'device', 'game'))

    def test_buttons(self):
        for text in ('更新', '立即更新', '下載更新', 'Update'):
            self.assertEqual(classify_store_screen([item(text)])[:2], ('update', (360, 830)))
        for text in ('開啟', '打开', '開始遊戲', 'Open', 'PLAY', '播放'):
            self.assertEqual(classify_store_screen([item(text)])[0], 'ready')
        for text in ('下載中', '安裝中', '正在下载', '正在安装', '等待中', 'Downloading', 'Installing', 'Pending', '12%'):
            self.assertEqual(classify_store_screen([item(text)])[0], 'installing')
        for label in (item('更新應用程式'), item('更新日志'), item('關於此更新'), item('更新日期'),
                      item('更新', .899), item('Update', y=80), item('open', .89)):
            self.assertEqual(classify_store_screen([label])[:2], ('unknown', None))

    def test_success(self):
        for versions, store in [([10260, 10280], ['update']), ([None, None, None], ['update', 'pending', 'Open'])]:
            frames = DIALOG + ['old'] + store + ['download_dialog'] * 5 + ['common.home']
            texts = {s: [s] for s in store} | {'update_dialog': ['前往商店'], 'old': ['更新應用程式', '下載更新'],
                                               'download_dialog': ['資料下載12MB確定']}
            result = self.home.simulate(frames, texts, versions=versions)
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.home.engine.start_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)
            self.assertEqual(self.home.engine.tap.call_args_list, [JUMP, UPDATE,
                             call(450, 830, asserted_screen='common.data_download', allow_danger_band=False)])

    def test_disabled_and_unsafe_dialog(self):
        for enabled in (False, True):
            result = self.home.simulate(DIALOG, ['使用寶石'], auto_app_update=enabled)
            self.assertEqual(result.status, TaskStatus.APP_UPDATE_REQUIRED)
            self.home.engine.tap.assert_not_called()

    def test_blocked(self):
        for text in ('登入', 'Sign in', '登錄帳戶', '不支援', '無法在您的國家', '地区不可用', 'Item not available',
                     '不相容', '不兼容', '无法安装', '購買', '付款', '支付', '新增付款', 'Buy', 'NT$', 'HK$', 'USD',
                     '¥', '權限', '允許', '同意並繼續', '接受', '使用寶石', '更新'):
            with self.subTest(text=text):
                self.assert_blocked(['Update', item(text, y=420)])
        for text in ('搜索或输入网址', 'Search or type web address'):
            self.assertIn('空白浏览器', self.assert_blocked([text]))
        self.assert_blocked([item('Update', y=1100)])

    def assert_blocked(self, labels):
        result = self.home.simulate(DIALOG + ['store'], {'update_dialog': ['前往商店'], 'store': labels})
        self.assertEqual(result.status, TaskStatus.APP_UPDATE_REQUIRED)
        self.assertEqual(self.home.engine.tap.call_args_list, [JUMP])
        self.home.engine.start_app.assert_not_called()
        return result.reason

    def test_timeout_and_install_guard(self):
        for frames, reason, taps in [(['unknown'] * 11, '跳转商店超时', [JUMP]),
                                     (['Update'] * 202, '安装客户端超时', [JUMP, UPDATE]),
                                     (['Update', '付款'], '付款', [JUMP, UPDATE])]:
            texts = {s: [s] for s in frames} | {'update_dialog': ['前往商店']}
            result = self.home.simulate(DIALOG + frames, texts)
            self.assertEqual(result.status, TaskStatus.APP_UPDATE_REQUIRED)
            self.assertIn(reason, result.reason)
            self.assertEqual(self.home.engine.tap.call_args_list, taps)
            self.home.engine.start_app.assert_not_called()

    def test_no_second_attempt(self):
        result = self.home.simulate(DIALOG + ['update', 'ready'] + DIALOG,
                                    {'update_dialog': ['前往商店'], 'update': ['Update'], 'ready': ['Open']})
        self.assertEqual(result.status, TaskStatus.APP_UPDATE_REQUIRED)
        self.assertEqual(self.home.engine.tap.call_args_list, [JUMP, UPDATE])
        self.home.engine.start_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)

    def test_direct_install_and_missing_action(self):
        engine, waits = Mock(), []
        engine.fullscreen_ocr_fallback.side_effect = [[item('前往商店')], [item('Pending')]]
        engine.ocr_roi.return_value = [item('前往商店')]
        result = attempt_store_app_update(engine, 'dialog', package_name='game', version_reader=Mock(side_effect=[1, 2]),
                                          sleep_fn=waits.append, monotonic_fn=lambda: sum(waits))
        self.assertEqual((result.ok, result.updated, result.before_version, result.after_version), (True, True, 1, 2))
        self.assertEqual(max(waits), .25)
        engine.tap.assert_called_once()
        engine.ocr_roi.return_value = []
        engine.fullscreen_ocr_fallback.side_effect = [[item('前往商店')]]
        self.assertFalse(attempt_store_app_update(engine, 'dialog', package_name='game').ok)
        engine.tap.assert_called_once()

    def test_scheduler_halts_and_notifies(self):
        with TemporaryDirectory() as root:
            store = SchedulerStore([HomePlugin()], runtime_root=root)
            cfg = store.load()
            cfg.enabled = cfg.notify_enabled = cfg.tasks['home']['enabled'] = True
            store.save(cfg)
            engine, events = Mock(perf=PerfCounter(), package_name=DEFAULT_PACKAGE_NAME), []
            engine.match.return_value = None
            engine.ocr_roi.side_effect = lambda f, roi, **kw: [item({385: '更新應用程式', 480: '請前往商店更新',
                                                                    790: '前往商店', 760: '前往商店'}[roi[1]])]
            engine.fullscreen_ocr_fallback.side_effect = [[item('前往商店')], [item('搜索或输入网址')]]
            factory = lambda key, settings, state: TaskContext(key, settings, engine, Navigator(engine), Mock())
            runner = SchedulerRunner(store, factory, Mock(), [],
                                     notifier=lambda k, p: events.append(classify_notification(k, p)))
            self.assertEqual(runner.run_task_now('home').status, TaskStatus.APP_UPDATE_REQUIRED)
            saved = SchedulerStore([HomePlugin()], runtime_root=root).load()
            self.assertFalse(saved.enabled)
            self.assertEqual([a['level'] for a in saved.alerts], ['error'])
            self.assertEqual([e[:2] for e in events if e], [('app_update', 'error')])
            engine.tap.assert_called_once()
