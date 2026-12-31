import re
from dataclasses import dataclass

from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import ScreenAnchor, ScreenSpec, TaskStatus
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.redline import RedlineKind, RedlineVerdict, RedlineViolationError


EX_TITLE = (225, 25, 270, 85)
EX_NAME = (40, 110, 640, 200)
EX_REQUIREMENT = (40, 560, 460, 95)
EX_TRACK = (45, 400, 399, 48)
EX_ENTRY = (400, 1120, 250, 110)
EX_ENTRY_TEXT = (468, 1154, 104, 52)
EX_CANCEL = (60, 1120, 250, 110)
EX_SELECT = (18, 12, 152, 30)
EX_DECIDE = (313, 1055, 94, 49)
EX_VIEW = (340, 1000, 350, 230)
EX_LINEUP = (348, 70, 95, 39)
EX_NEXT = (303, 1148, 120, 53)
EX_PADDOCK = (315, 24, 115, 41)
EX_FORWARD = (279, 1146, 161, 55)
EX_WIN = (136, 25, 175, 35)
EX_RANK = (98, 225, 198, 150)
EX_WIN_NEXT = (303, 1148, 120, 59)
EX_RESULT = (40, 110, 640, 480)
EX_CLOSE = (220, 1120, 280, 100)


def _anchor(name, x, y, w, h):
    return ScreenAnchor(f'story/{name}.png', (x-6, y-6, w+12, h+12), 0.92, offset=(6, 6))


STORY_CATEGORIES = ScreenSpec('story.categories', (
    _anchor('category_heading', 52, 164, 79, 45), _anchor('category_main', 151, 908, 122, 29),
    _anchor('category_character', 430, 908, 157, 30)))
MAIN_PARTS = ScreenSpec('story.parts', (
    _anchor('parts_heading', 22, 17, 86, 24), _anchor('parts_first', 35, 537, 148, 52),
    _anchor('parts_second', 375, 536, 130, 54)))
MAIN_CHAPTERS = ScreenSpec('story.chapters', (
    _anchor('chapter_part_heading', 15, 12, 82, 33), _anchor('chapter_first', 477, 441, 168, 41),
    _anchor('chapter_first_title', 468, 497, 176, 27)))
EPISODES_LIST = ScreenSpec('story.episodes', (
    _anchor('episodes_heading', 21, 17, 128, 27), _anchor('episodes_back', 51, 1066, 62, 28),
    _anchor('episodes_book_settings', 570, 1068, 102, 27)))
# 主线标题包含具体章号，角色故事只能复用底栏。
CHARACTER_LIST = ScreenSpec('story.character', EPISODES_LIST.anchors[1:])
PLAY_DIALOG = ScreenSpec('story.play', (
    _anchor('play_title', 264, 398, 193, 35), _anchor('voice_heading', 32, 618, 94, 29),
    _anchor('play_ok', 481, 815, 75, 38)))
CONNECTION_LOST = ScreenSpec('story.connection', (
    _anchor('connection_title', 295, 398, 132, 34), _anchor('connection_message', 230, 597, 251, 28),
    _anchor('return_title', 301, 816, 119, 36)))
SCREENS = (CONNECTION_LOST, PLAY_DIALOG, STORY_CATEGORIES, MAIN_PARTS, MAIN_CHAPTERS, EPISODES_LIST, CHARACTER_LIST)


def unlock_risk(text):
    return re.search('付费|支付|购买|消耗|解[鎖锁]|解放道具|[鑰钥]匙|转蛋|抽卡|使用道具', normalize_for_match(text))


def _block(reason):
    raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (reason,), reason))


class _StoryVision:
    # 共享判定只返回命中按钮；必须在同一次 OCR 中检查按钮外的剧情解锁条件。
    def __init__(self, engine):
        self.match = engine.match
        self.read = engine.fullscreen_ocr_fallback

    def fullscreen_ocr_fallback(self, frame, *, reason):
        items = self.read(frame, reason=reason)
        body = ''.join(i.text for i in items if not (
            normalize_for_match(i.text) == '转蛋' and i.box[1] + i.box[3]//2 >= 1225))
        if risk := unlock_risk(body):
            _block(risk.group())
        return items


def fallback_dismiss(ctx, frame, *, reason='story_unknown') -> tuple[str, str]:
    decision = classify_unknown_screen(frame, engine=_StoryVision(ctx.engine), redline_specs=COMMON_REDLINE_SPECS,
                                       runtime_root=ctx.runtime_root)
    if decision.action == 'abort_redline' or unlock_risk(decision.matched_label):
        _block(decision.reason)
    if decision.action == 'service_notice':
        if decision.service_kind in ('common.maintenance', 'common.app_update'):
            return 'service', decision.service_kind
        return 'recoverable', decision.reason
    if decision.action == 'wait':
        return 'wait', ''
    if decision.action != 'tap_dismiss' or decision.target_pos is None or decision.target_pos[1] >= 1090:
        return 'unknown', ''
    ctx.check_cancelled()
    ctx.engine.tap(*decision.target_pos, asserted_screen=reason, allow_danger_band=False)
    ctx.navigator.record_step()
    ctx.log(f'[fallback] {reason} {decision.matched_label} sample={decision.sample_path}')
    return 'tapped', decision.matched_label


@dataclass
class NavigationGuard:
    source: ScreenSpec | None = None
    pos: tuple[int, int] | None = None
    since: float = 0
    misses: int = 0
    first: float = 0
    dismissed: int = 0
    unsafe: bool = False
    retried: bool = False

    def arm(self, sid, pos, now):
        pages = (COMMON_HOME, STORY_CATEGORIES, MAIN_PARTS, MAIN_CHAPTERS, CHARACTER_LIST, EPISODES_LIST)
        self.source = next((page for page in pages if page.screen_id == sid), None)
        self.pos, self.since, self.misses, self.dismissed = pos, now, 0, 0
        self.unsafe = self.retried = False

    def retry(self, ctx, pos, now):
        if self.retried or self.unsafe or pos != self.pos or now - self.since < 3:
            return
        ctx.check_cancelled()
        ctx.engine.tap(*pos, asserted_screen=self.source.screen_id, allow_danger_band=self.source == COMMON_HOME)
        ctx.navigator.record_step()
        self.retried = True

    def unknown(self, ctx, frame, now):
        if not self.misses:
            self.first = now
        self.misses += 1
        if self.misses < 3 or now - self.first < 1.5 or self.dismissed >= 3:
            return None, ''
        self.misses = 0
        action, detail = fallback_dismiss(ctx, frame)
        if action in ('service', 'recoverable'):
            status = {'common.maintenance': TaskStatus.MAINTENANCE, 'common.app_update': TaskStatus.APP_UPDATE_REQUIRED}
            return status.get(detail, TaskStatus.RECOVERABLE), detail
        if action == 'tapped':
            self.dismissed += 1
        return None, action
