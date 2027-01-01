from dataclasses import dataclass
from time import monotonic, sleep
from typing import Literal

from maaura.core.text_norm import normalize_for_match, parse_ratio
from maaura.tasks._base import TaskResult
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.train import guards as g
from maaura.tasks.train import screens as s
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.matcher import color_ratio_in_roi, frame_diff_score


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    id: str
    index: int
    label: str
    keywords: tuple[str, ...]


LATEST_SCENARIO_ID = 'latest'
SCENARIOS: tuple[ScenarioSpec, ...] = (
    ScenarioSpec('ura_1', 1, '第 1 剧本 · 新設立！URA 決勝系列賽',
                 ('ura', '决胜系列赛', '新设立')),
    ScenarioSpec('aoharu_2', 2, '第 2 剧本 · 青春盃～閃耀吧，團隊的羈絆～',
                 ('青春杯', '团队的羁绊', '闪耀吧')),
    ScenarioSpec('mant_3', 3, '第 3 剧本 · Make a new track!!～巔峰盃開跑～',
                 ('makeanewtrack', '巅峰杯', '开跑')),
    ScenarioSpec('grand_live_4', 4, '第 4 剧本 · 我們的 Grand Live',
                 ('grandlive', '系起', '照亮', '我们的grand')),
    ScenarioSpec('grand_masters_5', 5, '第 5 剧本 · Grand Masters -繼承者們-',
                 ('grandmasters', '继承者', '三女神')),
    ScenarioSpec('larc_6', 6, '第 6 剧本 · Reach for the stars 凱旋門賞計畫',
                 ('reachforthestars', '凯旋门', 'larc')),
    ScenarioSpec('uaf_7', 7, '第 7 剧本 · U.A.F. Ready GO!',
                 ('uaf', 'readygo', '运动员')),
    ScenarioSpec('food_8', 8, '第 8 剧本 · 收穫！滿腹！大豐食祭',
                 ('大丰食祭', '收获', '满腹')),
    ScenarioSpec('mech_9', 9, '第 9 剧本 · 打造夢想的機械賽馬娘',
                 ('机械赛马娘', '打造梦想', 'st2')),
    ScenarioSpec('legends_10', 10, '第 10 剧本 · The Twinkle Legends',
                 ('twinklelegends', 'thetwinkle')),
    # 艺术字「島」实测会误读为「鳥」，保留副标题和首行介绍作独立证据。
    ScenarioSpec('island_11', 11, '第 11 剧本 · 歡迎來到無人島',
                 ('designyourisland', '无人岛计画', '无人岛计划', '突如其来的无人', '欢迎来到')),
)
SCENARIO_BY_ID: dict[str, ScenarioSpec] = {spec.id: spec for spec in SCENARIOS}
VALID_SCENARIO_IDS: frozenset[str] = frozenset((*SCENARIO_BY_ID, LATEST_SCENARIO_ID))
_SIMPLIFIED = str.maketrans(
    '無島計畫來歡決勝設盃閃團隊羈絆巔開繫現們繼凱門賞運動員穫滿豐夢機賽馬傳說',
    '无岛计画来欢决胜设杯闪团队羁绊巅开系现们继凯门赏运动员获满丰梦机赛马传说',
    ".'’",
)


def normalize_scenario_text(text: str) -> str:
    return normalize_for_match(text).translate(_SIMPLIFIED)


def scenario_options() -> list[dict[str, str]]:
    return [dict(label='自动选择最新剧本', value=LATEST_SCENARIO_ID),
            *(dict(label=spec.label, value=spec.id) for spec in reversed(SCENARIOS))]


def _fixed_spec(scenario_id: str) -> ScenarioSpec:
    if scenario_id not in SCENARIO_BY_ID:
        raise ValueError(f'scenario={scenario_id!r} 应为 {sorted(VALID_SCENARIO_IDS)} 之一')
    return SCENARIO_BY_ID[scenario_id]


def matches_scenario(page: tuple[int, int] | None, info_text: str, scenario_id: str) -> bool:
    if scenario_id == LATEST_SCENARIO_ID:
        return page is not None and page[0] == page[1] >= 1
    spec = _fixed_spec(scenario_id)
    # 1/11 也是 11/11 的子串，且新剧本只改变总页数。
    if page is None or not 1 <= page[0] == spec.index <= page[1]:
        return False
    info = normalize_scenario_text(info_text)
    return any(word in info for word in spec.keywords)


