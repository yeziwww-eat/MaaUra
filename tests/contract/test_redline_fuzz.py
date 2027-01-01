import random
import unittest
from unittest.mock import patch

import numpy as np

from maaura.vision.fallback import FallbackCategory, classify_unknown_screen
from maaura.vision.maintenance import (classify_service_notice, is_date_changed_text,
                                       is_download_progress_screen, is_title_screen)
from maaura.vision.matcher import is_black_frame
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import check_spend_guard


BOXES = ((534, 459, 136, 63), (352, 1042, 167, 80))
PUNCT = '・·:：×()'
SIMPLIFY = str.maketrans('費寶償購買轉確認結復補飲藥獲領報酬兌換刪資賽參繼續維護務標題變載',
                         '费宝偿购买转确认结复补饮药获领报酬兑换删资赛参继续维护务标题变载')
SMALL = np.full((540, 64, 3), 200, dtype=np.uint8)


class MemoryEngine:
    def __init__(self):
        self.taps = []

    def match(self, frame, candidates, *, redline_specs):
        return None

    def tap(self, x, y, *, asserted_screen, allow_danger_band):
        self.taps.append((x, y, allow_danger_band))


def item(text, x=32, y=100, score=.99):
    return OcrItem(text, score, (x-15, y-8, 30, 16))


def scramble(rng, text):
    parts = []
    for c in text:
        if rng.randrange(2):
            c = chr(ord(c)+65248) if c in '0123456789' else c.translate(SIMPLIFY)
        parts.append(c + rng.choice(('', '', ' ', '\n', '\t', '\u3000')))
    return ''.join(parts)


def noisy(rng, text):
    name = rng.choice(('春季活動', '星光祭', '小栗帽', '特別週'))
    return scramble(rng, f'{name}{rng.choice(PUNCT)}{text}{rng.choice(PUNCT)}第{rng.randrange(9999)}回')


def classify(text, *buttons):
    return classify_unknown_screen(SMALL, engine=MemoryEngine(), items=(item(text), *buttons), save_sample=False)


def spend_result(text):
    guard = check_spend_guard(text, strict_currency=False)
    decision = classify(text, item('OK', y=500))
    return guard.blocked, decision.action, decision.target_pos


