import re
import time
from datetime import timedelta
from threading import Event

from maaura.core.clock import now_local
from maaura.core.text_norm import normalize_for_match, normalize_text, parse_remaining_seconds
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.nationwide_tour import NationwideTourPlugin, screens as s
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import TemplateMatcher, frame_diff_score, match_color_points
from maaura.vision.redline import RedlineViolationError, check_spend_guard


# 适配赛季、元旦新活动连跳动画，每次实际推进后重新计时。
REWARD_ANIMATION_PROBE_S = 30.0


class _OrEvent:
    def __init__(self, missing, host):
        self.missing, self.host = missing, host

    def is_set(self):
        return self.missing.is_set() or (self.host is not None and self.host.is_set())


class Stop(Exception):
    def __init__(self, reason, status=Status.NEEDS_REVIEW, next_run=None):
        self.result = status, reason, next_run


class Probe:
    def __init__(self, timeout):
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.limit = self.deadline + 2 * timeout
        self.reset()

    def reset(self, *, advanced=False):
        if advanced:
            self.deadline = min(self.limit, time.monotonic() + self.timeout)
        self.misses = 0
        self.after = time.monotonic() + 1.5

    def unknown(self, tour, *, extend_wait=True):
        self.misses += 1
        if self.misses < 3 or time.monotonic() < self.after:
            return
        action = tour.fallback()
        self.reset(advanced=action == 'dismissed' or (extend_wait and action == 'wait'))


