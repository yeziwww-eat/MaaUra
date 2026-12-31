from time import monotonic, sleep

from maaura.core.text_norm import normalize_for_match, parse_int
from maaura.tasks._base import ColorPoint, ScreenAnchor, ScreenSpec, TaskStatus
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.matcher import color_ratio_in_roi, match_color_points
from maaura.vision.redline import (RedlineKind, RedlineVerdict, RedlineViolationError,
                                 check_redline_screen, check_spend_guard)


def _spec(name, image, roi, threshold=0.90, offset=(6, 6)):
    return ScreenSpec('train.' + name, (ScreenAnchor(f'train/{image}.png', roi, threshold, offset=offset),))


TRAIN_MODE = _spec('mode', 'mode_title', (220, 35, 280, 75))
TRAIN_PANEL = _spec('panel', 'train_panel', (360, 785, 310, 95))
TRAIN_HISTORY = _spec('history', 'history_title', (70, 6, 560, 92))
TRAIN_END = _spec('end_confirm', 'train_end', (0, 0, 240, 56))
SKILL_PAGE = _spec('skill_page', 'skill_page', (0, 0, 190, 56))
TRAIN_EVO = _spec('evo', 'train_evo', (235, 1082, 255, 56))
TRAIN_AWAKEN = _spec('awaken', 'awaken_warn', (190, 1092, 350, 44))
# 分数变化使正例只有 0.803，次高仅 0.276；结果页也有主页签，必须先匹配评价。
TRAIN_RANK = _spec('rank', 'train_rank', (300, 640, 400, 110), 0.78)


def _color(image, roi):
    return ScreenAnchor(f'train/{image}.png', roi, .90, offset=(6, 6), color_tolerance=40.)


CONTINUE = _color('continue_btn', (285, 1050, 150, 55))
SCENARIO = ScreenSpec('train.scenario', (_color('scenario_title', (17, 160, 98, 33)), CONTINUE))
INHERIT = ScreenSpec('train.inherit', (_color('inherit_title', (17, 160, 158, 33)), CONTINUE))
INHERIT_TITLE = ScreenSpec('train.inherit_title', INHERIT.anchors[:1])
SCENARIO_TITLE = ScreenSpec('train.scenario_title', SCENARIO.anchors[:1])
SUPPORT = ScreenSpec('train.support', (_color('support_title', (17, 160, 98, 33)),))
SUPPORT_READY = ScreenSpec('train.support_ready', (*SUPPORT.anchors, _color('support_start_btn', (310, 1050, 166, 55))))
SCHEDULE_PROMPT = ScreenSpec('train.schedule_prompt', (_color('schedule_prompt_title', (210, 390, 300, 48)),))
FINAL_TITLE = ScreenSpec('train.final_title', (_color('auto_confirm_title', (285, 42, 150, 46)),))
EDITOR = ScreenSpec('train.editor', (_color('schedule_editor_title', (271, 42, 178, 46)),))
SCHEDULE_LIST = ScreenSpec('train.my_schedule', (_color('schedule_list_title', (271, 42, 178, 46)),))
GRADE = ScreenSpec('train.grade', (_color('grade_title', (183, 13, 354, 88)),
                                   _color('result_continue_btn', (285, 1150, 150, 55))))
GRADE_TITLE = ScreenSpec('train.grade_title', GRADE.anchors[:1])
FACTOR = ScreenSpec('train.factor_title', (_color('factor_title', (183, 13, 354, 88)),))
PASS_NOTICE = ScreenSpec('train.pass_notice', (_color('pass_notice_title', (223, 390, 274, 48)),
                                               _color('pass_cancel_btn', (130, 805, 145, 55))))
COLOR_SCREENS = (SCENARIO, INHERIT, SUPPORT_READY, SUPPORT, SCHEDULE_PROMPT, FINAL_TITLE,
                 EDITOR, SCHEDULE_LIST, GRADE, FACTOR, PASS_NOTICE, INHERIT_TITLE, SCENARIO_TITLE, GRADE_TITLE)
SCREENS = (TRAIN_MODE, TRAIN_PANEL, TRAIN_HISTORY, TRAIN_END, SKILL_PAGE, TRAIN_EVO, TRAIN_AWAKEN,
           TRAIN_RANK, *COLOR_SCREENS)
