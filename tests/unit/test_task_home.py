import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, Mock, call, patch

import numpy as np
from PIL import Image

from maaura.core.device import DEFAULT_PACKAGE_NAME
from maaura.runtime import AwakeGuard, launch_game_app, perform_hard_recovery
from maaura.runtime.context import TaskContext
from maaura.runtime.recovery import AwakeGuard as LegacyGuard
from maaura.tasks._base import TaskPlugin, TaskStatus
from maaura.tasks.home import HomePlugin
from maaura.tasks.home.runner import run_home
from maaura.tasks.home.screens import (BACK, BACK_GREEN, DAILY_CHALLENGE_HUB, ENHANCE_TAB, HOME_TAB,
                                       HOME_TAB_UNSELECTED_ANCHOR, RACE_TAB, SCREENS, STORY_TAB, TOUR_RESULT_CONTINUE)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import MatchResult, TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import RedlineViolationError

HOME = 'common.home'


class HomeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = []

    def simulate(self, frames, texts=(), tp=(26, 100), box=(300, 800, 120, 60), has_skip=True,
                 assets=None, matcher=None, arena_button=(), capture_ms=0, **settings):
        plugin = HomePlugin()
        engine = self.engine = Mock(perf=PerfCounter(), package_name=DEFAULT_PACKAGE_NAME)
        engine.matcher.templates_root.joinpath.return_value.is_file.return_value = has_skip
        self.ledger = Mock()
        self.ms = 0

        def sleep(seconds):
            self.ms += round(seconds * 1000)

        def capture(*, tag):
            self.ms += capture_ms
            engine.perf.captures += 1
            return frames[engine.perf.captures - 1]

        def match(frame, candidates, *, redline_specs):
            self.assertCountEqual(redline_specs, COMMON_REDLINE_SPECS)
            if isinstance(frame, np.ndarray):
                return matcher.match_candidates(frame, candidates, redline_specs=redline_specs) if matcher else None
            if (frame in ('race', 'challenge') and len(candidates) == 1
                    and candidates[0].anchors == (HOME_TAB_UNSELECTED_ANCHOR,)):
                return MatchResult(candidates[0].screen_id, .99, HOME_TAB_UNSELECTED_ANCHOR.roi, 1, False)
            for spec in (*redline_specs, *candidates):
                if frame == spec.screen_id:
                    engine.perf.template_hits += 1
                    return MatchResult(frame, .99, (200, 1100, 282, 84), 1, spec.is_redline)

        def fallback(frame, *, reason):
            self.assertGreaterEqual(self.ms, 1500)
            self.assertGreaterEqual(engine.perf.captures, 3)
            engine.perf.fullscreen_ocr_calls += 1
            lines = texts[frame] if isinstance(texts, dict) else texts
            return [t if isinstance(t, OcrItem) else OcrItem(t, .99, box) for t in lines]

        def roi_items(frame, roi, **kwargs):
            if isinstance(frame, np.ndarray):
                if roi == (460, 1174, 120, 56):
                    self.assertIs(kwargs['only_rec'], True)
                    return arena_button
                return ()
            if frame == 'downloading' and roi == (27, 1077, 132, 36):
                return [OcrItem('資料下載中', .99, roi)]
            if frame == 'startup' and roi == (234, 1125, 122, 36):
                return [OcrItem('遊戲啟動中', .99, roi)]
            if frame == 'date':
                labels = {385: '日期已變更', 480: '將返回標題畫面', 790: 'OK', 760: 'OK'}
                return [OcrItem(labels[roi[1]], .90, roi)]
            if frame not in ('update_dialog', 'download_dialog'):
                return ()
            labels = ('更新應用程式', '目前已推出最新版本請前往下載更新', '前往商店') if frame == 'update_dialog' else (
                '資料下載', '需要下載 12MB', '確定')
            if roi[1] == 760:
                return [OcrItem(labels[2], .99, (400, 805, 100, 50))]
            return [OcrItem(labels[{385: 0, 480: 1, 790: 2}[roi[1]]], .99, roi)]

        engine.ocr_roi.side_effect = roi_items
        engine.capture.side_effect = capture
        engine.match.side_effect = match
        engine.fullscreen_ocr_fallback.side_effect = fallback
        if isinstance(tp, list):
            engine.read_tp.side_effect = tp
        else:
            engine.read_tp.return_value = tp
        engine.read_rp.return_value = (3, 5)
        if assets is not None:
            engine.read_gold_gems.return_value = assets
        nav = Navigator(engine, sleep_fn=sleep, monotonic_fn=lambda: self.ms / 1000)
        ctx = TaskContext('home', plugin.default_settings() | settings, engine, nav, self.ledger,
                          runtime_root=self.root, log_sink=self.logs.append)
        return run_home(ctx, sleep_fn=sleep, monotonic_fn=lambda: self.ms / 1000)

    def popup(self, *texts):
        frame = np.full((1280, 720, 3), 150, np.uint8)
        result = self.simulate([frame] * 11 + [HOME], texts)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
        self.engine.press_key.assert_not_called()
        return result.status
    def test_refresh_reenters_after_missed_home(self):
        result = self.simulate([HOME, 'unknown', HOME], tp=[None, (42, 100)], assets=(80, 1234))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(self.engine.read_tp.call_args_list, [call(HOME), call(HOME)])
        self.assertEqual(self.engine.read_rp.call_args_list, [call(HOME), call(HOME)])
        self.engine.read_gold_gems.assert_called_once_with(HOME)
        self.ledger.observe_tp.assert_called_once_with(42, maximum=100, now=ANY)
        self.ledger.observe_rp.assert_called_once_with(3, maximum=5, now=ANY)
        self.ledger.observe_assets.assert_called_once_with(gold=80, gems=1234)
    def test_balance_without_spend_or_confirmation(self):
        self.assertEqual(self.popup('寶石 1234'), TaskStatus.SUCCESS)
        self.engine.tap.assert_not_called()
        self.assertEqual(self.popup('寶石 1234', '取消', '確定'), TaskStatus.BLOCKED_REDLINE)
        self.engine.tap.assert_not_called()
    def test_fallback_samples(self):
        for label, normalized in [('關閉', '关闭'), ('繼續', '继续')]:
            self.assertEqual(self.popup('春季新活動', label), TaskStatus.SUCCESS)
            self.assertTrue(any(f'「{normalized}」' in line for line in self.logs))
            self.engine.tap.assert_called_once_with(360, 830, asserted_screen='home.fallback',
                                                    allow_danger_band=False)
        samples = list((self.root / 'tmp/fallback_hits').glob('*.png'))
        self.assertEqual(len(samples), 2)
        for path in samples:
            self.assertTrue(path.read_bytes().startswith(b'\x89PNG'))
            self.assertTrue(any(str(path) in line for line in self.logs))
    def test_fallback_redlines(self):
        for word in ('寶石', '消耗寶石', '抽轉蛋', '恢復藥水'):
            with self.subTest(word=word):
                self.assertEqual(self.popup(word, '關閉'), TaskStatus.BLOCKED_REDLINE)
                self.engine.tap.assert_not_called()
        for word in ('購買', '刪除', '放棄', '轉籍', '消耗'):
            with self.subTest(word=word):
                self.assertEqual(self.popup(word, '關閉'), TaskStatus.SUCCESS)
                self.engine.tap.assert_not_called()
    def test_continue_career_only_cancels(self):
        frame = np.full((1280, 720, 3), 150, np.uint8)
        frame[895:945, 80:325] = 245
        frame[895:945, 390:640] = (0, 210, 80)
        items = [OcrItem('繼續培育', .99, (295, 308, 129, 38)), OcrItem('刪除資料', .99, (500, 340, 80, 30)),
                 OcrItem('取消', .99, (164, 904, 74, 36)), OcrItem('繼續', .98, (480, 900, 75, 36))]
        result = self.simulate([frame] * 11 + [HOME], items)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.tap.assert_called_once_with(201, 922, asserted_screen='home.continue_career', allow_danger_band=False)
        for extra in ('使用道具', '寶石', items[-1]):
            self.simulate([frame] * 11 + [HOME], [*items, extra])
            self.engine.tap.assert_not_called()
    def test_fallback_cancel_or_hold(self):
        cancel = OcrItem('取消', .99, (120, 800, 120, 60))
        self.assertEqual(self.popup(cancel, '確定'), TaskStatus.SUCCESS)
        self.engine.tap.assert_called_once_with(180, 830, asserted_screen='home.fallback', allow_danger_band=False)
        self.assertTrue(any('「取消」' in line for line in self.logs))
        self.assertEqual(self.popup('神秘頁面'), TaskStatus.SUCCESS)
        self.engine.tap.assert_not_called()
    def test_fallback_service(self):
        for text, status in [('伺服器維護中', TaskStatus.MAINTENANCE), ('版本更新前往商店', TaskStatus.APP_UPDATE_REQUIRED)]:
            self.assertEqual(self.popup(text, '確定'), status)
            self.engine.tap.assert_not_called()
    def test_hard_recovery_fallback(self):
        unsafe = ('購買', '刪除', '放棄', '轉籍', '消耗')
        redlines = ('使用寶石', '抽轉蛋', '恢復藥水')
        for word in ('新活動', '寶石 1234', *unsafe, *redlines, '伺服器維護中', '版本更新前往商店'):
            with self.subTest(word=word):
                engine, waits = Mock(), []
                engine.capture.return_value = np.full((1280, 720, 3), 150, np.uint8)
                engine.match.side_effect = lambda *a, **kw: COMMON_HOME if engine.tap.called else None
                engine.ocr_roi.return_value = ()
                engine.read_tp.return_value = engine.read_rp.return_value = None
                engine.fullscreen_ocr_fallback.return_value = [OcrItem(t, .99, (300, 800, 120, 60))
                                                               for t in (word, '繼續')]
                def recover():
                    return perform_hard_recovery(engine, Mock(), runtime_root=self.root, home_timeout_s=3,
                                                 sleep_fn=waits.append, monotonic_fn=lambda: sum(waits))

                if word == '新活動':
                    self.assertTrue(recover().ok)
                    engine.tap.assert_called_once_with(360, 830, asserted_screen='common.fallback',
                                                       allow_danger_band=False)
                elif word in unsafe or word == '寶石 1234':
                    result = recover()
                    self.assertFalse(result.ok)
                    self.assertNotEqual(result.status, TaskStatus.BLOCKED_REDLINE)
                    engine.tap.assert_not_called()
                elif word in redlines:
                    self.assertRaises(RedlineViolationError, recover)
                    engine.tap.assert_not_called()
                else:
                    expected = TaskStatus.MAINTENANCE if '維護' in word else TaskStatus.APP_UPDATE_REQUIRED
                    self.assertEqual(recover().status, expected)
                    engine.tap.assert_not_called()
                engine.fullscreen_ocr_fallback.assert_called_once()

    @patch('maaura.tasks.home.runner.restart_game_app')
    def test_landscape(self, restart):
        frames = [np.zeros((720, 1280, 3), np.uint8)] * 3 + [HOME]
        self.assertEqual(self.simulate(frames, auto_restart_on_stuck=True).status, TaskStatus.SUCCESS)
        restart.assert_called_once_with(self.engine, sleep_fn=ANY)
    def test_date_changed(self):
        for frame in ('date', 'unknown'):
            result = self.simulate([frame] * 11 + [HOME], ['日期已變更', '將返回標題畫面', 'OK'])
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.engine.tap.assert_called_once_with(360, 830, asserted_screen='common.date_changed',
                                                    allow_danger_band=False)
            self.assertEqual(any(c.args[1][1] == 760 for c in self.engine.ocr_roi.call_args_list), frame == 'date')
            self.engine.press_key.assert_not_called()
            self.engine.stop_app.assert_not_called()
            self.engine.start_app.assert_not_called()
    def test_date_guard(self):
        for frame in ('date', 'unknown'):
            result = self.simulate([frame] * 11, ['日期已變更', '將返回標題畫面', '消耗寶石', 'OK'])
            self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
            self.engine.tap.assert_not_called()
        for buttons in (['OK', '確認'], [OcrItem('OK', .89, (300, 800, 120, 60))],
                        [OcrItem('OK', .99, (300, 1040, 120, 60))]):
            self.simulate(['unknown'] * 11 + [HOME], ['日期已變更', *buttons])
            self.engine.tap.assert_not_called()
    def test_download_wait(self):
        frames = ['download_dialog'] * 11 + ['progress'] * 55 + [HOME]
        result = self.simulate(frames, {'download_dialog': ['資料下載12MB確定'], 'progress': ['下載中']},
                               max_steps=15, auto_restart_on_stuck=True)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.tap.assert_called_once_with(450, 830, asserted_screen='common.data_download', allow_danger_band=False)
        self.engine.stop_app.assert_not_called()
        self.engine.start_app.assert_not_called()
    def test_update_no_tap(self):
        result = self.simulate(['update_dialog'] * 15)
        self.assertEqual(result.status, TaskStatus.APP_UPDATE_REQUIRED)
        self.assertIn('请手动安装新版本', result.reason)
        self.engine.tap.assert_not_called()
    def test_update_once(self):
        from maaura.runtime import ApkUpdateResult

        for after, status in [(['download_dialog'] * 5 + ['progress', HOME], TaskStatus.SUCCESS),
                              (['update_dialog'] * 15, TaskStatus.APP_UPDATE_REQUIRED)]:
            with unittest.mock.patch('maaura.tasks.home.runner.perform_official_apk_update',
                                     return_value=ApkUpdateResult(True, '成功')) as update:
                result = self.simulate(['update_dialog'] * 11 + after, {'download_dialog': ['資料下載12MB確定'],
                                       'progress': ['下載中']}, auto_official_apk_update=True)
                self.assertEqual(result.status, status)
                update.assert_called_once()
                if status == TaskStatus.SUCCESS:
                    self.engine.tap.assert_called_once_with(450, 830, asserted_screen='common.data_download',
                                                            allow_danger_band=False)
                else:
                    self.engine.tap.assert_not_called()
    def test_home_assets(self):
        self.simulate([HOME], assets=(12345, 0))
        self.engine.read_gold_gems.assert_called_once_with(HOME)
        self.ledger.observe_assets.assert_called_once_with(gold=12345, gems=0)
        for invalid in (Mock(), (1,), (1, True), ('20', 2)):
            self.simulate([HOME], assets=invalid)
            self.ledger.observe_assets.assert_not_called()
    def test_home(self):
        result = self.simulate([HOME])
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual((result.perf.captures, result.perf.fullscreen_ocr_calls), (1, 0))
        self.ledger.observe_tp.assert_called_once_with(26, maximum=100, now=ANY)
        self.ledger.observe_rp.assert_called_once_with(3, maximum=5, now=ANY)
        self.simulate([HOME] * 4, tp=None)
        self.assertEqual(self.engine.capture.call_count, 4)
        self.ledger.observe_tp.assert_not_called()
        self.ledger.observe_rp.assert_called_once()
    def test_home_banner_retry(self):
        for blocked in (0, 1, 2):
            result = self.simulate([HOME] * (blocked + 1), tp=[None] * blocked + [(26, 100)], assets=(12345, 50))
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.assertEqual((self.engine.capture.call_count, self.ms), (blocked + 1, blocked * 400))
            self.ledger.observe_tp.assert_called_once_with(26, maximum=100, now=ANY)
            self.ledger.observe_rp.assert_called_once_with(3, maximum=5, now=ANY)
            self.ledger.observe_assets.assert_called_once_with(gold=12345, gems=50)
    def test_back_contains_live_mission_button(self):
        x, y, w, h = BACK.anchors[0].roi
        self.assertTrue(x <= 12 and x + w >= 152)
        self.assertTrue(y <= 1040 and y + h >= 1106)
    def test_buttons(self):
        ids = ['home.close_white', 'home.back', 'home.login_skip']
        result = self.simulate(ids + [HOME], sync_resources=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.read_tp.assert_not_called()
        self.assertEqual(self.engine.tap.call_args_list, [
            call(341, 1142, asserted_screen=s, allow_danger_band=True) for s in ids])
    def test_stop(self):
        self.assertEqual(self.simulate(['common.refill_confirm', HOME]).status, TaskStatus.SUCCESS)
        self.engine.tap.assert_not_called()
        for frames, texts in [(['common.refill_panel'], ()), (['common.refill_confirm'] * 11, ('恢復藥水',)),
                              ([None] * 11, ('將使用寶石', '關閉')), ([None] * 11, ('使用道具',))]:
            result = self.simulate(frames, texts)
            self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
            self.engine.stop_app.assert_not_called()
            self.engine.start_app.assert_not_called()
            self.engine.tap.assert_not_called()
            self.engine.press_key.assert_not_called()
            self.engine.dump_failure_frames.assert_called_once()
    def test_gacha(self):
        for tail, status in [([HOME], TaskStatus.SUCCESS), (['common.gacha'] * 2, TaskStatus.BLOCKED_REDLINE)]:
            self.assertEqual(self.simulate(['common.gacha'] + tail, max_steps=3).status, status)
            self.engine.press_key.assert_called_once_with(4)
            self.engine.tap.assert_not_called()
    def test_l3(self):
        result = self.simulate([None] * 13 + [HOME], ('獲得 寶石×50', '關閉'))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
        self.engine.tap.assert_called_once_with(360, 830, asserted_screen='home.close_ocr', allow_danger_band=False)
        self.simulate([None] * 11 + [HOME], ('確定', '確認'))
        self.engine.tap.assert_not_called()
        self.engine.press_key.assert_called_once_with(4)
    def test_login_reward(self):
        summary = OcrItem('已獲得以上內容', .9361, (271, 894, 175, 28))
        get = OcrItem('GET!', .97, (325, 1009, 70, 30))
        frames = [None] * 11 + [HOME]
        preview = ['明天好像能拿到這個', OcrItem('NEXT', .9941, (146, 1049, 90, 33)), OcrItem('GET.', .99, get.box)]
        for items in (preview, ['寶石', summary, get], ['寶石', summary, OcrItem('登录奖励', .9, (290, 259, 140, 32))]):
            result = self.simulate(frames, items)
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.engine.tap.assert_called_once_with(360, 640, asserted_screen='home.login_reward', allow_danger_band=False)
        for word in ('消耗', '購買', '取消', '確認', '確定', '刪除', '放棄'):
            with self.subTest(word=word):
                self.simulate(frames, ['寶石', summary, get, word, '關閉'])
                self.engine.tap.assert_not_called()
                self.simulate(frames, preview + [word, '關閉'])
                self.engine.tap.assert_not_called()
        for items in (preview[:-1], [get, OcrItem('NEXT', .99, (146, 1181, 90, 33))],
                      [get], [summary], [summary, OcrItem('GET', .89, get.box)],
                      [summary, OcrItem('GET', .99, (325, 949, 70, 30))]):
            self.simulate(frames, items)
            self.engine.tap.assert_not_called()
    def test_train_confirm_cancel_requires_all_anchors(self):
        title = OcrItem('最後確認', .99, (296, 46, 128, 38))
        cancel = OcrItem('取消', .99, (161, 1161, 79, 39))
        body = ['一般培育', '自主訓練培育', '將消耗15TP開始培育']
        for label in ('開始培育', '開始自主訓練培育'):
            right = OcrItem(label, .99, (393, 1165, 235, 32))
            items = [title, *body, cancel, right]
            self.assertEqual(self.simulate([None] * 11 + [HOME], items).status, TaskStatus.SUCCESS)
            self.engine.tap.assert_called_once_with(200, 1180, asserted_screen='home.train_confirm_cancel',
                                                    allow_danger_band=True)
            for partial in (items[1:], items[:-1], items + ['寶石'], items + ['恢復道具'], items + ['抽卡'],
                            [title, *body, right, OcrItem('取消', .99, (261, 1161, 79, 39))],
                            items[:-1] + [OcrItem(label, .89, right.box)],
                            items[:-1] + [OcrItem(label, .99, (349, 1165, 235, 32))]):
                self.simulate([None] * 11 + [HOME], partial)
                self.engine.tap.assert_not_called()
                self.engine.press_key.assert_not_called()
    def test_train_left_exit(self):
        frames = [np.zeros((1280, 720, 3), np.uint8)] * 11 + [HOME]
        end = [OcrItem('培育結束', .99, (295, 312, 130, 40)), OcrItem('再次培育', .99, (453, 896, 125, 42))]
        menu = [OcrItem('選單', .99, (320, 312, 80, 40)), OcrItem('放棄', .99, (518, 536, 78, 40)), '編組資訊']
        for anchors, button, screen, point in (
                (end, OcrItem('關閉', .90, (161, 896, 79, 41)), 'home.train_end_exit', (200, 916)),
                (end, OcrItem('前往主頁面', .99, (138, 896, 147, 41)), 'home.train_end_exit', (211, 916)),
                (menu, OcrItem('前往主頁面', .99, (154, 541, 147, 33)), 'home.train_menu_home', (227, 557))):
            items = [*anchors, button]
            self.assertEqual(self.simulate(frames, items).status, TaskStatus.SUCCESS)
            self.engine.tap.assert_called_once_with(*point, asserted_screen=screen, allow_danger_band=False)
            cases = [items + [v] for v in ('確認', '確定', '購買', '寶石', '消耗', button)]
            cases.extend([anchors[:-1] + [button], anchors + [OcrItem(button.text, .89, button.box)],
                          anchors + [OcrItem('前往主頁面', .99, (214, button.box[1], 147, 33))]])
            if anchors is menu:
                cases.append([menu[0], menu[2], button, OcrItem('放棄', .99, (375, 536, 78, 40))])
            else:
                cases.append(items + ['放棄'])
            for labels in cases:
                with self.subTest(labels=labels):
                    self.simulate(frames, labels)
                    self.engine.tap.assert_not_called()
                    self.engine.press_key.assert_not_called()
    def test_arena_done_dual_button_exit(self):
        frame = np.full((1280, 720, 3), 125, np.uint8)
        frame[1202:1236, 400:645] = (42, 204, 108)
        title = OcrItem('隊伍競技場', .994, (18, 13, 180, 40))
        summary = OcrItem('所有競賽結果', .958, (432, 561, 150, 28))
        retry = OcrItem('再次參賽', .874, (125, 1185, 150, 34))
        button = OcrItem('繼續', .949, (460, 1174, 120, 56))
        items = [title, summary, retry, button]
        for right, local in [(button, ()), (OcrItem('繼', .845, button.box), (button,))]:
            result = self.simulate([frame]*11 + [HOME], items[:-1] + [right], arena_button=local)
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.engine.tap.assert_called_once_with(573, 1179, asserted_screen='home.arena_done_continue',
                                                    allow_danger_band=True)
            self.assertEqual(sum(c.args[1] == button.box for c in self.engine.ocr_roi.call_args_list), len(local))
        bad = frame.copy()
        bad[1202:1236, 400:645] = (245, 160, 245)
        cases = [(frame, items[:i]+items[i+1:]) for i in range(4)]
        cases.extend([(bad, items), (frame, items + [title]), (frame, items + [button]),
                      (frame, items + ['購買']), (frame, items + ['消耗寶石'])])
        for image, labels in cases:
            with self.subTest(labels=labels):
                result = self.simulate([image]*11 + [HOME], labels)
                if '消耗寶石' in labels:
                    self.assertEqual(result.status, TaskStatus.BLOCKED_REDLINE)
                self.engine.tap.assert_not_called()
                self.engine.press_key.assert_not_called()
    def test_left_exit_requires_all_four_anchors(self):
        tour = [OcrItem('巡演完成！', .964, (169, 62, 389, 96)),
                OcrItem('全國巡演首頁', .993, (115, 1157, 174, 36)),
                OcrItem('再次巡演', .999, (448, 1158, 121, 38))]
        ticket = [OcrItem('購買每日競賽券', .995, (248, 396, 221, 37)),
                  OcrItem('每日競賽券不足。', .987, (264, 598, 184, 23)),
                  OcrItem('取消', .999, (164, 816, 74, 36))]
        for items, screen, point, danger, rows, words in (
                (tour, 'home.tour_result_exit', (202, 1175), True, slice(1140, 1205), ('消耗', '購買', '有償')),
                (ticket, 'home.daily_ticket_cancel', (200, 832), False, slice(800, 860), ('寶石', '有償'))):
            frame = np.zeros((1280, 720, 3), dtype=np.uint8)
            frame[rows, 80:320] = 255
            with self.subTest(screen=screen):
                self.assertEqual(self.simulate([frame] * 11 + [HOME], items).status, TaskStatus.SUCCESS)
                self.engine.tap.assert_called_once_with(*point, asserted_screen=screen, allow_danger_band=danger)
                self.engine.press_key.assert_not_called()
            cases = [(frame, items[:i] + items[i+1:]) for i in range(len(items))]
            cases.extend((frame, items + [word]) for word in (*words, items[0]))
            cases.extend((bad, items) for bad in (None, np.zeros_like(frame), frame[:, :, 0], frame[:1000]))
            for idx, (image, labels) in enumerate(cases):
                with self.subTest(screen=screen, case=idx):
                    self.simulate([image] * 11 + [HOME], labels)
                    self.engine.tap.assert_not_called()
                    self.engine.press_key.assert_not_called()
    def test_login_dialogs_require_exact_anchors(self):
        notice = [OcrItem('公告', .999, (325, 44, 69, 41)), OcrItem('關閉', .987, (325, 1164, 69, 34))]
        promo = [OcrItem('可購買高級通行證', .999, (234, 396, 251, 36)),
                 OcrItem('取消', .999, (162, 814, 76, 36)), OcrItem('購買', .999, (476, 810, 81, 43))]
        gift = [OcrItem('禮物盒', .9996, (309, 45, 99, 40)), OcrItem('領取紀錄', .9624, (480, 120, 98, 29)),
                OcrItem('關閉', .996, (164, 1164, 74, 34))]
        for partial in ([gift[0], gift[2]], gift[:2] + [notice[1]]):
            self.simulate([None] * 11 + [HOME], partial)
            self.engine.tap.assert_not_called()
        for items, point, screen, danger in ((notice, (360, 1181), 'home.blank_notice', True),
                                             (gift, (201, 1181), 'home.gift_box_close', True),
                                             (promo, (200, 832), 'home.pass_cancel', False)):
            self.assertEqual(self.simulate([None] * 11 + [HOME], items).status, TaskStatus.SUCCESS)
            self.engine.tap.assert_called_once_with(*point, asserted_screen=screen, allow_danger_band=danger)
            for partial in (items[1:], items[:-1], items + ['將使用寶石'], items + [items[-1]]):
                self.simulate([None] * 11 + [HOME], partial)
                self.engine.tap.assert_not_called()
    def test_race_tab_needs_all_three_anchors(self):
        items = [OcrItem('競賽', .999, (47, 160, 86, 50)), OcrItem('隊伍競技場', .998, (135, 901, 153, 37)),
                 OcrItem('主頁面', .948, (326, 1240, 59, 20))]
        self.simulate([None] * 11 + [HOME], items)
        self.engine.tap.assert_called_once_with(355, 1215, asserted_screen='home.race_tab', allow_danger_band=True)
        self.simulate(['a'] * 11 + ['b'] * 6 + [HOME], {'a': ['Loading'], 'b': items})
        self.engine.tap.assert_called_once_with(355, 1215, asserted_screen='home.race_tab', allow_danger_band=True)
        for partial in (items[:2], items[1:], items + ['取消']):
            self.simulate([None] * 11 + [HOME], partial)
            self.engine.tap.assert_not_called()
    def test_race_tab_simplified_home_recheck(self):
        items = [OcrItem('競賽', .999, (47, 160, 86, 50)), OcrItem('隊伍競技場', .998, (135, 901, 153, 37)),
                 OcrItem('主页面', .7959, (328, 1240, 59, 20))]
        result = self.simulate(['race'] * 11 + [HOME], items)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.tap.assert_called_once_with(355, 1215, asserted_screen='home.race_tab', allow_danger_band=True)
        for frame in ('race_low', None):
            self.simulate([frame] * 11 + [HOME], items)
            self.engine.tap.assert_not_called()
    def test_challenge_hub_needs_all_four_anchors_without_dialog(self):
        items = [OcrItem('每日挑戰內容', .991537, (326, 765, 171, 36)),
                 OcrItem('每日競賽', .950381, (146, 981, 129, 40)),
                 OcrItem('每日傳奇競賽', .959897, (418, 985, 180, 32)),
                 OcrItem('主頁面', .92268, (326, 1240, 59, 18))]
        result = self.simulate([None] * 11 + [HOME], items)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.tap.assert_called_once_with(355, 1215, asserted_screen='home.challenge_hub', allow_danger_band=True)
        self.engine.press_key.assert_not_called()
        invalid = [items[:i] + items[i+1:] for i in range(len(items))]
        for partial in invalid + [items + [word] for word in ('確定', '確認', '取消')]:
            with self.subTest(partial=partial):
                self.simulate([None] * 11 + [HOME], partial)
                self.engine.tap.assert_not_called()
    def test_challenge_hub_home_recheck(self):
        items = [OcrItem('每日挑戰內容', .99, (326, 765, 171, 36)),
                 OcrItem('每日競賽', .95, (146, 981, 129, 40)),
                 OcrItem('每日傳奇競賽', .96, (418, 985, 180, 32)),
                 OcrItem('主頁面', .796, (326, 1240, 59, 18))]
        result = self.simulate(['challenge'] * 11 + [HOME], items)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.fullscreen_ocr_fallback.assert_called_once()
        self.assertFalse(any(c.args[1][1] >= 1170 for c in self.engine.ocr_roi.call_args_list))
        self.engine.tap.assert_called_once_with(355, 1215, asserted_screen='home.challenge_hub', allow_danger_band=True)
        self.simulate([None] * 11 + [HOME], items)
        self.engine.tap.assert_not_called()
    def test_tour_result_continue_without_ocr(self):
        matcher = TemplateMatcher()
        synthetic = {}
        rng = np.random.default_rng(326)
        for screen in (*SCREENS, COMMON_HOME, *COMMON_REDLINE_SPECS):
            for anchor in screen.anchors:
                for key in (anchor.template, *anchor.alternates):
                    if not (matcher.templates_root / key).is_file() and key not in synthetic:
                        # 同一返回图可在不同大小的搜索窗复用。
                        w, h = anchor.roi[2:] if screen == TOUR_RESULT_CONTINUE else (16, 16)
                        synthetic[key] = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
                        matcher.register_template_array(key, synthetic[key])
        path = Path('.runtime/tmp/dumps/20270101_234523_601185_home_failed/000326.png')
        if path.is_file() and not any(a.template in synthetic for a in TOUR_RESULT_CONTINUE.anchors):
            with Image.open(path) as image:
                frame = np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
        else:
            frame = np.zeros((1280, 720, 3), np.uint8)
            for anchor in TOUR_RESULT_CONTINUE.anchors:
                x, y, w, h = anchor.roi
                if anchor.template in synthetic:
                    frame[y:y+h, x:x+w] = synthetic[anchor.template]
                    continue
                with Image.open(matcher.templates_root / anchor.template) as image:
                    frame[y:y+h, x:x+w] = np.asarray(image.convert('RGB'))[:, :, ::-1]
        self.assertGreaterEqual(matcher.match_screen(frame, TOUR_RESULT_CONTINUE).score, .96)
        self.assertIsNone(matcher.match_screen((frame * .63).astype(np.uint8), TOUR_RESULT_CONTINUE))
        result = self.simulate([frame, HOME], matcher=matcher, sync_resources=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.ocr_roi.assert_not_called()
        self.engine.fullscreen_ocr_fallback.assert_not_called()
        self.engine.tap.assert_called_once_with(360, 1177, asserted_screen='home.tour_result_continue',
                                                allow_danger_band=True)
    def test_tour_result_fallback_requires_single_green_button(self):
        frame = np.full((1280, 720, 3), 150, np.uint8)
        frame[1152:1202, 250:470] = (5, 210, 115)
        items = (OcrItem('巡演完成！', .99, (200, 90, 320, 60)), '獲得道具', '親密度',
                 OcrItem('繼續', .99, (320, 1155, 80, 40)))
        for sample, lines in ((frame, items + ('再次巡演',)), (frame // 2, items), (frame, items[:1] + items[2:])):
            self.simulate([sample] * 11 + [HOME], lines)
            self.engine.tap.assert_not_called()
        self.simulate([frame] * 11 + [HOME], items)
        self.engine.tap.assert_called_once_with(360, 1177, asserted_screen='home.tour_result_continue',
                                                allow_danger_band=True)
    def test_plain_back_without_fallback(self):
        matcher = TemplateMatcher()
        frame = np.zeros((1280, 720, 3), np.uint8)
        hall = frame.copy()
        for a in COMMON_HOME.anchors:
            x, y = a.roi[:2]
            with Image.open(matcher.templates_root / a.template) as im:
                frame[y:y+im.height, x:x+im.width] = np.asarray(im.convert('RGB'))[:, :, ::-1]
        self.assertIsNone(matcher.match_screen(frame, BACK))
        with Image.open(matcher.templates_root / BACK.anchors[0].alternates[0]) as image:
            hall[1053:1101, 31:127] = np.asarray(image)[:, :, ::-1]
        result = self.simulate([hall, frame], ('轉籍',), matcher=matcher)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.tap.assert_called_once_with(79, 1077, asserted_screen='home.back', allow_danger_band=False)
    def test_hall_color_navigation(self):
        matcher = TemplateMatcher()
        specs = (BACK_GREEN, ENHANCE_TAB)
        if not all((matcher.templates_root / a.template).is_file() for s in specs for a in s.anchors):
            self.skipTest('缺少本地殿堂模板')

        def render(*screens):
            frame = np.zeros((1280, 720, 3), np.uint8)
            for screen in screens:
                for anchor in screen.anchors:
                    x, y = (84, 1052) if screen == BACK_GREEN else anchor.roi[:2]
                    with Image.open(matcher.templates_root / anchor.template) as im:
                        frame[y:y+im.height, x:x+im.width] = np.asarray(im.convert('RGB'))[:, :, ::-1]
            return frame

        hall = render(*specs)
        gray = np.repeat(hall.mean(axis=2, keepdims=True).astype(np.uint8), 3, axis=2)
        for spec in specs:
            self.assertGreaterEqual(matcher.match_screen(hall, spec).score, .99)
            for negative in (render(COMMON_HOME), render(STORY_TAB), gray, hall // 2):
                self.assertIsNone(matcher.match_screen(negative, spec))
        for anchor in ENHANCE_TAB.anchors:
            covered = hall.copy()
            x, y, w, h = anchor.roi
            covered[y:y+h, x:x+w] //= 2
            self.assertIsNone(matcher.match_screen(covered, ENHANCE_TAB))
        for frame, target, screen in ((hall, HOME_TAB, ENHANCE_TAB), (render(BACK_GREEN), (131, 1088), BACK_GREEN),
                                      (render(ENHANCE_TAB), HOME_TAB, ENHANCE_TAB)):
            result = self.simulate([frame, HOME], ('特殊轉籍',), matcher=matcher)
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
            self.engine.tap.assert_called_once_with(*target, asserted_screen=screen.screen_id,
                                                    allow_danger_band=screen == ENHANCE_TAB)
    def test_race_and_daily_color_navigation(self):
        matcher = TemplateMatcher()
        for screen in (RACE_TAB, DAILY_CHALLENGE_HUB):
            with self.subTest(screen=screen.screen_id):
                frame = np.zeros((1280, 720, 3), np.uint8)
                for anchor in (*screen.anchors, *BACK_GREEN.anchors):
                    x, y = anchor.roi[:2]
                    with Image.open(matcher.templates_root / anchor.template) as image:
                        frame[y:y+image.height, x:x+image.width] = np.asarray(image.convert('RGB'))[:, :, ::-1]
                self.assertIsNotNone(matcher.match_screen(frame, BACK_GREEN))
                self.assertGreaterEqual(matcher.match_screen(frame, screen).score, .95)
                for anchor in screen.anchors:
                    covered = frame.copy()
                    x, y, w, h = anchor.roi
                    covered[y:y+h, x:x+w] //= 2
                    self.assertIsNone(matcher.match_screen(covered, screen))
                result = self.simulate([frame, HOME], matcher=matcher, sync_resources=False)
                self.assertEqual(result.status, TaskStatus.SUCCESS)
                self.assertEqual(self.engine.capture.call_count, 2)
                self.engine.tap.assert_called_once_with(355, 1215, asserted_screen=screen.screen_id,
                                                        allow_danger_band=True)
                self.engine.ocr_roi.assert_not_called()
                self.engine.fullscreen_ocr_fallback.assert_not_called()
    def test_story_color_pair(self):
        matcher = TemplateMatcher()
        frame = np.zeros((1280, 720, 3), dtype=np.uint8)
        for anchor in STORY_TAB.anchors:
            x, y, w, h = anchor.roi
            with Image.open(matcher.templates_root / anchor.template) as image:
                frame[y:y+h, x:x+w] = np.asarray(image)[:, :, ::-1]
        self.assertGreaterEqual(matcher.match_screen(frame, STORY_TAB).score, .99)
        gray = np.repeat(frame.mean(axis=2, keepdims=True).astype(np.uint8), 3, axis=2)
        for negative in (gray, frame // 2):
            self.assertIsNone(matcher.match_screen(negative, STORY_TAB))
        for anchor in STORY_TAB.anchors:
            negative = frame.copy()
            x, y, w, h = anchor.roi
            negative[y:y+h, x:x+w] = 0
            self.assertIsNone(matcher.match_screen(negative, STORY_TAB))
    def test_story_direct(self):
        result = self.simulate([STORY_TAB.screen_id, HOME])
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.tap.assert_called_once_with(*HOME_TAB, asserted_screen='home.story_tab', allow_danger_band=True)
    def test_story_tab_needs_unique_anchors_without_dialog(self):
        items = [OcrItem('故事', .99, (47, 160, 86, 50)), OcrItem('主線故事', .99, (135, 901, 153, 37)),
                 OcrItem('主頁面', .95, (326, 1240, 59, 20))]
        result = self.simulate([None] * 11 + [HOME], items)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.tap.assert_called_once_with(355, 1215, asserted_screen='home.story_tab', allow_danger_band=True)
        self.engine.press_key.assert_not_called()
        self.simulate([None] * 11 + [HOME], [OcrItem('↺故事', .99, (3, 160, 130, 50)), *items[1:]])
        self.engine.tap.assert_called_once_with(*HOME_TAB, asserted_screen='home.story_tab', allow_danger_band=True)
        for partial in (items[:2], items[1:], items[::2], items + items[:1],
                        items + ['取消'], items + ['確認'], items + ['確定']):
            self.simulate([None] * 11 + [HOME], partial)
            self.engine.tap.assert_not_called()
    def test_cold_loading_budget(self):
        frames = ['desktop']*3 + ['title']*3 + list(range(10)) + [HOME]
        texts = {'desktop': ['系統應用'], 'title': ['Tap To Start'], **dict.fromkeys(range(10), ['Now Loading...'])}
        result = self.simulate(frames, texts, capture_ms=800, max_steps=6)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.start_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)
        self.engine.tap.assert_called_once_with(360, 640, asserted_screen='home.title_screen', allow_danger_band=False)
        self.engine.stop_app.assert_not_called()
    def test_loading_budget_exhausted(self):
        result = self.simulate(range(96), ['Now Loading...'], capture_ms=800, max_steps=6)
        self.assertEqual((result.status, result.reason), (TaskStatus.FAILED, '回主页超过最大步数'))
        self.assertEqual(result.perf.captures, 96)
    def test_loading_timeout(self):
        result = self.simulate([None] * 32, ('Connecting', '關閉'), max_steps=20, auto_restart_on_stuck=False)
        self.assertEqual(result.perf.captures, 32)
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
        self.engine.dump_failure_frames.assert_called_once()
        self.engine.tap.assert_not_called()
        self.engine.press_key.assert_not_called()
    def test_frozen_restarts_once(self):
        result = self.simulate([None] * 44 + [HOME], max_steps=45)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.stop_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)
        self.engine.start_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)
        self.engine.tap.assert_not_called()
        self.engine.press_key.assert_not_called()
    def test_restart_guards(self):
        result = self.simulate([None] * 42, auto_restart_on_stuck=False)
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.engine.stop_app.assert_not_called()
        self.engine.start_app.assert_not_called()
        for frames in (['common.gacha'] + [None] * 41, [None] * 22 + ['common.refill_panel']):
            self.assertEqual(self.simulate(frames).status, TaskStatus.BLOCKED_REDLINE)
            self.engine.stop_app.assert_not_called()
            self.engine.start_app.assert_not_called()
        self.simulate([0] * 22 + [1] * 7 + [HOME])
        self.engine.stop_app.assert_not_called()
    def test_power(self):
        self.assertIs(AwakeGuard, LegacyGuard)
        engine, sleep = Mock(), Mock()
        for delay in (-1, 1, True, float('nan')):
            self.assertRaises(ValueError, launch_game_app, engine, wait_after_s=delay)
        engine.start_app.assert_not_called()
        launch_game_app(engine, package='test.app', sleep_fn=sleep)
        engine.start_app.assert_called_once_with('test.app')
        sleep.assert_called_once_with(.5)

    ICON = [OcrItem('更換App圖示', .983966, (260, 308, 197, 45)),
            OcrItem('確認更換後將關閉遊戲！', .983421, (260, 834, 228, 23)),
            OcrItem('確認', .999745, (321, 900, 77, 34))]
    def test_icon_change_relaunch(self):
        frames = [0]*11 + [1]*5 + [0]*11 + [HOME]
        result = self.simulate(frames, {0: ['系統應用'], 1: self.ICON}, auto_launch=True, max_steps=len(frames))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(self.engine.start_app.call_args_list, [call(DEFAULT_PACKAGE_NAME)]*2)
        self.engine.tap.assert_called_once_with(359, 917, asserted_screen='home.icon_change', allow_danger_band=False)
        self.engine.press_key.assert_not_called()
    def test_icon_change_rejects_unsafe_dialog(self):
        missing = [self.ICON[:n] + self.ICON[n+1:] for n in range(3)]
        for lines in missing + [self.ICON + [extra] for extra in ('寶石', '刪除', '道具', '購買', '確認')]:
            with self.subTest(lines=lines):
                self.simulate([0]*11, lines, max_steps=11)
                self.engine.tap.assert_not_called()
                self.engine.press_key.assert_not_called()

    CONN = [OcrItem('連線錯誤', .9963, (292, 393, 132, 40)), OcrItem('將返回遊戲標題畫面。', .9964, (239, 658, 234, 27)),
            OcrItem('返回標題', .9952, (297, 814, 123, 38))]
    def test_conn_error(self):
        result = self.simulate([0]*11 + [1]*6 + [HOME], {0: self.CONN, 1: ['Tap To Start']})
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(self.engine.tap.call_args_list, [call(358, 833, asserted_screen='home.conn_error', allow_danger_band=False),
                                                        call(360, 640, asserted_screen='home.title_screen', allow_danger_band=False)])
    def test_conn_error_rejects_unsafe_dialog(self):
        for lines in [self.CONN[::2], *(self.CONN + [extra] for extra in ('取消', '維護', '寶石', self.CONN[-1]))]:
            with self.subTest(lines=lines):
                self.simulate([0]*11, lines, max_steps=11)
                self.engine.tap.assert_not_called()
                self.engine.press_key.assert_not_called()
    def test_cold_start(self):
        frames = [0] * 11 + [1] * 6 + [2] * 6 + ['home.login_skip', HOME]
        result = self.simulate(frames, {0: ['系統應用'], 1: ['Loading'], 2: ['Tap To Start']})
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 3)
        self.engine.start_app.assert_called_once_with(DEFAULT_PACKAGE_NAME)
        self.engine.press_key.assert_not_called()
        self.assertEqual(self.engine.tap.call_args_list, [
            call(360, 640, asserted_screen='home.title_screen', allow_danger_band=False),
            call(341, 1142, asserted_screen='home.login_skip', allow_danger_band=True)])
    def test_desktop_loop(self):
        for enabled in (True, False):
            result = self.simulate([None] * 47, ['游戏中心'], auto_launch=enabled)
            self.assertEqual(result.status, TaskStatus.FAILED)
            self.assertEqual(self.engine.start_app.call_count, int(enabled))
            self.engine.tap.assert_not_called()
            self.engine.press_key.assert_not_called()
    def test_legacy_templates(self):
        result = self.simulate(['home.login_skip', HOME], has_skip=False)
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.engine.tap.assert_not_called()
    def test_animated_title_requires_both_corners_without_dialog(self):
        version = OcrItem('Ver.2.18.6-10260', .996016, (30, 12, 196, 22))
        copyright = OcrItem('© Cygames, Inc.', .904566, (553, 13, 148, 24))
        partial = OcrItem('TAP TO STAR', .920084, (201, 1097, 295, 52))
        for lines in ([version, copyright, partial], [version, copyright]):
            self.simulate([None] * 11 + [HOME], lines)
            self.engine.tap.assert_called_once_with(360, 640, asserted_screen='home.title_screen', allow_danger_band=False)
        for lines in ([version, partial], [copyright, partial], [version, copyright, '未知彈窗'],
                      [version, copyright, '取消', 'TAP TO START'], [version, copyright, '確認'],
                      [version, OcrItem(copyright.text, .89, copyright.box)]):
            self.simulate([None] * 11 + [HOME], lines)
            self.engine.tap.assert_not_called()
    def test_startup_progress_is_not_an_animated_title(self):
        lines = [OcrItem('Ver.2.30.5-10620', .99, (29, 9, 198, 25)),
                 OcrItem('© Cygames, Inc.', .95, (553, 13, 148, 24)),
                 OcrItem('遊戲啟動中', .987, (239, 1128, 111, 30))]
        download = [OcrItem('資料下載中', .99, (26, 1076, 130, 36)), '有可能花费更多時間']
        for phase, items in [('startup', lines), ('downloading', download)]:
            result = self.simulate([phase] * 55 + [HOME], items, max_steps=15)
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.assertEqual(result.perf.fullscreen_ocr_calls, 1)
            self.engine.tap.assert_not_called()
            self.engine.stop_app.assert_not_called()
            self.engine.press_key.assert_not_called()
    def test_startup_guards(self):
        for text in ('點選畫面', '遊戲開始', '点击画面'):
            self.simulate([None] * 11 + [HOME], [text])
            self.engine.tap.assert_called_once_with(360, 640, asserted_screen='home.title_screen', allow_danger_band=False)
        for text in ('消耗', '使用道具', '購買寶石'):
            self.simulate([None] * 11 + [HOME], [text, 'SKIP', '游戏开始', '游戏中心'])
            self.engine.start_app.assert_not_called()
            self.engine.tap.assert_not_called()
        self.simulate([None] * 11 + [HOME], ['公告', 'SKIP'])
        self.engine.tap.assert_called_once_with(360, 830, asserted_screen='home.close_ocr', allow_danger_band=False)
        self.simulate([None] * 11 + [HOME], ['SKIP', '游戏开始'], box=(300, 1080, 120, 60))
        self.engine.tap.assert_not_called()
    def test_settings(self):
        plugin = HomePlugin()
        self.assertIsInstance(plugin, TaskPlugin)
        self.assertIs(plugin.verified, True)
        defaults = plugin.default_settings()
        self.assertEqual(plugin.validate_settings(defaults), defaults)
        legacy = defaults.copy()
        self.assertEqual(set(defaults), {'enabled', 'max_steps', 'sync_resources', 'auto_launch',
                                         'auto_restart_on_stuck', 'auto_official_apk_update'})
        self.assertIs(legacy.pop('auto_official_apk_update'), False)
        self.assertEqual(plugin.validate_settings(legacy), defaults)
        with self.assertRaisesRegex(ValueError, 'auto_official_apk_update'):
            plugin.validate_settings(defaults | {'auto_official_apk_update': 1})
        self.assertEqual({s['key'] for s in plugin.settings_schema()}, set(defaults))
        self.assertTrue(legacy.pop('auto_restart_on_stuck'))
        self.assertEqual(plugin.validate_settings(legacy), defaults)
        self.assertEqual({s['key']: s['type'] for s in plugin.settings_schema()}['auto_restart_on_stuck'], 'bool')
        self.assertTrue(legacy.pop('auto_launch'))
        self.assertEqual(plugin.validate_settings(legacy), defaults)
        self.assertEqual(plugin.validate_settings(defaults | {'max_steps': 60})['max_steps'], 60)
        for key, value in [('extra', 1), ('max_steps', 2), ('max_steps', 61), ('max_steps', 3.0),
                           ('enabled', 1), ('sync_resources', 'false'), ('auto_launch', 1), ('auto_restart_on_stuck', 1)]:
            with self.assertRaisesRegex(ValueError, key):
                plugin.validate_settings(defaults | {key: value})
