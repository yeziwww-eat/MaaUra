from maaura.tasks._base import ScreenAnchor, ScreenSpec


def _anchor(name, x, y, w, h):
    return ScreenAnchor(f'legend_race/{name}.png', (x - 12, y - 12, w + 24, h + 24))


# 右上红色「刪除資料」(540, 465, 123, 50) 是禁区，绝不作为点击目标。
RESUME_TITLE_ROI = (288, 392, 144, 44)
RESUME_RACE_ROI = (30, 466, 500, 50)
RESUME_BTN_ROI = (377, 797, 282, 74)

LEGEND_RACE_HUB = ScreenSpec('legend_race.hub', (_anchor('race_heading', 53, 168, 78, 37),))
DAILY_CARD = ScreenSpec('legend_race.daily_card', (
    ScreenAnchor('legend_race/race_daily_card.png', (117, 1015, 260, 86), .92),))
LEGEND_CHALLENGE_HUB = ScreenSpec('legend_race.challenge_hub', (_anchor('hub_heading', 326, 770, 170, 28),))
LEGEND_LIST = ScreenSpec('legend_race.list', (
    _anchor('legend_heading', 378, 143, 255, 66), _anchor('legend_sort', 419, 978, 128, 27)))
LEGEND_ENTRY = ScreenSpec('legend_race.entry', (_anchor('entry_title', 296, 50, 128, 32),))
LEGEND_SELECT = ScreenSpec('legend_race.select', (
    _anchor('selection_instruction', 40, 90, 450, 28), _anchor('selection_decide', 238, 1062, 245, 37)))
LEGEND_RESULT = ScreenSpec('legend_race.result', (
    _anchor('race_result_heading', 265, 42, 193, 48), _anchor('race_result_end', 325, 1162, 72, 40)))
DATE_CHANGED = ScreenSpec('legend_race.date_changed', (
    _anchor('date_changed_title', 296, 398, 128, 34), _anchor('date_changed_ok', 330, 816, 60, 34)))
SCREENS = (LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB, LEGEND_LIST, LEGEND_ENTRY, LEGEND_SELECT, LEGEND_RESULT, DATE_CHANGED)