class Tour:
    def __init__(self, ctx):
        self.committed = False
        self.ctx, self.engine = ctx, ctx.engine
        self.cfg = NationwideTourPlugin().validate_settings(ctx.settings)
        self.cursor = self.cfg['venue_seq_index']
        self.pending = None
        self.home_taps = 0
        self.targets = set(self.cfg['venues'])
        self.next_slot = None

    def read(self, roi, *, detect=False):
        items = self.engine.ocr_roi(self.frame, roi, only_rec=not detect)
        raw = ''.join(i.text for i in sorted(items, key=lambda i: i.box[0]))
        # 时钟图标会被读作①，必须在 NFKC 把它变成数字 1 之前剔除。
        line = normalize_text(re.sub(r'^\s*①(?=\s*[還还]有)', '', raw))
        for raw_text in [line, *(i.text for i in items if len(items) > 1)]:
            text = normalize_for_match(raw_text).replace('縮', '缩')
            verdict = check_spend_guard(text)
            if verdict.blocked:
                raise RedlineViolationError(verdict)
            if '消耗tp' in text or '使用tp' in text:
                raise Stop('禁止巡演消耗 TP')
        if (detect or len(items) == 1) and all(.90 <= i.score <= 1 for i in items):
            return line
        return ''

    def check_popup(self):
        text = normalize_for_match(''.join(self.read(roi) for roi in s.POPUP))
        if any(word in text for word in ('连线错误', '通信错误', '通讯错误', '连接失败', '連線錯誤')):
            raise Stop('巡演连线错误', Status.RECOVERABLE)

    def enter_home(self, hit, frame):
        self.ctx.check_cancelled()
        if self.home_taps >= 2:
            return None
        self.frame = frame
        self.check_popup()
        icon = self.engine.match(frame, (s.TOUR_HOME_ENTRY,), redline_specs=COMMON_REDLINE_SPECS)
        if icon and icon.is_redline:
            raise Stop(icon.screen_id, Status.BLOCKED_REDLINE)
        if not icon or icon.screen_id != s.TOUR_HOME_ENTRY.screen_id:
            raise Stop('未核实主页巡演入口', Status.RECOVERABLE)
        self.home_taps += 1
        x, y, w, h = icon.matched_roi
        return x+w//2, y+h//2

    def capture(self, expected=None, source=None, *, detail=None, timeout=15., interval=4., entry=False):
        self.ctx.check_cancelled()
        pages = s.PAGES
        targets = [pages[expected]] if expected else [s.TOUR_HUB, *s.REWARDS]
        if detail or source == s.MAP:
            targets.insert(0, s.TOUR_DETAIL)
        for page in (source, s.CONFIRM):
            if page and pages[page] not in targets:
                targets.append(pages[page])
        # 通用清障不认识缩时禁区。首个未识别帧交还巡演专属检查，L3 仍须通过 Probe 双门控。
        missing = Event()

        def inspect_missing(frame):
            missing.set()
            return False

        def wait_animation(hit, frame):
            self.ctx.check_cancelled()

        handlers = [(s.TOUR_LOADING, wait_animation)]
        # 结算放大动画先出现报酬栏与赛场名，标题和返回键尚未就绪；此时只等，不走确认页兜底。
        if s.TOUR_RESULT in targets:
            handlers.append((s.REWARD_BANNER, wait_animation))
        if entry and not self.home_taps:
            handlers.append((COMMON_HOME, self.enter_home))
        handlers.extend((spec, wait_animation) for spec in s.INCOMPLETE
                        if any(spec.anchors[0] in target.anchors for target in targets))
        out = self.ctx.navigator.ui_loop(targets, handlers, gentle_recover=inspect_missing,
                                         fallback_after_frames=1, fallback_after_s=0,
                                         cancel_event=_OrEvent(missing, self.ctx.cancel_event),
                                         click_interval_s=interval, stuck_timeout_s=max(.01, timeout),
                                         runtime_root=self.ctx.runtime_root)
        self.ctx.check_cancelled()
        if out.status == 'timeout':
            raise Stop('巡演加载或按钮等待超时', Status.NEEDS_REVIEW if self.committed else Status.RECOVERABLE)
        self.frame = out.frame
        hit = out.match
        self.spec = next((t for t in targets if hit and t.screen_id == hit.screen_id), None)
        if self.spec is None:
            self.check_popup()
        if self.spec == s.TOUR_DETAIL:
            return s.MAP
        if self.spec in s.REWARDS:
            return self.spec.screen_id
        return next((name for name, spec in pages.items() if spec == self.spec), None)

    def fallback(self):
        # 目录常驻缩时按钮不是消费确认；即使误识为关闭也不能点击。
        result = self.ctx.navigator.probe_unknown(
            self.frame, asserted_prefix='nationwide_tour', redline_specs=COMMON_REDLINE_SPECS,
            allow_danger_band=False, forbid_boxes=((352, 1042, 167, 80),),
            forbid_words=('缩短时间', '縮短時間', '消耗tp', '使用tp', '開始巡演', '开始巡演'),
            cancel_event=self.ctx.cancel_event, runtime_root=self.ctx.runtime_root)
        if result.action == 'service_notice':
            status = {'common.maintenance': Status.MAINTENANCE, 'common.app_update': Status.APP_UPDATE_REQUIRED}
            raise Stop(result.reason, status.get(result.service_kind, Status.RECOVERABLE))
        return result.action

    def retry(self, source, roi):
        if source == s.HUB:
            slots = self.read_slots()
            if slots and roi in slots[1]:
                self.tap(roi)
        elif source == s.MAP and roi in s.CARDS:
            light = s.CARD_LIGHTS[s.CARDS.index(roi)]
            if match_color_points(self.frame, (light,)) and self.read(roi).removesuffix('賽場') == self.venue:
                self.tap(roi)
        elif source == s.MAP and roi == s.NEXT and self.read(s.DETAIL) == self.venue and self.ready(s.TOUR_DETAIL):
            self.tap(roi)
        elif (source == s.OPTIONS and self.read(s.OPTION) == self.name and self.ready(s.TOUR_OPTIONS)
              and parse_remaining_seconds(self.read(s.DURATION)) == self.duration):
            self.tap(roi)
        elif source == s.TEAM and self.ready(s.TOUR_TEAM) and self.read(s.TUTORIAL) != '繼續':
            if self.read(s.SELECTED) == self.read(s.CAPACITY) == self.count:
                self.tap(roi)

    def observe(self, expected=None, detail=None, *, timeout_s=25.0, retry_roi=None, click_interval_s=4):
        # 实测进巡演的连接与漫画加载耗时 7～15 秒，旧的 6 秒上限会误判超时。
        probe = Probe(timeout_s)
        source = self.page if retry_roi else None
        retry_at = time.monotonic() + click_interval_s
        strict = expected is not None and not retry_roi
        while time.monotonic() < probe.deadline:
            page = self.capture(expected, source, detail=detail, timeout=probe.deadline-time.monotonic(),
                                interval=click_interval_s, entry=expected is None)
            self.page = page or self.read(s.HEADER)
            if expected == s.MAP and not self.page:
                self.page = self.read(s.MAP_HEADER)
            if not expected and (self.page in (s.HUB, s.CONFIRM) or self.reward_action()):
                return
            if self.page == expected and (not detail or (self.spec != s.TOUR_MAP and self.read(s.DETAIL) == detail)):
                return
            if self.page == s.CONFIRM and not strict:
                raise Stop('意外进入巡演确认页')
            if self.page == source:
                probe.reset()
                if retry_roi and time.monotonic() >= retry_at:
                    self.retry(source, retry_roi)
                    retry_roi = None
            elif not strict:
                retry_roi = None
                if expected != s.CONFIRM:
                    probe.unknown(self)
                elif time.monotonic() >= probe.after and '開始巡演' in self.read(s.QUESTION):
                    raise Stop('疑似巡演确认页，禁止兜底')
            time.sleep(.15)
        reason = f'等待 {expected} 超时，不重放输入' if expected else '缺少巡演目录上下文'
        uncertain = self.committed or (strict and expected == s.CONFIRM)
        raise Stop(reason, Status.NEEDS_REVIEW if uncertain else Status.RECOVERABLE)

    def tap(self, roi):
        self.ctx.check_cancelled()
        x, y, w, h = roi
        self.engine.tap(x+w//2, y+h//2, asserted_screen='nationwide_tour.' + self.page,
                        allow_danger_band=roi in (s.CLOSE, s.RETURN))
        self.ctx.navigator.record_step()

    def advance(self, roi, target, detail=None):
        self.tap(roi)
        self.observe(target, detail, retry_roi=roi)

    def reward_action(self):
        if self.spec == s.TOUR_RESULT_CONTINUE:
            return '繼續', s.CLOSE
        if self.spec == s.TOUR_RESULT:
            return '全國巡演首頁', s.RETURN
        if self.spec in (s.TOUR_STORY, s.TOUR_STORY_TALL):
            _, _, close, green, white = s.STORIES[int(self.spec == s.TOUR_STORY_TALL)]
            if s.story_green(self.frame, green) and match_color_points(self.frame, (white,)):
                return '故事通知', close
            raise Stop('故事通知正文或关闭按钮不明')
        if self.spec:
            return None
        for title, body, close, green, white in s.STORIES:
            if self.read(title) != '開放賽馬娘故事':
                continue
            if (s.story_green(self.frame, green) and match_color_points(self.frame, (white,))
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
        probe = Probe(REWARD_ANIMATION_PROBE_S)
        previous = None
        previous_frame = None
        continue_taps = 0
        while time.monotonic() < probe.deadline:
            if not resume:
                self.page = self.capture(timeout=probe.deadline-time.monotonic()) or self.read(s.HEADER)
            resume = False
            action = self.reward_action()
            if self.page == s.CONFIRM:
                raise Stop('结算误入巡演确认页')
            # 活动 Pt 页沿用道具页的「繼續」，只比较卡片区，避开顶部彩带。
            is_continue = action == ('繼續', s.CLOSE)
            if action and (action != previous or (
                    is_continue and previous_frame is not None and continue_taps < 4
                    and previous_frame.shape == self.frame.shape == (1280, 720, 3)
                    and frame_diff_score(previous_frame, self.frame, roi=(40, 440, 640, 640)) >= .04)):
                self.page, roi = action
                self.tap(roi)
                previous = action
                previous_frame = self.frame
                continue_taps = continue_taps + 1 if is_continue else 0
                probe.reset(advanced=True)
                continue
            if not action and previous and self.page == s.HUB:
                return
            if not action and self.page != s.HUB:
                probe.unknown(self, extend_wait=False)
            else:
                probe.reset()
            time.sleep(.15)
        raise Stop('巡演结算动画或按钮等待超时，不重放输入', Status.RECOVERABLE if previous else Status.NEEDS_REVIEW)

    def commit_guard(self):
        if self.cfg['dry_run']:
            raise Stop('dry_run 拦截：已核验巡演槽位与配置，开始/领取前停手', Status.SKIPPED)
        if not self.cfg['enabled'] or not (NationwideTourPlugin.verified is True or self.ctx.allow_unverified is True):
            raise Stop('巡演未验证或未启用', Status.SKIPPED)

    def slots(self):
        deadline = time.monotonic() + 5.0
        status = Status.NEEDS_REVIEW if self.committed else Status.RECOVERABLE
        while True:
            self.ctx.check_cancelled()
            if self.page == s.HUB and (slots := self.read_slots()) is not None:
                self.committed = False
                return slots
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Stop('槽位或倒计时无法核实', status)
            time.sleep(min(.2, remaining))
            if time.monotonic() >= deadline:
                raise Stop('槽位或倒计时无法核实', status)
            self.page = self.capture(s.HUB, timeout=deadline-time.monotonic()) or self.read(s.HEADER)

    def read_slots(self):
        done, empty, timers = [], [], []
        for i, (banner, blank, clock) in enumerate(s.SLOTS):
            if self.spec == s.TOUR_HUB:
                complete, vacant = self.slot_hit(s.DONE[i]), self.slot_hit(s.EMPTY[i])
            else:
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
            elif self.spec == s.TOUR_HUB and not complete and not vacant and seconds == 0:
                # 漫画淡出时倒计时可能先于完成徽章可读，仍须检查后槽矛盾。
                continue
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
        self.next_slot = now_local() + timedelta(seconds=min(timers)+30) if timers else None
        if not done and not empty:
            raise Stop('巡演进行中', Status.WAITING, self.next_slot)
        if self.cfg['venue_mode'] == 'specific' and not self.targets and timers and not done:
            raise Stop('指定场地已派发', Status.WAITING, self.next_slot)
        return done, empty

    def slot_hit(self, spec):
        # 目录帧已由 ui_loop 过红线，槽位只需局部灰度。
        if self.spec == s.TOUR_HUB and hasattr(self.engine, 'matcher') and isinstance(self.engine.matcher, TemplateMatcher):
            return self.engine.matcher.match_screen(self.frame, spec) is not None
        hit = self.engine.match(self.frame, (spec,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            raise Stop(hit.screen_id, Status.BLOCKED_REDLINE)
        return hit is not None and hit.screen_id == spec.screen_id

    def ready(self, spec):
        if self.spec:
            return self.spec == spec
        return self.read(s.PICK) == '前往選擇賽馬娘' if spec == s.TOUR_OPTIONS else self.read(s.NEXT) == '繼續'

    def choose_venue(self):
        mode = self.cfg['venue_mode']
        start = self.cursor if mode == 'sequence' else 0
        occupied = set()
        for offset in range(len(s.CARDS)):
            index = (start + offset) % len(s.CARDS)
            card = s.CARDS[index]
            # 已派遣场地会灰掉，但仍能准确读出名称。
            if not match_color_points(self.frame, (s.CARD_LIGHTS[index],)):
                if mode == 'specific' and self.next_slot:
                    occupied.add(self.read(card).removesuffix('賽場'))
                continue
            venue = self.read(card).removesuffix('賽場')
            if venue in s.VENUES and (mode != 'specific' or venue in self.targets):
                return index, card, venue
        if self.next_slot and mode == 'specific' and self.targets <= occupied:
            raise Stop('指定场地已派发', Status.WAITING, self.next_slot)
        raise Stop('未识别目标场地', Status.RECOVERABLE)

    def check_bond_order(self):
        # 只信任游戏内亲密度升序且列表在顶端的实帧；同等级进度条无法靠等级数字区分。
        ordered = (self.spec == s.TOUR_TEAM and self.slot_hit(s.BOND_ORDER)) or (
            self.read((414, 889, 78, 34)) == '親密度' and self.read((603, 889, 51, 34)) == '升序')
        if (not ordered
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
        if not (self.spec == s.TOUR_TEAM and self.slot_hit(s.TEAM_RESET)) and self.read(reset).replace(' ', '') != '重置':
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
        self.venue = venue
        self.advance(card, s.MAP, venue)
        if not self.ready(s.TOUR_DETAIL):
            raise Stop('场地未确认')
        self.advance(s.NEXT, s.OPTIONS)
        self.name = name = self.read(s.OPTION)
        self.duration = duration = parse_remaining_seconds(self.read(s.DURATION))
        if not name.startswith(f'【{venue}賽場】') or not duration or not self.ready(s.TOUR_OPTIONS):
            raise Stop('场地、选项或时长不明')
        self.ctx.log(f'{name} duration_s={duration}')
        self.advance(s.PICK, s.TEAM)
        self.count = count = self.read(s.SELECTED)
        if not re.fullmatch('[1-9]', count) or count != self.read(s.CAPACITY):
            raise Stop('人数未满或不清')
        if self.read(s.TUTORIAL) == '繼續' or not self.ready(s.TOUR_TEAM):
            raise Stop('无法核实选人页继续按钮')
        if self.cfg['member_mode'] == 'lowest_bond':
            self.select_lowest()
            if not self.ready(s.TOUR_TEAM):
                raise Stop('无法核实选人页继续按钮')
        self.advance(s.NEXT, s.CONFIRM)
        # 标题比下方确认面板先到，空读时只刷新画面，不重放继续。
        for attempt in range(5):
            selected = self.read(s.NAME)
            if self.spec == s.TOUR_CONFIRM:
                verified = True
            else:
                question, button = self.read(s.QUESTION), self.read(s.START)
                verified = question == '要以此內容開始巡演嗎?' and button in ('開始', '開始!')
                if question and button and not verified:
                    raise Stop('确认页问题或开始按钮不符')
            if verified and selected:
                break
            if attempt < 4:
                self.observe(s.CONFIRM, timeout_s=3)
        if not verified or selected != name:
            raise Stop(f'确认页与所选巡演不符：{selected!r}')
        self.commit_guard()
        self.committed = True
        self.tap(s.START)
        self.observe(s.HUB)
        if self.cfg['venue_mode'] != 'auto':
            self.pending = blank, venue, index

    def run(self):
        self.observe()
        if self.page == s.CONFIRM:
            self.commit_guard()
            raise Stop('确认页缺少所选巡演上下文')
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
                self.committed = True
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
    except (Stop, RedlineViolationError) as stop:
        status, reason, next_run = stop.result if isinstance(stop, Stop) else (Status.BLOCKED_REDLINE, str(stop), None)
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