# 宽框会切掉数字上沿并混入进度条，导致到期的 0:00:00 不可读。
REMAINING = (532, 691, 100, 34)
# 三横线无文字锚点，只能在同帧核实训练中后阶梯微偏点击。
MENU_ICON_POINTS = ((638, 1225), (638, 1218), (634, 1230), (642, 1222))
DEFAULT_AUTO_TRAIN_MINUTES = 50
PLUS = (630, 555, 44, 460)
# TP 在 (236–246,1093) 附近，禁止扩到上行金币余额。
TP_LINE = (220, 1080, 320, 54)
HALL_WORDS = ('殿堂赛马娘上限', '数量已达上限')
RENTAL_CANCEL = (210, 830)
INHERIT_ROW = (35, 925, 650, 60)
RESET, AUTO_SELECT = (132, 955), (586, 955)
RENTAL_BOX, RENTAL_TOGGLE = (250, 695, 42, 40), (271, 715)
AUTO_OK = (410, 805, 215, 55)
DECK_TITLE, DECK_DOTS = (30, 204, 340, 48), (265, 976, 190, 14)
DECK_ARROW = {'prev': (28, 571), 'next': (693, 571)}
AUTO_TABS, AUTO_TAB = (10, 185, 700, 60), (528, 215)
SCHEDULE_EDIT, MY_SCHEDULE, SCHEDULE_CLOSE = (626, 613), (625, 1086), (359, 1180)
SCHEDULE_CARDS = (35, 380, 650, 668)
PROMPT_CANCEL, PROMPT_OK = (201, 833), (517, 833)
GOLD_COST, GOLD_BALANCE = (193, 1042, 155, 35), (503, 1042, 161, 35)
SCENARIO_PREV = (26, 584)
SCENARIO_PAGE_ROI = (310, 999, 100, 29)
SCENARIO_INFO_ROI = (85, 680, 550, 230)
# 三横线会被识别成「升序三」；省略说明与顶部筛选是不同开关。
SORT_ORDER_ROI = (610, 976, 43, 31)
COMPACT_ROI = (20, 963, 160, 53)
# 旧版余额中心在 (555,404)，新版可能下移，不能包含下方技能价格。
SKILL_PT_ROI = (180, 375, 510, 165)
SKILL_LIST = (60, 555, 620, 420)
OK, DESC = (516, 1180), (644, 996)
DECIDE, CLOSE, BACK, LEAVE = (378, 1078), (359, 833), (80, 1169), (517, 833)


class Review(RuntimeError):
    pass


class Recoverable(RuntimeError):
    pass


class ServiceNotice(RuntimeError):
    def __init__(self, kind):
        super().__init__(kind)
        self.status = {'common.maintenance': TaskStatus.MAINTENANCE,
                       'common.app_update': TaskStatus.APP_UPDATE_REQUIRED}[kind]


def is_end_skill_btn_ready(frame):
    # 避开居中文字；局部高亮不能代替整条按钮已亮的判据。
    points = (ColorPoint(x, 1063, (57, 207, 224), 60) for x in (111, 302))
    return any(match_color_points(frame, (p,)) for p in points) and color_ratio_in_roi(
        frame, (95, 1056, 225, 20), lambda b, g, r: (b > 175) & (g > 150) & (g-r > 65)) > .65


def reject_destructive(text):
    if any(w in text for w in ('放棄', '放弃', '刪除', '删除', '转籍')):
        raise Review('疑似不可逆操作，停止培育')


def protected_page(text):
    return any(w in text.replace('後', '后') for w in (
        '最后确认', '开始自主训练', '因子', '再次', '培育结束', '技能進化', '技能进化', '觉醒', '覺醒',
        '自主训练中', '消耗', '租借', '殿堂', '技能pt'))


def fallback_dismiss(ctx, frame, *, reason='train_unknown', expected_semantics=()) -> str:
    decision = classify_unknown_screen(frame, engine=ctx.engine, expected_semantics=expected_semantics,
                                       redline_specs=COMMON_REDLINE_SPECS, runtime_root=ctx.runtime_root)
    if decision.action == 'abort_redline':
        raise RedlineViolationError(RedlineVerdict(True, RedlineKind.NONE, reason=decision.reason))
    if decision.action == 'service_notice':
        if decision.service_kind in ('common.maintenance', 'common.app_update'):
            raise ServiceNotice(decision.service_kind)
        raise Recoverable(decision.reason)
    if decision.action == 'wait':
        return 'wait'
    if decision.action in ('tap_dismiss', 'tap_target') and decision.target_pos is not None:
        label = normalize_for_match(decision.matched_label)
        if any(w in label for w in ('放棄', '放弃', '刪除', '删除', '结束', '开始', '确认', '再次', '转籍')):
            return 'unknown'
        if 1090 <= decision.target_pos[1] <= 1265:
            return 'unknown'
        tap(ctx, f'train.fallback.{decision.matched_label}', decision.target_pos)
        ctx.log(f'{reason}: {decision.reason} {decision.target_pos}')
        return 'tapped'
    return 'unknown'


class OpeningWatch:
    def __init__(self, now):
        self.last_action = now
        self.deadline = now + 12
        self.misses = self.dismissals = 0
        self.protected = False

    def progress(self, now):
        self.last_action, self.deadline = now, now + 20
        self.misses = 0

    def unknown(self, ctx, frame, now):
        self.misses += 1
        if self.protected or self.misses < 3 or now - self.last_action < 3:
            return
        self.misses = 0
        outcome = fallback_dismiss(ctx, frame, reason='train_opening_unknown')
        if outcome == 'tapped':
            self.dismissals += 1
            if self.dismissals >= 5:
                raise Recoverable('开局非消费弹窗反复出现')
            self.progress(now)
        elif outcome == 'wait':
            # 每次动作最多宽限至 35 秒，黑屏不能无限续期。
            self.deadline = max(self.deadline, min(now + 5, self.last_action + 35))