def choose_carousel_direction(page: tuple[int, int] | None, scenario_id: str) -> Literal['next', 'prev']:
    if page is None or not 1 <= page[0] <= page[1]:
        return 'prev'
    cur, total = page
    target = total if scenario_id == LATEST_SCENARIO_ID else min(_fixed_spec(scenario_id).index, total)
    forward, backward = (target - cur) % total, (cur - target) % total
    return 'next' if forward <= backward else 'prev'


LOADED_TITLES = ('竞赛預約完畢', '參加竞赛設定完成')
SCHEDULE_OVERLAYS = (*LOADED_TITLES, '确认載入我的赛程表', '要載入這份我的赛程表', '已載入我的赛程表')
SCENARIO_NEXT = (694, 584)
# 2.30.5 宽底栏活动角标会拉低绿钮置信度。
CONTINUE_ROI = (210, 1025, 300, 100)


class Carousel:
    def __init__(self):
        self.turns = 0
        self.previous = None

    def select(self, ctx, frame):
        x, y, w, h = s.SCENARIO_INFO_ROI
        crop = frame[y:y+h, x:x+w]
        page = normalize_for_match(ctx.engine.ocr_roi_text(frame, s.SCENARIO_PAGE_ROI))
        if self.previous is not None:
            old_page, old_crop = self.previous
            if page == old_page and frame_diff_score(old_crop, crop) < .012:
                return False
        ratio = parse_ratio(page)
        scenario = ctx.settings['scenario']
        info = '' if scenario == LATEST_SCENARIO_ID else s.read(ctx, frame, s.SCENARIO_INFO_ROI)[0]
        if matches_scenario(ratio, info, scenario):
            return True
        limit = max(12, ratio[1] + 2) if ratio else 12
        if self.turns >= limit:
            raise s.Review('未找到目标剧本')
        self.previous = page, crop.copy()
        self.turns += 1
        arrow = SCENARIO_NEXT if choose_carousel_direction(ratio, scenario) == 'next' else s.SCENARIO_PREV
        s.tap(ctx, 'train.scenario', arrow)
        return False


def setup_action(header, text, footer, seen):
    if '培育剧本一览' in header.replace('劇', '剧').replace('覽', '览'):
        return 'scenario_list', '關閉', (200, 1130, 320, 100)
    scenario = '选择剧本' in header.replace('劇', '剧')
    if not scenario and ('', '培育') not in seen and ('scenario', '繼續') not in seen:
        return None
    if ('support', '開始培育！') in seen and '确认載入我的赛程表' in text and '要載入這份我的赛程表' in text:
        return 'schedule', '決定', (400, 770, 220, 110)
    if any(t in text for t in LOADED_TITLES) and '已載入我的赛程表' in text:
        return 'loaded', '關閉', (260, 770, 200, 105)
    if scenario:
        return 'scenario', '繼續', CONTINUE_ROI
    for name, page, previous in (('选择培育赛馬娘', 'character', 'scenario'), ('选择继承赛馬娘', 'inherit', 'character')):
        if (previous, '繼續') in seen and name in header and '继续' in footer:
            return page, '繼續', CONTINUE_ROI
    if '編組支援' in header and ('inherit', '繼續') in seen:
        return 'support', '開始培育！', (230, 1000, 270, 145)


