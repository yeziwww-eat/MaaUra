from dataclasses import replace
from datetime import timedelta

from maaura.core.clock import next_game_day_reset, now_local
from maaura.runtime.context import TaskContext
from maaura.tasks._base import TaskResult, TaskStatus
from maaura.tasks.daily_gifts.screens import (
    GIFT_CLAIM_ALL, GIFT_CLOSE, GIFT_ICON, GIFT_RESULT_CLOSE, MISSION_BACK,
    MISSION_CLAIM_ALL, MISSION_ICON, MISSION_TABS,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.navigator import NavigationTimeoutError
from maaura.vision.redline import DANGER_Y_MAX, DANGER_Y_MIN, RedlineViolationError


def _wait(ctx, *expected, delay=0):
    return ctx.navigator.wait_for_screen((*COMMON_REDLINE_SPECS, *expected), min_delay_ms=delay,
                                         poll_ms=150, runtime_root=ctx.runtime_root).match


def _tap(ctx, match, *expected, pos=None):
    ctx.check_cancelled()
    x, y, w, h = match.matched_roi
    point = pos or (x + w // 2, y + h // 2)
    if pos is not None and match.screen_id != MISSION_BACK.screen_id:
        raise ValueError(f'任务坐标 {pos} 需要任务页，实际 {match.screen_id}')
    return ctx.navigator.tap_and_wait(
        point, (*COMMON_REDLINE_SPECS, *expected), asserted_screen=match.screen_id, poll_ms=150,
        allow_danger_band=DANGER_Y_MIN <= point[1] <= DANGER_Y_MAX, runtime_root=ctx.runtime_root,
    ).match


def _claim(ctx, match, parent, pos=None):
    expected = (GIFT_RESULT_CLOSE, parent)
    result = _tap(ctx, match, *expected, pos=pos)
    # 请求刚发出时，底层返回键仍可能可见，复核迟到的奖励框。
    if result.screen_id == parent.screen_id:
        result = _wait(ctx, *expected, delay=600)
    return _dismiss(ctx, result, parent)


def _dismiss(ctx, page, parent, target=None):
    goal = target or parent
    closed = backs = 0
    while page.screen_id != goal.screen_id:
        popup = page.screen_id == GIFT_RESULT_CLOSE.screen_id
        closed += int(popup)
        backs += int(not popup)
        if max(closed, backs) > 3:
            raise NavigationTimeoutError((goal.screen_id,), ())
        expected = (parent, goal) if popup and target else (goal,)
        page = _tap(ctx, page, GIFT_RESULT_CLOSE, *expected)
    return page, bool(closed)


def _collect(ctx):
    settings = ctx.settings
    claimed, checked = False, 0
    if settings['claim_gifts']:
        box = _tap(ctx, _wait(ctx, GIFT_ICON), GIFT_CLAIM_ALL, GIFT_CLOSE)
        if box.screen_id == GIFT_CLAIM_ALL.screen_id:
            box, claimed = _claim(ctx, box, GIFT_CLOSE)
        _, late = _dismiss(ctx, box, GIFT_CLOSE, COMMON_HOME)
        claimed |= late
    if settings['claim_missions']:
        page = _tap(ctx, _wait(ctx, MISSION_ICON), MISSION_BACK)
        for tab, point in MISSION_TABS.items():
            if tab in settings['mission_tabs']:
                page = _tap(ctx, page, MISSION_BACK, pos=point)
                page, _ = _claim(ctx, page, MISSION_BACK, MISSION_CLAIM_ALL)
                checked += 1
        _dismiss(ctx, page, MISSION_BACK, COMMON_HOME)
    now, hours = now_local(), settings['cooldown_hours']
    due = now + timedelta(hours=hours) if hours else next_game_day_reset(now)
    return TaskResult(TaskStatus.SUCCESS, next_run=due,
                      payload={'gifts_claimed': claimed, 'missions_checked': checked})


def run_daily_gifts(ctx: TaskContext) -> TaskResult:
    nav = ctx.navigator
    started = nav.reset_perf()
    ctx.check_cancelled()
    try:
        frame = ctx.engine.capture(tag='daily_gifts')
        hit = ctx.engine.match(frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            result = TaskResult(TaskStatus.BLOCKED_REDLINE, hit.screen_id)
            try:
                ctx.engine.dump_failure_frames('redline_' + hit.screen_id, runtime_root=ctx.runtime_root)
            except OSError as exc:
                ctx.log(f'红线现场转储失败：{exc}')
        elif not hit or hit.screen_id != COMMON_HOME.screen_id:
            result = TaskResult(TaskStatus.SKIPPED, '当前不在主页面，请先执行回主页')
        elif not (ctx.settings['claim_gifts'] or ctx.settings['claim_missions']):
            result = TaskResult(TaskStatus.SKIPPED, '未选择领取目标')
        else:
            result = _collect(ctx)
    except RedlineViolationError as exc:
        result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
    except NavigationTimeoutError as exc:
        result = TaskResult(TaskStatus.FAILED, str(exc))
    perf = nav.snapshot_perf(started)
    ctx.log(perf.format_line(ctx.task_id))
    return replace(result, perf=perf)
