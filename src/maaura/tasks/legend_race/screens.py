from dataclasses import dataclass

import numpy as np

from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import ScreenAnchor, ScreenSpec, TaskStatus
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.redline import RedlineKind, RedlineVerdict, RedlineViolationError


def _anchor(name, x, y, w, h, tolerance=None):
    return ScreenAnchor(f'legend_race/{name}.png', (x - 12, y - 12, w + 24, h + 24),
                        offset=(6, 6), color_tolerance=tolerance)


# 右上红色「刪除資料」(540, 465, 123, 50) 是禁区，绝不作为点击目标。
RESUME_TITLE_ROI = (288, 392, 144, 44)
RESUME_RACE_ROI = (30, 466, 500, 50)
RESUME_BTN_ROI = (377, 797, 282, 74)

LEGEND_RACE_HUB = ScreenSpec('legend_race.hub', (_anchor('race_heading', 53, 168, 78, 37),))
DAILY_CARD = ScreenSpec('legend_race.daily_card', (
    ScreenAnchor('legend_race/race_daily_card.png', (117, 1015, 260, 86), .92, offset=(6, 6), color_tolerance=24),))
LEGEND_CHALLENGE_HUB = ScreenSpec('legend_race.challenge_hub', (_anchor('hub_heading', 326, 770, 170, 28),))
LEGEND_LIST = ScreenSpec('legend_race.list', (
    _anchor('legend_heading', 378, 143, 255, 66), _anchor('legend_sort', 419, 978, 128, 27)))
LEGEND_ENTRY = ScreenSpec('legend_race.entry', (_anchor('entry_title', 296, 50, 128, 32),))
LEGEND_SELECT = ScreenSpec('legend_race.select', (
    _anchor('selection_instruction', 40, 90, 450, 28), _anchor('selection_decide', 238, 1062, 245, 37, 45)))
LEGEND_RESULT = ScreenSpec('legend_race.result', (
    _anchor('race_result_heading', 265, 42, 193, 48), _anchor('race_result_end', 325, 1162, 72, 40, 45)))
DATE_CHANGED = ScreenSpec('legend_race.date_changed', (
    _anchor('date_changed_title', 296, 398, 128, 34), _anchor('date_changed_ok', 330, 816, 60, 34, 45)))
SCREENS = (LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB, LEGEND_LIST, LEGEND_ENTRY, LEGEND_SELECT, LEGEND_RESULT, DATE_CHANGED)


def hub_match(ctx, frame, *specs):
    hit = ctx.engine.match(frame, specs, redline_specs=ctx.navigator.redline_specs)
    if hit and hit.is_redline:
        ctx.engine.dump_failure_frames('legend_redline', runtime_root=ctx.runtime_root)
        raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN,
                                                  (hit.screen_id,), hit.screen_id))
    return hit


def fallback_dismiss(ctx, frame, *, reason='legend_unknown') -> tuple[str, str]:
    decision = classify_unknown_screen(frame, engine=ctx.engine, redline_specs=COMMON_REDLINE_SPECS,
                                       runtime_root=ctx.runtime_root)
    if decision.action == 'service_notice':
        if decision.service_kind in ('common.maintenance', 'common.app_update'):
            return 'service', decision.service_kind
        return 'recoverable', decision.reason
    if decision.action == 'wait':
        return 'wait', ''
    label = normalize_for_match(decision.matched_label)
    forbidden = ('删除', '刪除', '参赛', '參赛', '购买', '消耗', '使用', '开始', '放弃', '放棄')
    if decision.action == 'abort_redline' or any(word in label for word in forbidden):
        raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (label,), decision.reason))
    if decision.action != 'tap_dismiss' or decision.target_pos is None:
        return 'unknown', ''
    x, y = decision.target_pos
    # 续赛、名单和扣券框都可能只剩「繼續」可读，不能用它绕过完整核验。
    if (534 <= x <= 669 and 459 <= y <= 521) or y >= 1090 or label == '继续':
        return 'unknown', ''
    ctx.check_cancelled()
    ctx.engine.tap(x, y, asserted_screen=reason, allow_danger_band=False)
    ctx.navigator.record_step()
    ctx.log(f'[fallback] {reason} {label} sample={decision.sample_path}')
    return 'tapped', decision.matched_label


class NavigationStop(RuntimeError):
    def __init__(self, reason, *, spent=False):
        super().__init__(reason)
        default = TaskStatus.NEEDS_REVIEW if spent else TaskStatus.RECOVERABLE
        self.status = {'common.maintenance': TaskStatus.MAINTENANCE,
                       'common.app_update': TaskStatus.APP_UPDATE_REQUIRED}.get(reason, default)


@dataclass
class NavigationGuard:
    misses: int = 0
    since: float = 0
    dismissed: int = 0
    retried: bool = False

    def unknown(self, ctx, frame, now, *, spent):
        if not self.misses:
            self.since = now
        self.misses += 1
        if self.misses < 3 or now - self.since < 1.5 or self.dismissed >= 3:
            return False
        self.misses = 0
        action, detail = fallback_dismiss(ctx, frame)
        if action in ('service', 'recoverable'):
            raise NavigationStop(detail, spent=spent)
        if action == 'tapped':
            self.dismissed += 1
            return True
        return False

    def retry(self, frame, previous, pos, elapsed):
        self.misses = 0
        if self.retried or elapsed < 3:
            return False
        # 列表会自动滚动，只有目标周边也与点前一致才允许补点。
        x, y = pos
        region = np.s_[max(0, y-40):y+40, max(0, x-85):x+85, :3]
        if np.abs(frame[region].astype(np.int16) - previous[region]).mean() > 5:
            return False
        self.retried = True
        return True
