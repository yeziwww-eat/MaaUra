from dataclasses import dataclass
from enum import StrEnum
from time import monotonic, sleep

import numpy as np

from maaura.core.text_norm import normalize_for_match, parse_int
from maaura.runtime.context import TaskContext
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.matcher import color_ratio_in_roi
from maaura.vision.redline import RedlineViolationError, check_redline_screen

RACE_INFO_ROI = (35, 110, 650, 36)
GROUNDS = ('草地', '沙地')
DISTANCES = ('短距離', '一哩', '中距離', '長距離')
FILTER_CHECKBOXES = {'草地': (71, 276), '沙地': (295, 276), '短距離': (71, 416),
                     '一哩': (295, 416), '中距離': (521, 416), '長距離': (71, 492)}
FIRST_ROW_CARDS = tuple(((x, 788, 115, 24), (120 if i == 0 else x + 58, 750))
                        for i, x in enumerate((30, 166, 302, 438, 574)))
FIRST_CARD_SCORE_ROI, FIRST_CARD_POS = FIRST_ROW_CARDS[0]
FILTER_OPEN_ROI = (411, 973, 99, 37)
FILTER_RESET_ROI = (453, 1047, 164, 35)
FILTER_OK_ROI = (472, 1158, 96, 45)
SORT_ROI = (603, 975, 54, 34)
TITLE_ROI = (280, 43, 159, 44)
RATING_ROI = (99, 255, 72, 37)
TAB_ROI = (487, 115, 90, 40)
GROUND_ROI = (60, 188, 108, 35)
LIST_NOTICE_ROI = (90, 615, 540, 95)
EMPTY_LIST_WORDS = ('没有符合', '无符合', '没有赛马娘', '无可出赛')
_OPEN = ('登錄日期', '评价', '場地資質')
_CHARS = str.maketrans('離長沒無馬顯設篩評價', '离长没无马显设筛评价')


@dataclass(frozen=True, slots=True)
class TrackCondition:
    ground: str
    distance: str


class SelectorStatus(StrEnum):
    SELECTED = 'selected'
    NO_QUALIFIED_RUNNER = 'no_qualified_runner'
    UNREADABLE_TRACK = 'unreadable_track'
    FILTER_FAILED = 'filter_failed'


@dataclass(frozen=True, slots=True)
class SelectionOutcome:
    status: SelectorStatus
    condition: TrackCondition | None
    first_card_score: int | None = None
    reason: str = ''


def _norm(text):
    return normalize_for_match(text).translate(_CHARS)


def parse_track_condition(text: str) -> TrackCondition | None:
    text = _norm(text)
    grounds = [g for g in GROUNDS if g in text]
    distances = [d for d in DISTANCES if _norm(d) in text]
    return TrackCondition(grounds[0], distances[0]) if len(grounds) == len(distances) == 1 else None


def is_checkbox_checked(frame: np.ndarray, center: tuple[int, int], *, radius: int = 16) -> bool:
    x, y = center
    # 灰勾与绿勾轮廓相同，只有高亮绿色占比能区分选中态。
    roi = (x - radius, y - radius, radius * 2, radius * 2)
    return color_ratio_in_roi(frame, roi, lambda b, g, r: (g > 140) & (g-r > 35) & (g-b > 45)) >= 0.08


def compute_checkbox_toggles(frame: np.ndarray, condition: TrackCondition) -> tuple[tuple[str, tuple[int, int]], ...]:
    targets = (condition.ground, condition.distance)
    return tuple((key, pos) for key, pos in FILTER_CHECKBOXES.items()
                 if is_checkbox_checked(frame, pos) != (key in targets))


def has_no_qualified_runner(text: str) -> bool:
    text = _norm(text)
    return any(word in text for word in EMPTY_LIST_WORDS)


def parse_first_card_score(text: str) -> int | None:
    score = parse_int(text)
    return score if score is not None and 1000 <= score <= 999999 else None


def is_card_grayed(frame: np.ndarray, score_roi: tuple[int, int, int, int]) -> bool:
    x, y, w, h = score_roi
    pill = frame[y:y+h, x:x+w]
    # 两翼避开评分数字，限定中性灰遮罩以排除黑帧和空白卡位。
    wings = np.concatenate((pill[2:20, 5:18], pill[2:20, 97:110]), axis=1)
    channels = wings.mean(axis=(0, 1))
    return bool(80 <= channels.mean() <= 215 and np.ptp(channels) < 25
                and (pill > 235).all(axis=2).mean() < .20)