def _at(items, label, point, radius=55):
    matches = [i for i in items if i.score >= .9 and normalize_for_match(i.text) == normalize_for_match(label)]
    if len(matches) != 1:
        return False
    x, y, w, h = matches[0].box
    return abs(x+w//2-point[0]) <= radius and abs(y+h//2-point[1]) <= 32


class Opening:
    def __init__(self, ctx, payload, watch):
        self.ctx, self.payload = ctx, payload
        self.inherit = ctx.settings['inherit_mode']
        self.deck = ctx.settings['support_deck']
        self.schedule = ctx.settings['schedule_mode']
        self.policy_clicked = False
        self.requested = self.accepted = self.switched = False
        self.toggles = self.turns = 0
        self.last_deck = None
        self.confirm_ready_at = None
        self.watch = watch
        self.carousel = Carousel()
        self.retried_home = False

    def continue_ready(self, frame, text, items):
        edges, edge_items = s.read(self.ctx, frame, (0, 0, 720, 210), (35, 925, 650, 320))
        # 原正文与页脚恰好切断两钮，保留原红线文本并同帧补读完整按钮。
        extra, dialog = s.read(self.ctx, frame, (45, 270, 630, 710))
        if g.is_continue_career_dialog(frame, edges + text + extra, dialog):
            return True
        if sum(normalize_for_match(i.text) == '继续' for i in dialog) > 1:
            raise s.Review('继续培育按钮不唯一')
        # 灰色删除入口先于双按钮淡入，不据此判定为删除确认。
        s.reject_destructive(normalize_for_match(''.join(
            i.text for i in (*edge_items, *items, *dialog)
            if not (i.box[0] >= 360 and i.box[1] < 400 and i.text in ('刪除資料', '删除资料')))))
        return False

    def dialog(self, frame, text, items, seen, now):
        self.watch.protected = True
        if '继续培育' in text:
            if not self.continue_ready(frame, text, items):
                return False
            if self.ctx.settings['dry_run']:
                return TaskResult(Status.SKIPPED, '演练模式跳过继续培育弹窗', payload=self.payload)
            key = ('continue_career', '繼續')
            if key in seen:
                if now - self.watch.last_action > 8:
                    raise s.Review('继续培育弹窗点击未生效')
                return False
            seen.add(key)
            s.tap(self.ctx, 'train.continue_career', (520, 920))
            return True
        self.watch.misses = 0
        before = self.toggles, self.accepted
        if result := self.handle_rental(frame, text, items):
            return result
        return before != (self.toggles, self.accepted)

    def handle_rental(self, frame, text, items):
        if self.accepted:
            return
        if not self.requested or self.inherit not in ('auto', 'auto_with_rental'):
            s.tap(self.ctx, 'train.rental', s.RENTAL_CANCEL)
            return TaskResult(Status.SKIPPED, '已取消租借')
        if not g.is_auto_select_ok_ready(frame, text, items):
            return
        checked = g.is_rental_checkbox_checked(frame)
        if checked is (self.inherit == 'auto_with_rental'):
            s.tap(self.ctx, 'train.auto_select', s.PROMPT_OK)
            self.accepted = True
            self.payload['inherit_applied'] = self.inherit
        elif checked is None or self.toggles >= 2:
            s.tap(self.ctx, 'train.rental', s.PROMPT_CANCEL)
            if self.inherit == 'auto':
                raise s.Review('自动选择未能关闭租借勾选，已取消防花金币')
            raise s.Review('无法确认租借勾选，已取消')
        else:
            s.tap(self.ctx, 'train.rental', s.RENTAL_TOGGLE)
            self.toggles += 1
            # 动画残影不能作为再次反转的依据，仍需外层重新确认弹窗再点 OK。
            until = monotonic() + 1.2
            while (remaining := until - monotonic()) > 0:
                sleep(min(.15, remaining))
                current = g.is_rental_checkbox_checked(s.observe(self.ctx, ())[0])
                if current is not None and current != checked:
                    break

    def prepare(self, page, frame):
        if page == 'scenario':
            turns = self.carousel.turns
            if not self.carousel.select(self.ctx, frame):
                return self.carousel.turns != turns
        if page == 'inherit' and self.inherit != 'keep' and not self.accepted:
            if self.requested:
                return False
            clear = self.inherit == 'clear'
            label, point = ('重置', s.RESET) if clear else ('自動選擇', s.AUTO_SELECT)
            if not _at(s.read(self.ctx, frame, s.INHERIT_ROW)[1], label, point):
                return False
            s.tap(self.ctx, 'train.inherit', point)
            self.requested = True
            if clear:
                self.accepted = True
                self.payload['inherit_applied'] = 'clear'
            return True
        if page == 'support' and self.deck:
            deck = g.detect_support_deck(frame, '') or g.detect_support_deck(
                frame, self.ctx.engine.ocr_roi_text(frame, s.DECK_TITLE))
            if not deck or deck[0] == self.last_deck:
                return False
            current, total = deck
            if current != self.deck:
                if self.turns >= 12 or self.deck > total:
                    raise s.Review('未找到目标支援牌组')
                direction = g.choose_deck_direction(current, self.deck, total)
                s.tap(self.ctx, 'train.support', s.DECK_ARROW[direction])
                self.last_deck = current
                self.turns += 1
                return True
            self.payload['support_deck_selected'] = current

    def prompt(self, text, items, seen):
        if ('schedule', '取消') in seen or ('schedule', '決定') in seen:
            return False
        accept = self.schedule == f'slot_{g.parse_schedule_slot(text)}'
        label, point = ('決定', s.PROMPT_OK) if accept else ('取消', s.PROMPT_CANCEL)
        if not _at(items, label, point):
            return False
        s.tap(self.ctx, 'train.schedule', point)
        seen.add(('schedule', label))
        if accept or self.schedule == 'skip':
            self.payload['schedule_applied'] = self.schedule
        return True

    def navigate(self, frame, spec, seen):
        if spec in (s.INHERIT_TITLE, s.SCENARIO_TITLE):
            return False
        if spec == s.SCENARIO:
            if ('scenario', '繼續') in seen:
                return False
            if (changed := self.prepare('scenario', frame)) is not None:
                return changed
            s.tap(self.ctx, spec, s.DECIDE)
            seen.add(('scenario', '繼續'))
            return True
        if spec == s.INHERIT:
            if (changed := self.prepare('inherit', frame)) is not None:
                return changed
            frame, spec = s.continue_page(self.ctx, spec, (s.SUPPORT_READY, s.SUPPORT))
            seen.add(('inherit', '繼續'))
        if (changed := self.prepare('support', frame)) is not None:
            return changed
        if spec != s.SUPPORT_READY or g.is_support_start_disabled(frame):
            return False
        s.tap(self.ctx, spec, (390, 1078))
        seen.add(('support', '開始培育！'))
        return True

    def advance(self, frame, spec, header, text, items, footer, buttons, seen, now) -> bool | None:
        # 连接常需 4～6 秒，过早补点会在切页瞬间打开劇本一覽。
        if (spec == COMMON_HOME and not self.retried_home and seen == {('', '培育')}
                and now - self.watch.last_action >= 8):
            s.tap(self.ctx, spec, s.button((*items, *buttons), '培育'))
            self.retried_home = True
            return True
        action = setup_action(header, text, footer, seen)
        if action:
            if action[0] == 'schedule' and self.schedule != 'auto_load':
                return self.prompt(text, items, seen)
            return _advance(self.ctx, frame, action, seen, self)
        label = next_label(spec, seen, header, footer)
        # 未知页才交给诊断；已识别但按钮尚未就绪或已点过时只等下一帧。
        if not label:
            return None
        key = (header if label == '下一步' else '', label)
        if key in seen:
            return False
        s.tap(self.ctx, spec or 'train.setup', s.button((*items, *buttons), label))
        seen.add(key)
        if len(seen) > 10:
            raise s.Review('开局页面未收敛')
        return True

    def policy_ready(self, frame, items):
        policy = self.ctx.settings['auto_policy']
        if policy == 'keep':
            return True
        labels = {'balance': '平衡', 'stamina': '持久力', 'sprint': '短距離'}
        visible = [i for i in items if i.score >= .90]
        if not any('方針' in i.text or '方针' in i.text for i in visible):
            raise s.Review('未核实自主训练方针')
        points = {k: s.button(visible, label) for k, label in labels.items()}
        if not all(70 <= x <= 650 and 270 <= y <= 920 for x, y in points.values()):
            raise s.Review('方针按钮位置异常')
        # 只认唯一亮绿选中态，切换后必须在新帧重新核实，避免动画残影导致重复点击。
        active = [k for k, (x, y) in points.items() if color_ratio_in_roi(
            frame, (max(0, x-95), max(0, y-40), 60, 60),
            lambda b, g, r: (g > 140) & (g > r+20) & (g > b+35)) > .12]
        if active == [policy]:
            self.payload['auto_policy_applied'] = policy
            return True
        if len(active) == 1 and not self.policy_clicked:
            s.tap(self.ctx, 'train.auto_confirm', points[policy])
            self.policy_clicked = True
        return False

    def ready(self, frame, text, items, footer, seen):
        if '开始自主训练培育' not in footer:
            if not self.switched and '开始培育' in footer and _at(
                    s.read(self.ctx, frame, s.AUTO_TABS)[1], '自主訓練培育', s.AUTO_TAB):
                s.tap(self.ctx, 'train.general', s.AUTO_TAB)
                self.switched = True
            return
        if self.schedule.startswith('slot_') and 'schedule_applied' not in self.payload:
            if '参赛行程表' in text.replace('參', '参') and _at(items, '編輯', s.SCHEDULE_EDIT):
                s.tap(self.ctx, 'train.auto_confirm', s.SCHEDULE_EDIT)
                _load_slot(self.ctx, int(self.schedule[-1]))
                self.payload['schedule_applied'] = self.schedule
            return
        if self.inherit != 'keep' and not self.accepted or self.deck and 'support_deck_selected' not in self.payload:
            raise s.Review('开局配置未完成，拒绝确认')
        if ('schedule', '決定') in seen and self.schedule == 'auto_load':
            self.payload['schedule_applied'] = 'auto_load'
        return self.policy_ready(frame, items)


def _load_slot(ctx, slot):
    opened = clicked = decided = loaded = closed = False
    swipes = 0
    deadline = monotonic() + 20
    while monotonic() < deadline:
        sleep(.15)
        frame, spec = s.observe(ctx, (s.SCHEDULE_PROMPT, s.EDITOR, s.SCHEDULE_LIST))
        text, items = s.read(ctx, frame, (45, 270, 630, 650))
        if spec == s.SCHEDULE_PROMPT or any(t in text for t in SCHEDULE_OVERLAYS):
            if clicked and not decided and '确认載入我的赛程表' in text and _at(items, '決定', s.PROMPT_OK):
                if g.parse_schedule_slot(text) != slot:
                    raise s.Review('载入确认的赛程表编号不一致')
                s.tap(ctx, 'train.schedule', s.PROMPT_OK)
                decided = True
            elif clicked and not loaded and '已載入我的赛程表' in text and _at(items, '關閉', s.CLOSE):
                s.tap(ctx, 'train.loaded', s.CLOSE)
                loaded = True
            continue
        title = () if spec else s.read(ctx, frame, (0, 0, 720, 210))[1]
        _, footer = s.read(ctx, frame, (35, 925, 650, 320))
        if not _at(footer, '關閉', s.SCHEDULE_CLOSE):
            continue
        if spec == s.EDITOR or _at(title, '參賽行程表', (360, 65)):
            if loaded:
                s.tap(ctx, 'train.editor', s.SCHEDULE_CLOSE)
                return
            if not opened and _at(footer, '我的賽程表', s.MY_SCHEDULE):
                s.tap(ctx, 'train.editor', s.MY_SCHEDULE)
                opened = True
        elif opened and not closed and (spec == s.SCHEDULE_LIST or _at(title, '我的賽程表', (360, 65))):
            if loaded:
                s.tap(ctx, 'train.my_schedule', s.SCHEDULE_CLOSE)
                closed = True
            elif not clicked:
                cards = s.read(ctx, frame, s.SCHEDULE_CARDS)[1]
                if pos := g.find_schedule_load_button(frame, cards, slot):
                    s.tap(ctx, 'train.my_schedule', pos)
                    clicked = True
                elif slot >= 3 and swipes < 3:
                    ctx.check_cancelled()
                    ctx.engine.swipe(360, 860, 360, 420, 350, asserted_screen='train.my_schedule')
                    ctx.navigator.record_step()
                    swipes += 1
                else:
                    s.tap(ctx, 'train.my_schedule', s.SCHEDULE_CLOSE)
                    raise s.Review(f'我的赛程表{slot}不可载入或为空')
    raise s.Review(f'未核实我的赛程表{slot}载入完成')


def _advance(ctx, frame, action, seen, opening):
    page, label, roi = action
    if (page, label) in seen:
        return False
    if (changed := opening.prepare(page, frame)) is not None:
        return changed
    if page == 'support' and g.is_support_start_disabled(frame):
        return False
    targets = s.read(ctx, frame, roi)[1]
    ready = [i for i in targets if i.score >= .90]
    # 标题可能先于按钮淡入；缺失时沿用外层截止时间，歧义仍立即停手。
    pos = s.button(ready, label, wait_missing=True)
    if pos is None:
        return False
    s.tap(ctx, 'train.' + page, pos)
    seen.add((page, label))
    return True


def next_label(spec, seen, header, footer):
    if spec == COMMON_HOME:
        return '培育'
    if spec == s.TRAIN_MODE:
        return '決定' if ('', '一般模式') in seen else '一般模式'
    if '下一步' in footer and any(w in header for w in ('培育赛馬娘', '继承', '支援卡')):
        return '下一步'