def identify(ctx, frame, specs):
    hit = ctx.engine.match(frame, specs, redline_specs=COMMON_REDLINE_SPECS)
    if hit and hit.is_redline:
        raise RedlineViolationError(check_redline_screen(hit.screen_id))
    return next((s for s in specs if hit and s.screen_id == hit.screen_id), None)


def observe(ctx, specs):
    ctx.check_cancelled()
    frame = ctx.engine.capture(tag='train')
    return frame, identify(ctx, frame, specs)


def continue_page(ctx, source, targets):
    # 仅标题与亮绿按钮同时命中的非消费页允许补点，目标页原帧交还业务护栏。
    point = {INHERIT: (360, 1078), GRADE: (360, 1178)}[source]

    def recover(frame):
        text, _ = read(ctx, frame, (0, 0, 720, 270), (0, 270, 720, 695), (0, 965, 720, 315))
        reject_destructive(text)
        if protected_page(text):
            raise Review('过场遇到受保护页面，拒绝兜底')
        # 通用分类器前额外过滤培育危险带；fallback_dismiss 已自行记步。
        fallback_dismiss(ctx, frame, reason='train_transition')
        return False

    outcome = ctx.navigator.ui_loop(
        targets, handlers=((source, lambda hit, frame: point),), safe_popups=((PASS_NOTICE, (201, 833)),),
        gentle_recover=recover, max_gentle_attempts=7, click_interval_s=2.5,
        fallback_after_s=3, stuck_timeout_s=20, cancel_event=ctx.cancel_event, runtime_root=ctx.runtime_root)
    ctx.check_cancelled()
    if outcome.status == 'service_notice' and outcome.service_kind in ('common.maintenance', 'common.app_update'):
        raise ServiceNotice(outcome.service_kind)
    if outcome.status != 'matched':
        raise Recoverable(f'{source.screen_id} 非消费过场未收敛：{outcome.reason}')
    return outcome.frame, next(t for t in targets if t.screen_id == outcome.match.screen_id)


def read(ctx, frame, *regions):
    # 多行弹窗和费用需要独立文字框；单行倒计时仍走纯识别。
    items = tuple(i for roi in regions for i in ctx.engine.ocr_roi(frame, roi, only_rec=False))
    text = normalize_for_match(''.join(i.text for i in items))
    verdict = check_spend_guard(text)
    if verdict.blocked:
        raise RedlineViolationError(verdict)
    return text, items


def is_grade(items):
    # URA 无进化时先出现等级页，尚无「主要獲勝經歷」模板。
    return (any(i.score >= .9 and i.text == '培育等級' and i.box[1] < 100 for i in items)
            and any(i.score >= .9 and i.text == '評價分數' and 600 <= i.box[1] <= 660 for i in items))


def settlement_score(ctx, frame, spec, text, items):
    if '赛馬娘詳情' in text and '培育資訊' in text:
        score = parse_int(ctx.engine.ocr_roi_text(frame, (91, 265, 104, 27)).replace(',', ''))
        if score is not None:
            return score
    if is_grade(items):
        values = [i.text for i in items if i.score >= .9 and 320 <= i.box[0] <= 400 and 600 <= i.box[1] <= 660]
        if len(values) == 1 and (score := parse_int(values[0].replace(',', ''))) is not None:
            return score
    if spec == TRAIN_RANK:
        return parse_int(ctx.engine.ocr_roi_text(frame, (300, 525, 390, 110)))


def settlement(ctx, frame):
    # 奖励标题和宝石数量可能分在两块，必须合并后检查消费动词。
    # 无人岛结尾的按钮跨过 y=905，分割会同时截断「前往主頁面」与「再次培育」。
    return read(ctx, frame, (0, 0, 720, 205), (45, 300, 630, 665), (25, 965, 670, 290))


def tap(ctx, spec, pos):
    ctx.check_cancelled()
    ctx.engine.tap(*pos, asserted_screen=spec.screen_id if isinstance(spec, ScreenSpec) else spec,
                   allow_danger_band=1090 <= pos[1] <= 1265)
    ctx.navigator.record_step()


def wait(ctx, specs=(), *, word='', roi=None, timeout=8):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        frame, spec = observe(ctx, specs)
        if (not specs or spec) and (not word or normalize_for_match(word) in read(ctx, frame, roi)[0]):
            return frame, spec
        sleep(0.12)
    raise Review(f'未确认 {word or [s.screen_id for s in specs]}')


def button(items, label, *, wait_missing=False):
    target = normalize_for_match(label).rstrip('!！')
    boxes = [i.box for i in items if normalize_for_match(i.text).rstrip('!！') == target]
    if not boxes and wait_missing:
        return None
    if len(boxes) != 1:
        raise Review(f'{label} 按钮不唯一')
    x, y, w, h = boxes[0]
    return x + w // 2, y + h // 2
