import re

from maaura.core.clock import next_game_day_reset, now_local
from maaura.tasks._base import TaskResult, TaskStatus
from maaura.tasks.legend_race.plugin import LegendRacePlugin
from maaura.tasks.legend_race.screens import (
    DAILY_CARD,
    DATE_CHANGED, LEGEND_CHALLENGE_HUB, LEGEND_ENTRY, LEGEND_LIST, LEGEND_RACE_HUB, LEGEND_RESULT, LEGEND_SELECT,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.navigator import NavigationTimeoutError
from maaura.vision.redline import RedlineKind, RedlineVerdict, RedlineViolationError, check_spend_guard


class _Skip(Exception):
    pass


def _guard(ctx, text):
    verdict = check_spend_guard(text)
    if verdict.blocked:
        try:
            ctx.engine.dump_failure_frames('legend_redline', runtime_root=ctx.runtime_root)
        except OSError as exc:
            raise RedlineViolationError(verdict) from exc
        raise RedlineViolationError(verdict)


def _ticket(ctx, page):
    roi = (360, 210, 340, 50) if page.match.screen_id == LEGEND_LIST.screen_id else (330, 956, 360, 54)
    text = ctx.engine.ocr_roi_text(page.frame, roi, only_rec=True)
    _guard(ctx, text)
    if not re.fullmatch(r'(?:今日)?剩[餘余](?:次[數数][:：]?1(?:/1)?|[:：]?1/1)', ''.join(text.split())):
        raise _Skip('免费传奇券不足或无法核验')


def _items(ctx, page, roi):
    # 多行必须检测文字框，单行识别不提供可点击的行坐标。
    items = ctx.engine.ocr_roi(page.frame, roi, only_rec=False)
    _guard(ctx, ' '.join(i.text for i in items))
    return items


def _locate(items, roi, labels, *, first=False):
    hits = [i for i in items if i.score >= .9 and i.text.strip() in labels]
    if not hits or (not first and len(hits) != 1):
        raise _Skip('未找到明确可用目标或按钮')
    hit = min(hits, key=lambda i: (labels.index(i.text.strip()), i.box[1]))
    x, y, w, h = hit.box
    if not (0 < w and 0 < h and roi[0] <= x < x+w <= roi[0]+roi[2]
            and roi[1] <= y < y+h <= roi[1]+roi[3]):
        raise _Skip('目标框越界')
    return x + w//2, y + h//2


def _hub_target(ctx, page):
    # 左下卡片文字跨过旧搜索框下缘，不能只截到字的上半部分。
    roi = (40, 245, 640, 865)
    items = _items(ctx, page, roi)
    labels = ('每日傳奇競賽', '傳奇競賽')
    if page.match.screen_id == LEGEND_RACE_HUB.screen_id and not any(i.score >= .9 and i.text.strip() in labels for i in items):
        hit = ctx.engine.match(page.frame, (DAILY_CARD,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN,
                                                      (hit.screen_id,), hit.screen_id))
        if hit:
            # 模板右端包含箭头和卡片边缘，取左侧文字中心。
            x, y, _, _ = hit.matched_roi
            return (x + 79, y + 19), LEGEND_CHALLENGE_HUB
        return _locate(items, roi, ('每日挑戰內容', '每日挑战内容')), LEGEND_CHALLENGE_HUB
    return _locate(items, roi, labels), LEGEND_LIST


def _race(ctx, settings, verified):
    nav = ctx.navigator
    ctx.check_cancelled()
    page = nav.wait_for_screen((DATE_CHANGED, LEGEND_LIST, LEGEND_CHALLENGE_HUB, LEGEND_RACE_HUB, COMMON_HOME),
                               runtime_root=ctx.runtime_root)

    def tap(pos, *targets, danger=False):
        ctx.check_cancelled()
        outcome = nav.tap_and_wait(pos, (DATE_CHANGED, *targets), asserted_screen=page.match.screen_id,
                                   allow_danger_band=danger, timeout_s=15, runtime_root=ctx.runtime_root)
        if outcome.match.screen_id == DATE_CHANGED.screen_id:
            raise _Skip('日期已变更，停止本轮')
        return outcome

    if page.match.screen_id == DATE_CHANGED.screen_id:
        raise _Skip('日期已变更，停止本轮')
    if page.match.screen_id == COMMON_HOME.screen_id:
        page = tap((545, 1215), LEGEND_RACE_HUB, danger=True)
    for hub in (LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB):
        if page.match.screen_id == hub.screen_id:
            pos, target = _hub_target(ctx, page)
            page = tap(pos, target, danger=1090 <= pos[1] <= 1265)
    _ticket(ctx, page)
    first = settings['mode'] == 'first_new'
    labels = ('未首通', 'NEW', '可挑戰') if first else (settings['target_name'].strip(),)
    roi = (30, 260, 660, 705)
    pos = _locate(_items(ctx, page, roi), roi, labels, first=first)
    # 详情与普通每日竞赛共用模板，必须从双锚点传奇列表进入。
    page = tap(pos, LEGEND_ENTRY, LEGEND_SELECT)
    if page.match.screen_id == LEGEND_ENTRY.screen_id:
        _ticket(ctx, page)
        _authorize(settings, verified)
        roi = (150, 1010, 440, 78)
        pos = _locate(_items(ctx, page, roi), roi, ('出賽', '參賽', '出賽！'))
        page = tap(pos, LEGEND_SELECT, LEGEND_RESULT)
    if page.match.screen_id == LEGEND_SELECT.screen_id:
        _ticket(ctx, page)
        _authorize(settings, verified)
        page = tap((360, 1080), LEGEND_RESULT)
    tap((361, 1182), LEGEND_LIST, COMMON_HOME, danger=True)


def _authorize(settings, verified):
    if settings['dry_run']:
        raise _Skip('dry_run 拦截：已核验免费传奇券，出赛确认前停手')
    if verified is not True or not settings['enabled']:
        raise _Skip('未验证或未启用，禁止出赛')


def run_legend_race(ctx, *, plugin=None):
    plugin = plugin or LegendRacePlugin()
    settings = plugin.validate_settings(ctx.settings)
    start = ctx.navigator.reset_perf()
    original = ctx.navigator.redline_specs
    ctx.navigator.redline_specs = tuple(dict.fromkeys((*COMMON_REDLINE_SPECS, *original)))
    try:
        _race(ctx, settings, plugin.verified)
        status, reason = TaskStatus.SUCCESS, '每日传奇竞赛已结束'
    except _Skip as exc:
        status, reason = TaskStatus.SKIPPED, str(exc)
    except RedlineViolationError as exc:
        status, reason = TaskStatus.BLOCKED_REDLINE, str(exc)
    except NavigationTimeoutError as exc:
        status, reason = TaskStatus.NEEDS_REVIEW, str(exc)
    finally:
        ctx.navigator.redline_specs = original
    perf = ctx.navigator.snapshot_perf(start)
    ctx.log(perf.format_line(ctx.task_id))
    reset = next_game_day_reset(now_local()) if status in (TaskStatus.SUCCESS, TaskStatus.SKIPPED) else None
    return TaskResult(status, reason, reset, perf=perf)
