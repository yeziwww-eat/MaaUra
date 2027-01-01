from dataclasses import replace

from maaura.tasks._base import ScreenAnchor, ScreenSpec


class ServiceNotice(Exception):
    pass


def probe_dialog(ctx, nav, frame):
    outcome = nav.probe_unknown(
        frame, asserted_prefix='daily_race', allow_danger_band=False, forbid_cancel_with_confirm=True,
        forbid_words=('购买', '購', '再次', '参赛', '參賽', '决定', '決定', '使用', '消耗'),
        cancel_event=ctx.cancel_event, runtime_root=ctx.runtime_root)
    if outcome.action == 'service_notice':
        raise ServiceNotice(outcome.service_kind)
    if outcome.action == 'dismissed':
        ctx.log(f'每日竞赛清障 {outcome.matched_label} 样本={outcome.sample_path}')
        return 'dismissed'
    return 'wait'


def _anchor(name, x, y, w, h, *, color_tolerance=None):
    return ScreenAnchor(f'daily_race/{name}.png', (x-5, y-5, w+10, h+10), 0.92,
                        offset=(6, 6), color_tolerance=color_tolerance)


def center(roi):
    x, y, w, h = roi
    return x + w//2, y + h//2


RACE_HUB = ScreenSpec('daily_race.race_hub', (
    _anchor('race_heading', 53, 168, 78, 37, color_tolerance=35.0),
    _anchor('race_daily_card', 122, 1064, 250, 32, color_tolerance=35.0)))
DAILY_HUB = ScreenSpec('daily_race.hub', (
    _anchor('hub_heading', 326, 770, 170, 28, color_tolerance=35.0),
    _anchor('hub_daily_label', 150, 989, 124, 29, color_tolerance=35.0)))
DAILY_EVENTS = ScreenSpec('daily_race.events', (
    _anchor('events_moon', 267, 645, 78, 30), _anchor('events_jupiter', 268, 786, 76, 30)))
DAILY_DIFFICULTY = ScreenSpec('daily_race.difficulty', (
    _anchor('difficulty_extreme_available', 89, 680, 109, 28, color_tolerance=25.0),), (
    _anchor('difficulty_extreme', 93, 726, 106, 22, color_tolerance=25.0),
    _anchor('difficulty_very_hard', 84, 870, 121, 24, color_tolerance=25.0)))
# 无券灰卡的相关度仍达 0.9999，结构只用于读券或结算后离场，不能授权点卡。
DIFFICULTY_LAYOUT = ScreenSpec('daily_race.difficulty_layout', (
    replace(DAILY_DIFFICULTY.anchors[0], color_tolerance=None),),
    tuple(replace(a, color_tolerance=None) for a in DAILY_DIFFICULTY.alternatives))
# 宽框包含券图标，斜杠易被误读成 1。
HUB_TICKETS = (275, 835, 60, 18)
DIFFICULTY_TICKETS = (610, 14, 72, 20)
DAILY_ENTRY = ScreenSpec('daily_race.entry', (_anchor('entry_title', 296, 50, 128, 32, color_tolerance=35.0),))
ENTRY_RACE_BUTTON = ScreenSpec('daily_race.entry_button', (
    _anchor('entry_race_btn', 468, 1163, 100, 38, color_tolerance=25.0),))
ENTRY_BUTTON_LAYOUT = ScreenSpec('daily_race.entry_layout', (
    replace(ENTRY_RACE_BUTTON.anchors[0], color_tolerance=None),))
DAILY_SELECT = ScreenSpec('daily_race.select', (
    _anchor('selection_instruction', 40, 90, 450, 28),
    _anchor('selection_decide', 238, 1062, 245, 37, color_tolerance=25.0)))
DAILY_BATCH_CONFIRM = ScreenSpec('daily_race.batch_confirm', (
    _anchor('batch_confirm_heading', 295, 393, 132, 41, color_tolerance=35.0),
    _anchor('batch_confirm_instruction', 253, 749, 212, 23, color_tolerance=35.0),
    _anchor('final_ticket_holdings', 220, 704, 34, 25, color_tolerance=35.0),
    _anchor('final_ticket_cost', 403, 840, 34, 24, color_tolerance=35.0)))
# 模板只含券图标，必须另读右侧数字，不能把图标命中当作有票。
TICKET_ROIS = ((365, 701, 72, 32), (529, 840, 32, 24))
LOWER_ROWS = (50, 929, 210, 260)
SUMMARY_RANKS = (50, 110, 620, 395)
DAILY_SUMMARY = ScreenSpec('daily_race.summary', (
    _anchor('summary_heading', 265, 42, 193, 48), _anchor('summary_rewards', 317, 524, 75, 27),
    _anchor('summary_close', 320, 1160, 80, 41, color_tolerance=25.0)))
DAILY_SALE_POPUP = ScreenSpec('daily_race.sale', (
    _anchor('sale_heading', 264, 396, 191, 37), _anchor('sale_cancel', 161, 814, 77, 35)))
DATE_CHANGED = ScreenSpec('daily_race.date_changed', (
    _anchor('date_changed_title', 296, 398, 128, 34), _anchor('date_changed_ok', 330, 816, 60, 34)))
SCREENS = (RACE_HUB, DAILY_HUB, DAILY_EVENTS, DAILY_DIFFICULTY, DAILY_ENTRY, DAILY_SELECT,
           DAILY_BATCH_CONFIRM, DAILY_SUMMARY, DAILY_SALE_POPUP, DATE_CHANGED)
