from time import monotonic, sleep

from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import ScreenAnchor, ScreenSpec
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.redline import RedlineViolationError, check_redline_screen, check_spend_guard


def _spec(name, image, roi, threshold=0.90):
    return ScreenSpec('train.' + name, (ScreenAnchor(f'train/{image}.png', roi, threshold),))


TRAIN_MODE = _spec('mode', 'mode_title', (220, 35, 280, 75))
TRAIN_PANEL = _spec('panel', 'train_panel', (360, 785, 310, 95))
TRAIN_HISTORY = _spec('history', 'history_title', (70, 6, 560, 92))
TRAIN_END = _spec('end_confirm', 'train_end', (0, 0, 240, 56))
SKILL_PAGE = _spec('skill_page', 'skill_page', (0, 0, 190, 56))
TRAIN_EVO = _spec('evo', 'train_evo', (235, 1082, 255, 56))
TRAIN_AWAKEN = _spec('awaken', 'awaken_warn', (190, 1092, 350, 44))
# 分数变化使正例只有 0.803，次高仅 0.276；结果页也有主页签，必须先匹配评价。
TRAIN_RANK = _spec('rank', 'train_rank', (300, 640, 400, 110), 0.78)
SCREENS = (TRAIN_MODE, TRAIN_PANEL, TRAIN_HISTORY, TRAIN_END, SKILL_PAGE, TRAIN_EVO, TRAIN_AWAKEN, TRAIN_RANK)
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


def observe(ctx, specs):
    ctx.check_cancelled()
    frame = ctx.engine.capture(tag='train')
    hit = ctx.engine.match(frame, specs, redline_specs=COMMON_REDLINE_SPECS)
    if hit and hit.is_redline:
        raise RedlineViolationError(check_redline_screen(hit.screen_id))
    return frame, next((s for s in specs if hit and s.screen_id == hit.screen_id), None)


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
