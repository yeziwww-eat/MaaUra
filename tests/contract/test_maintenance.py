from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
from maa.controller import CustomController
from maa.resource import Resource
from maa.tasker import Tasker
from PIL import Image

from maaura.core.atomic_io import write_json_atomic
from maaura.core.clock import now_local
from maaura.core.device import wait_job_bounded
from maaura.core.paths import resource_dir
from maaura.runtime import (
    ProbeState,
    RecoveryOutcome,
    ServerProbeResult,
    ServerStatusProbe,
    TaskContext,
    perform_hard_recovery,
    safe_probe_server,
)
from maaura.scheduler import SchedulerRunner, SchedulerStore, pick_next_due_task
from maaura.scheduler.notify import classify_notification
from maaura.scheduler.policy import next_maintenance_backoff
from maaura.tasks._base import RecoveryMode, TaskResult
from maaura.tasks._base import TaskStatus as S
from maaura.tasks.home import HomePlugin
from maaura.tasks.home.runner import run_home
from maaura.vision.common_screens import COMMON_APP_UPDATE, COMMON_HOME, COMMON_MAINTENANCE
from maaura.vision.engine import PerfCounter
from maaura.vision.maintenance import (
    DIALOG_BODY_ROI,
    DIALOG_BTN_ROI,
    DIALOG_TITLE_ROI,
    classify_service_notice,
    detect_maintenance_or_update,
)
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem, OcrRunner
from tests.contract.test_scheduler_contract import DummyPlugin