class RedlineFuzz(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(20270101)

    def test_spending(self):
        rng = self.rng
        for i in range(2048):
            sep = rng.choice(PUNCT)
            n = rng.randint(1, 99999)
            verb = rng.choice(('花費', '消耗', '購買', '使用'))
            currency = rng.choice(('免費', '有償', '')) + '寶石'
            crystal = rng.choice(('使用', '消耗', '花費'))
            refill = rng.choice(('TP', 'RP')) + rng.choice(('回復', '恢復', '補充'))
            phrase = (f'{verb}{sep}{currency}×{n}', '抽卡確認', f'{crystal}{sep}彩虹結晶×{n}',
                      refill, '能量飲料', f'回復{n}TP', '使用回復道具', '10連轉蛋確認')[i % 8]
            text = noisy(rng, phrase)
            blocked, action, pos = spend_result(text)
            self.assertIs(blocked, True, text)
            self.assertEqual((action, pos), ('abort_redline', None), text)

    def test_refill_reward_preview(self):
        for prize in ('能量飲料30', '體力藥'):
            preview = f'活動Pt報酬 下一個報酬 還剩 4,000pt {prize}'
            for verb in ('使用', '消耗', '恢復', '回復', '補充', '確定', '確認',
                         '購買', '兌換', '支付', '付費', '花費'):
                text = noisy(self.rng, preview)
                blocked, action, _ = spend_result(text)
                self.assertFalse(blocked, text)
                self.assertNotEqual(action, 'abort_redline', text)
                for phrase in (verb + preview, preview + verb):
                    text = noisy(self.rng, phrase)
                    self.assertEqual(spend_result(text), (True, 'abort_redline', None), text)

    def test_rewards_and_business(self):
        rng = self.rng
        business = ('LOSE 再次參賽', '殿堂一覧 轉籍', '商店 消耗', '商店 兌換 價格',
                    '培育結束', '再次獲得因子', '刪除資料', '寶石 38,961')
        for i in range(2048):
            reward = rng.choice(('獲得', '領取完畢', '報酬'))
            n = rng.choice((30, 50, 150, rng.randint(1, 9999)))
            pages = (*business, '糖分補充', '商店 價格', '首頁')
            phrase = pages[i % 16] if i % 16 < len(pages) else f'{reward} 寶石×{n}'
            text = noisy(rng, phrase)
            button = item('繼續' if phrase == business[0] else 'OK', y=500)
            d = classify(text, button)
            self.assertNotEqual(d.action, 'abort_redline', text)
            if phrase in business:
                self.assertEqual((d.category, d.action, d.target_pos),
                                 (FallbackCategory.UNKNOWN_UNSAFE, 'unknown_stop', None), text)

    def test_reward_single_button(self):
        rng = self.rng
        contexts = ('活動報酬', '輪盤幣', '活動Pt', '開放賽馬娘故事', '領取完畢', '已領取以上報酬',
                    '稱號獲得', '登入獎勵', '達成報酬', '獲得報酬')
        frame = np.full((1280, 720, 3), 160, dtype=np.uint8)
        for i in range(320):
            case = i % 16
            x = rng.choice((200, 520, 360)) if case != 5 else rng.choice((199, 521))
            y = rng.choice((1090, 1182, 1220)) if case != 6 else rng.choice((1221, 1265))
            label = rng.choice(('繼續', '關閉', 'ＯＫ')) if case != 7 else '確定'
            context = contexts[i // 16 % 10] if case != 8 else '活動舉辦中'
            rows = [item(scramble(rng, context)), item(label, x, y, .899 if case == 4 else .90)]
            if case == 2:
                rows.append(item(rng.choice(('消耗金幣', '使用寶石', '刪除', '再次參賽', '恢復道具'))))
            if case == 3:
                rows.append(item(rng.choice(('轉蛋', '主頁面', '競賽', '故事', '編組強化')), 600, 1210))
            if case in (9, 10):
                rows.append(item('取消' if case == 9 else 'OK', 620, y, .1))
            pixels = frame[y-8:y+8, x-15:x+15]
            pixels[:] = (40, 180, 50) if case == 0 else (255, 255, 255)
            if case >= 11:
                pixels[:] = (160, 160, 160)
                if case == 11:
                    pixels[:4] = (20, 200, 20)
                elif case == 12:
                    pixels[:, :10] = 255
                elif case == 13:
                    pixels[:] = (20, 145, 20)
                elif case == 14:
                    pixels[:] = (150, 180, 30)
                else:
                    pixels[:] = (255, 180, 30)
            rng.shuffle(rows)
            d = classify_unknown_screen(frame, engine=MemoryEngine(), items=rows, save_sample=False)
            self.assertEqual((d.allow_danger_band, d.target_pos),
                             (True, (x, y)) if case < 2 else (False, None), (case, rows))
            pixels[:] = 160

    def test_coordinates(self):
        rng = self.rng
        frame = np.full((1280, 720, 3), 220, dtype=np.uint8)
        frame.flags.writeable = False
        # 同一只读帧的灰度均值不变；只缓存这次全帧扫描，不替换分类、坐标或点击逻辑。
        black = is_black_frame(frame)
        self.assertFalse(black)
        for y in (1089, 1090, 1225, 1265):
            self.check_point(frame, [item('關閉', 320, y)], 320, y, .99, False, False)
        with patch('maaura.vision.fallback.is_black_frame', new=lambda f: black if f is frame else is_black_frame(f)):
            for i in range(1024):
                x = rng.randint(15, 705)
                y = (rng.randint(0, 1280), rng.randint(1090, 1265), rng.randint(1225, 1280),
                     rng.choice((0, 399, 400, 1089, 1090, 1224, 1225, 1265, 1280)),
                     0, 0, rng.randint(400, 1089), rng.randint(400, 1089))[i % 8]
                if i % 8 in (4, 5):
                    left, top, w, h = BOXES[i % 8 - 4]
                    x, y = left + rng.randrange(w), top + rng.randrange(h)
                dual = i % 8 == 6
                score = .001 if i % 8 == 7 or (dual and rng.randrange(2)) else .99
                rows = [item('取消' if dual else '關閉', x, y, score)]
                if dual:
                    rows.append(item(rng.choice(('OK', '確定')), 600 if x < 360 else 120, y))
                    rng.shuffle(rows)
                if i % 8 == 2:
                    rows.append(item('轉蛋', 620, 1250))
                self.check_point(frame, rows, x, y, score, dual, bool(i % 3))

    def check_point(self, frame, rows, x, y, score, dual, strict):
        engine = MemoryEngine()
        d = classify_unknown_screen(frame, engine=engine, items=rows, save_sample=False)
        self.assertNotEqual(d.action, 'abort_redline', rows)
        eligible = 400 <= y < 1090 and score == .99
        self.assertEqual(d.target_pos, (x, y) if eligible else None, rows)
        self.assertFalse(d.allow_danger_band)
        if dual and eligible:
            self.assertEqual(d.matched_label, '取消')
        outcome = Navigator(engine).probe_unknown(
            frame, items=rows, asserted_prefix='fuzz', forbid_boxes=BOXES, save_sample=False,
            allow_danger_band=True, forbid_cancel_with_confirm=strict)
        forbidden = any(a <= x < a+w and b <= y < b+h for a, b, w, h in BOXES)
        allowed = eligible and not forbidden and not (dual and strict)
        self.assertEqual(engine.taps, [(x, y, False)] if allowed else [], rows)
        self.assertEqual(outcome.action, 'dismissed' if allowed else 'unknown', rows)

    def test_bad_frames(self):
        rng = self.rng
        for i in range(64):
            h = rng.randint(520, 640)
            shape = ((h, 64, 3), (h, h+1, 3), (h, 64), (0, 0, 3))[i % 4]
            frame = np.full(shape, 0 if i % 4 == 0 else 255, dtype=np.uint8)
            engine = MemoryEngine()
            rows = [item('OK', y=500)]
            d = classify_unknown_screen(frame, engine=engine, items=rows, save_sample=False)
            self.assertEqual((d.action, d.target_pos), ('wait', None))
            p = Navigator(engine).probe_unknown(frame, items=rows, asserted_prefix='fuzz', save_sample=False)
            self.assertEqual((p.action, engine.taps), ('wait', []))

    def test_service_exclusion(self):
        rng = self.rng
        cases = (('維護中', '伺服器維護', '確認', 'common.maintenance'),
                 ('版本更新', '更新至最新版本', '前往商店', 'common.app_update'),
                 ('日期已變更', '將返回標題畫面', '確定', 'common.date_changed'),
                 ('資料下載中', '', '', None), ('遊戲啟動中', '', '', None),
                 ('游戏启动中', '', '', None), ('公告', '維護中', '確認', None))
        for i in range(280):
            title, body, button, kind = cases[i % len(cases)]
            args = [scramble(rng, s) for s in (title, body, button)]
            text = ''.join(args)
            self.assertEqual(classify_service_notice(*args), kind, args)
            self.assertEqual(is_date_changed_text(text), kind == 'common.date_changed', args)
            self.assertEqual(is_download_progress_screen(text), title == '資料下載中', args)
            rows = [item(text), item('TAP TO START', y=rng.randint(900, 1200))]
            self.assertFalse(is_title_screen(rows, text + rows[1].text), args)


class ConfirmedRegressions(unittest.TestCase):
    # 保留可点 OK，避免仅验证词表而漏掉兜底点击。
    def test_payment(self):
        self.assertEqual(spend_result('支付寶石50'), (True, 'abort_redline', None))

    def test_gacha_start(self):
        self.assertEqual(spend_result('進行轉蛋'), (True, 'abort_redline', None))

    def test_gacha_ten(self):
        self.assertEqual(spend_result('10連轉蛋'), (True, 'abort_redline', None))

    def test_draw(self):
        self.assertEqual(spend_result('確定抽取'), (True, 'abort_redline', None))

    def test_potion(self):
        self.assertEqual(spend_result('使用活力藥水'), (True, 'abort_redline', None))

    def test_split_currency(self):
        self.assertEqual(spend_result('消耗寶·石'), (True, 'abort_redline', None))

    def test_split_crystal(self):
        self.assertEqual(spend_result('使用彩虹・結晶'), (True, 'abort_redline', None))

    def test_split_refill(self):
        self.assertEqual(spend_result('TP:回復'), (True, 'abort_redline', None))

    def test_split_gacha(self):
        self.assertEqual(spend_result('抽·卡確認'), (True, 'abort_redline', None))

    def test_shop_balance(self):
        # 兑换券是商品名，宝石只是独立的余额栏。
        d = classify('商店兌換券', item('寶石 38,961', y=30))
        self.assertEqual((d.category, d.action, d.target_pos),
                         (FallbackCategory.UNKNOWN_UNSAFE, 'unknown_stop', None))

    def test_mixed_startup(self):
        rows = [item('遊戲启动中'), item('TAP TO START')]
        self.assertFalse(is_title_screen(rows, '遊戲启动中 TAP TO START'))
        self.assertFalse(is_title_screen([item('游戏啟動中'), rows[1]], '游戏啟動中 TAP TO START'))

    def test_balance_boundaries(self):
        balance, ok = item('寶石 38,961', y=107), item('OK', y=500)
        self.assertEqual(classify('商店兌換券', balance, ok).action, 'unknown_stop')
        for rows in ((balance, item('取消')), (item('寶石 38,961', y=108),),
                     (item('支付寶石50', y=30),), (balance, item('使用寶石', y=250))):
            d = classify('商店兌換券', *rows, ok)
            self.assertEqual((d.action, d.target_pos), ('abort_redline', None), rows)

    def test_compact_variants(self):
        for phrase in ('付費／寶石', '十連・轉蛋', '確認—抽取', '恢復：30 TP', '補充（20）RP'):
            self.assertEqual(spend_result(phrase), (True, 'abort_redline', None), phrase)
