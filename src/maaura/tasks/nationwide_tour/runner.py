import re
import time
from datetime import timedelta

from maaura.core.clock import now_local
from maaura.core.text_norm import normalize_for_match, normalize_text, parse_remaining_seconds
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.nationwide_tour import NationwideTourPlugin, screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.redline import check_spend_guard


class Stop(Exception):
    def __init__(self, reason, status=Status.NEEDS_REVIEW, next_run=None):
        self.result = status, reason, next_run


class Tour:
    def __init__(self, ctx):
        self.ctx, self.engine, self.cfg = ctx, ctx.engine, ctx.settings

    def read(self, roi, *, detect=False):
        items = self.engine.ocr_roi(self.frame, roi, only_rec=not detect)
        raw = ''.join(i.text for i in sorted(items, key=lambda i: i.box[0]))
        # 时钟图标会被读作①，必须在 NFKC 把它变成数字 1 之前剔除。
        line = normalize_text(re.sub(r'^\s*①(?=\s*[還还]有)', '', raw))
        if '缩短时间' in normalize_for_match(line).replace('縮', '缩'):
            raise Stop('禁止缩时：' + line, Status.BLOCKED_REDLINE)
        for item in items:
            text = normalize_for_match(item.text).replace('縮', '缩')
            if check_spend_guard(text).blocked or any(w in text for w in ('缩短时间', '消耗tp', '使用tp')):
                raise Stop('禁止缩时或消费：' + text, Status.BLOCKED_REDLINE)
        if (detect or len(items) == 1) and all(.90 <= i.score <= 1 for i in items):
            return line
        return ''

    def observe(self, expected=None, detail=None, *, timeout_s=25.0):
        # 实测进巡演的连接与漫画加载耗时 7～15 秒，旧的 6 秒上限会误判超时。
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.ctx.check_cancelled()
            self.frame = self.engine.capture(tag='nationwide_tour')
            hit = self.engine.match(self.frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
            if hit and hit.is_redline:
                raise Stop(hit.screen_id, Status.BLOCKED_REDLINE)
            for roi in s.POPUP:
                self.read(roi)
            if not expected and hit and hit.screen_id == COMMON_HOME.screen_id:
                icon = self.engine.match(self.frame, (s.TOUR_HOME_ENTRY,), redline_specs=COMMON_REDLINE_SPECS)
                if not icon:
                    raise Stop('未核实主页巡演入口')
                if icon.is_redline:
                    raise Stop(icon.screen_id, Status.BLOCKED_REDLINE)
                self.page, self.entry = 'home', icon.matched_roi
                return
            self.page = self.read(s.HEADER)
            if expected == '巡演完成' and self.read(s.RESULT).rstrip('!/') == expected:
                self.page = expected
            if not expected or (self.page == expected and (not detail or self.read(s.DETAIL) == detail)):
                return
            time.sleep(.15)
        raise Stop(f'等待 {expected} 超时，不重放输入')

    def advance(self, roi, target, detail=None):
        self.ctx.check_cancelled()
        x, y, w, h = roi
        home = self.page == 'home'
        self.engine.tap(x+w//2, y+h//2, asserted_screen=COMMON_HOME.screen_id if home else 'nationwide_tour.' + self.page,
                        allow_danger_band=home or roi in (s.CLOSE, s.RETURN))
        self.ctx.navigator.record_step()
        self.observe(target, detail)

    def commit_guard(self):
        if self.cfg['dry_run']:
            raise Stop('dry_run 拦截：已核验巡演槽位与配置，开始/领取前停手', Status.SKIPPED)
        if not self.cfg['enabled'] or not (NationwideTourPlugin.verified is True or self.ctx.allow_unverified is True):
            raise Stop('巡演未验证或未启用', Status.SKIPPED)

    def slots(self):
        done, empty, timers = [], [], []
        for banner, blank, clock in s.SLOTS:
            complete = self.read(banner, detect=True).rstrip('!/') == '巡演完成'
            vacant = self.read(blank) == '請選擇巡演'
            seconds = parse_remaining_seconds(self.read(clock))
            if complete and not vacant and seconds == 0:
                done.append(banner)
            elif vacant and not complete and seconds is None:
                empty.append(blank)
            elif not complete and not vacant and seconds:
                timers.append(seconds)
            else:
                raise Stop('槽位或倒计时无法核实')
        if not done and not empty:
            raise Stop('巡演进行中', Status.WAITING, now_local() + timedelta(seconds=min(timers)+30))
        return done, empty

    def start(self, blank):
        self.advance(blank, s.MAP)
        for card in s.CARDS:
            venue = self.read(card).removesuffix('賽場')
            if venue in s.VENUES and self.cfg['venue'] in ('auto', venue):
                break
        else:
            raise Stop('未识别目标场地')
        self.advance(card, s.MAP, venue)
        if self.read(s.NEXT) != '繼續':
            raise Stop('场地未确认')
        self.advance(s.NEXT, s.OPTIONS)
        name = self.read(s.OPTION)
        duration = parse_remaining_seconds(self.read(s.DURATION))
        if not name.startswith(f'【{venue}賽場】') or not duration or self.read(s.PICK) != '前往選擇賽馬娘':
            raise Stop('场地、选项或时长不明')
        self.ctx.log(f'{name} duration_s={duration}')
        self.advance(s.PICK, s.TEAM)
        count = self.read(s.SELECTED)
        if not re.fullmatch('[1-9]', count) or count != self.read(s.CAPACITY):
            raise Stop('人数未满或不清')
        if self.read(s.TUTORIAL) == '繼續' or self.read(s.NEXT) != '繼續':
            raise Stop('无法核实选人页继续按钮')
        self.advance(s.NEXT, s.CONFIRM)
        if (self.read(s.QUESTION) != '要以此內容開始巡演嗎?' or self.read(s.NAME) != name
                or self.read(s.START) not in ('開始', '開始!')):
            raise Stop('确认页与所选巡演不符')
        self.commit_guard()
        self.advance(s.START, s.HUB)

    def run(self):
        self.observe()
        if self.page == 'home':
            self.advance(self.entry, s.HUB)
        if self.page == s.CONFIRM and self.cfg['dry_run']:
            self.commit_guard()
        if self.page != s.HUB:
            raise Stop('缺少巡演目录上下文')
        claimed, started = set(), set()
        while True:
            done, empty = self.slots()
            if done and self.cfg['auto_claim']:
                self.commit_guard()
                if done[0] in claimed:
                    raise Stop('领取未生效')
                claimed.add(done[0])
                self.advance(done[0], '巡演完成')
                if self.read(s.CLOSE) == '繼續' and self.read(s.ITEMS) == '獲得道具':
                    self.advance(s.CLOSE, '巡演完成')
                if self.read(s.CLOSE) in ('關閉', '確定'):
                    self.advance(s.CLOSE, s.HUB)
                elif self.read(s.RETURN) == '全國巡演首頁':
                    self.advance(s.RETURN, s.HUB)
                else:
                    raise Stop('奖励按钮不明')
            elif empty and self.cfg['auto_start']:
                if empty[0] in started:
                    raise Stop('开始未生效')
                started.add(empty[0])
                self.start(empty[0])
            else:
                raise Stop('无更多启用操作', Status.SUCCESS if claimed or started else Status.SKIPPED)


def run_nationwide_tour(ctx):
    started = ctx.navigator.reset_perf()
    try:
        Tour(ctx).run()
    except Stop as stop:
        status, reason, next_run = stop.result
        perf = ctx.navigator.snapshot_perf(started)
        ctx.log(perf.format_line(ctx.task_id))
        return ctx.make_result(status, reason, next_run=next_run, perf=perf)
