import re
import time
from dataclasses import replace
from maaura.core.clock import game_month_key, next_game_month_reset, now_local
from maaura.core.text_norm import normalize_for_match as norm, parse_int
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.monthly_shop import MonthlyShopPlugin, screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.matcher import color_ratio_in_roi, frame_diff_score, is_black_frame
from maaura.vision.redline import (
    DANGER_Y_MIN, RedlineKind, RedlineVerdict, RedlineViolationError, check_spend_guard,
)

_TRADE = ('兑换', '交换', '购买', '消耗', '消费', '消費', '价格', '價格', '单价', '單價', '支付', '花费', '扣款')


class _Stop(Exception):
    def __init__(self, reason, status=Status.NEEDS_REVIEW):
        self.reason, self.status = reason, status


class _Shop:
    def __init__(self, ctx, cfg, key, now, strict):
        self.ctx, self.engine = ctx, ctx.engine
        self.cfg, self.key = cfg, key
        self.currency, self.entry = s.SHOPS[self.key]
        self.committed = False
        self.strict = strict
        self.retry = None
        self.now = now
        self.data = dict(month=game_month_key(self.now), shop=self.key, available=[])

    def read(self, roi):
        try:
            items = self.engine.ocr_roi(self.frame, roi, only_rec=True)
        except (RuntimeError, OSError) as exc:
            raise _Stop(f'商店读数中断：{exc}') from exc
        return items[0].text if len(items) == 1 and items[0].score >= .90 else ''

    def number(self, roi):
        text = self.read(roi).strip()
        return parse_int(text) if re.fullmatch(r'[0-9,]+', text) else None

    def match(self, specs):
        hit = self.engine.match(self.frame, specs, redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            raise _Stop(hit.screen_id, Status.BLOCKED_REDLINE)
        return hit

    def fallback(self):
        if is_black_frame(self.frame):
            return True
        # 通用清障允许 OK；先排除残留的交易窗和仅有价格提示的改版弹窗。
        items = self.engine.fullscreen_ocr_fallback(self.frame, reason='monthly_shop_trade_guard')
        text = norm(''.join(i.text for i in items))
        verdict = check_spend_guard(text)
        if verdict.blocked:
            raise RedlineViolationError(verdict)
        if any(w in text for w in _TRADE):
            raise _Stop('浏览中发现交易信息，禁止清障', Status.BLOCKED_REDLINE if '消耗' in text else Status.NEEDS_REVIEW)
        d = classify_unknown_screen(self.frame, engine=self.engine, redline_specs=COMMON_REDLINE_SPECS,
                                    runtime_root=self.ctx.runtime_root)
        if d.action == 'abort_redline':
            raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (d.reason,), d.reason))
        if d.action == 'service_notice':
            statuses = {'common.maintenance': Status.MAINTENANCE, 'common.app_update': Status.APP_UPDATE_REQUIRED}
            raise _Stop(d.reason, statuses.get(d.service_kind, Status.RECOVERABLE))
        if d.action != 'tap_dismiss' or not d.target_pos:
            return d.action == 'wait'
        x, y = d.target_pos
        label = norm(d.matched_label)
        if not label or any(w in label for w in (*_TRADE, '决定', '決定', '确认', '確認', '交換')):
            raise _Stop('疑似交易按钮，禁止清障')
        if not (0 <= x < self.frame.shape[1] and 400 <= y < DANGER_Y_MIN):
            return False
        self.tap((x, y, 0, 0), 'fallback.' + label)
        self.ctx.log(f'商店清障：{label} 样本={d.sample_path}')
        return True

    def wait(self, ready, specs=(), *, browse=False):
        started = since = time.monotonic()
        deadline, misses = started + 5, 0
        safe = browse and not self.strict
        retry, self.retry = self.retry if safe else None, None
        while time.monotonic() < deadline:
            self.ctx.check_cancelled()
            try:
                self.frame = self.engine.capture(tag='monthly_shop')
            except (RuntimeError, OSError) as exc:
                raise _Stop(f'商店截图中断：{exc}', Status.RECOVERABLE if safe else Status.NEEDS_REVIEW) from exc
            hit = self.match(specs)
            if browse:
                heading = norm(self.read(s.HEADING))
                if check_spend_guard(heading).blocked:
                    raise _Stop('商店红线弹窗', Status.BLOCKED_REDLINE)
                if self.strict and heading == '确认兑换':
                    time.sleep(.12)
                    continue
                if any(word in heading for word in _TRADE):
                    raise _Stop('意外交易弹窗')
            if (not specs or hit) and (result := ready()):
                return result
            now = time.monotonic()
            if retry and (roi := retry[0]()):
                misses = 0
                if now - started >= 3:
                    self.tap(roi, retry[1])
                    retry = None
            elif safe:
                if not misses:
                    since = now
                misses += 1
                if self.ctx.navigator.should_trigger_l3(misses, now - since):
                    misses = 0
                    if self.fallback():
                        deadline = min(started + 15, time.monotonic() + 5)
            time.sleep(.12)
        if safe:
            raise _Stop('未核实预期商店页面，可自愈重入', Status.RECOVERABLE)
        raise _Stop('未核实预期商店页面，禁止重试扣款')

    def tap(self, roi, page):
        self.ctx.check_cancelled()
        x,y,w,h = roi
        try:
            self.engine.tap(x+w//2, y+h//2, asserted_screen=page, allow_danger_band=page == COMMON_HOME.screen_id)
        except RedlineViolationError:
            raise
        except (RuntimeError, OSError) as exc:
            raise _Stop(f'商店点击中断：{exc}') from exc
        self.ctx.navigator.record_step()

    def back(self):
        self.ctx.check_cancelled()
        try:
            self.engine.press_key(4)
        except (RuntimeError, OSError) as exc:
            raise _Stop(f'商店返回中断：{exc}') from exc
        self.ctx.navigator.record_step()

    def leave(self):
        if self.committed:
            self.back()
            if self.listing() != self.data['balance']:
                raise _Stop('兑换后余额不符')
        self.back()

    def home_icon(self):
        if icon := self.match((s.SHOP_HOME_ENTRY,)):
            return icon.matched_roi

    def navigate(self, locate, page, specs=()):
        roi = self.wait(locate, specs, browse=True)
        self.tap(roi, page)
        self.retry = (lambda: (not specs or self.match(specs)) and locate()), page

    def enter(self):
        if self.key == self.cfg['shops'][0]:
            self.navigate(self.home_icon, COMMON_HOME.screen_id, (COMMON_HOME,))
        hoof = self.key.endswith('_hoof')
        entry, label = ((135,670,150,55), '蹄鐵兌換') if hoof else (self.entry, self.currency+'兌換')
        self.navigate(lambda: self.read(s.HEADER) == '商店' and norm(self.read(entry)) == norm(label) and entry,
                      'monthly_shop.categories')
        if hoof:
            self.navigate(lambda: self.read(s.HEADER) == '商店' and self.read(self.entry) == self.currency and self.entry,
                          'monthly_shop.tabs')

    def listing(self, previous=None):
        specs = () if self.key == 'friend_pt' else (s.SPECS[self.key],)
        # 截图和读标题也占用轮询时间，给反扫惯性留足稳帧窗口。
        deadline = time.monotonic() + 3.5
        last = None

        def ready():
            nonlocal last
            if not (specs or s.friend_icon(self.frame)) or self.read(s.HEADER) != '商店':
                return False
            if previous is None:
                return True
            if norm(self.read(s.HEADING)) == '确认兑换':
                raise _Stop('意外交易弹窗')
            if last is not None and frame_diff_score(last, self.frame, roi=s.LIST) < .008:
                return True
            if time.monotonic() >= deadline:
                raise _Stop('商店列表未稳定', Status.RECOVERABLE)
            last = self.frame
            return False

        self.wait(ready, specs, browse=previous is None)
        balance = self.number(s.BALANCE)
        if balance is None:
            raise _Stop('顶栏余额不明')
        self.data['balance'] = balance
        # 回弹瞬间也有大帧差，只能用稳帧后的净位移判边。
        if previous is not None and frame_diff_score(previous, self.frame, roi=s.LIST) < .015:
            return None
        return balance

    def preview(self, name, price, button):
        self.strict = True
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
            if name not in names or item.score < .90 or not 460 <= y <= 845 or not 145 <= item.box[0] <= 180:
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
        if offers := self.scan(names, sold, balance):
            return self.preview(*offers[0])
        # 重进会记住滚动位置，缺项时才反扫上半段。
        for start, end in ((915, 650), (650, 915)):
            for _ in range(16):
                if not names:
                    break
                self.ctx.check_cancelled()
                self.engine.swipe(415, start, 415, end, 700, asserted_screen='monthly_shop.'+self.key)
                self.ctx.navigator.record_step()
                moved = self.listing(self.frame) is not None
                if self.data['balance'] != balance:
                    raise _Stop('翻页余额变化')
                if not moved:
                    break
                if offers := self.scan(names, sold, balance):
                    return self.preview(*offers[0])
        if names:
            raise _Stop(f'未定位全部白名单商品：{sorted(names)}')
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
    strict = False
    for key in shops:
        shop = _Shop(ctx, cfg, key, now, strict)
        reports[key] = shop.data
        try:
            result = shop.run()
            strict = shop.strict
            if len(shops) == 1:
                return result
            shop.data['reason'] = result.reason
            if key != shops[-1]:
                shop.leave()
        except RedlineViolationError as exc:
            return TaskResult(Status.BLOCKED_REDLINE, str(exc), payload=shop.data if len(shops) == 1 else payload)
        except _Stop as stop:
            status = stop.status
            if status == Status.RECOVERABLE and shop.strict:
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
    if result.status in (Status.RECOVERABLE, Status.NEEDS_REVIEW, Status.BLOCKED_REDLINE):
        try:
            ctx.engine.dump_failure_frames(result.status.value, runtime_root=ctx.runtime_root)
        except OSError as exc:
            ctx.log(f'商店现场转储失败：{exc}')
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line('monthly_shop'))
    return replace(result, perf=perf)
