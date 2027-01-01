import time
from dataclasses import replace
from datetime import timedelta

from maaura.core.clock import next_game_day_reset, now_local
from maaura.runtime.context import TaskContext
from maaura.tasks._base import TaskResult, TaskStatus
from maaura.tasks.daily_gifts.screens import (
    GIFT_CLAIM_ALL, GIFT_CLOSE, GIFT_ICON, GIFT_RESULT_CLOSE, MISSION_BACK,
    MISSION_CLAIM_ALL, MISSION_ICON, MISSION_TABS, is_mission_tab_selected,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import frame_diff_score
from maaura.vision.navigator import NavigationTimeoutError
from maaura.vision.redline import (
    DANGER_Y_MAX, DANGER_Y_MIN, GEM_SPEND_VERBS, RedlineViolationError, check_redline_screen,
)


class _Notice(Exception):
    pass


def _click(ctx, point, sid):
    ctx.check_cancelled()
    ctx.engine.tap(*point, asserted_screen=sid, allow_danger_band=DANGER_Y_MIN <= point[1] <= DANGER_Y_MAX)
    ctx.navigator.record_step()


def _wait(ctx, *expected, grace_parent=None, retry=None, tab_frame=None):
    started = since = time.monotonic()
    deadline, misses = started + 8, 0
    icons = tuple(s for s in (GIFT_ICON, MISSION_ICON) if retry and s.screen_id == retry[1])
    retried = False
    while time.monotonic() < deadline:
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag='daily_gifts')
        hit = ctx.engine.match(frame, (*expected, *icons), redline_specs=COMMON_REDLINE_SPECS)
        now = time.monotonic()
        if hit:
            if hit.is_redline:
                raise RedlineViolationError(check_redline_screen(hit.screen_id))
            misses = 0
            if retry and hit.screen_id == retry[1]:
                # 分页前后都可见返回键，只有页签区域变化才说明切换已响应。
                if tab_frame is not None and frame_diff_score(tab_frame, frame, roi=(15, 455, 690, 60)) > .02:
                    return hit, frame
                if not retried and now - started >= 3:
                    _click(ctx, *retry)
                    retried = True
            elif any(hit.screen_id == spec.screen_id for spec in expected):
                if hit.screen_id != grace_parent or now - started >= .6:
                    return hit, frame
        else:
            if not misses:
                since = now
            misses += 1
            # 子页淡入时返回键可能先于页面锚点出现，不能把它当弹窗关掉。
            if misses >= 3 and now - since >= 4.0:
                misses = 0
                probe = ctx.navigator.probe_unknown(
                    frame, asserted_prefix=ctx.task_id, redline_specs=COMMON_REDLINE_SPECS,
                    forbid_words=(*GEM_SPEND_VERBS, '消費', '消费', '扣除', '耗費', '耗费', '扣款'),
                    forbid_labels=('返回',) if MISSION_BACK in expected or GIFT_CLOSE in expected else (),
                    cancel_event=ctx.cancel_event, runtime_root=ctx.runtime_root,
                )
                if probe.action == 'service_notice':
                    raise _Notice(probe.service_kind)
                if probe.action == 'dismissed':
                    ctx.log(f'领奖清障：{probe.matched_label} 样本={probe.sample_path}')
                if probe.action in ('dismissed', 'wait'):
                    deadline = min(started + 16, time.monotonic() + 8)
        time.sleep(.15)
    raise NavigationTimeoutError(tuple(s.screen_id for s in expected), ())


def _tap(ctx, page, *expected, pos=None, grace_parent=None):
    match, frame = page
    x, y, w, h = match.matched_roi
    point = pos or (x + w // 2, y + h // 2)
    if pos is not None and match.screen_id != MISSION_BACK.screen_id:
        raise ValueError(f'任务坐标 {pos} 需要任务页，实际 {match.screen_id}')
    _click(ctx, point, match.screen_id)
    tab = pos in MISSION_TABS.values()
    entry = match.screen_id in (GIFT_ICON.screen_id, MISSION_ICON.screen_id)
    return _wait(ctx, *expected, grace_parent=grace_parent, retry=(point, match.screen_id) if tab or entry else None,
                 tab_frame=frame if tab else None)


def _claim(ctx, match, parent, pos=None):
    # 请求刚发出时底层返回键仍可见，只延迟接受父页，不延迟处理奖励框。
    result = _tap(ctx, match, GIFT_RESULT_CLOSE, parent, pos=pos, grace_parent=parent.screen_id)
    return _dismiss(ctx, result, parent)


def _dismiss(ctx, page, parent, target=None):
    goal = target or parent
    closed = backs = 0
    while page[0].screen_id != goal.screen_id:
        popup = page[0].screen_id == GIFT_RESULT_CLOSE.screen_id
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
        if box[0].screen_id == GIFT_CLAIM_ALL.screen_id:
            box, claimed = _claim(ctx, box, GIFT_CLOSE)
        _, late = _dismiss(ctx, box, GIFT_CLOSE, COMMON_HOME)
        claimed |= late
    if settings['claim_missions']:
        page = _tap(ctx, _wait(ctx, MISSION_ICON), MISSION_BACK)
        for tab, point in MISSION_TABS.items():
            if tab in settings['mission_tabs']:
                # 重复点击已选页签不会产生切页帧差，会误判为吞点。
                if not is_mission_tab_selected(page[1], tab):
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
            raise RedlineViolationError(check_redline_screen(hit.screen_id))
        elif not hit or hit.screen_id != COMMON_HOME.screen_id:
            result = TaskResult(TaskStatus.SKIPPED, '当前不在主页面，请先执行回主页')
        elif not (ctx.settings['claim_gifts'] or ctx.settings['claim_missions']):
            result = TaskResult(TaskStatus.SKIPPED, '未选择领取目标')
        else:
            result = _collect(ctx)
    except RedlineViolationError as exc:
        result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
    except (_Notice, NavigationTimeoutError) as exc:
        status = {'common.maintenance': TaskStatus.MAINTENANCE, 'common.app_update': TaskStatus.APP_UPDATE_REQUIRED}
        result = TaskResult(status.get(str(exc), TaskStatus.RECOVERABLE), str(exc))
    if result.status in (TaskStatus.BLOCKED_REDLINE, TaskStatus.RECOVERABLE):
        try:
            ctx.engine.dump_failure_frames(result.status.value, runtime_root=ctx.runtime_root)
        except OSError as exc:
            ctx.log(f'领奖现场转储失败：{exc}')
    perf = nav.snapshot_perf(started)
    ctx.log(perf.format_line(ctx.task_id))
    return replace(result, perf=perf)
