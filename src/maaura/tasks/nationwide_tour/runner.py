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
        self.started = False
        self.ctx, self.engine = ctx, ctx.engine
        self.cfg = NationwideTourPlugin().validate_settings(ctx.settings)
        self.cursor = self.cfg['venue_seq_index']
        self.pending = None
        self.targets = set(self.cfg['venues'])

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

    def capture(self):
        self.ctx.check_cancelled()
        self.frame = self.engine.capture(tag='nationwide_tour')
        hit = self.engine.match(self.frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            raise Stop(hit.screen_id, Status.BLOCKED_REDLINE)
        for roi in s.POPUP:
            self.read(roi)
        return hit

    def observe(self, expected=None, detail=None, *, timeout_s=25.0):
        # 实测进巡演的连接与漫画加载耗时 7～15 秒，旧的 6 秒上限会误判超时。
        start = time.monotonic()
        deadline = start + timeout_s
        retry_entry = expected == s.HUB and self.page == 'home' and not self.started
        while time.monotonic() < deadline:
            hit = self.capture()
            if (hit and hit.screen_id == COMMON_HOME.screen_id
                    and (not expected or (retry_entry and time.monotonic() - start >= 4.0))):
                icon = self.engine.match(self.frame, (s.TOUR_HOME_ENTRY,), redline_specs=COMMON_REDLINE_SPECS)
                if icon and icon.is_redline:
                    raise Stop(icon.screen_id, Status.BLOCKED_REDLINE)
                if icon and icon.screen_id == s.TOUR_HOME_ENTRY.screen_id:
                    self.page, self.entry = 'home', icon.matched_roi
                    if not expected:
                        return
                    self.tap(self.entry)
                    retry_entry = False
                elif not expected:
                    raise Stop('未核实主页巡演入口', Status.RECOVERABLE)
            self.page = self.read(s.HEADER)
            if expected == s.MAP and not self.page:
                self.page = self.read(s.MAP_HEADER)
            if not expected or (self.page == expected and (not detail or self.read(s.DETAIL) == detail)):
                return
            time.sleep(.15)
        status = Status.NEEDS_REVIEW if expected == s.HUB and self.started else Status.RECOVERABLE
        raise Stop(f'等待 {expected} 超时，不重放输入', status)

    def tap(self, roi):
        self.ctx.check_cancelled()
        x, y, w, h = roi
        home = self.page == 'home'
        self.engine.tap(x+w//2, y+h//2, asserted_screen=COMMON_HOME.screen_id if home else 'nationwide_tour.' + self.page,
                        allow_danger_band=home or roi in (s.CLOSE, s.RETURN))
        self.ctx.navigator.record_step()

    def advance(self, roi, target, detail=None):
        self.tap(roi)
        self.observe(target, detail)

    def reward_action(self):
        for title, body, close, green, white in (
            (s.STORY_TITLE, s.STORY_BODY, s.STORY_CLOSE, (410, 190), (830, 260)),
            (s.STORY_TALL_TITLE, s.STORY_TALL_BODY, s.CLOSE, (65, 190), (1180, 260)),
        ):
            if self.read(title) != '開放賽馬娘故事':
                continue
            b, g, r = map(int, self.frame[green])
            if (g > 145 and g > max(b, r) + 40 and min(self.frame[white]) > 215
                    and self.read(body) in ('已可開放賽馬娘故事', '已開放賽馬娘故事',
                                            '已可開放多個故事內容', '已開放多個故事內容')
                    and self.read(close).replace(' ', '') == '關閉'):
                return '故事通知', close
            raise Stop('故事通知正文或关闭按钮不明')
        if self.read(s.RESULT).rstrip('!/') == '巡演完成':
            label = self.read(s.CLOSE)
            if label in ('關閉', '確定') or (label == '繼續' and self.read(s.ITEMS) == '獲得道具'):
                return label, s.CLOSE
            if self.read(s.RETURN) == '全國巡演首頁':
                return '全國巡演首頁', s.RETURN
        return None

    def rewards(self, *, resume=False):
        deadline = time.monotonic() + 15
        previous = None
        while time.monotonic() < deadline:
            if not resume:
                self.capture()
            resume = False
            action = self.reward_action()
            if action and action != previous:
                self.page, roi = action
                self.tap(roi)
                previous = action
                if self.page == '故事通知':
                    deadline = time.monotonic() + 15
            elif not action and previous and self.read(s.HEADER) == s.HUB:
                self.page = s.HUB
                return
            else:
                time.sleep(.15)
        raise Stop('巡演结算动画或按钮等待超时，不重放输入')

    def commit_guard(self):
        if self.cfg['dry_run']:
            raise Stop('dry_run 拦截：已核验巡演槽位与配置，开始/领取前停手', Status.SKIPPED)
        if not self.cfg['enabled'] or not (NationwideTourPlugin.verified is True or self.ctx.allow_unverified is True):
            raise Stop('巡演未验证或未启用', Status.SKIPPED)

    def slots(self):
        deadline = time.monotonic() + 5.0
        while True:
            self.ctx.check_cancelled()
            if self.page == s.HUB and (slots := self.read_slots()) is not None:
                return slots
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Stop('槽位或倒计时无法核实')
            time.sleep(min(.2, remaining))
            if time.monotonic() >= deadline:
                raise Stop('槽位或倒计时无法核实')
            self.capture()
            self.page = self.read(s.HEADER)

    def read_slots(self):
        done, empty, timers = [], [], []
        for banner, blank, clock in s.SLOTS:
            complete = self.read(banner).rstrip('!！') == '巡演完成'
            vacant = self.read(blank) == '請選擇巡演'
            seconds = parse_remaining_seconds(self.read(clock))
            if seconds is None and not vacant and not complete:
                digits = self.read((480, clock[1]+1, 100, 34))
                if re.fullmatch(r'\d{1,2}:\d{2}:\d{2}', digits):
                    seconds = parse_remaining_seconds(digits)
            if complete and not vacant and seconds == 0:
                done.append(banner)
            elif vacant and not complete and seconds is None:
                empty.append(blank)
            elif not complete and not vacant and seconds:
                timers.append(seconds)
            elif complete or vacant or seconds is not None:
                raise Stop('槽位或倒计时无法核实')
        # 只对缺失信号重采；即使前槽未淡入，后槽矛盾也必须当帧停手。
        if len(done) + len(empty) + len(timers) != len(s.SLOTS):
            return None
        if self.pending:
            blank, venue, index = self.pending
            banner = next(b for b, slot, _ in s.SLOTS if slot == blank)
            if blank in empty or banner in done:
                raise Stop('开始未生效')
            if self.cfg['venue_mode'] == 'sequence':
                self.cursor = (index + 1) % len(s.CARDS)
            self.targets.discard(venue)
            self.pending = None
        if not done and not empty:
            raise Stop('巡演进行中', Status.WAITING, now_local() + timedelta(seconds=min(timers)+30))
        if self.cfg['venue_mode'] == 'specific' and not self.targets and timers and not done:
            raise Stop('指定场地已派发', Status.WAITING, now_local() + timedelta(seconds=min(timers)+30))
        return done, empty

    def choose_venue(self):
        mode = self.cfg['venue_mode']
        start = self.cursor if mode == 'sequence' else 0
        for offset in range(len(s.CARDS)):
            index = (start + offset) % len(s.CARDS)
            card = s.CARDS[index]
            # 已派遣场地会灰掉，但仍能准确读出名称。
            x, y, _, _ = card
            if min(self.frame[y+5, x+130]) < 220:
                continue
            venue = self.read(card).removesuffix('賽場')
            if venue not in s.VENUES:
                continue
            if mode == 'specific' and venue not in self.targets:
                continue
            return index, card, venue
        raise Stop('未识别目标场地')

    def check_bond_order(self):
        # 只信任游戏内亲密度升序且列表在顶端的实帧；同等级进度条无法靠等级数字区分。
        if (self.read((414, 889, 78, 34)) != '親密度' or self.read((603, 889, 51, 34)) != '升序'
                or max(self.frame[490, 697]) > 165 or self.read(s.CAPACITY) != '5'
                or self.read(s.TUTORIAL) == '繼續'):
            raise Stop('选人页需亲密度升序、列表置顶且容量为 5')

    def change_selection(self, roi, expected):
        self.tap(roi)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.observe(s.TEAM, timeout_s=3)
            if self.read(s.SELECTED) == str(expected):
                self.check_bond_order()
                return
            time.sleep(.1)
        raise Stop('选人数量未生效，不重放输入')

    def select_lowest(self):
        self.check_bond_order()
        reset = (168, 969, 68, 39)
        if self.read(reset).replace(' ', '') != '重置':
            raise Stop('未核实重置按钮')
        self.change_selection(reset, 0)
        # 第三排被筛选栏遮挡；前两排按升序扫描，灰色爱心为不可派遣。
        count = 0
        for i in range(10):
            x, y = 36 + 134 * (i % 5), 620 + 157 * (i // 5)
            b, g, r = map(int, self.frame[y, x])
            if 145 <= r <= 175 and 50 <= g < b < 110:
                continue
            if not (r >= 230 and 90 <= g < b < 175):
                raise Stop('无法核实亲密度图标')
            count += 1
            self.change_selection((x+20, y-90, 60, 60), count)
            if count == 5:
                return
        raise Stop('可识别候选不足 5 人')

    def start(self, blank):
        self.advance(blank, s.MAP)
        index, card, venue = self.choose_venue()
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
        if self.cfg['member_mode'] == 'lowest_bond':
            self.select_lowest()
            if self.read(s.NEXT) != '繼續':
                raise Stop('无法核实选人页继续按钮')
        self.advance(s.NEXT, s.CONFIRM)
        # 标题比下方确认面板先到，空读时只刷新画面，不重放继续。
        for _ in range(5):
            question, selected, button = (self.read(r) for r in (s.QUESTION, s.NAME, s.START))
            if question and selected and button:
                break
            self.observe(s.CONFIRM, timeout_s=3)
        if question != '要以此內容開始巡演嗎?' or selected != name or button not in ('開始', '開始!'):
            raise Stop(f'确认页与所选巡演不符：{question!r} {selected!r} {button!r}')
        self.commit_guard()
        self.started = True
        self.advance(s.START, s.HUB)
        if self.cfg['venue_mode'] != 'auto':
            self.pending = blank, venue, index

    def run(self):
        self.observe()
        if self.page == 'home':
            self.advance(self.entry, s.HUB)
        if self.page == s.CONFIRM and self.cfg['dry_run']:
            self.commit_guard()
        if self.page != s.HUB:
            if not self.cfg['auto_claim'] or not self.reward_action():
                raise Stop('缺少巡演目录上下文', Status.RECOVERABLE)
            self.commit_guard()
            self.rewards(resume=True)
        claimed, started = set(), set()
        while True:
            # 开始后标题先出现，槽位仍在淡入；始终整帧重读，不能拼接多帧结果。
            done, empty = self.slots()
            if done and self.cfg['auto_claim']:
                self.commit_guard()
                if done[0] in claimed:
                    raise Stop('领取未生效')
                claimed.add(done[0])
                self.tap(done[0])
                self.rewards()
            elif empty and self.cfg['auto_start']:
                if empty[0] in started:
                    raise Stop('开始未生效')
                started.add(empty[0])
                self.start(empty[0])
            else:
                raise Stop('无更多启用操作', Status.SUCCESS if claimed or started else Status.SKIPPED)


def run_nationwide_tour(ctx):
    tour = Tour(ctx)
    started = ctx.navigator.reset_perf()
    try:
        tour.run()
    except Stop as stop:
        status, reason, next_run = stop.result
        if status in (Status.NEEDS_REVIEW, Status.RECOVERABLE, Status.BLOCKED_REDLINE):
            try:
                ctx.engine.dump_failure_frames('tour_stop', runtime_root=ctx.runtime_root)
            except OSError as error:
                ctx.log(f'巡演留证失败：{error}')
        perf = ctx.navigator.snapshot_perf(started)
        ctx.log(perf.format_line(ctx.task_id))
        payload = {'venue_seq_index': tour.cursor}
        if tour.cursor != tour.cfg['venue_seq_index']:
            payload['persist_settings'] = {'venue_seq_index': tour.cursor}
        return ctx.make_result(status, reason, next_run=next_run, perf=perf, payload=payload)
