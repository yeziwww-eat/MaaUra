from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import numpy as np
from maaura.core.clock import now_local
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import ResourceLedger
from maaura.tasks._base import RecoveryMode, TaskPlugin, TaskStatus as Status, TaskTier
from maaura.tasks.train import TrainPlugin, screens as s
from maaura.tasks.train.guards import parse_tp_cost_line
from maaura.tasks.train.scenarios import SCENARIOS, VALID_SCENARIO_IDS, choose_carousel_direction, matches_scenario
from maaura.vision.common_screens import COMMON_HOME, COMMON_REFILL_PANEL
from maaura.vision.engine import PerfCounter
from maaura.vision.matcher import TemplateMatcher
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
def item(t, x=240, y=1093): return OcrItem(t, 1., (x, y, 20, 20))
LINE = (item('ＴＰ'), item('35', 460), item('50', 320), item('999', 559, 1070))
FIXED_IDS = ['ura_1', 'aoharu_2', 'mant_3', 'grand_live_4', 'grand_masters_5', 'larc_6',
             'uaf_7', 'food_8', 'mech_9', 'legends_10', 'island_11']
FINAL = '最後確認開始自主訓練培育'
URA = {0: ['選擇劇本'], 270: ['URA'], 680: ['新設立！URA 決勝系列賽'], 925: ['劇本一覽', '繼續'], 999: '1/11'}
ISLAND = {**URA, 270: [], 680: ['歡迎来到 無人鳥 DESIGN YOUR ISLAND 突如其來的無人島計畫。'], 999: '１１ / １１'}
RUNNING = {0: ['自主訓練中'], 320: [], 925: []}
MENU = [item('選單', 320, 80), OcrItem('前往主頁面', .9929, (155, 541, 146, 32)),
        OcrItem('放棄', .99, (519, 537, 76, 37))]
PURCHASE = [item('技能獲得確認', 240, 50), item('確定要獲得以上技能嗎？', 200, 1090), item('確定', 510, 1170)]
class Replay:
    def __init__(self, frames):
        self.frames, self.perf = iter(frames), PerfCounter()
        self.clicks, self.dumps, self.swipes = [], [], []
        self.pt_reads = []
        self.matcher, self.icon = TemplateMatcher(), np.random.default_rng(7).integers(0, 255, (30, 30, 3), np.uint8)
        for name in ('evo_check', 'evo_radio', 'awaken_radio'):
            self.matcher.register_template_array(f'train/{name}.png', self.icon)
    def swipe(self, *args, asserted_screen): self.swipes.append((args, asserted_screen))
    def capture(self, *, tag):
        self.perf.captures += 1
        self.screen = next(self.frames)
        # 连续主页模拟静止残影，其余帧模拟页面或选中状态变化。
        shade = 0 if self.screen == COMMON_HOME else self.perf.captures * 8 % 255
        frame = np.full((1280, 720, 3), shade, np.uint8)
        if self.screen == s.TRAIN_END:
            frame[1056:1076, 95:320] = (224, 207, 57)
        if isinstance(self.screen, list):
            colors = {'灰钮': (1050, 1105, 280, 490, 195), '持有SP': (110, 130, 55, 115, (40, 90, 255)),
                      '粉徽': (122, 142, 300, 320, (120, 40, 245)),
                      '亮绿': (1064, 1092, 324, 344, (135, 233, 197)), 'OK': (1165, 1195, 400, 450, (10, 210, 150)),
                      '確認自動選擇': (805, 860, 410, 625, (0, 210, 80)), '勾': (695, 735, 250, 292, (0, 210, 80)),
                      '灰': (695, 735, 250, 292, 236), '可载入': (520, 560, 530, 670, (0, 210, 80))}
            colors['金幣'] = colors['持有SP']
            for i in self.screen:
                if i.text == '选中': frame[470:502, i.box[0]-64:i.box[0]-32] = (0, 210, 80)
                if i.text.startswith('页'):
                    frame[978:986, 276:444] = 0
                    for n in range(11):
                        frame[978:986, 276+16*n:283+16*n] = (0, 210, 80) if n+1 == int(i.text[1:]) else (0, 40, 140)
                if i.text in colors:
                    top, bottom, left, right, color = colors[i.text]
                    frame[top:bottom, left:right] = color
        if isinstance(self.screen, tuple) and self.screen[0] == s.SKILL_PAGE:
            frame.fill(self.screen[1])
            if len(self.screen) == 7:
                frame[375:540, 180:690] = self.screen[2] % 256
            for y in self.screen[3]:
                frame[y-15:y+15, 635:665] = (0, 210, 0)
        if isinstance(self.screen, tuple) and self.screen[0] in (s.TRAIN_EVO, s.TRAIN_AWAKEN):
            for y in self.screen[1:]:
                frame[y-15:y+15, 55:85] = self.icon
        return frame
    def match(self, frame, specs, *, redline_specs):
        visible = self.screen if isinstance(self.screen, tuple) else (self.screen,)
        hit = next((p for p in (*redline_specs, *specs) if p in visible), None)
        self.perf.template_hits += int(hit is not None)
        return hit
    def ocr_roi(self, frame, roi, *, only_rec):
        self.perf.roi_ocr_calls += 1
        if only_rec and roi == (10, 10, 175, 38): return (self.title,)
        if only_rec and roi == (476, 1164, 84, 36): return (OcrItem('決定', .999313, roi),)
        if only_rec and roi == s.SKILL_PT_DIGITS and len(self.screen) == 7:
            self.pt_reads.append((self.screen[2], self.perf.roi_ocr_calls))
            return (OcrItem(f'{self.screen[2]:,}', .98, roi),)
        if roi == s.SKILL_PT_ROI:
            return (item('現有技能Pt', 300, 432), item(str(self.screen[2]), 550, 432), item('80', 550, 500))
        if roi == (20, 963, 160, 53): return (item(self.screen[5], 90, 979),)
        if roi == s.TP_LINE: return LINE
        if isinstance(self.screen, dict):
            if roi in self.screen: return self.screen[roi]
            y = 925 if roi == (210, 1025, 300, 100) else roi[1]
            return tuple(item(word, 350, y + 20) for word in self.screen[y])
        if isinstance(self.screen, list):
            tight = ((322, 892, 54, 30), (322, 970, 54, 30), (460, 1152, 115, 56))
            if roi in tight and only_rec: return tuple(i for i in self.screen if i.box == roi)
            return tuple(i for i in self.screen if roi[1] <= i.box[1] < roi[1]+roi[3] and i.box not in tight)
        if isinstance(self.screen, tuple) and self.screen[0] == s.TRAIN_AWAKEN:
            return (item('不進化' if roi[1] == 295 else '進化技能', 200, roi[1]+95),)
        if self.screen in (FINAL, FINAL + '！', FINAL + '!'):
            return (item(self.screen[4:], 500, 1170),) if roi[1] > 900 else (item('最後確認'),)
        if self.screen in (COMMON_HOME, s.TRAIN_MODE):
            words = {COMMON_HOME: ('', '培育', ''), s.TRAIN_MODE: ('選擇培育模式', '一般模式', '決定')}
            return (item(words[self.screen][{0: 0, 270: 1, 925: 2}[roi[1]]], 350, roi[1] + 20),)
        if self.screen in (s.TRAIN_EVO, s.TRAIN_AWAKEN):
            return (item('決定', 350, 1160),)
        return (item(str(self.screen)),)
    def ocr_roi_text(self, frame, roi):
        self.perf.roi_ocr_calls += 1
        if roi == (610, 976, 43, 31): return self.screen[4]
        if roi in (s.GOLD_COST, s.GOLD_BALANCE, s.SCENARIO_PAGE_ROI):
            return self.screen[999 if roi == s.SCENARIO_PAGE_ROI else roi]
        return self.screen[1] if roi == s.REMAINING else '12345'
    def tap(self, x, y, *, asserted_screen, allow_danger_band):
        if (x, y) == s.DECIDE: self.decide_ocr = self.perf.roi_ocr_calls
        self.clicks.append((x, y))
    def dump_failure_frames(self, reason, *, runtime_root): self.dumps.append(reason)