class _Selection:
    def __init__(self, ctx, screen):
        self.ctx, self.screen = ctx, screen
        self.frame = self.capture()

    def capture(self):
        self.ctx.check_cancelled()
        image = self.ctx.engine.capture(tag=self.screen)
        if hit := self.ctx.engine.match(image, (), redline_specs=COMMON_REDLINE_SPECS):
            raise RedlineViolationError(check_redline_screen(hit.screen_id))
        return image

    def read(self, roi):
        return _norm(self.ctx.engine.ocr_roi_text(self.frame, roi, only_rec=True))

    def panel(self):
        read = self.read
        return (read(TITLE_ROI) == '显示设定' and read(FILTER_OK_ROI) == 'ok' and
                read(GROUND_ROI) == '場地資質' and read(FILTER_RESET_ROI) == '重置筛选項目')

    def tap(self, pos, screen=None):
        self.ctx.check_cancelled()
        engine = self.ctx.engine
        if pos == (518, 1182):
            engine.tap(*pos, asserted_screen=screen, allow_danger_band=True)
        else:
            engine.tap(*pos, asserted_screen=screen or self.screen)

    def wait(self, predicate, *, timeout=None):
        deadline = monotonic() + timeout if timeout is not None else None
        for _ in range(8):
            if deadline is not None and monotonic() >= deadline:
                break
            sleep(.15 if deadline is None else .1)
            self.frame = self.capture()
            if deadline is not None and monotonic() > deadline:
                break
            if predicate():
                return True
        return False

    def wait_cards(self, *, card_x=None):
        left, right = (30, 689) if card_x is None else (card_x, card_x + 115)
        previous = self.frame[710:812, left:right].astype(np.int16)

        def ready():
            current = self.frame[710:812, left:right]
            delta = np.abs(current - previous).mean() / 255
            if card_x is not None:
                return delta >= .008
            previous[:] = current
            return delta < .008

        return self.wait(ready, timeout=1.2)


def select_best_runner(ctx: TaskContext, *, condition: TrackCondition | None = None,
                       asserted_screen: str = 'race.select') -> SelectionOutcome:
    ui = _Selection(ctx, asserted_screen)
    read, tap, wait = ui.read, ui.tap, ui.wait

    def failed(reason):
        return SelectionOutcome(SelectorStatus.FILTER_FAILED, condition, reason=reason)

    if condition is None:
        condition = parse_track_condition(read(RACE_INFO_ROI))
    if not condition or condition.ground not in GROUNDS or condition.distance not in DISTANCES:
        return SelectionOutcome(SelectorStatus.UNREADABLE_TRACK, condition, reason='无法唯一确定赛道')
    if read(FILTER_OPEN_ROI) not in _OPEN or read(SORT_ROI) not in ('升序', '降序'):
        return failed('未识别筛选入口')
    tap((492, 990))
    def sorting():
        return read(TITLE_ROI) == '显示设定' and read(RATING_ROI) == '评价' and read(TAB_ROI) == '筛选'
    if not wait(sorting):
        return failed('未确认排序弹窗')
    if not is_checkbox_checked(ui.frame, (70, 274)):
        tap((70, 274), 'race.sort')
        if not wait(lambda: sorting() and is_checkbox_checked(ui.frame, (70, 274))):
            return failed('未确认评价选中')
    tap((530, 134), 'race.sort')
    if not wait(ui.panel):
        return failed('未确认筛选弹窗')
    for key, pos in compute_checkbox_toggles(ui.frame, condition):
        before = is_checkbox_checked(ui.frame, pos)
        tap(pos, 'race.filter')
        if not wait(lambda pos=pos, before=before: ui.panel() and is_checkbox_checked(ui.frame, pos) != before):
            return failed(f'未确认{key}切换')
    if compute_checkbox_toggles(ui.frame, condition):
        return failed('筛选条件不匹配')
    tap((518, 1182), 'race.filter')
    if not wait(lambda: read(FILTER_OPEN_ROI) == '评价' and read(SORT_ROI) in ('升序', '降序')):
        return failed('未返回评价列表')
    if read(SORT_ROI) == '升序':
        tap((641, 992))
        if not wait(lambda: read(FILTER_OPEN_ROI) == '评价' and read(SORT_ROI) == '降序'):
            return failed('未确认评价降序')
    return _select_card(ui, condition)


def _select_card(ui, condition):
    if not ui.wait_cards():
        return SelectionOutcome(SelectorStatus.FILTER_FAILED, condition, reason='排序后首行未稳定')
    engine, frame = ui.ctx.engine, ui.frame
    if has_no_qualified_runner(engine.ocr_roi_text(frame, LIST_NOTICE_ROI)):
        return SelectionOutcome(SelectorStatus.NO_QUALIFIED_RUNNER, condition, reason='当前赛道无符合资质的候补赛马娘')
    if _norm(engine.ocr_roi_text(frame, SORT_ROI)) != '降序':
        return SelectionOutcome(SelectorStatus.FILTER_FAILED, condition, reason='未确认评价降序')
    for score_roi, pos in FIRST_ROW_CARDS:
        if is_card_grayed(frame, score_roi):
            continue
        score = parse_first_card_score(engine.ocr_roi_text(frame, score_roi, only_rec=True))
        if score is None:
            return SelectionOutcome(SelectorStatus.FILTER_FAILED, condition, reason='首卡评价不可读')
        ui.tap(pos)
        if not ui.wait_cards(card_x=score_roi[0]):
            return SelectionOutcome(SelectorStatus.FILTER_FAILED, condition, reason='未确认候选卡选中')
        return SelectionOutcome(SelectorStatus.SELECTED, condition, score, f'已选最高评分候补({score})')
    return SelectionOutcome(SelectorStatus.NO_QUALIFIED_RUNNER, condition, reason='首行候选赛马娘均不可出赛（灰卡禁用）')
