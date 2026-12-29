import re
import time
from dataclasses import replace
from maaura.core.clock import game_month_key, next_game_month_reset, now_local
from maaura.core.text_norm import normalize_for_match as norm, parse_int
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.monthly_shop import MonthlyShopPlugin, screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import color_ratio_in_roi, frame_diff_score
from maaura.vision.redline import check_spend_guard


class _Stop(Exception):
    def __init__(self, reason, status=Status.NEEDS_REVIEW):
        self.reason, self.status = reason, status


class _Shop:
    def __init__(self, ctx, cfg, key, now):
        self.ctx, self.engine = ctx, ctx.engine
        self.cfg, self.key = cfg, key
        self.currency, self.entry = s.SHOPS[self.key]
        self.committed = False
        self.now = now
        self.data = dict(month=game_month_key(self.now), shop=self.key, available=[])

    def read(self, roi):
        items = self.engine.ocr_roi(self.frame, roi, only_rec=True)
        return items[0].text if len(items) == 1 and items[0].score >= .90 else ''

    def number(self, roi):
        text = self.read(roi).strip()
        return parse_int(text) if re.fullmatch(r'[0-9,]+', text) else None

    def match(self, specs):
        hit = self.engine.match(self.frame, specs, redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            raise _Stop(hit.screen_id, Status.BLOCKED_REDLINE)
        return hit

    def wait(self, ready, specs=(), *, pre_commit=None):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.ctx.check_cancelled()
            self.frame = self.engine.capture(tag='monthly_shop')
            hit = self.match(specs)
            if (not specs or hit) and (result := ready()):
                return result
            time.sleep(.12)
        if not self.committed and pre_commit is not False:
            raise _Stop('未核实预期商店页面，可自愈重入', Status.RECOVERABLE)
        raise _Stop('未核实预期商店页面，禁止重试扣款')

    def tap(self, roi, page):
        self.ctx.check_cancelled()
        x,y,w,h = roi
        self.engine.tap(x+w//2, y+h//2, asserted_screen=page, allow_danger_band=page == COMMON_HOME.screen_id)
        self.ctx.navigator.record_step()

    def back(self):
        self.ctx.check_cancelled()
        self.engine.press_key(4)
        self.ctx.navigator.record_step()

    def leave(self):
        if self.committed:
            self.back()
            if self.listing() != self.data['balance']:
                raise _Stop('兑换后余额不符')
        self.back()

    def enter(self):
        if self.key == self.cfg['shops'][0]:
            icon = self.wait(lambda: self.match((s.SHOP_HOME_ENTRY,)), (COMMON_HOME,))
            self.tap(icon.matched_roi, COMMON_HOME.screen_id)
        hoof = self.key.endswith('_hoof')
        entry, label = ((135,670,150,55), '蹄鐵兌換') if hoof else (self.entry, self.currency+'兌換')
        self.wait(lambda: self.read(s.HEADER) == '商店' and norm(self.read(entry)) == norm(label))
        self.tap(entry, 'monthly_shop.categories')
        if hoof:
            self.wait(lambda: self.read(s.HEADER) == '商店' and self.read(self.entry) == self.currency)
            self.tap(self.entry, 'monthly_shop.tabs')

    def listing(self, previous=None):
        specs = () if self.key == 'friend_pt' else (s.SPECS[self.key],)
        self.wait(lambda: (specs or s.friend_icon(self.frame)) and self.read(s.HEADER) == '商店'
                  and norm(self.read(s.HEADING)) != '确认兑换'
                  and (previous is None or frame_diff_score(previous, self.frame, roi=s.LIST) > .03), specs)
        balance = self.number(s.BALANCE)
        if balance is None:
            raise _Stop('顶栏余额不明')
        self.data['balance'] = balance
        return balance

    def preview(self, name, price, button):
        self.tap(button, 'monthly_shop.' + self.key)
        self.wait(lambda: norm(self.read(s.HEADING)) == '确认兑换')
        cost, title = self.read(s.COST), self.read(s.TITLE)
        before, after, qty = map(self.number, (s.BEFORE, s.AFTER, s.QTY))
        blocked = any(check_spend_guard(t).blocked for t in (cost, title))
        valid = (not blocked and norm(title) == name and norm(cost) == norm(f'確定要使用{self.currency}兌換選擇的道具嗎?')
                 and before == self.data['balance'] and before >= price and qty == 1 and after == before-price*qty
                 and norm(self.read(s.CONFIRM)) == '兑换' and self.data['month'] == game_month_key(now_local()))
        if self.read(s.CANCEL) != '取消':
            raise _Stop('无法安全取消', Status.BLOCKED_REDLINE if blocked else Status.NEEDS_REVIEW)
        authorized = MonthlyShopPlugin.verified is True or self.ctx.allow_unverified is True
        if not valid or self.cfg['dry_run'] or not self.cfg['enabled'] or not authorized:
            self.tap(s.CANCEL, 'monthly_shop.preview')
            if blocked:
                raise _Stop('禁止消耗：'+cost, Status.BLOCKED_REDLINE)
            if not valid or self.listing() != before:
                raise _Stop('商品、币种或扣款金额不符')
            self.data.update(before=before, after=after)
            reason = 'dry_run 拦截：已核验商品与代用币余额，取消未扣款' if self.cfg['dry_run'] else '未验收或未启用，取消未扣款'
            return TaskResult(Status.SKIPPED, reason, payload=self.data)
        self.committed = True
        self.tap(s.CONFIRM, 'monthly_shop.preview')
        self.wait(lambda: norm(self.read(s.RECEIPT)) == '兑换完畢' and self.number(s.PAID) == after
                  and self.number((279,710,125,35)) == before)
        self.data.update(before=before, balance=after, purchased=title)
        return TaskResult(Status.SUCCESS, '已核实单笔扣款', payload=self.data)

    def scan(self, names, sold, balance):
        offers = []
        for item in self.engine.ocr_roi(self.frame, s.LIST, only_rec=False):
            y, name = item.box[1], norm(item.text)
            if name not in names or item.score < .90 or not 460 <= y <= 915 or not 145 <= item.box[0] <= 180:
                continue
            names.remove(name)
            button = (556, y+12, 110, 60)
            action = norm(self.read(button))
            state = norm(self.read((265, y+75, 260, 33)))
            gray = color_ratio_in_roi(self.frame, (565, y+20, 93, 45), lambda b,g,r:
                                      (b > 120) & (b < 190) & (abs(b-g) < 22) & (abs(b-r) < 22)) > .75
            # 余额不足也可能灰显；漏读时只认三字橙标，长文案不能当作售罄。
            orange = gray and not state and color_ratio_in_roi(self.frame, (275, y+81, 61, 21),
                     lambda b,g,r: (r > 225) & (g < 200) & (g > 100) & (b < 115)) > .22
            compact = orange and color_ratio_in_roi(self.frame, (340, y+78, 100, 25),
                      lambda b,g,r: (b < 220) | (g < 220) | (r < 220)) < .01
            if action == '已兑换' or state in ('已兑换', '本月还剩0次') or compact:
                sold.add(name)
                continue
            if gray:
                continue
            price = self.number((260,y+(42 if self.key == 'friend_pt' else 33),120,38))
            if check_spend_guard(name).blocked or not s.same_currency(self.frame, y):
                raise _Stop('商品或扣款币种不安全', Status.BLOCKED_REDLINE)
            if not price or action != '兑换':
                raise _Stop('未核实单价或兑换按钮')
            if price <= balance:
                offers.append((name, price, button))
                self.data['available'].append(item.text)
        return offers

    def run(self):
        names = {norm(t) for t in self.cfg['whitelist_items']}
        reset, total = next_game_month_reset(self.now), len(names)
        if not names:
            return TaskResult(Status.SKIPPED, '白名单为空', reset)
        self.enter()
        balance, sold = self.listing(), set()
        for page in range(16):
            if offers := self.scan(names, sold, balance):
                return self.preview(*offers[0])
            if not names or page == 15:
                break
            self.ctx.check_cancelled()
            self.engine.swipe(415, 915, 415, 600, 450, asserted_screen='monthly_shop.'+self.key)
            self.ctx.navigator.record_step()
            if self.listing(self.frame) != balance:
                raise _Stop('翻页余额变化')
        if names:
            raise _Stop('未定位全部白名单商品')
        if len(sold) == total:
            self.data['cleared'] = [self.data['month'], [self.key], self.cfg['whitelist_items']]
            return TaskResult(Status.SUCCESS, '本月已兑清', reset, payload=self.data)
        return TaskResult(Status.SKIPPED, '余额不足', reset, payload=self.data)


def _run_shops(ctx, cfg):
    now, shops = now_local(), cfg['shops']
    if not shops or not cfg['whitelist_items']:
        return TaskResult(Status.SKIPPED, '商店或白名单为空', next_game_month_reset(now))
    reports = {}
    payload = dict(shops=reports)
    for key in shops:
        shop = _Shop(ctx, cfg, key, now)
        reports[key] = shop.data
        try:
            result = shop.run()
            if len(shops) == 1:
                return result
            shop.data['reason'] = result.reason
            if key != shops[-1]:
                shop.leave()
        except _Stop as stop:
            status = stop.status
            if status == Status.RECOVERABLE and any('purchased' in d for d in reports.values()):
                status = Status.NEEDS_REVIEW
            return TaskResult(status, stop.reason, payload=shop.data if len(shops) == 1 else payload)
    if all('cleared' in d for d in reports.values()):
        payload['cleared'] = [game_month_key(now), shops, cfg['whitelist_items']]
        return TaskResult(Status.SUCCESS, '本月已兑清', next_game_month_reset(now), payload=payload)
    purchased = sum('purchased' in d for d in reports.values())
    if purchased:
        return TaskResult(Status.SUCCESS, f'已核实 {purchased} 笔扣款', payload=payload)
    return TaskResult(Status.SKIPPED, '各店未扣款', next_game_month_reset(now), payload=payload)


def run_monthly_shop(ctx):
    started = ctx.navigator.reset_perf()
    result = _run_shops(ctx, MonthlyShopPlugin().validate_settings(ctx.settings))
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line('monthly_shop'))
    return replace(result, perf=perf)