class MaintenanceContract(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.at = datetime(2026, 12, 27, 12, 0, tzinfo=now_local().tzinfo)
        self.plugin = DummyPlugin()
        self.plugin.run = Mock(return_value=TaskResult(S.MAINTENANCE, '维护'))
        self.store = SchedulerStore([self.plugin], runtime_root=tmp.name)
        cfg = self.store.load()
        cfg.enabled = True
        cfg.task_states[self.plugin.id].next_run = self.at
        self.store.save(cfg)
        self.factory, self.external, self.events = Mock(), Mock(probe=Mock()), []
        self.external.probe.return_value = ServerProbeResult(ProbeState.UNKNOWN)
        self.game = Mock(return_value=TaskResult(S.MAINTENANCE))
        self.recover = Mock()
        self.runner = self.restart()

    def restart(self):
        self.store = SchedulerStore([self.plugin], runtime_root=self.store.runtime_root)
        return SchedulerRunner(self.store, self.factory, Mock(), [], server_probe=self.external,
                               maintenance_probe_fn=self.game, hard_recovery_fn=self.recover,
                               on_event=lambda kind, data: self.events.append(kind))

    def test_unlimited_backoff_and_restart(self):
        at = self.at
        for attempt, delay in enumerate((300, 600, 1200, 1800, 1800, 1800), 1):
            self.runner.tick_once(at)
            self.runner = self.restart()
            cfg = self.store.load()
            self.assertTrue(cfg.enabled and cfg.maintenance_mode)
            self.assertEqual((cfg.maintenance_attempts, cfg.maintenance_backoff_s), (attempt, delay))
            self.assertEqual(cfg.maintenance_since, self.at)
            at += timedelta(seconds=delay)
            self.assertEqual((cfg.wake_at, cfg.maintenance_next_probe), (at, at))
            self.assertEqual(pick_next_due_task([self.plugin], cfg, at), (None, at, '官服维护等待中'))
            state = cfg.task_states[self.plugin.id]
            self.assertEqual((state.consecutive_failures, state.daily_runs, state.last_status), (0, 0, None))
            self.assertEqual(state.next_run, self.at)
            self.assertEqual(cfg.alerts, [])
            self.assertEqual(self.events.count('log'), attempt + 1)
            with patch('maaura.scheduler.runner.DeviceLease') as lease:
                self.runner.tick_once(at - timedelta(microseconds=1))
                lease.assert_not_called()
        self.assertEqual(self.events.count('maintenance'), 6)
        self.assertEqual(self.game.call_count, 5)
        self.assertEqual(next_maintenance_backoff(10**20), 1800)
        self.recover.assert_not_called()

    def test_recovery_notice_does_not_count(self):
        self.plugin.recovery_mode = RecoveryMode.SESSION_REENTER
        self.plugin.run.return_value = TaskResult(S.RECOVERABLE)
        self.recover.return_value = RecoveryOutcome(False, '官服维护中', status=S.MAINTENANCE)
        self.assertEqual(self.runner.tick_once(self.at).status, S.MAINTENANCE)
        self.recover.assert_called_once()
        cfg = self.store.load()
        self.assertTrue(cfg.maintenance_mode and cfg.enabled)
        self.assertEqual(cfg.task_states[self.plugin.id].consecutive_failures, 0)
        self.assertEqual(cfg.alerts, [])

    def test_external_and_manual_probe(self):
        self.assertIsInstance(self.external, ServerStatusProbe)
        self.assertEqual(safe_probe_server(None).state, ProbeState.UNKNOWN)
        before = self.runner.probe_maintenance_now(self.at)
        self.assertFalse(before['maintenance_mode'])
        self.external.probe.assert_not_called()
        self.runner.tick_once(self.at)
        self.external.probe.return_value = ServerProbeResult(ProbeState.MAINTENANCE, '公告确认')
        with patch('maaura.scheduler.runner.DeviceLease') as lease:
            snap = self.runner.probe_maintenance_now(self.at)
            lease.assert_not_called()
        self.assertEqual((snap['maintenance_reason'], snap['maintenance_backoff_s']), ('公告确认', 600))
        self.game.assert_not_called()
        self.external.probe.side_effect = OSError('offline')
        with self.assertLogs(level='ERROR'):
            self.assertEqual(self.runner.probe_maintenance_now(self.at)['maintenance_attempts'], 3)
        self.game.assert_called_once()
        self.external.probe.side_effect = None
        self.external.probe.return_value = ServerProbeResult(ProbeState.ONLINE)
        self.game.return_value = TaskResult(S.SUCCESS)
        self.assertEqual(self.runner.probe_maintenance_now(self.at), before)
        self.assertEqual(self.game.call_count, 2)
        self.assertIn('maintenance_cleared', self.events)
        self.plugin.run.return_value = TaskResult(S.SUCCESS)
        self.assertEqual(self.runner.tick_once(self.at).status, S.SUCCESS)
        self.assertEqual(self.store.load().task_states[self.plugin.id].daily_runs, 1)

    def test_update_halts_and_deduplicates(self):
        self.runner.tick_once(self.at)
        self.game.return_value = TaskResult(S.APP_UPDATE_REQUIRED, '强制更新')
        self.runner.tick_once(self.store.load().wake_at)
        self.runner.tick_once(self.at + timedelta(days=2))
        self.game.assert_called_once()
        self.plugin.run.assert_called_once()
        cfg = self.store.load()
        self.assertFalse(cfg.enabled or cfg.maintenance_mode)
        self.assertIsNone(cfg.wake_at)
        self.plugin.run.return_value = TaskResult(S.APP_UPDATE_REQUIRED)
        self.runner.run_task_now(self.plugin.id)
        cfg = self.store.load()
        self.assertEqual([a['level'] for a in cfg.alerts], ['error'])
        self.assertIn('应用商店', cfg.alerts[0]['message'])
        self.assertEqual(cfg.task_states[self.plugin.id].last_status, S.APP_UPDATE_REQUIRED)

    def test_home_forced_update_halts_and_notifies(self):
        store = SchedulerStore([HomePlugin()], runtime_root=Path(self.store.runtime_root) / 'home')
        cfg = store.load()
        cfg.enabled = cfg.notify_enabled = cfg.tasks['home']['enabled'] = True
        cfg.task_states['home'].next_run = self.at
        store.save(cfg)
        engine, ledger = Mock(perf=PerfCounter()), Mock()
        engine.match.return_value = None
        labels = {DIALOG_TITLE_ROI: '更新應用程式', DIALOG_BODY_ROI: '請前往商店更新', DIALOG_BTN_ROI: '前往商店'}
        engine.ocr_roi.side_effect = lambda frame, roi, **kw: [OcrItem(labels[roi], .99, roi)]
        nav = Navigator(engine)
        notices = []
        def context(key, settings, state):
            return TaskContext(key, settings, engine, nav, ledger, store.runtime_root)
        runner = SchedulerRunner(store, context, ledger, [],
                                 notifier=lambda *args: notices.append(classify_notification(*args)))
        with patch.object(nav, 'should_trigger_l3', return_value=True):
            result = runner.tick_once(self.at)
        self.assertEqual(result.status, S.APP_UPDATE_REQUIRED)
        engine.tap.assert_not_called()
        engine.press_key.assert_not_called()
        cfg = store.load()
        self.assertFalse(cfg.enabled)
        self.assertEqual([a['level'] for a in cfg.alerts], ['error'])
        self.assertIn(result.reason, cfg.alerts[0]['message'])
        self.assertEqual([n[:2] for n in notices if n], [('app_update', 'error')])

    def test_automatic_resume_from_baseline(self):
        self.game = None
        runner = self.restart()
        runner.tick_once(self.at)
        engine = self.factory.return_value.engine
        engine.match.return_value = COMMON_HOME
        engine.read_tp.return_value, engine.read_rp.return_value = (35, 100), (1, 5)
        engine.ocr_roi.return_value = ()
        at = self.store.load().wake_at
        self.assertEqual(runner.tick_once(at).status, S.SUCCESS)
        runner.ledger.observe_tp.assert_called_once()
        runner.ledger.observe_rp.assert_called_once()
        cfg = self.store.load()
        self.assertEqual((cfg.maintenance_mode, cfg.maintenance_backoff_s, cfg.wake_at), (False, 300, None))
        self.plugin.run.return_value = TaskResult(S.SUCCESS)
        self.assertEqual(runner.tick_once(at).status, S.SUCCESS)

    def test_store_bounds(self):
        for field, value in [('maintenance_attempts', -1), ('maintenance_attempts', True),
                             ('maintenance_backoff_s', 299), ('maintenance_backoff_s', 1801)]:
            write_json_atomic(self.store.path, {field: value})
            with self.assertRaisesRegex(ValueError, field):
                self.store.load()


class ServiceNoticeContract(TestCase):
    def test_notice_boundaries(self):
        for button in ('返回標題', '確定', '確認'):
            self.assertEqual(classify_service_notice('維護中', '', button), COMMON_MAINTENANCE)
        for body in ('維護期間', '目前正在進行維護'):
            self.assertEqual(classify_service_notice('維護中', body), COMMON_MAINTENANCE)
        self.assertEqual(classify_service_notice('發現新版本', '請前往商店更新'), COMMON_APP_UPDATE)
        for title in ('公告', '新版本公告', '緊急維護補償', '維護中獎勵', '獲得獎勵'):
            self.assertIsNone(classify_service_notice(title, '維護期間發現新版本，請前往商店更新', '確認'))
        self.assertIsNone(classify_service_notice('版本更新', '已是最新版本'))
        engine = Mock()
        engine.ocr_roi.return_value = [OcrItem('維護中', .899, DIALOG_TITLE_ROI)]
        self.assertIsNone(detect_maintenance_or_update(engine, 'frame'))
        engine.ocr_roi.assert_called_once_with('frame', DIALOG_TITLE_ROI, only_rec=False)

    def test_home_and_recovery_before_fullscreen(self):
        for title, body, status in [('維護中', '目前正在進行維護', S.MAINTENANCE),
                                    ('發現新版本', '請前往商店更新', S.APP_UPDATE_REQUIRED)]:
            engine = Mock(perf=PerfCounter())
            engine.match.return_value = None
            labels = {DIALOG_TITLE_ROI: title, DIALOG_BODY_ROI: body, DIALOG_BTN_ROI: '確認'}
            engine.ocr_roi.side_effect = lambda frame, roi, labels=labels, **kw: [OcrItem(labels[roi], .90, roi)]
            outcome = perform_hard_recovery(engine, Mock(), restart_pause_s=0)
            self.assertEqual((outcome.ok, outcome.status), (False, status))
            waits = []
            ctx = TaskContext('home', HomePlugin().default_settings(), engine, Navigator(engine), Mock())
            result = run_home(ctx, sleep_fn=waits.append, monotonic_fn=lambda waits=waits: sum(waits))
            self.assertEqual(result.status, status)
            engine.fullscreen_ocr_fallback.assert_not_called()
            engine.tap.assert_not_called()

    def test_download(self):
        for size in ('15 MB', '1.2GB', '900KB'):
            self.assertEqual(classify_service_notice('資料下載', size, '確定'), 'common.data_download')
        for word in ('前往商店', '寶石', '購買', '消耗', '刪除', '道具', '付費', '放棄', '轉蛋'):
            self.assertIsNone(classify_service_notice('資料下載', '12MB' + word, 'OK'), word)
        self.assertIsNone(classify_service_notice('資料下載', '123', '確定'))
        self.assertEqual(classify_service_notice('更新應用程式', '資料下載12MB 最新版本 請下載更新'), COMMON_APP_UPDATE)

    def test_date_changed(self):
        from maaura.vision.maintenance import is_date_changed_text

        for title, body, button in [('日期已變更', '將返回標題畫面', 'OK'), ('日期已變更', '將返回標題畫面', '確定'),
                                    ('通知', '日期已更新，將返回標題畫面', 'OK'), ('日期', '返回标题', ''),
                                    ('提示', '已切换至新的一天', '关闭'), ('日期已变更', '', '返回标题')]:
            self.assertEqual(classify_service_notice(title, body, button), 'common.date_changed')
        for word in ('寶石', '消耗', '購買', '刪除', '公告', '付費', '放棄', '轉蛋', '道具', '取消', '獎勵', '預告'):
            self.assertIsNone(classify_service_notice('日期已變更', word + '將返回標題畫面', 'OK'), word)
            self.assertFalse(is_date_changed_text(word + '日期已變更將返回標題畫面OK'), word)
        self.assertIsNone(classify_service_notice('通知', '日期已更新', '取消OK'))
        self.assertTrue(is_date_changed_text('將返回標題畫面'))

    def test_recovery_login_dialogs_and_spend_guard(self):
        from maaura.vision.redline import RedlineViolationError

        def label(text, x, y):
            return OcrItem(text, .99, (x-10, y-10, 20, 20))

        engine, waits = Mock(), []
        dialogs = [[label('SKIP', 630, 75)], [label('關閉', 360, 900)],
                   [label('公告', 360, 65), label('關閉', 360, 1181)],
                   [label('可購買高級通行證', 360, 415), label('取消', 200, 832), label('購買', 520, 832)]]
        engine.ocr_roi.return_value = []
        engine.capture.side_effect = lambda: engine.tap.call_count
        engine.match.side_effect = lambda frame, *a, **kw: COMMON_HOME if frame == len(dialogs) else None
        engine.read_tp.return_value = engine.read_rp.return_value = None
        engine.fullscreen_ocr_fallback.side_effect = lambda frame, **kw: dialogs[frame]
        clock = dict(sleep_fn=waits.append, monotonic_fn=lambda: sum(waits))
        self.assertTrue(perform_hard_recovery(engine, Mock(), **clock).ok)
        self.assertEqual([c.args for c in engine.tap.call_args_list], [(630, 75), (360, 900), (360, 1181), (200, 832)])
        engine.tap.reset_mock()
        dialogs[0] = [*dialogs[-1], label('消耗寶石', 360, 600)]
        with self.assertRaises(RedlineViolationError):
            perform_hard_recovery(engine, Mock(), **clock)
        engine.tap.assert_not_called()

    def test_recovery_login_reward(self):
        from maaura.vision.redline import RedlineViolationError

        reward = [OcrItem('寶石', .9945, (300, 700, 60, 28)),
                  OcrItem('已獲得以上內容', .9361, (271, 894, 175, 28)),
                  OcrItem('GET!', .97, (325, 1009, 70, 30))]
        preview = [OcrItem('明天好像能拿到這個', .994, (99, 766, 185, 23)),
                   OcrItem('NEXT', .9941, (146, 1049, 90, 33)), OcrItem('GET', .99, (328, 1010, 49, 27))]
        cases = [(items, word) for items in (reward, preview) for word in ('', '消耗', '購買', '取消', '確認')]
        cases.extend([(preview[:-1], None), ([preview[1], OcrItem('GET', .99, (328, 949, 49, 27))], None)])
        for items, word in cases:
            with self.subTest(items=items, word=word):
                engine, waits = Mock(), []
                engine.capture.side_effect = lambda engine=engine: engine.tap.called
                engine.match.side_effect = lambda frame, *a, **kw: COMMON_HOME if frame else None
                engine.read_tp.return_value = engine.read_rp.return_value = None
                engine.ocr_roi.return_value = []
                engine.fullscreen_ocr_fallback.return_value = items + (
                    [OcrItem(word, .99, (350, 820, 60, 28))] if word else [])
                clock = dict(sleep_fn=waits.append, monotonic_fn=lambda waits=waits: sum(waits), home_timeout_s=2)
                if items is reward and word in ('消耗', '購買'):
                    with self.assertRaises(RedlineViolationError):
                        perform_hard_recovery(engine, Mock(), **clock)
                else:
                    self.assertEqual(perform_hard_recovery(engine, Mock(), **clock).ok, word == '')
                if word != '':
                    engine.tap.assert_not_called()
                else:
                    engine.tap.assert_called_once_with(360, 640, asserted_screen='common.login_reward',
                                                       allow_danger_band=False)

    def test_recovery_date_changed(self):
        from unittest.mock import ANY, call

        engine, ledger, waits = Mock(), Mock(), []
        engine.capture.side_effect = ['date'] * 2 + ['title'] * 5 + ['home']
        engine.match.side_effect = lambda frame, *a, **kw: COMMON_HOME if frame == 'home' else None
        engine.read_tp.return_value, engine.read_rp.return_value = (35, 100), (1, 5)
        engine.read_gold_gems.return_value = (12345, 0)
        labels = {385: '通知', 480: '日期已更新，將返回標題畫面', 790: 'OK', 760: 'OK'}
        engine.ocr_roi.side_effect = lambda frame, roi, **kw: (
            [OcrItem(labels[roi[1]], .90, roi)] if frame == 'date' else [])
        engine.fullscreen_ocr_fallback.return_value = [OcrItem('Ver.2.30.5', .99, (8, 10, 100, 20)),
                                                      OcrItem('© Cygames, Inc.', .99, (555, 10, 140, 20))]
        outcome = perform_hard_recovery(engine, ledger, sleep_fn=waits.append, monotonic_fn=lambda: sum(waits))
        self.assertTrue(outcome.ok)
        self.assertEqual(engine.tap.call_args_list, [
            call(360, 830, asserted_screen='common.date_changed', allow_danger_band=False),
            call(360, 640, asserted_screen='common.title', allow_danger_band=False)])
        ledger.observe_tp.assert_called_once_with(35, maximum=100, now=ANY)
        ledger.observe_rp.assert_called_once_with(1, maximum=5, now=ANY)
        ledger.observe_assets.assert_called_once_with(gold=12345, gems=0)

    def test_recovery_download(self):
        engine, waits = Mock(), []
        engine.capture.side_effect = ['prompt'] + ['progress'] * 25 + ['home']
        engine.match.side_effect = lambda frame, *a, **kw: COMMON_HOME if frame == 'home' else None
        engine.read_tp.return_value = engine.read_rp.return_value = None
        engine.fullscreen_ocr_fallback.return_value = [OcrItem('資料下載12MB', .99, DIALOG_BODY_ROI)]
        labels = {385: '資料下載', 480: '12MB', 790: '確定', 760: '確定'}
        engine.ocr_roi.side_effect = lambda frame, roi, **kw: (
            [OcrItem(labels[roi[1]], .99, roi)] if frame == 'prompt' else [])
        outcome = perform_hard_recovery(engine, Mock(), sleep_fn=waits.append, monotonic_fn=lambda: sum(waits))
        self.assertTrue(outcome.ok)
        engine.tap.assert_called_once_with(360, 830, asserted_screen='common.data_download', allow_danger_band=False)
        engine.stop_app.assert_called_once()
        engine.start_app.assert_called_once()

    def test_offline_download_frame(self):
        folder = Path(__file__).resolve().parents[2] / '.runtime/tmp/live_ingame_update'
        if not (folder / '01_data_download_dialog.png').is_file():
            self.skipTest('未提供追加资料下载截图')
        self.check_frames(folder, [('01_data_download_dialog.png', 'common.data_download')])

    def test_offline_update_frames(self):
        folder = Path(__file__).resolve().parents[2] / '.runtime/tmp/live_update'
        if not (folder / '02_update_dialog.png').is_file():
            self.skipTest('未提供强更现场截图')
        self.check_frames(folder, [('02_update_dialog.png', COMMON_APP_UPDATE), ('00_current.png', None)])

    def test_offline_service_frames(self):
        folder = Path(__file__).resolve().parents[2] / '.runtime/tmp/live_train_89'
        if not (folder / 'stopped.png').is_file():
            self.skipTest('未提供维护现场截图')
        self.check_frames(folder, [('stopped.png', COMMON_MAINTENANCE), ('initial.png', None)])

    def check_frames(self, folder, cases):

        class OfflineController(CustomController):
            def request_uuid(self):
                return 'offline-notice'

        resource, controller, tasker = Resource(), OfflineController(), Tasker()
        wait_job_bounded(resource.post_bundle(resource_dir()), timeout_s=15, label='bundle')
        self.assertTrue(tasker.bind(resource, controller))
        engine = OcrRunner(tasker)
        for name, expected in cases:
            with Image.open(folder / name) as image:
                frame = np.ascontiguousarray(np.asarray(image.convert('RGB'))[:, :, ::-1])
            self.assertEqual(detect_maintenance_or_update(engine, frame), expected, name)
            if expected == 'common.data_download':
                from maaura.vision.maintenance import find_dialog_action_button
                self.assertEqual(find_dialog_action_button(engine, frame, ('确定', 'ok', '下载')), (518, 833))
