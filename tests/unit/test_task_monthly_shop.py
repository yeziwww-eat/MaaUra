import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest.mock import Mock, call, patch

import numpy as np

from maaura.core.clock import next_game_month_reset, now_local
from maaura.runtime.context import TaskContext
from maaura.tasks._base import RecoveryMode, TaskTier
from maaura.tasks._base import TaskStatus as S
from maaura.tasks.monthly_shop import MonthlyShopPlugin
from maaura.tasks.monthly_shop import screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem


class MonthlyShopTest(unittest.TestCase):
    def test_wrong_icon_color(self):
        matcher = TemplateMatcher()
        rng = np.random.default_rng(3)
        for spec in s.SPECS.values():
            anchor, = spec.anchors
            x, y, w, h = anchor.roi
            tile = rng.integers(20, 145, (h, w, 3), dtype=np.uint8)
            matcher.register_template_array(anchor.template, tile)
            frame = np.zeros((1280, 720, 3), np.uint8)
            frame[y:y+h, x:x+w] = tile
            self.assertGreater(matcher.match_screen(frame, spec).score, .99)
            frame[y:y+h, x:x+w, 2] += 95
            self.assertIsNone(matcher.match_screen(frame, spec))

    def setUp(self):
        self.plugin = MonthlyShopPlugin()
        self.engine = e = Mock(perf=PerfCounter())
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = TaskContext(self.plugin.id, self.plugin.default_settings(), e, Navigator(e), None, self.root)
        self.ctx.settings.update(shop='clover', whitelist='彩虹結晶片', enabled=True, dry_run=True)
        self.row = {s.HEADER:'商店', s.BALANCE:'300', (556,516,110,60):'兌換', (260,537,120,38):'200'}
        self.dialog = {s.HEADING:'確認兌換', s.TITLE:'彩虹結晶片', s.BEFORE:'300', s.AFTER:'100', s.QTY:'1',
                       s.COST:'確定要使用四葉草兌換選擇的道具嗎？', s.CANCEL:'取消', s.CONFIRM:'兌換'}
        self.pages = [{}, {s.HEADER:'商店', s.SHOPS['clover'][1]:'四葉草兌換'}, self.row,
                      self.dialog, self.row]
        frame = np.zeros((1280,720,3), np.uint8)
        frame[12:38,487:514] = frame[540:566,212:239] = np.arange(27)[None,:,None]
        e.capture.return_value = frame
        e.match.side_effect = lambda f, specs, redline_specs: (
            Obj(is_redline=False, matched_roi=(224, 1069, 52, 46)) if specs == (s.SHOP_HOME_ENTRY,)
            else specs[0] if specs else None)
        e.ocr_roi.side_effect = self.ocr

    def ocr(self, frame, roi, *, only_rec):
        if roi == s.LIST:
            return [Obj(text='彩虹結晶片', score=.99, box=(155,504,120,32))]
        page = self.pages[self.engine.tap.call_count]
        return [Obj(text=page[roi], score=.99)] if roi in page else []

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_unknown_entry(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * 6
        self.engine.match.side_effect = [None]
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason), (S.RECOVERABLE, '未核实预期商店页面'))
        self.assertIsNone(result.next_run)
        self.engine.tap.assert_not_called()
        self.engine.dump_failure_frames.assert_called_once()

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_home_retry_once(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .6
        self.pages[1:3] = [{}, {}]
        self.assertEqual(self.plugin.run(self.ctx).status, S.RECOVERABLE)
        self.assertEqual(self.engine.tap.call_count, 2)
        self.assertEqual(self.engine.tap.call_args_list[0], self.engine.tap.call_args_list[1])
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    @patch.object(Navigator, 'probe_unknown')
    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_second_shop_after_preview_is_strict(self, timer, fallback):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .6
        settings = dict(enabled=True, dry_run=True, shops=['clover', 'gold_hoof'], whitelist_items=['彩虹結晶片'])
        self.engine.press_key.side_effect = lambda key: self.pages.__setitem__(4, {})
        result = self.plugin.run(replace(self.ctx, settings=settings))
        self.assertEqual(result.status, S.NEEDS_REVIEW)
        fallback.assert_not_called()
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_entry_popup(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .6
        self.pages.insert(1, {})
        self.engine.capture.return_value[100:500] = 180
        match = self.engine.match.side_effect
        self.engine.match.side_effect = lambda *a, **kw: None if self.engine.tap.call_count == 1 else match(*a, **kw)
        self.engine.fullscreen_ocr_fallback.return_value = [OcrItem('新活動公告', .99, (150, 400, 200, 35)),
                                                           OcrItem('關閉', .99, (300, 870, 120, 40))]
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.payload['after']), (S.SKIPPED, 100))
        self.assertEqual(self.engine.tap.call_args_list[1].args, (360, 890))
        self.engine.fullscreen_ocr_fallback.assert_called_once()
        self.assertTrue(list((self.root / 'tmp/fallback_hits').glob('*.png')))

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_unexpected_trade_before_entry(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .6
        self.engine.capture.return_value[100:1100] = 180
        self.engine.match.side_effect = None
        self.engine.match.return_value = None
        for text, status in [('消耗寶石', S.BLOCKED_REDLINE), ('價格100', S.RECOVERABLE),
                             ('確認兌換', S.RECOVERABLE), ('消耗', S.RECOVERABLE)]:
            self.engine.fullscreen_ocr_fallback.return_value = [OcrItem(text, .99, (220, 500, 160, 50)),
                                                               OcrItem('關閉', .99, (300, 870, 120, 40))]
            self.assertEqual(self.plugin.run(self.ctx).status, status)
        self.engine.tap.assert_not_called()

    @patch.object(Navigator, 'probe_unknown')
    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_transaction_lock(self, timer, fallback):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .6
        self.ctx.settings['dry_run'] = False
        for key, value, status in [(s.HEADING, '异常', S.NEEDS_REVIEW), (s.BEFORE, '290', S.NEEDS_REVIEW),
                                   (s.QTY, '2', S.NEEDS_REVIEW), (s.COST, '消耗寶石', S.BLOCKED_REDLINE),
                                   (s.AFTER, '100', S.NEEDS_REVIEW)]:
            self.engine.tap.reset_mock()
            with self.subTest(key=key), patch.dict(self.dialog, {key:value}):
                self.assertEqual(self.plugin.run(self.ctx).status, status)
        self.engine.tap.reset_mock()
        self.engine.capture.side_effect = [self.engine.capture.return_value]*5 + [ConnectionError('断连')]
        self.assertEqual(self.plugin.run(self.ctx).status, S.NEEDS_REVIEW)
        self.assertEqual(self.engine.tap.call_args.args, (517, 919))
        fallback.assert_not_called()
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_receipt_timeout(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .6
        self.ctx.settings['dry_run'] = False
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason), (S.NEEDS_REVIEW, '未核实预期商店页面，禁止重试扣款'))
        self.assertEqual(self.engine.tap.call_count, 4)
        self.assertEqual(self.engine.tap.call_args.args, (517, 919))

    def test_scroll_waits_for_list_change(self):
        first = self.engine.capture.return_value
        stale = first.copy()
        stale[:300] = 255
        second = first.copy()
        second[700:880] = 255
        moving = first.copy()
        moving[600:800] = 255
        self.engine.capture.side_effect = [first]*4 + [stale, moving] + [second]*5
        self.engine.ocr_roi.side_effect = lambda f, roi, only_rec: (
            [] if roi == s.LIST and f is not second else self.ocr(f, roi, only_rec=only_rec))
        result = self.plugin.run(self.ctx)
        self.engine.swipe.assert_called_once_with(415, 915, 415, 650, 900, asserted_screen='monthly_shop.clover')
        self.assertEqual(self.engine.capture.call_count, 11)
        self.assertEqual((result.status, result.payload['after']), (S.SKIPPED, 100))

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_bottom_rebound_reverses_to_top_offer(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .12
        bottom = self.engine.capture.return_value
        bounce, settled, top = (bottom.copy() for _ in range(3))
        bounce[700:790] = 255
        settled[700:704] = 255
        top[780:900] = 255
        self.engine.capture.side_effect = [bottom]*4 + [bounce, settled, settled] + [top]*5
        self.engine.ocr_roi.side_effect = lambda f, roi, only_rec: (
            [] if roi == s.LIST and f is not top else self.ocr(f, roi, only_rec=only_rec))
        result = self.plugin.run(self.ctx)
        self.assertEqual(self.engine.swipe.call_args_list, [
            call(415, 915, 415, 650, 900, asserted_screen='monthly_shop.clover'),
            call(415, 650, 415, 915, 900, asserted_screen='monthly_shop.clover')])
        self.assertEqual((result.status, result.payload['available'], result.payload['balance']),
                         (S.SKIPPED, ['彩虹結晶片'], 300))
        self.assertIn('dry_run 拦截', result.reason)

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_scroll_bottom_checks_balance_and_reports_missing(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * .12
        self.engine.ocr_roi.side_effect = lambda f, roi, only_rec: (
            [] if roi == s.LIST else self.ocr(f, roi, only_rec=only_rec))
        result = self.plugin.run(self.ctx)
        self.assertIn('未定位全部白名单商品', result.reason)
        self.assertIn('彩虹', result.reason)
        self.assertEqual(self.engine.swipe.call_args_list, [
            call(415, 915, 415, 650, 900, asserted_screen='monthly_shop.clover'),
            call(415, 650, 415, 915, 900, asserted_screen='monthly_shop.clover')])
        self.engine.tap.reset_mock()
        self.engine.swipe.side_effect = lambda *a, **kw: self.row.update({s.BALANCE:'299'})
        self.assertEqual(self.plugin.run(self.ctx).reason, '翻页余额变化')

    def test_clipped_sold_card_rechecked_after_scroll(self):
        first = self.engine.capture.return_value
        first[910:955, 565:658] = 155
        second = first.copy()
        second[620:760] = 155
        self.engine.capture.side_effect = [first] * 4 + [second] * 3

        def read(frame, roi, *, only_rec):
            if roi == s.LIST:
                y = 890 if frame is first else 620
                return [Obj(text='彩虹結晶片', score=.99, box=(155, y, 120, 32))]
            if frame is second and roi == (265, 695, 260, 33):
                return [Obj(text='已兌換', score=.99)]
            return self.ocr(frame, roi, only_rec=only_rec)

        self.engine.ocr_roi.side_effect = read
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason), (S.SUCCESS, '本月已兑清'))
        self.engine.swipe.assert_called_once()
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_currency_mismatch(self):
        self.engine.capture.return_value[540:566,212:239] = 0
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason), (S.NEEDS_REVIEW, '商品币种未核实，禁止兑换'))
        self.assertEqual(self.engine.tap.call_count, 2)

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_first_listing_late_stable_frame(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * 5.5
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason, result.next_run), (S.RECOVERABLE, '商店列表未稳定', None))
        self.assertEqual(self.engine.tap.call_count, 2)

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_strict_listing_timeout_after_cancel(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * 5.5 if self.engine.tap.call_count == 4 else 0
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason, result.next_run), (S.NEEDS_REVIEW, '商店列表未稳定', None))
        self.assertEqual(self.engine.tap.call_args.args, (202, 918))

    @patch('maaura.tasks.monthly_shop.runner.time')
    def test_listing_settles_after_five_seconds(self, timer):
        timer.monotonic.side_effect = lambda: timer.sleep.call_count * 5.4
        first = self.engine.capture.return_value
        settled = first.copy()
        # 列表高 560 像素，五行黑白变化对应帧差约 0.009。
        settled[700:705] = 255
        self.engine.capture.side_effect = [first]*3 + [settled]*4
        self.row[556,516,110,60] = '已兌換'
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.reason), (S.SUCCESS, '本月已兑清'))
        self.assertEqual(self.engine.capture.call_count, 4)

    def test_browse_capture_interrupted(self):
        self.engine.capture.side_effect = ConnectionError('断连')
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status, result.next_run), (S.RECOVERABLE, None))
        self.engine.tap.assert_not_called()

    def test_browse_ocr_interrupted(self):
        self.engine.ocr_roi.side_effect = OSError('中断')
        result = self.plugin.run(self.ctx)
        self.assertEqual(result.status, S.RECOVERABLE)
        self.assertIsNone(result.next_run)
        self.engine.tap.assert_not_called()

    def test_missing_first_shop_still_checks_second(self):
        settings = dict(enabled=True, dry_run=True, shops=['clover', 'gold_hoof'], whitelist_items=['彩虹結晶片'])
        self.engine.ocr_roi.side_effect = lambda f, roi, only_rec: (
            [] if roi == s.LIST and not self.engine.press_key.called else self.ocr(f, roi, only_rec=only_rec))
        self.engine.press_key.side_effect = lambda key: self.pages.__setitem__(2,
            {s.HEADER:'商店', (135,670,150,55):'蹄鐵兌換'})
        self.pages[3:] = [{s.HEADER:'商店', s.SHOPS['gold_hoof'][1]:'黃金蹄鐵'}, self.row,
                          {**self.dialog, s.COST:'確定要使用黃金蹄鐵兌換選擇的道具嗎？'}, self.row]
        result = self.plugin.run(replace(self.ctx, settings=settings))
        self.assertEqual(result.status, S.SKIPPED)
        reports = result.payload['shops']
        self.assertTrue(reports['clover']['missing'])
        self.assertNotIn('cleared', reports['clover'])
        self.assertNotIn('cleared', result.payload)
        self.assertEqual(reports['gold_hoof']['after'], 100)
        self.assertEqual(self.engine.tap.call_args.args, (202, 918))

    def test_preview_crystal(self):
        result = self.plugin.run(self.ctx)
        self.assertIsNotNone(result.perf)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.assertEqual(self.engine.match.call_args_list[0].args[1], (COMMON_HOME,))
        self.engine.tap.assert_any_call(250, 1092, asserted_screen=COMMON_HOME.screen_id, allow_danger_band=True)
        self.assertEqual((result.status,result.payload['after'],result.payload['balance']), (S.SKIPPED,100,300))
        self.assertEqual(self.engine.tap.call_args.args, (202,918))
        self.assertTrue(all(c.kwargs['redline_specs'] == COMMON_REDLINE_SPECS for c in self.engine.match.call_args_list))
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_redline_preempts_home(self):
        self.engine.match.side_effect = [COMMON_REDLINE_SPECS[0]]
        result = self.plugin.run(self.ctx)
        self.assertEqual(result.status, S.BLOCKED_REDLINE)
        self.assertEqual(result.perf.fullscreen_ocr_calls, 0)
        self.engine.tap.assert_not_called()

    def test_reset(self):
        reset = next_game_month_reset(now_local())
        self.row[s.BALANCE] = '10'
        self.assertEqual(self.plugin.run(self.ctx).next_run, reset)
        self.engine.tap.reset_mock()
        self.row[556,516,110,60] = '已兌換'
        result = self.plugin.run(self.ctx)
        self.assertEqual((result.status,result.next_run), (S.SUCCESS,reset))
        self.assertFalse(self.plugin.can_schedule({'payload':result.payload}, self.ctx.settings, now_local()).allow)

    def test_gray_button(self):
        frame = self.engine.capture.return_value
        frame[524:569,565:658] = 155
        frame[582:607,340:440] = 255
        frame[585:606,275:336] = (30,150,255)
        self.assertEqual(self.plugin.run(self.ctx).reason, '本月已兑清')
        self.engine.tap.reset_mock()
        self.row[265,579,260,33] = '本月還剩1次'
        self.assertEqual(self.plugin.run(self.ctx).status, S.SKIPPED)
        self.assertEqual(self.engine.tap.call_count, 2)

    def test_invalid_quotes(self):
        for key,value,status in [(s.COST,'消耗寶石',S.BLOCKED_REDLINE),(s.AFTER,'90',S.NEEDS_REVIEW),
                                 (s.TITLE,'其他',S.NEEDS_REVIEW),(s.COST,'好友Pt',S.NEEDS_REVIEW)]:
            self.engine.tap.reset_mock()
            with patch.dict(self.dialog,{key:value}):
                self.assertEqual(self.plugin.run(self.ctx).status,status)
                self.assertEqual(self.engine.tap.call_args.args,(202,918))

    def test_verified_gate_and_receipt(self):
        defaults = self.plugin.default_settings()
        self.assertIs(defaults['enabled'], False)
        self.assertIs(defaults['dry_run'], False)
        self.assertIs(self.plugin.verified, True)
        self.assertIs(self.plugin.tier, TaskTier.STANDARD)
        self.assertIs(self.plugin.recovery_mode, RecoveryMode.TRANSACTION_VERIFY)
        self.ctx.settings['dry_run'] = False
        with patch.object(MonthlyShopPlugin, 'verified', False):
            self.assertEqual(self.plugin.run(self.ctx).status,S.SKIPPED)
            self.assertEqual(self.engine.tap.call_args.args, (202, 918))
        self.engine.tap.reset_mock()
        self.pages[-1] = {s.RECEIPT:'兌換完畢',s.PAID:'100',(279,710,125,35):'300'}
        self.assertEqual(self.plugin.run(self.ctx).status,S.SUCCESS)
        self.assertEqual(self.engine.tap.call_args.args,(517,919))
        self.engine.tap.reset_mock()
        with patch.object(MonthlyShopPlugin, 'verified', False):
            self.assertEqual(self.plugin.run(replace(self.ctx, allow_unverified=True)).status, S.SUCCESS)
        self.assertEqual(self.engine.tap.call_args.args,(517,919))
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_multi_purchase(self):
        settings = dict(enabled=True, dry_run=False, shops=['clover', 'gold_hoof'], whitelist_items=['彩虹結晶片'])
        receipt = {s.RECEIPT:'兌換完畢', s.PAID:'100', (279,710,125,35):'300'}
        self.pages[-1] = receipt
        self.pages.extend([{s.HEADER:'商店', s.SHOPS['gold_hoof'][1]:'黃金蹄鐵'}, self.row,
                           {**self.dialog, s.COST:'確定要使用黃金蹄鐵兌換選擇的道具嗎？'}, receipt])
        self.engine.press_key.side_effect = lambda key: self.pages.__setitem__(4,
            {**self.row, s.BALANCE:'100'} if self.engine.press_key.call_count == 1 else
            {s.HEADER:'商店', (135,670,150,55):'蹄鐵兌換'})
        result = self.plugin.run(replace(self.ctx, settings=settings))
        self.assertEqual(result.status, S.SUCCESS)
        self.assertEqual([d['purchased'] for d in result.payload['shops'].values()], ['彩虹結晶片']*2)
        self.assertEqual(self.engine.press_key.call_count, 2)

    def test_settings(self):
        self.assertEqual([f['type'] for f in self.plugin.settings_schema()],['bool','bool','multi_select','multi_select'])
        legacy = dict(enabled=True, dry_run=False, shop='clover', whitelist='彩虹結晶片， 支援卡片轉蛋券')
        self.assertEqual(self.plugin.validate_settings(legacy), dict(enabled=True, dry_run=False, shops=['clover'],
                         whitelist_items=['彩虹結晶片', '支援卡片轉蛋券']))
        aliases = legacy | {'whitelist': '彩虹結晶碎片，黃金結晶碎片，女神像'}
        self.assertEqual(self.plugin.validate_settings(aliases)['whitelist_items'], ['彩虹結晶片', '金結晶片', '女神像'])
        with self.assertRaisesRegex(ValueError, 'whitelist_items'):
            self.plugin.validate_settings(legacy | {'whitelist': '金結晶片,黃金結晶碎片'})
        for key, value in [('shops', ['clover']*2), ('shops', 'clover'), ('whitelist_items', ['寶石'])]:
            with self.assertRaisesRegex(ValueError, key):
                self.plugin.validate_settings({**self.plugin.default_settings(), key:value})
        for key,value in [('enabled',1),('shop','gem'),('dry_run','true'),('whitelist',[]),('extra',True)]:
            with self.assertRaisesRegex(ValueError,key):
                self.plugin.validate_settings({**self.ctx.settings,key:value})
        self.ctx.settings['whitelist'] = ''
        self.assertEqual(self.plugin.run(self.ctx).status,S.SKIPPED)
        self.engine.capture.assert_not_called()