class TrainReplayCase(TestCase):
    def menu_clock(self, *, capture_time=0):
        clock = self.enterContext(patch('maaura.tasks.train.runner.monotonic', return_value=0))
        def advance(seconds):
            clock.return_value = round(clock.return_value + seconds + capture_time, 2)
        self.enterContext(patch('maaura.tasks.train.runner.sleep', side_effect=advance))
        self.enterContext(patch.multiple('maaura.tasks.train.scenarios', monotonic=clock, sleep=advance))
        return clock
    def play(self, *frames, tp=50, allow_unverified=False, **options):
        ledger = ResourceLedger(runtime_root=(root := Path(self.enterContext(TemporaryDirectory()))))
        if tp is not None:
            ledger.observe_tp(tp, now=now_local())
        self.engine, plugin = Replay(frames), TrainPlugin()
        ctx = TaskContext('train', plugin.validate_settings({'dry_run': self.dry_run} | options), self.engine, Navigator(self.engine), ledger, root,
                          allow_unverified=allow_unverified)
        return plugin.run(ctx)
class TestTrain(TrainReplayCase):
    dry_run = True
    def test_settings_schema(self):
        schema = (plugin := TrainPlugin()).settings_schema()
        self.assertCountEqual([f['key'] for f in schema], plugin.default_settings().keys())
        legacy = {k: v for k, v in plugin.default_settings().items() if not k.startswith(('hall_filter_', 'hall_retire_'))}
        choices = {'inherit_mode': ['keep', 'auto', 'auto_with_rental', 'clear'], 'support_deck': list(range(11)),
                   'auto_policy': ['keep', 'balance', 'stamina', 'sprint'],
                   'schedule_mode': ['auto_load', 'skip', *(f'slot_{n}' for n in range(1, 6))]}
        for key, values in choices.items():
            self.assertEqual(legacy.pop(key), values[0])
        self.assertEqual(plugin.validate_settings(legacy), plugin.default_settings())
        for key, value in [('auto_policy', 'bad'), ('inherit_mode', 'bad'), ('inherit_mode', 0), ('schedule_mode', 'slot_6'),
                           ('daily_limit', 21), ('tp_cost', 20), ('tp_cost', True), ('tp_cost', 15.0),
                           ('scenario', 'unknown'), ('unknown', 1), ('confirm_grace_s', 0.5), ('confirm_grace_s', 121),
                           *(('support_deck', v) for v in (True, -1, 11, 2.0, '2'))]:
            with self.assertRaisesRegex(ValueError, key):
                plugin.validate_settings({key: value})
        self.assertEqual(legacy.pop('scenario'), 'island_11')
        self.assertEqual(len(legacy), 7)
        self.assertEqual(plugin.validate_settings(legacy), plugin.default_settings())
        self.assertEqual((legacy['enabled'], legacy['dry_run'], legacy['tp_cost']), (False, False, 15))
        bounds = {'daily_limit': (1, 20), 'confirm_grace_s': (5, 120)}
        for f in (field for field in schema if not field['key'].startswith(('hall_filter_', 'hall_retire_'))):
            key = f['key']
            self.assertTrue(f['label'].strip())
            self.assertIn(f['type'], {'bool', 'int', 'select', 'str'})
            if key in bounds:
                self.assertEqual(f['type'], 'int')
                self.assertEqual((f['min'], f['max']), bounds[key])
            elif key in choices:
                self.assertEqual((f['type'], [o['value'] for o in f['options']]), ('select', choices[key]))
            elif key in ('scenario', 'tp_cost'):
                self.assertEqual(f['type'], 'select')
                self.assertEqual([o['value'] for o in f['options']],
                                 ['latest', *reversed(FIXED_IDS)] if key == 'scenario' else [15, 30])
            elif key == 'hall_limit_policy':
                self.assertEqual(f['type'], 'select')
                self.assertEqual(f['options'], [{'label': '停手待人工处理', 'value': 'stop'},
                                                {'label': '跳过本次育成', 'value': 'skip'},
                                                {'label': '自动退役非编组最低分（不排除收藏）', 'value': 'auto'}, {'label': '筛选退役·保护种马', 'value': 'filter'}])
            else:
                self.assertEqual(f['type'], 'bool')
    def test_scenario_catalog(self):
        plugin = TrainPlugin()
        self.assertIs(TrainPlugin.verified, True)
        self.assertEqual(plugin.tier, TaskTier.STANDARD)
        self.assertEqual(plugin.recovery_mode, RecoveryMode.SESSION_REENTER)
        self.assertEqual([spec.id for spec in SCENARIOS], FIXED_IDS)
        self.assertEqual([spec.index for spec in SCENARIOS], list(range(1, 12)))
        self.assertEqual(VALID_SCENARIO_IDS, {'latest', *FIXED_IDS})
        for sid in VALID_SCENARIO_IDS:
            self.assertEqual(plugin.validate_settings({'scenario': sid})['scenario'], sid)
        with self.assertRaisesRegex(ValueError, 'scenario'):
            matches_scenario(None, '', 'unknown')
        for spec in SCENARIOS:
            page = (spec.index, 12)
            self.assertTrue(matches_scenario(page, spec.label, spec.id))
            self.assertFalse(matches_scenario(None, spec.label, spec.id))
            self.assertFalse(matches_scenario((spec.index + 1, 12), spec.label, spec.id))
            for word in spec.keywords:
                hits = [s.id for s in SCENARIOS if matches_scenario((s.index, 12), word, s.id)]
                self.assertEqual(hits, [spec.id], word)
    def test_latest_carousel(self):
        for total in (11, 12, 13):
            self.assertTrue(matches_scenario((total, total), '', 'latest'))
        for start, arrows in [([1], [(26, 584)]), ([10, 11], [(694, 584)] * 2)]:
            frames = [{**URA, 680: [], 999: f'{n}/12'} for n in [*start, 12]]
            result = self.play(*frames, FINAL, scenario='latest')
            self.assertEqual((result.status, result.spent_tp), (Status.SKIPPED, 0))
            self.assertEqual(self.engine.clicks, arrows + [(360, 955)])
    def test_scenario_continue_local_confidence(self):
        box = (319, 1059, 76, 35)
        for score, clicks in ((.956, [(357, 1076)]), (.899, [])):
            with self.subTest(score=score):
                frame = {**ISLAND, (35, 925, 650, 320): (OcrItem('繼續', .88, box),),
                         (210, 1025, 300, 100): (OcrItem('繼續', score, box),)}
                result = self.play(frame, FINAL)
                self.assertEqual((result.status, self.engine.clicks), (Status.SKIPPED, clicks))
    def test_carousel_shortest_path(self):
        for page in (None, (0, 12), (0, 0), (13, 12)):
            self.assertFalse(matches_scenario(page, '', 'latest'))
            self.assertEqual(choose_carousel_direction(page, 'latest'), 'prev')
        for cur in range(1, 13):
            for target, sid in enumerate([*FIXED_IDS, 'latest'], 1):
                delta = target - cur
                expected = 'next' if 0 <= delta <= 6 or delta <= -6 else 'prev'
                self.assertEqual(choose_carousel_direction((cur, 12), sid), expected, (cur, sid))
    def test_tp_geometry(self):
        self.assertEqual(parse_tp_cost_line(LINE), (50, 35))
        for text, expected in (('86 71', (86, 71)), ('86▸71', (86, 71)), ('671', None), ('86 -71', None)):
            wide = OcrItem(text, .91, (346, 1091, 133, 30))
            self.assertEqual(parse_tp_cost_line((LINE[0], wide)), expected, text)
            self.assertIsNone(parse_tp_cost_line((LINE[0], wide, item('72', 430))))
        for bad in (item('34', 460), item('-35', 460), item('35', 511), item('35', 460, 1062)):
            self.assertIsNone(parse_tp_cost_line((LINE[0], LINE[2], bad)))
        self.assertIsNone(parse_tp_cost_line((*LINE, item('72', 430))))
    def test_rental(self):
        r = self.play('確認自動選擇 包含租借賽馬娘（消耗金幣）')
        self.assertEqual((r.status, self.engine.clicks), (Status.SKIPPED, [(210, 830)]))
    def test_limit(self):
        for policy, status in [('stop', Status.NEEDS_REVIEW), ('skip', Status.SKIPPED)]:
            self.assertEqual(self.play('殿堂賽馬娘上限340/340', hall_limit_policy=policy).status, status)
            self.assertFalse(self.engine.clicks)
    def hall_frames(self):
        cap = [item('殿堂賽馬娘上限340/340', 250, 500), item('前往', 507, 808)]
        title = item('殿堂賽馬娘一覽', 84, 18)
        normal = [title, item('轉籍', 428, 1069), item('特殊轉籍', 610, 1069), OcrItem('OFF', .99, (322, 970, 54, 30))]
        entry = normal + [item('登錄數340/340', 110, 978)]
        cards = [item(f'{33000+n:,}', x-10, y-10) for n, (x, y) in enumerate(
            (x, y) for y in (256, 411, 569, 725, 882) for x in (90, 224, 357, 488, 620))]
        common = [title, item('轉籍', 350, 1069), item('登錄數340/340', 110, 900), OcrItem('OFF', .99, (322, 892, 54, 30)),
                  item('持有SP', 110, 972), item('編組中', 214, 115), *cards]
        preview = '2,372,305 2,373,105(+800)'
        grid = common + [item('2,372,305-', 220, 972)]
        selected = common + [item('粉徽', 300, 122), item('亮绿'), item(preview, 220, 972)]
        confirm = [item('轉籍', 349, 55), item('持有SP', 90, 1051), item(preview, 220, 1051),
                   item('轉籍後的賽馬娘資料將遭到刪除', 130, 1105), item('取消', 191, 1170), item('OK', 506, 1170)]
        return [cap, entry, grid, selected, confirm, normal + [item('登錄數339/340', 110, 978)]]
    def test_hall_read_only_and_authorization(self):
        cap, entry, grid, *_ = self.hall_frames()
        live = dict(dry_run=False, allow_unverified=True)
        with patch.object(TrainPlugin, 'verified', False):
            for page, options in [(cap, {}), (cap, dict(enabled=True)), (cap, live), (entry, live),
                                  (cap, dict(enabled=True, dry_run=False))]:
                self.assertEqual(self.play(page, hall_limit_policy='auto', **options).status, Status.SKIPPED)
                self.assertFalse(self.engine.clicks)
        self.assertEqual(self.play(grid, hall_limit_policy='auto').payload['hall_target'], (33002, 357, 256))
        self.assertFalse(self.engine.clicks)
        with self.assertRaisesRegex(ValueError, 'hall_limit_policy'):
            TrainPlugin().validate_settings({'hall_limit_policy': 'ignore'})
    def test_hall_direct_entry_rejected(self):
        _, entry, *_, result = self.hall_frames()
        entry[0] = OcrItem(title := entry[0].text, .894, entry[0].box)
        for page, word, q in [(entry, title, .89), (entry, '殿堂', .992), (result, title, .992)]:
            with patch.object(Replay, 'title', OcrItem(word, q, entry[0].box), create=True):
                r = self.play(page, enabled=True, dry_run=False, allow_unverified=True, hall_limit_policy='auto')
                self.assertEqual(r.status, Status.NEEDS_REVIEW)
                self.assertFalse(self.engine.clicks)
    def test_hall_single_ok_and_poll(self):
        frames = self.hall_frames()
        frames.insert(-1, frames[1])
        title = frames[1][0]
        frames[1][0] = OcrItem(title.text, .894, title.box)
        for start in (0, 1):
            with patch.object(Replay, 'title', OcrItem(title.text, .992, title.box), create=True):
                result = self.play(*frames[start:], enabled=True, dry_run=False, allow_unverified=True, hall_limit_policy='auto')
            self.assertEqual(result.status, Status.SKIPPED)
            self.assertIn('340→339', result.reason)
            self.assertEqual(self.engine.clicks, [(517, 818), (438, 1079), (357, 186), (360, 1078), (516, 1180)][start:])
    def test_hall_gold_direct_grid(self):
        _, _, grid, selected, confirm, result = self.hall_frames()
        for page in (grid, selected):
            page[3:5] = [OcrItem('OFF', .99, (322, 892, 54, 30)), item('金幣', 110, 972)]
        confirm[1], confirm[-1] = item('金币', 90, 1051), OcrItem('OK', .56, (460, 1152, 115, 56))
        r = self.play(grid, selected, confirm, result, enabled=True, dry_run=False, allow_unverified=True, hall_limit_policy='auto')
        self.assertEqual((r.status, r.reason), (Status.SKIPPED, '转籍一张已核验 340→339，本次未育成'))
        self.assertEqual(self.engine.clicks, [(357, 186), (360, 1078), (516, 1180)])
    def test_hall_fail_closed(self):
        for stage, index in [(0, 1), (1, 2), (1, 3), (1, 4), (2, 6), (2, -1), (3, -3), (3, -2), (3, -1),
                             *((4, i) for i in range(6)), (5, -1), (3, None), (4, None)]:
            with self.subTest(stage=stage, index=index), patch('maaura.tasks.train.hall_retire.sleep'):
                frames = self.hall_frames()[:stage+1]
                if index is None:
                    frames[-1][4 if stage == 3 else 1] = item('金幣', 110, 972 if stage == 3 else 1051)
                else:
                    frames[-1].pop(index)
                with patch('maaura.tasks.train.hall_retire.monotonic', side_effect=[0, 1] * stage + [30]):
                    result = self.play(*frames, enabled=True, dry_run=False, allow_unverified=True, hall_limit_policy='auto')
                self.assertEqual(result.status, Status.NEEDS_REVIEW)
                self.assertEqual(len(self.engine.clicks), stage)
    def test_dry_run(self):
        page = [item('最後確認', 300, 50), item('自主訓練方針', 300, 400), item(FINAL[4:]),
                item('平衡', 150, 490), item('持久力', 350, 490), item('短距離', 550, 490)]
        for policy, x in zip(('balance', 'stamina', 'sprint'), (150, 350, 550)):
            result = self.play(page+[item('选中', 350 if x != 350 else 150)], page+[item('选中', x)], auto_policy=policy)
            self.assertEqual((result.payload['auto_policy_applied'], self.engine.clicks), (policy, [(x+10, 500)]))
        r = self.play(FINAL, enabled=True, dry_run=True)
        self.assertEqual((r.status, r.reason, r.spent_tp), (Status.SKIPPED, 'dry_run 拦截：到达扣 TP 确认前已停手', 0))
        self.assertEqual((r.payload['tp_after'], self.engine.clicks), (35, []))
    def test_regular_cost(self):
        result = self.play(FINAL, tp_cost=30, enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '不能核实扣费为 30 TP'))
        self.assertFalse(self.engine.clicks)
        with patch(__name__ + '.LINE', (LINE[0], item('20', 460), LINE[2])):
            result = self.play(FINAL, tp_cost=30)
        self.assertEqual((result.status, result.payload['tp_after']), (Status.SKIPPED, 20))
        self.assertFalse(self.engine.clicks)
    def test_island_opening(self):
        r = self.play(COMMON_HOME, s.TRAIN_MODE, s.TRAIN_MODE, URA, ISLAND, FINAL)
        self.assertEqual((r.status, r.payload['tp_after'], r.spent_tp), (Status.SKIPPED, 35, 0))
        self.assertEqual(self.engine.clicks, [(360, 300), (360, 300), (360, 955), (26, 584), (360, 955)])
    def test_resume_scenario(self):
        result = self.play(URA, ISLAND, {0: ['選擇培育賽馬娘'], 270: [], 925: ['繼續']}, FINAL)
        self.assertEqual((result.status, result.payload['tp_after']), (Status.SKIPPED, 35))
        self.assertEqual(self.engine.clicks, [(26, 584), (360, 955), (360, 955)])
    def test_home_retry_once(self):
        for frames, taps in ((4, 1), (5, 2), (9, 2)):
            self.menu_clock(capture_time=1.85)
            r = self.play(*([COMMON_HOME] * frames), ISLAND, FINAL)
            self.assertEqual((r.status, self.engine.clicks), (Status.SKIPPED, [(360, 300)] * taps + [(360, 955)]))
    def test_right_turn_refreshes_deadline(self):
        self.menu_clock(capture_time=10.85)
        result = self.play(COMMON_HOME, {**URA, 999: '10/11'}, ISLAND, FINAL)
        self.assertEqual((result.status, result.payload['tp_after']), (Status.SKIPPED, 35))
        self.assertEqual(self.engine.clicks, [(360, 300), (694, 584), (360, 955)])
    def test_unknown_scenario_limit(self):
        result = self.play(COMMON_HOME, *([{**ISLAND, 999: '?'}] * 13))
        self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '未找到目标剧本'))
        self.assertEqual(self.engine.clicks, [(360, 300)] + [(26, 584)] * 12)
    def test_ura_requires_page_and_info(self):
        result = self.play(COMMON_HOME, {**URA, 999: '11/11'}, {**ISLAND, 999: '1/11'}, URA, FINAL, scenario='ura_1')
        self.assertEqual(result.status, Status.SKIPPED)
        # 从末页回到第一页向右只需一步；页码相同但文案冲突时仍不能点继续。
        self.assertEqual(self.engine.clicks, [(360, 300), (694, 584), (694, 584), (360, 955)])
    def test_scenario_waits_for_continue(self):
        result = self.play(COMMON_HOME, {**ISLAND, 925: ['劇本一覽']}, ISLAND, FINAL)
        self.assertEqual((result.status, self.engine.clicks), (Status.SKIPPED, [(360, 300), (360, 955)]))
    def test_character_inherit_continue_fade_and_ambiguity(self):
        def page(title, *buttons):
            return {0: [title], 270: [], 925: ['繼續'], (210, 1025, 300, 100): buttons}

        early = OcrItem('繼續', .82, (300, 1050, 20, 20))
        ready = OcrItem('繼續', .95, (350, 1060, 20, 20))
        other = OcrItem('繼續', .90, (400, 1060, 20, 20))
        frames, clicks = [COMMON_HOME, ISLAND], [(360, 300), (360, 955)]
        for title in ('選擇培育賽馬娘', '選擇繼承賽馬娘'):
            with self.subTest(title=title):
                result = self.play(*frames, page(title, ready, other))
                self.assertEqual((result.status, result.reason), (Status.NEEDS_REVIEW, '繼續 按钮不唯一'))
                self.assertEqual(self.engine.clicks, clicks)
            frames.extend((page(title, early), page(title, ready)))
            clicks.append((360, 1070))
        result = self.play(*frames, FINAL)
        self.assertEqual((result.status, result.spent_tp), (Status.SKIPPED, 0))
        self.assertEqual(self.engine.clicks, clicks)
    def test_disabled_support_start(self):
        self.menu_clock(capture_time=.95)
        deck = [item('編組支援', 20, 160), item('開始培育！', 350, 1060), item('灰钮')]
        r = self.play(ISLAND, *({0: ['選擇' + name + '賽馬娘'], 270: [], 925: ['繼續']} for name in ('培育', '繼承')), *([deck] * 22))
        self.assertEqual((r.status, r.reason), (Status.RECOVERABLE, '开局非消费导航未收敛，交调度器排后重入'))
        self.assertEqual(self.engine.clicks, [(360, 955)] * 3)
    def test_opening_options(self):
        self.menu_clock(capture_time=.95)
        inherit = [item('選擇繼承賽馬娘', 20, 160), item('自動選擇', 576, 945), item('重置', 122, 945), item('繼續', 350, 1060)]
        start = (ISLAND, {0: ['選擇培育賽馬娘'], 270: [], 925: ['繼續']}, inherit)
        dialog = [item('確認自動選擇', 270, 390), item('並自動選擇繼承賽馬娘嗎？租借', 210, 570), item('取消', 190, 820)]
        on, off = [*dialog, item('勾')], [*dialog, item('灰')]
        deck = [item('編組支援', 20, 160), item('開始培育！', 350, 1060)]
        general = [item('最後確認', 300, 50), item('自主訓練培育', 518, 205), item('開始培育！')]
        prompt = [item('確認載入我的賽程表', 220, 390), item('我的賽程表1', 110, 485), item('要載入這份我的賽程表嗎', 220, 715),
                  item('取消', 191, 823), item('決定', 507, 823)]
        fee = {0: ['最後確認'], 270: [], 925: ['消耗金幣', FINAL[4:]], s.GOLD_COST: '1,000', s.GOLD_BALANCE: '1,001'}
        for mode, frames, schedule, point, final in [('auto', (on, on, off, off), 'skip', s.PROMPT_CANCEL, FINAL),
                ('auto_with_rental', (off, on, on), 'slot_1', s.PROMPT_OK, fee), ('clear', (), 'skip', s.PROMPT_CANCEL, FINAL)]:
            r = self.play(*start, *frames, inherit, [*deck, item('页1')], [*deck, item('页11')], [*deck, item('页10')],
                          general, prompt, final, inherit_mode=mode, support_deck=10, schedule_mode=schedule)
            self.assertEqual((r.status, r.spent_tp, r.payload['inherit_applied'], r.payload['support_deck_selected'],
                              r.payload['schedule_applied']), (Status.SKIPPED, 0, mode, 10, schedule))
            self.assertEqual(self.engine.clicks[2:], [*([s.AUTO_SELECT, s.RENTAL_TOGGLE, s.PROMPT_OK] if frames else [s.RESET]),
                                                      (360, 1070), (28, 571), (28, 571), (360, 1070), s.AUTO_TAB, point])
        for mode, state, balance, reason in [('auto', off, '1,001', '未授权租借却出现消耗金币行'),
                ('auto_with_rental', on, '999', '继承金币余额不足或不能核实')]:
            r = self.play(*start, state, inherit, {**fee, s.GOLD_BALANCE: balance}, inherit_mode=mode)
            self.assertEqual((r.status, r.reason), (Status.NEEDS_REVIEW, reason))
        r = self.play(*start, off, inherit, FINAL, (s.TRAIN_PANEL, '0:30:00'), inherit_mode='auto', enabled=True, dry_run=False)
        self.assertEqual((r.status, r.spent_tp, self.engine.clicks[-1]), (Status.WAITING, 15, (510, 1180)))
        self.assertEqual(self.play(*start, *([on] * 7), inherit_mode='auto').status, Status.NEEDS_REVIEW)
        self.assertEqual(self.engine.clicks[3:], [s.RENTAL_TOGGLE, s.RENTAL_TOGGLE, s.PROMPT_CANCEL])
        close = item('關閉', 349, 1170)
        auto = [item('最後確認', 300, 50), item('參賽行程表', 50, 600), item('編輯', 616, 603), item('開始自主訓練培育')]
        editor = [item('參賽行程表', 350, 55), item('我的賽程表', 615, 1076), close]
        cards = [item('我的賽程表', 350, 55), item('我的賽程表3', 50, 405), item('保存到這裡', 590, 460), item('載入', 590, 530), close]
        loaded = [item('已載入我的賽程表', 200, 400), item('關閉', 349, 823)]
        r = self.play(*start, deck, prompt, auto, editor, cards, [*cards, item('可载入')], loaded, cards, editor, FINAL, schedule_mode='slot_3')
        self.assertEqual((r.status, r.payload['schedule_applied'], len(self.engine.swipes)), (Status.SKIPPED, 'slot_3', 1))
        self.assertEqual(self.engine.clicks[-7:], [s.PROMPT_CANCEL, s.SCHEDULE_EDIT, s.MY_SCHEDULE, (600, 540), s.CLOSE, s.SCHEDULE_CLOSE, s.SCHEDULE_CLOSE])
        self.assertEqual(self.play(auto, editor, *([cards]*4), schedule_mode='slot_3').status, Status.NEEDS_REVIEW)
        self.assertEqual((len(self.engine.swipes), self.engine.clicks), (3, [s.SCHEDULE_EDIT, s.MY_SCHEDULE, s.SCHEDULE_CLOSE]))
    def test_direct_ura_and_schedule_fade(self):
        character = {0: ['選擇培育賽馬娘'], 270: [], 925: ['繼續']}
        inherit = {0: ['選擇繼承賽馬娘'], 270: [], 925: ['繼續']}
        support = {0: ['編組支援'], 270: [], 925: [], 1000: ['開始培育！']}
        schedule = {0: [], 270: ['確認載入我的賽程表', '要載入這份我的賽程表嗎？'], 925: [], 770: ['決定']}
        done = {0: [], 270: ['競賽預約完畢', '已載入我的賽程表'], 925: [], 770: ['關閉']}
        fading = {**done, 0: ['最後確認'], 925: ['開始自主訓練培育']}
        result = self.play(COMMON_HOME, URA, character, inherit, support, schedule, done, fading, FINAL, scenario='ura_1')
        self.assertEqual((result.status, result.spent_tp, self.engine.perf.captures), (Status.SKIPPED, 0, 9))
        self.assertEqual(self.engine.clicks, [(360, 300)] + [(360, 955)] * 3 + [(360, 1030)] + [(360, 800)] * 2)
    def test_delayed_schedule_before_confirm(self):
        self.menu_clock()
        character = {0: ['選擇培育賽馬娘'], 270: [], 925: ['繼續']}
        inherit = {0: ['選擇繼承賽馬娘'], 270: [], 925: ['繼續']}
        support = {0: ['編組支援'], 270: [], 925: [], 1000: ['開始培育！']}
        schedule = {0: ['最後確認'], 925: ['開始自主訓練培育！'],
                    270: ['確認載入我的賽程表', '要載入這份我的賽程表嗎？'],
                    (400, 770, 220, 110): [item('決定', 500, 820)]}
        loaded = {**schedule, 270: ['參加競賽設定完成', '已載入我的賽程表'], 770: ['關閉']}
        result = self.play(ISLAND, character, inherit, support, FINAL, schedule, loaded, FINAL,
                           (s.TRAIN_PANEL, '0:30:00'), enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((result.status, result.spent_tp), (Status.WAITING, 15))
        self.assertEqual(self.engine.clicks, [(360, 955)] * 3 + [(360, 1030), (510, 830), (360, 800), (510, 1180)])
    def test_schedule_2305_overlay_and_fade(self):
        title = '參加競賽設定完成'
        overlay = {0: ['最後確認'], 270: [title], 925: ['開始自主訓練培育！'], 770: ['關閉']}
        loaded = {**overlay, 270: [title, '已載入我的賽程表']}
        result = self.play(COMMON_HOME, loaded, overlay, FINAL)
        self.assertEqual((result.status, result.spent_tp, self.engine.perf.captures), (Status.SKIPPED, 0, 4))
        self.assertEqual(self.engine.clicks, [(360, 300), (360, 800)])
        self.assertFalse(result.payload['confirm_clicked'])
    def test_schedule_2305_missing_body(self):
        overlay = {0: ['最後確認'], 270: ['參加競賽設定完成'], 925: ['開始自主訓練培育！'], 770: ['關閉']}
        result = self.play(COMMON_HOME, overlay, COMMON_REFILL_PANEL, enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((result.status, result.spent_tp), (Status.BLOCKED_REDLINE, 0))
        self.assertEqual(self.engine.clicks, [(360, 300)])
        self.assertFalse(result.payload['confirm_clicked'])
    def test_missing_tp_and_unverified(self):
        self.assertIsInstance(TrainPlugin(), TaskPlugin)
        self.assertIs(TrainPlugin.verified, True)
        for tp in (None, 14):
            r = self.play(FINAL, tp=tp, enabled=True, dry_run=False)
            self.assertEqual(r.status, Status.SKIPPED)
            self.assertFalse(self.engine.clicks)
            self.assertIsNotNone(r.next_run)
        with patch.object(TrainPlugin, 'verified', False):
            r = self.play(FINAL, tp=50, enabled=True, dry_run=False)
            self.assertEqual(r.status, Status.SKIPPED)
            self.assertFalse(self.engine.clicks)
    def test_confirm_once(self):
        with patch('maaura.tasks.train.runner.TrainPlugin', wraps=TrainPlugin, verified=True):
            r = self.play(FINAL, FINAL, FINAL, (s.TRAIN_PANEL, '0:30:00'), enabled=True, dry_run=False)
            self.assertEqual((r.status, r.spent_tp), (Status.WAITING, 15))
            self.assertEqual(self.engine.clicks, [(510, 1180)])
            r = self.play(*([FINAL] * 12), enabled=True, dry_run=False, confirm_grace_s=1)
            self.assertEqual(r.status, Status.NEEDS_REVIEW)
            self.assertEqual(r.reason, '确认后未核实进入自主训练（严禁重试扣 TP）')
            self.assertEqual(self.engine.clicks, [(510, 1180)])
    def test_menu_button_after_three_seconds(self):
        clock = self.menu_clock(capture_time=.6)
        r = self.play(FINAL, RUNNING, MENU[:1], MENU[:1], MENU[:1], MENU, COMMON_HOME,
                      enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual(clock.return_value, 3.2)
        self.assertEqual((r.status, r.payload['backgrounded']), (Status.WAITING, True))
        self.assertEqual(self.engine.clicks, [(510, 1180), (638, 1225), (228, 557)])
        self.assertEqual(self.engine.screen, COMMON_HOME)
    def test_menu_fade_in(self):
        self.menu_clock()
        r = self.play(FINAL, RUNNING, RUNNING, MENU[:1], MENU, COMMON_HOME,
                      enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((r.status, r.spent_tp, r.payload['backgrounded']), (Status.WAITING, 15, True))
        self.assertEqual(self.engine.clicks, [(510, 1180), (638, 1225), (228, 557)])
    def test_menu_rejects_right_home_and_remembers_title(self):
        self.menu_clock(capture_time=.3)
        fake = [MENU[0], OcrItem('前往主頁面', .99, (450, 541, 146, 32))]
        r = self.play(FINAL, RUNNING, fake, *([RUNNING] * 9),
                      enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((r.status, r.spent_tp, r.payload['backgrounded']), (Status.WAITING, 15, False))
        self.assertEqual(self.engine.clicks, [(510, 1180), (638, 1225)])
    def test_manual_background(self):
        self.menu_clock(capture_time=.3)
        now = now_local()
        for mark, points in [('！', [(638, 1225)]), ('!', [(638, 1225), (638, 1218)])]:
            with patch('maaura.tasks.train.runner.now_local', return_value=now):
                missed = [RUNNING] * (10 * (len(points) - 1))
                r = self.play(FINAL + mark, FINAL, 'Connecting', RUNNING, *missed, MENU, COMMON_HOME,
                              enabled=True, dry_run=False, allow_unverified=True)
            self.assertEqual((r.status, r.spent_tp, r.next_run), (Status.WAITING, 15, now + timedelta(minutes=50)))
            self.assertEqual(r.payload, dict(confirm_clicked=True, backgrounded=True, tp_before=50, tp_after=35))
            self.assertEqual(self.engine.clicks, [(510, 1180), *points, (228, 557)])
    def test_ura_running_footer(self):
        running = {0: ['自主訓練培育'], 320: [], 925: ['剩餘時間', '自主訓練中.', '還有0:49:35']}
        now = now_local()
        with patch('maaura.tasks.train.runner.now_local', return_value=now):
            r = self.play(FINAL, {**running, 925: ['剩餘時間']}, running, MENU, COMMON_HOME,
                          enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((r.status, r.spent_tp, r.next_run), (Status.WAITING, 15, now + timedelta(seconds=2990)))
        self.assertTrue(r.payload['backgrounded'])
        self.assertEqual(self.engine.clicks, [(510, 1180), (638, 1225), (228, 557)])
    def test_manual_gates(self):
        for enabled, dry in [(False, False), (True, True)]:
            r = self.play(FINAL, enabled=enabled, dry_run=dry, allow_unverified=True)
            self.assertEqual((r.status, r.spent_tp, self.engine.clicks), (Status.SKIPPED, 0, []))
    def test_menu_failure_keeps_spend(self):
        self.menu_clock(capture_time=.3)
        now = now_local()
        with patch('maaura.tasks.train.runner.now_local', return_value=now):
            missed = [RUNNING] * (10 * len(s.MENU_ICON_POINTS))
            r = self.play(FINAL, {**RUNNING, 320: ['剩餘時間 0：02：03']}, *missed,
                          enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((r.status, r.spent_tp, r.next_run), (Status.WAITING, 15, now + timedelta(seconds=138)))
        self.assertFalse(r.payload['backgrounded'])
        self.assertEqual(self.engine.clicks, [(510, 1180), *s.MENU_ICON_POINTS])
    def test_static_transition(self):
        with patch('maaura.tasks.train.runner.sleep'):
            r = self.play(*([COMMON_HOME] * 5), FINAL)
        self.assertEqual((r.perf.captures, r.perf.roi_ocr_calls), (6, 7))
        self.assertEqual(self.engine.clicks, [(360, 300)])
    def test_running_redline_and_fading_confirm(self):
        fading = {**RUNNING, 925: ['開始自主訓練培育！']}
        r = self.play(FINAL, fading, RUNNING, COMMON_REFILL_PANEL, enabled=True, dry_run=False, allow_unverified=True)
        self.assertEqual((r.status, r.spent_tp), (Status.BLOCKED_REDLINE, 15))
        self.assertEqual(self.engine.clicks, [(510, 1180), (638, 1225)])
    def test_wait(self):
        now = now_local()
        with patch('maaura.tasks.train.runner.now_local', return_value=now):
            r = self.play((s.TRAIN_PANEL, '剩餘時間 0：02：03'), tp=None)
        self.assertEqual((r.status, r.next_run), (Status.WAITING, now + timedelta(seconds=138)))
        self.assertFalse(self.engine.clicks)
class TestSettlement(TrainReplayCase):
    dry_run = False
    def replay_cart(self, pt, pages):
        self.menu_clock()
        self.enterContext(patch('maaura.tasks.train.skill_buy.sleep'))
        frames, clicks = [], []
        for page, prices in enumerate(pages):
            rows = [580 + i * 80 for i in range(len(prices))]
            def screen(): return (s.SKILL_PAGE, 20 * page, pt, tuple(rows), '降序', '', '紧框')
            frames.extend([screen()] * 2)
            for cost in prices:
                clicks.append((652, rows.pop(0)))
                pt -= cost
                frames.append(screen())
        r = self.play(s.TRAIN_END, *frames, PURCHASE, '關閉', frames[-1], s.TRAIN_END, '結束', s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual((r.status, r.payload['remaining_skill_pt']), (Status.SUCCESS, 40))
        self.assertEqual([p for p in self.engine.clicks if p[0] == 652], clicks)
        self.assertEqual(self.engine.clicks.count(s.DECIDE), 1)
    def test_skill_high_pt_batch_cuts_ocr_over_70_percent(self):
        self.replay_cart(4000, [[132] * 5] * 6)
        calls = self.engine.decide_ocr - self.engine.pt_reads[0][1] + 1
        self.assertLessEqual(calls, 30 * .30)
        self.assertEqual([pt for pt, _ in self.engine.pt_reads], [4000, 3340, 2680, 2020, 1360, 700, 40, 40])
    def test_skill_low_pt_switches_to_each_pick(self):
        self.replay_cart(400, [[120], [120, 120]])
        self.assertEqual([pt for pt, _ in self.engine.pt_reads], [400, 280, 160, 40, 40])
    def test_settlement(self):
        p = (s.SKILL_PAGE, 20, 600, (615,), '升序', '省略說明OFF')
        reward = [item('新增粉絲', 200, 400), item('+12,345', 450, 400), item('玩家經驗值＋1,234', 200, 600)]
        low = (s.SKILL_PAGE, 40, 50, (615,), '', '')
        r = self.play((s.TRAIN_PANEL, '0:00:00'), s.TRAIN_HISTORY, (s.TRAIN_END,), s.TRAIN_END, p, p, p, p, low,
                      PURCHASE, '關閉', low, '尚未獲得技能並將返回首頁', s.TRAIN_END, '結束',
                      (s.TRAIN_EVO, 300, 600), (s.TRAIN_EVO, 600), s.TRAIN_EVO, [item('確認', 517, 773)],
                      (s.TRAIN_AWAKEN, 400, 700), (s.TRAIN_AWAKEN, 400), (s.TRAIN_AWAKEN, 400),
                      (s.TRAIN_AWAKEN, 500), s.TRAIN_AWAKEN, (s.TRAIN_EVO, 600), s.TRAIN_EVO,
                      (COMMON_HOME, s.TRAIN_RANK), reward, COMMON_HOME)
        self.assertEqual((r.status, r.payload['score'], r.perf.fullscreen_ocr_calls), (Status.SUCCESS, 12345, 0))
        self.assertEqual(r.payload, dict(score=12345, fans=12345, exp=1234, remaining_skill_pt=50))
        self.assertEqual(self.engine.swipes[0], ((360, 580, 360, 920, 400), s.SKILL_PAGE.screen_id))
        self.assertEqual(self.engine.clicks, [(517, 832), (360, 1178), (207, 1063),
                         (644, 996), (100, 989), (652, 615), (378, 1078), (516, 1180), (359, 833), (80, 1169),
                         (517, 833), (510, 1100), (527, 783), (70, 300), (70, 600), (520, 1175), (527, 783),
                         (70, 700), (520, 1175), (70, 500), (520, 1175), (70, 600), (520, 1175), (362, 1175)])
        self.assertEqual(self.engine.swipes[-1], ((360, 900, 360, 620, 350), s.TRAIN_AWAKEN.screen_id))
    def test_skill_entry_retry_after_animation(self):
        self.menu_clock()
        plus, low = (s.SKILL_PAGE, 20, 60, (615,), '降序', ''), (s.SKILL_PAGE, 40, 50, (815,), '', '')
        self.enterContext(patch('maaura.tasks.train.skill_buy.sleep'))
        r = self.play(*([s.TRAIN_END] * 19), plus, plus, low, PURCHASE, '關閉', low, s.TRAIN_END, '結束', s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual((r.status, r.spent_tp, r.payload['remaining_skill_pt']), (Status.SUCCESS, 0, 50))
        self.assertEqual(self.engine.clicks, [(207, 1063), (207, 1063), (652, 615), s.DECIDE, s.OK,
                                              s.CLOSE, s.BACK, (510, 1100), (527, 783), (362, 1175)])
    def test_scroll_warning_direct_return(self):
        p = s.SKILL_PAGE
        first, low = (p, 0, 600, (715,), '降序', ''), (p, 130, 50, (915,), '', '')
        empty = [(p, shade, 500, (), '', '') for shade in range(20, 120, 20) for _ in range(2)]
        plus = (p, 120, 500, (615, 815), '', '')
        with patch('maaura.tasks.train.skill_buy.sleep'):
            r = self.play(s.TRAIN_END, first, first, first, *empty, plus, plus, plus, low,
                          [*PURCHASE[:2], item('確定獲得', 510, 1170)], '不會發動', '獲得完畢關閉', low, s.TRAIN_END, '結束', s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual((r.status, r.payload['remaining_skill_pt']), (Status.SUCCESS, 50))
        self.assertEqual(self.engine.swipes, [((360, 580, 360, 920, 400), p.screen_id)] +
                         [((360, 900, 360, 620, 750), p.screen_id)] * 6)
        self.assertEqual(self.engine.clicks, [(207, 1063), (652, 715), (652, 615), (652, 815), s.DECIDE, s.OK, s.OK,
                                              s.CLOSE, s.BACK, (510, 1100), (527, 783), (362, 1175)])
    def test_skill_two_pass_limit(self):
        plus, end = (s.SKILL_PAGE, 0, 80, (615,), '', ''), (s.SKILL_PAGE, 0, 80, (), '', '')
        batch = [plus, end, end, end]
        with patch('maaura.tasks.train.skill_buy.sleep'):
            r = self.play(s.TRAIN_END, plus, *batch, *batch, PURCHASE, '關閉', end, s.TRAIN_END, '結束', s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual((r.status, r.payload['remaining_skill_pt']), (Status.SUCCESS, 80))
        self.assertEqual([args[-1] for args, _ in self.engine.swipes], [400, 750, 750] * 2)
        self.assertNotIn((496, 996), self.engine.clicks)
        self.assertNotIn(s.DESC, self.engine.clicks)
        self.assertEqual([self.engine.clicks.count(p) for p in ((652, 615), s.DECIDE, s.OK)], [2, 1, 1])
    def test_skill_unknown_pt_page_limit(self):
        pages = [(s.SKILL_PAGE, i * 8, '?', (), '', '') for i in range(25) for _ in range(2)]
        reward = [item('累計粉絲數', 120, 400), item('99,999人（＋3,456人）', 200, 470), item('EXP+789', 200, 600)]
        with patch('maaura.tasks.train.skill_buy.sleep'):
            r = self.play(s.TRAIN_END, *pages, s.TRAIN_END, '結束', s.TRAIN_RANK, reward, COMMON_HOME)
        self.assertEqual(r.payload, dict(score=12345, fans=3456, exp=789, remaining_skill_pt=None))
        self.assertEqual([args[-1] for args, _ in self.engine.swipes], [400] + [750] * 24)
        self.assertEqual(r.perf.fullscreen_ocr_calls, 0)
    def test_island_evolution_and_long_rewards(self):
        dialog = [item('確認技能進化', 267, 51), item('確定要讓技能照此進化嗎？', 217, 1060),
                  item('決定', 478, 1162)]
        tap = item('TAP', 315, 1182)
        animation = [item('技能進化！', 45, 837), tap]
        reward = [item('獲得報酬', 176, 12), item('累計粉絲數', 45, 427),
                  item('186,639,572人(+488,932人)', 45, 485), item('繼續', 350, 1160)]
        with patch('maaura.tasks.train.skill_buy.sleep'), patch('maaura.tasks.train.runner.sleep'):
            r = self.play(s.TRAIN_END, '結束', dialog, dialog, [tap], animation, animation, *([[]] * 13), s.TRAIN_RANK,
                          *([[]] * 15), reward, *([[]] * 13), COMMON_HOME, buy_skills=False)
        self.assertEqual((r.status, r.payload['fans'], r.payload['exp']), (Status.SUCCESS, 488932, None))
        self.assertEqual(self.engine.clicks, [(510, 1100), (527, 783), (488, 1172), (360, 640),
                                             (362, 1175), (360, 1170)])
    def test_end_detail_afterimage_does_not_skip_awakening(self):
        stale = [item('培育結束確認', 20, 12), item('詳情', 580, 90)]
        awaken = (s.TRAIN_AWAKEN, 400, 610)
        animation = [item('技能進化！', 45, 837), item('TAP', 315, 1182)]
        with patch('maaura.tasks.train.skill_buy.sleep'), patch('maaura.tasks.train.runner.sleep'):
            r = self.play(s.TRAIN_END, '結束', stale, awaken, awaken, animation,
                          s.TRAIN_RANK, COMMON_HOME, buy_skills=False)
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(510, 1100), (527, 783), (70, 610), (520, 1175),
                                             (360, 640), (362, 1175)])
    def test_resume_awakening_without_tp(self):
        awaken = (s.TRAIN_AWAKEN, 400, 610)
        evo = (s.TRAIN_EVO, 550)
        with patch('maaura.tasks.train.skill_buy.sleep'), patch('maaura.tasks.train.runner.sleep'):
            r = self.play(awaken, awaken, awaken, evo, evo, s.TRAIN_RANK, COMMON_HOME, tp=0, dry_run=False)
        self.assertEqual((r.status, r.spent_tp, r.perf.fullscreen_ocr_calls), (Status.SUCCESS, 0, 0))
        self.assertEqual(self.engine.clicks, [(70, 610), (520, 1175), (70, 550), (520, 1175), (362, 1175)])
    def test_evolution_idle_budget_after_choices(self):
        awaken, evo = (s.TRAIN_AWAKEN, 400, 610), (s.TRAIN_EVO, 550)
        dialog = [item('確認技能進化', 267, 51), item('確定要讓技能照此進化嗎？', 217, 1060), item('決定', 478, 1162)]
        animation = [item('技能進化！', 45, 837), item('TAP', 315, 1182)]
        with patch('maaura.tasks.train.skill_buy.sleep'), patch('maaura.tasks.train.runner.sleep'):
            r = self.play(awaken, awaken, awaken, evo, evo, dialog, *([[]] * 14), animation, s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(70, 610), (520, 1175), (70, 550), (520, 1175),
                                             (488, 1172), (360, 640), (362, 1175)])
    def test_resume_two_evolutions_with_local_tap_only(self):
        title = (item('技能進化！', 45, 837),)
        animation = {0: [], (45, 270, 630, 650): title, (45, 300, 630, 665): title,
                     (25, 965, 670, 290): (), (260, 1140, 200, 90): (OcrItem('TAP', .989, (318, 1182, 88, 33)),)}
        dark = {**animation, (260, 1140, 200, 90): ()}
        with patch('maaura.tasks.train.skill_buy.sleep'), patch('maaura.tasks.train.runner.sleep'):
            r = self.play(dark, animation, animation, [], animation, s.TRAIN_RANK, COMMON_HOME, tp=0)
        self.assertEqual((r.status, r.spent_tp, r.perf.fullscreen_ocr_calls), (Status.SUCCESS, 0, 0))
        self.assertEqual(self.engine.clicks, [(360, 640), (360, 640), (362, 1175)])
    def test_resume_evolution_rechecks_dim_button_once(self):
        dialog = [item('確認技能進化', 267, 51), item('確定要讓技能照此進化嗎？', 217, 1060),
                  OcrItem('決定', .687056, (478, 1162, 78, 38))]
        with patch('maaura.tasks.train.skill_buy.sleep'), patch('maaura.tasks.train.runner.sleep'):
            r = self.play(dialog, dialog, dialog, s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual((r.status, r.spent_tp), (Status.SUCCESS, 0))
        self.assertEqual(self.engine.clicks, [(518, 1182), (362, 1175)])
    def test_panel_resume_grade_and_factor(self):
        grade = [item('培育等級', 169, 7), item('評價分數', 196, 621), item('36,246', 346, 618),
                 item('繼續', 350, 1168)]
        factor = [item('因子獲得', 180, 10), item('再次獲得因子', 118, 1145), item('確定因子', 452, 1160)]
        confirm = [item('確認獲得因子', 262, 50), item('確定要獲得此因子嗎？', 242, 1050),
                   item('確定後將無法再次獲得因子', 236, 1095), item('確定', 478, 1160)]
        r = self.play((s.TRAIN_PANEL, '0:00:00'), grade, factor, confirm, COMMON_HOME)
        self.assertEqual((r.status, r.spent_tp, r.payload['score']), (Status.SUCCESS, 0, 36246))
        self.assertEqual(self.engine.clicks, [(517, 832), (360, 1178), (512, 1178), (488, 1170)])
    def test_grade_without_evolution(self):
        grade = [item('培育等級', 169, 7), item('評價分數', 196, 621), item('10,527', 346, 618),
                 item('繼續', 350, 1168)]
        r = self.play(s.TRAIN_END, '結束', grade, s.TRAIN_RANK, COMMON_HOME, buy_skills=False)
        self.assertEqual((r.status, r.payload['score'], r.spent_tp), (Status.SUCCESS, 10527, 0))
        self.assertEqual(self.engine.clicks, [(510, 1100), (527, 783), (360, 1178), (362, 1175)])
        r = self.play(grade, s.TRAIN_RANK, COMMON_HOME)
        self.assertEqual((r.status, r.payload['score'], r.spent_tp), (Status.SUCCESS, 10527, 0))
        self.assertEqual(self.engine.clicks, [(360, 1178), (362, 1175)])
    def test_factor_and_reward(self):
        factor = [item('因子獲得', 200, 80), item('再次獲得', 160, 1168), item('確定', 502, 1168)]
        confirm = [item('確定要獲得此因子', 120, 550), item('確認', 517, 773)]
        details = [item('詳情', 120, 80), item('下一步', 350, 1168)]
        reward = [item('報酬', 120, 80), item('獲得 寶石×50', 120, 560), item('繼續', 350, 1168)]
        end = [item('前往主頁面', 170, 1168), item('再次培育', 510, 1168)]
        r = self.play(s.TRAIN_RANK, factor, confirm, details, reward, end, COMMON_HOME)
        self.assertEqual((r.status, r.spent_tp, r.perf.fullscreen_ocr_calls), (Status.SUCCESS, 0, 0))
        self.assertIs(TrainPlugin.verified, True)
        self.assertEqual(self.engine.clicks, [(362, 1175), (512, 1178), (527, 783), (360, 1178),
                                              (360, 1178), (180, 1178)])
        for danger in (COMMON_REFILL_PANEL, [*reward, item('消耗', 300, 600)]):
            self.assertEqual(self.play(s.TRAIN_RANK, danger).status, Status.BLOCKED_REDLINE)
            self.assertEqual(self.engine.clicks, [(362, 1175)])
        reroll = [*factor, item('確定要再次獲得此因子？消耗TP', 90, 500)]
        self.assertEqual(self.play(s.TRAIN_RANK, reroll).status, Status.NEEDS_REVIEW)
        self.assertEqual(self.engine.clicks, [(362, 1175)])
    def test_island_factor_fee_only_on_left(self):
        f = [item('因子獲得', 180, 10), item('再次獲得因子', 118, 1145),
             item('TP 消耗30', 145, 1183), item('確定因子', 452, 1160)]
        self.assertEqual(self.play(s.TRAIN_RANK, f, COMMON_HOME).status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(362, 1175), (512, 1178)])
        self.assertEqual(self.play(s.TRAIN_RANK, [*f, item('消耗TP', 420, 790)]).status, Status.NEEDS_REVIEW)
        self.assertEqual(self.engine.clicks, [(362, 1175)])
        event = [f[0], f[1], OcrItem('TP 消耗0', .910424, (154, 1185, 103, 21)), f[3]]
        self.assertEqual(self.play(event, COMMON_HOME).status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(512, 1178)])
        self.assertEqual(self.play([*event, item('TP 消耗0', 454, 1185)]).status, Status.NEEDS_REVIEW)
        self.assertEqual(self.engine.clicks, [])

    factor_body = [item('確認獲得因子', 262, 50), item('確定要獲得此因子嗎？', 242, 1050), item('確定後將無法再次獲得因子', 236, 1095)]
    def test_island_factor_full_height_confirmation(self):
        self.menu_clock()
        dialog = [*self.factor_body, item('確定', 478, 1160)]
        stale = [item('再次獲得因子', 118, 1145), item('TP 消耗30', 145, 1183), item('確定因子', 452, 1160)]
        self.assertEqual(self.play(s.TRAIN_RANK, dialog, dialog, stale, stale[1:2], COMMON_HOME).status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(362, 1175), (488, 1170)])
        r = self.play(s.TRAIN_RANK, dialog, *([[item('因子獲得', 180, 10), *stale]] * 17))
        self.assertEqual((r.status, r.reason), (Status.NEEDS_REVIEW, '疑似再次获得因子，停止结算'))
        self.assertEqual(self.engine.clicks, [(362, 1175), (488, 1170)])
    def test_factor_warning_ocr_omission(self):
        for warning in ('確定後将無法再次得因子', '确定后将无法再次获得因子'):
            live = [*self.factor_body[:2], item(warning, 236, 1095), OcrItem('確定', .985, (478, 1161, 78, 40))]
            self.assertEqual((self.play(live, COMMON_HOME).status, self.engine.clicks), (Status.SUCCESS, [(517, 1181)]))
            for risk in ('再次獲得此因子', '消耗', 'TP'):
                self.assertEqual(self.play([*live, item(risk)]).status, Status.NEEDS_REVIEW)
                self.assertEqual(self.engine.clicks, [])
    def test_resume_factor_fade_and_duplicate(self):
        dim = [*self.factor_body, OcrItem('確定', .899, (470, 1150, 78, 41))]
        ready = [*self.factor_body, OcrItem('確定', .994, (478, 1160, 78, 41))]
        self.assertEqual(self.play(dim, ready, COMMON_HOME).status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(517, 1180)])
        self.assertEqual(self.play([*ready, ready[-1]]).status, Status.NEEDS_REVIEW)
        self.assertEqual(self.engine.clicks, [])
    def test_event_complete(self):
        modal = [item('達成報酬制霸！', 240, 400), item('已獲得所有活動個人報酬！', 150, 600), OcrItem('關閉', .9895, (322, 815, 75, 37))]
        self.assertEqual(self.play(s.TRAIN_RANK, modal, COMMON_HOME).status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(362, 1175), (359, 833)])
    def test_resume_event_complete(self):
        title, body = item('達成報酬製霸！', 240, 400), item('已獲得所有活動個人報酬！', 150, 600)
        close = OcrItem('關閉', .9895, (322, 815, 75, 37))
        result = self.play([title, body, close], COMMON_HOME, tp=0, dry_run=False)
        self.assertEqual((result.status, result.spent_tp, self.engine.clicks), (Status.SUCCESS, 0, [(359, 833)]))
        for extra in ([], [body, item('消耗', 250, 700)], [body, item('取消', 250, 700)]):
            self.play([title, *extra, close], COMMON_REFILL_PANEL, tp=0, dry_run=False)
            self.assertEqual(self.engine.clicks, [])
    def test_event_progress_then_loading_home(self):
        self.menu_clock()
        factor = [item('因子獲得', 200, 80), item('再次獲得', 160, 1168), item('確定', 502, 1168)]
        confirm = [item('確定要獲得此因子', 120, 550), item('確認', 517, 773)]
        progress = [[item('獲得活動Pt', 200, 450), item(str(n), 300, 500)] for n in range(56)]
        for n in (18, 37):
            progress[n].append(item('繼續', 350, 1168))
        end = [item('培育結束', 295, 312), item('前往主頁面', 138, 906), item('再次培育', 465, 906)]
        r = self.play(s.TRAIN_RANK, factor, confirm, *progress, end, *(['Now Loading...'] * 3), COMMON_HOME)
        self.assertEqual((r.status, r.reason), (Status.SUCCESS, '育成结算完成'))
        self.assertEqual(self.engine.clicks, [(362, 1175), (512, 1178), (527, 783), (360, 1178), (360, 1178), (148, 916)])
    def test_finished_dialog_home(self):
        early = [item('再次培育', 510, 860)]
        end = [*early, item('前往主頁面', 170, 860)]
        r = self.play(s.TRAIN_RANK, early, end, COMMON_HOME)
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(362, 1175), (180, 870)])
        island = [item('培育結束', 295, 312), item('前往主頁面', 138, 906), item('再次培育', 465, 906)]
        self.assertEqual(self.play(s.TRAIN_RANK, island, COMMON_HOME).status, Status.SUCCESS)
        self.assertEqual(self.engine.clicks, [(362, 1175), (148, 916)])
    def test_early_factor_and_missing_template(self):
        r = self.play(s.TRAIN_END, '結束', [item('因子獲得', 220, 80)], COMMON_HOME, buy_skills=False)
        self.assertEqual((r.status, r.payload['score']), (Status.SUCCESS, None))
        # 只有标题时按钮尚未出现，不能提前点危险带。
        self.assertEqual(self.engine.clicks, [(510, 1100), (527, 783)])
        with patch.object(TemplateMatcher, 'match_anchor', side_effect=FileNotFoundError):
            r = self.play(s.TRAIN_END, '結束', s.TRAIN_EVO, buy_skills=False)
        self.assertEqual(r.status, Status.NEEDS_REVIEW)
        self.assertEqual(self.engine.clicks, [(510, 1100), (527, 783)])
    def test_redline(self):
        for seq in [('消耗寶石',), ((COMMON_REFILL_PANEL, s.TRAIN_END),),
                    (s.TRAIN_END, (COMMON_REFILL_PANEL, s.SKILL_PAGE))]:
            self.assertEqual(self.play(*seq).status, Status.BLOCKED_REDLINE)
            self.assertEqual(len(self.engine.clicks), len(seq) - 1)
            self.assertTrue(self.engine.dumps)
