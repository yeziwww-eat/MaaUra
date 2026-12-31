from types import SimpleNamespace

from maaura.tasks._base import ScreenAnchor, ScreenSpec
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.redline import RedlineKind, RedlineVerdict, RedlineViolationError


class ServiceNotice(Exception):
    pass


def fallback_dismiss(ctx, nav, frame):
    labels = []

    def read(image, *, reason):
        items = ctx.engine.fullscreen_ocr_fallback(image, reason=reason)
        labels.extend(i.text.strip().lower() for i in items)
        return items

    # 取消与确定共存时不能只看分类器选出的单一按钮。
    engine = SimpleNamespace(match=ctx.engine.match, fullscreen_ocr_fallback=read)
    decision = classify_unknown_screen(frame, engine=engine, redline_specs=nav.redline_specs,
                                       runtime_root=ctx.runtime_root)
    if decision.action == 'abort_redline':
        reason = decision.reason
        kind = RedlineKind.REFILL_ASK_USER if '药' in reason or '恢复' in reason else RedlineKind.GEM_SPEND_FORBIDDEN
        raise RedlineViolationError(RedlineVerdict(True, kind, (reason,), reason))
    if decision.action == 'service_notice':
        raise ServiceNotice(decision.service_kind)
    pos = decision.target_pos
    forbidden = ('购买', '購', '再次', '参赛', '參賽', '决定', '決定', '使用', '消耗')
    if (decision.action == 'tap_dismiss' and pos and 0 <= pos[0] < frame.shape[1] and 0 <= pos[1] < 1090
            and not any(w in ''.join(labels) + decision.matched_label for w in forbidden)
            and not ('取消' in labels and set(labels) & {'ok', '确定', '確定', '确认', '確認'})):
        ctx.check_cancelled()
        ctx.engine.tap(*pos, asserted_screen='daily_race.fallback', allow_danger_band=False)
        nav.record_step()
        ctx.log(f'每日竞赛清障 {decision.matched_label} 样本={decision.sample_path}')
        return 'dismissed'
    return 'wait' if decision.action == 'wait' else 'stop'


def _anchor(name, x, y, w, h):
    return ScreenAnchor(f'daily_race/{name}.png', (x-5, y-5, w+10, h+10), 0.92, offset=(6, 6))


def center(roi):
    x, y, w, h = roi
    return x + w//2, y + h//2


RACE_HUB = ScreenSpec('daily_race.race_hub', (
    _anchor('race_heading', 53, 168, 78, 37), _anchor('race_daily_card', 122, 1064, 250, 32)))
DAILY_HUB = ScreenSpec('daily_race.hub', (
    _anchor('hub_heading', 326, 770, 170, 28), _anchor('hub_daily_label', 150, 989, 124, 29)))
DAILY_EVENTS = ScreenSpec('daily_race.events', (
    _anchor('events_moon', 267, 645, 78, 30), _anchor('events_jupiter', 268, 786, 76, 30)))
DAILY_DIFFICULTY = ScreenSpec('daily_race.difficulty', (
    _anchor('difficulty_extreme_available', 89, 680, 109, 28),), (
    _anchor('difficulty_extreme', 93, 726, 106, 22), _anchor('difficulty_very_hard', 84, 870, 121, 24)))
DAILY_ENTRY = ScreenSpec('daily_race.entry', (_anchor('entry_title', 296, 50, 128, 32),))
ENTRY_RACE_BUTTON = ScreenSpec('daily_race.entry_button', (_anchor('entry_race_btn', 468, 1163, 100, 38),))
DAILY_SELECT = ScreenSpec('daily_race.select', (
    _anchor('selection_instruction', 40, 90, 450, 28), _anchor('selection_decide', 238, 1062, 245, 37)))
DAILY_BATCH_CONFIRM = ScreenSpec('daily_race.batch_confirm', (
    _anchor('batch_confirm_heading', 295, 393, 132, 41),
    _anchor('batch_confirm_instruction', 253, 749, 212, 23),
    _anchor('final_ticket_holdings', 220, 704, 34, 25), _anchor('final_ticket_cost', 403, 840, 34, 24)))
# 模板只含券图标，必须另读右侧数字，不能把图标命中当作有票。
TICKET_ROIS = ((365, 701, 72, 32), (529, 840, 32, 24))
LOWER_ROWS = (50, 929, 210, 260)
SUMMARY_RANKS = (50, 110, 620, 395)
DAILY_SUMMARY = ScreenSpec('daily_race.summary', (
    _anchor('summary_heading', 265, 42, 193, 48), _anchor('summary_rewards', 317, 524, 75, 27),
    _anchor('summary_close', 320, 1160, 80, 41)))
DAILY_SALE_POPUP = ScreenSpec('daily_race.sale', (
    _anchor('sale_heading', 264, 396, 191, 37), _anchor('sale_cancel', 161, 814, 77, 35)))
DATE_CHANGED = ScreenSpec('daily_race.date_changed', (
    _anchor('date_changed_title', 296, 398, 128, 34), _anchor('date_changed_ok', 330, 816, 60, 34)))
SCREENS = (RACE_HUB, DAILY_HUB, DAILY_EVENTS, DAILY_DIFFICULTY, DAILY_ENTRY, DAILY_SELECT,
           DAILY_BATCH_CONFIRM, DAILY_SUMMARY, DAILY_SALE_POPUP, DATE_CHANGED)
