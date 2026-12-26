import re
from collections.abc import Sequence
from unicodedata import normalize

from maauma.core.text_norm import normalize_for_match, parse_remaining_seconds
from maauma.tasks.train.screens import HALL_WORDS
from maauma.vision.ocr import OcrItem


def parse_tp_cost_line(items: Sequence[OcrItem], *, expected_cost: int = 15) -> tuple[int, int] | None:
    labels = [i.box[:2] for i in items if normalize_for_match(i.text) == 'tp']
    if len(labels) != 1 or type(expected_cost) is not int or expected_cost <= 0:
        return None
    x, y = labels[0]
    if not (220 <= x <= 260 and abs(y - 1093) <= 28):
        return None
    values = []
    for i in items:
        if 40 <= i.box[0] - x <= 270 and abs(i.box[1] - y) <= 30:
            text = normalize('NFKC', i.text).strip()
            if re.fullmatch('[0-9]{1,4}', text):
                values.append((i.box[0], int(text)))
            elif re.search(r'\d|[-−]', text):
                return None
    if len(values) != 2 or values[0][0] == values[1][0]:
        return None
    before, after = (v for _, v in sorted(values))
    return (before, after) if before - after == expected_cost else None


def is_rental_auto_select_dialog(text: str) -> bool:
    t = normalize_for_match(text)
    return '确认自动选择' in t and ('租借' in t or '金币' in t)


def is_hall_of_fame_limit_dialog(text: str) -> bool:
    t = normalize_for_match(text).replace('馬', '马')
    return any(w in t for w in HALL_WORDS) and ('340/340' in t or '转籍' in t)


def parse_panel_remaining(text: str) -> int | None:
    return parse_remaining_seconds(text)
