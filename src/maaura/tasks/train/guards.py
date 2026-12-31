import re
from collections.abc import Sequence
from unicodedata import normalize

import numpy as np

from maaura.core.text_norm import normalize_for_match, parse_remaining_seconds
from maaura.tasks.train import screens as s
from maaura.vision.common_screens import continue_career_cancel
from maaura.vision.ocr import OcrItem


def parse_tp_cost_line(items: Sequence[OcrItem], *, expected_cost: int = 15) -> tuple[int, int] | None:
    labels = [i.box[:2] for i in items if normalize_for_match(i.text) == 'tp']
    if len(labels) != 1 or type(expected_cost) is not int or expected_cost <= 0:
        return None
    x, y = labels[0]
    if not (220 <= x <= 260 and abs(y - 1093) <= 28):
        return None
    values = []
    merged = None
    for i in items:
        if 40 <= i.box[0] - x <= 270 and abs(i.box[1] - y) <= 30:
            text = normalize('NFKC', i.text).strip()
            if re.fullmatch('[0-9]{1,4}', text):
                values.append((i.box[0], int(text)))
            elif i.box[2] >= 85 and (pair := re.fullmatch(r'([0-9]{1,4})\s*(?:[▸▶►>→]|\s)\s*([0-9]{1,4})', text)):
                if merged is not None:
                    return None
                merged = int(pair[1]), int(pair[2])
            elif re.search(r'\d|[-−]', text):
                return None
    # 箭头可能被识别成空格；必须扫完整行排除额外数字，不能命中宽框就放行。
    if merged is not None:
        return merged if not values and merged[0] - merged[1] == expected_cost else None
    if len(values) != 2 or values[0][0] == values[1][0]:
        return None
    before, after = (v for _, v in sorted(values))
    return (before, after) if before - after == expected_cost else None


def is_rental_auto_select_dialog(text: str) -> bool:
    t = normalize_for_match(text)
    return '确认自动选择' in t and ('租借' in t or '金币' in t)


def is_hall_of_fame_limit_dialog(text: str) -> bool:
    t = normalize_for_match(text).replace('馬', '马')
    return any(w in t for w in s.HALL_WORDS) and ('340/340' in t or '转籍' in t)


def _channels(frame, roi):
    x, y, w, h = roi
    return frame[y:y+h, x:x+w].astype(np.int16).transpose(2, 0, 1)


def _green(frame, roi):
    _, g, r = _channels(frame, roi)
    return float(((g > 140) & (g-r > 35)).mean())


def opening_pages(seen):
    if ('support', '開始培育！') in seen:
        return s.SCHEDULE_PROMPT, s.FINAL_TITLE
    if ('inherit', '繼續') in seen:
        return s.SUPPORT_READY, s.SUPPORT
    if ('character', '繼續') in seen:
        return s.INHERIT, s.INHERIT_TITLE
    if ('scenario', '繼續') in seen:
        return ()
    return s.SCENARIO, s.SCENARIO_TITLE


def is_continue_career_dialog(frame, text, items) -> bool:
    return (continue_career_cancel(frame, text, items) is not None
            and _green(frame, (390, 895, 250, 50)) > .55)


def is_support_start_disabled(frame) -> bool:
    patch = frame[1045:1110, 270:500]
    return float(patch.std()) > 10.0 and _green(frame, (270, 1045, 230, 65)) < .15


def is_rental_checkbox_checked(frame) -> bool | None:
    if _green(frame, s.RENTAL_BOX) > .25:
        return True
    b, g, r = _channels(frame, s.RENTAL_BOX)
    # 淡入、遮挡和低饱和绿都不能当作已关租借。
    if (g-r).max() <= 10 and min(b.mean(), g.mean(), r.mean()) > 190:
        return False
    return None


def is_auto_select_ok_ready(frame, text, items):
    t = normalize_for_match(text).replace('馬', '马').replace('並', '并').replace('嗎', '吗')
    return ('确认自动选择' in t and '并自动选择继承赛马娘吗' in t
            and any(i.score >= .9 and normalize_for_match(i.text) == '取消' and 120 <= i.box[0] <= 250
                    and 795 <= i.box[1] <= 850 for i in items) and _green(frame, s.AUTO_OK) > .70)


def detect_support_deck(frame, title_text):
    b, g, r = _channels(frame, s.DECK_DOTS)
    green = (g > 150) & (g-r > 40)
    brown = (r > 110) & (g < 80) & (b < 50)
    columns = np.flatnonzero((green | brown).sum(axis=0) >= 3)
    dots = [group for group in np.split(columns, np.where(np.diff(columns) > 1)[0]+1)
            if 4 <= len(group) <= 12 and group[0] > 0 and group[-1] < b.shape[1]-1]
    active = [n for n, group in enumerate(dots, 1) if green[:, group].sum() >= 12]
    if len(dots) >= 2 and len(active) == 1 and all(13 <= d <= 19 for d in np.diff([x.mean() for x in dots])):
        return active[0], len(dots)
    match = re.fullmatch(r'牌[組组]([1-9]|1[01])', normalize_for_match(title_text))
    return (int(match[1]), 11) if match else None


def choose_deck_direction(current, target, total):
    return 'next' if (target-current) % total <= (current-target) % total else 'prev'


def parse_schedule_slot(text):
    slots = re.findall(r'(?<![載载]入)我的赛程表([1-5])(?!\d)', normalize_for_match(text))
    return int(slots[0]) if len(slots) == 1 else None


def find_schedule_load_button(frame, items, target_slot):
    rows = [i.box[1] for i in items if i.score >= .9 and 380 <= i.box[1] < 1048
            and normalize_for_match(i.text) == f'我的赛程表{target_slot}']
    if len(rows) != 1:
        return None
    row, = rows
    # 2.30.5 空槽也可能显示亮绿「載入」，需额外排除設定數为零的卡片。
    if any(140 <= i.box[0] <= 190 and row+120 <= i.box[1] <= row+180 and normalize_for_match(i.text) == '0'
           for i in items):
        return None
    buttons = [i.box for i in items if i.score >= .90 and normalize_for_match(i.text) in ('載入', '载入')
               and i.box[0] >= 500 and row <= i.box[1] <= row+230 and i.box[1]+i.box[3] <= 1048]
    if len(buttons) == 1:
        x, y, w, h = buttons[0]
        cx, cy = x+w//2, y+h//2
        if 550 <= cx <= 650 and _green(frame, (cx-55, cy-15, 110, 30)) > .45:
            return cx, cy
    return None


def parse_panel_remaining(text: str) -> int | None:
    return parse_remaining_seconds(text)
