import time
from dataclasses import replace

import numpy as np

from maaura.core.clock import next_game_day_reset, now_local
from maaura.runtime.race_selector import RACE_INFO_ROI, SORT_ROI, SelectorStatus, parse_track_condition, select_best_runner
from maaura.tasks._base import TaskResult, TaskStatus
from maaura.tasks.legend_race import screens as s
from maaura.tasks.legend_race.plugin import LegendRacePlugin
from maaura.tasks.legend_race.screens import (
    DAILY_CARD, RESUME_RACE_ROI, hub_match as _hub_match,
    DATE_CHANGED, LEGEND_CHALLENGE_HUB, LEGEND_ENTRY, LEGEND_LIST, LEGEND_RACE_HUB, LEGEND_RESULT, LEGEND_SELECT,
)
from maaura.tasks.legend_race.stages import (
    _PreLineup, _Skip, _check_ticket_text, _click, _guard, _is_pre_lineup, _is_resume_dialog,
    _item_confirm, _items, _label, _locate, _opponent, _paddock, _playback, _result, _settlement, _target, _ticket,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_RACE_SKIP, COMMON_REDLINE_SPECS, race_skip_bright
from maaura.vision.navigator import NavigationTimeoutError, WaitOutcome
from maaura.vision.redline import RedlineViolationError


def _hub_target(ctx, page):
    if page.match.screen_id == LEGEND_CHALLENGE_HUB.screen_id:
        hit = _hub_match(ctx, page.frame, s.HUB_FINISHED, s.HUB_CARD)
        if hit and hit.screen_id == s.HUB_FINISHED.screen_id:
            raise _Skip('每日传奇竞赛本日分已结束')
        if hit:
            return (508, 1001), LEGEND_LIST
    # 左下卡片文字跨过旧搜索框下缘，不能只截到字的上半部分。
    roi = (40, 245, 640, 865)
    items = _items(ctx, page, roi)
    labels = ('每日傳奇競賽', '傳奇競賽')
    direct = tuple(map(_label, labels))
    if page.match.screen_id != LEGEND_RACE_HUB.screen_id or any(i.score >= .9 and _label(i.text) in direct for i in items):
        return _locate(items, roi, labels), LEGEND_LIST
    # 顶部标题先于底部卡片到位，不能沿用过渡帧的文字坐标。
    deadline = time.monotonic() + 2.5
    while True:
        hit = _hub_match(ctx, page.frame, DAILY_CARD)
        if hit:
            # 模板右端包含箭头和卡片边缘，取左侧文字中心。
            x, y, _, _ = hit.matched_roi
            return (x + 79, y + 19), LEGEND_CHALLENGE_HUB
        if time.monotonic() + .15 > deadline:
            break
        ctx.check_cancelled()
        time.sleep(.15)
        page = replace(page, frame=ctx.engine.capture(tag='legend_race'))
    if not _hub_match(ctx, page.frame, LEGEND_RACE_HUB):
        raise s.NavigationStop('无法核实竞赛大厅')
    items = _items(ctx, page, roi)
    return _locate(items, roi, ('每日挑戰內容',)), LEGEND_CHALLENGE_HUB


class _LocalPage(Exception):
    """续赛与名单没有独立模板，必须交还原帧给授权分支，不能作为弹窗消掉。"""


def _navigate(ctx, targets, retry):
    guard = s.NavigationGuard()
    started = time.perf_counter()
    timeout, poll_ms = 15, 150

    def recover(frame):
        if LEGEND_LIST in targets:
            hit = _settlement(ctx, frame, 'summary', None) if COMMON_HOME in targets else None
            hit = hit or _is_resume_dialog(ctx, frame) or _is_pre_lineup(ctx, frame)
            if hit:
                raise _LocalPage(hit, frame)
        # 通用清障不认识右上删除区，必须先过本插件的禁点过滤与连续未命中门槛。
        guard.unknown(ctx, frame, time.perf_counter(), spent=False)
        return False

    def repeat(hit, frame):
        if guard.retry(frame, retry[1], retry[2], time.perf_counter()-started):
            return retry[2]

    try:
        outcome = ctx.navigator.ui_loop(
            (DATE_CHANGED, *targets), ((retry[0], repeat),) if retry else (),
            gentle_recover=recover, max_gentle_attempts=timeout*1000//poll_ms + 1,
            fallback_after_frames=1, fallback_after_s=0,
            stuck_timeout_s=timeout, click_interval_s=3, poll_ms=poll_ms,
            cancel_event=ctx.cancel_event, runtime_root=ctx.runtime_root)
    except _LocalPage as page:
        return WaitOutcome(*page.args, 1, time.perf_counter()-started)
    ctx.check_cancelled()
    if not outcome.match:
        raise s.NavigationStop(outcome.service_kind or outcome.reason)
    if outcome.match.screen_id == DATE_CHANGED.screen_id:
        raise s.NavigationStop('日期已变更，停止本轮')
    return outcome


def _wait(ctx, *targets, playback=None, opponent=False, allow_item_confirm=False, initial_stage=None, retry=None):
    if playback is None and not opponent:
        return _navigate(ctx, targets, retry)
    started = time.perf_counter()
    guard = s.NavigationGuard()
    stage = initial_stage
    skips, last = [], None
    for attempt in range(1, 721):
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag='legend_race')
        expected = (LEGEND_LIST, COMMON_HOME) if stage in ('defeat', 'reward', 'returning') else targets
        if stage == 'reward' and (initial_stage or 'item_confirmed' in playback or 'resumed_race' in playback):
            expected += (LEGEND_CHALLENGE_HUB,)
        specs = (DATE_CHANGED, *expected, *((retry[0],) if retry else ()))
        hit = _hub_match(ctx, frame, *((COMMON_RACE_SKIP, *specs) if stage == 'race' else specs))
        if hit and hit.screen_id == DATE_CHANGED.screen_id:
            raise s.NavigationStop('日期已变更，停止本轮', spent=playback is not None)
        if stage == 'reward' and hit and hit.screen_id == LEGEND_CHALLENGE_HUB.screen_id:
            ticket = ctx.engine.ocr_roi_text(frame, (575, 830, 55, 30), only_rec=True)
            _guard(ctx, ticket or '')
            if ticket != '0/1':
                hit = None
        if not hit and opponent:
            hit = _opponent(ctx, frame)
        now = time.perf_counter()
        if hit and hit.screen_id == COMMON_RACE_SKIP.screen_id:
            if race_skip_bright(frame):
                if len(skips) < 8 and (not skips or now - skips[-1] >= 1.5):
                    _click(ctx, (561, 1223), hit.screen_id)
                    skips.append(now)
            else:
                stage = _settlement(ctx, frame, stage, playback)
        elif hit and opponent and hit.screen_id == LEGEND_LIST.screen_id:
            if guard.retry(frame, retry[1], retry[2], now-started):
                _ticket(ctx, WaitOutcome(hit, frame, attempt, now-started))
                _click(ctx, retry[2], hit.screen_id)
        elif hit:
            return WaitOutcome(hit, frame, attempt, time.perf_counter() - started)
        elif stage:
            before = stage
            stage = _settlement(ctx, frame, stage, playback)
            if stage != before:
                guard.misses = 0
            elif stage in ('victory', 'defeat', 'reward', 'returning') and guard.unknown(ctx, frame, now, spent=True):
                started = time.perf_counter()
        elif playback is None:
            if guard.unknown(ctx, frame, now, spent=False):
                started = time.perf_counter()
        elif allow_item_confirm and 'item_confirmed' not in playback and _item_confirm(ctx, frame):
            playback.update(item_confirmed=True, lineup=True, ticket_spent=True)
            stage, started = 'race', time.perf_counter()
            continue
        elif 'resumed_race' in playback and _paddock(ctx, frame, playback):
            playback.setdefault('lineup', True)
            stage, started = 'race', time.perf_counter()
            continue
        else:
            stage, last = _playback(ctx, frame, playback, last)
        # 实机完整赛程超过一分钟，拍摄和快进图标均不是确认按钮。
        racing = playback and 'lineup' in playback
        if time.perf_counter() - started >= (360 if racing else 45 if initial_stage else 15):
            break
        time.sleep(.65 if racing else .15)
    paths = ctx.engine.dump_failure_frames('legend_timeout', runtime_root=ctx.runtime_root)
    error = NavigationTimeoutError(tuple(t.screen_id for t in targets), paths)
    if playback is None:
        raise s.NavigationStop(str(error))
    raise error


def _tap(ctx, page, pos, *targets, danger=False):
    for source in (COMMON_HOME, LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB, LEGEND_LIST):
        if page.match.screen_id == source.screen_id:
            _click(ctx, pos, source.screen_id)
            return _wait(ctx, *targets, opponent=source == LEGEND_LIST, retry=(source, page.frame, pos))
    if page.match.screen_id in ('legend_race.opponent', LEGEND_RESULT.screen_id):
        _click(ctx, pos, page.match.screen_id)
        if page.match.screen_id == LEGEND_RESULT.screen_id:
            return _wait(ctx, *targets, initial_stage='returning', playback={})
        return _wait(ctx, *targets)
    ctx.check_cancelled()
    outcome = ctx.navigator.tap_and_wait(pos, (DATE_CHANGED, *targets), asserted_screen=page.match.screen_id,
                                         allow_danger_band=danger, timeout_s=15, runtime_root=ctx.runtime_root)
    if outcome.match.screen_id == DATE_CHANGED.screen_id:
        raise s.NavigationStop('日期已变更，停止本轮')
    return outcome


def _modal_button(ctx, page):
    items = _items(ctx, page, (30, 1135, 660, 95))
    _check_ticket_text(ctx, ''.join(i.text for i in items))
    if len(items) != 2:
        raise _Skip('详情双按钮不明确')
    _locate(items, (50, 1140, 300, 85), ('取消',))
    # 白字在黄绿色底上的原色识别置信度仅 0.76，蓝通道对比度最高。
    frame = page.frame
    for x, expected in ((65, False), (385, True)):
        band = frame[1150:1210, x:x+265]
        green = (band[:, :, 1] > 150) & (band[:, :, 0] < 100) & (band[:, :, 2] < 200)
        if (green.mean() > .55) != expected:
            raise _Skip('详情按钮颜色不符')
    roi = (375, 1140, 290, 82)
    blue = np.broadcast_to(frame[:, :, :1], frame.shape)
    buttons = _items(ctx, replace(page, frame=blue), roi)
    if len(buttons) != 1:
        raise _Skip('详情参赛按钮不唯一')
    return _locate(buttons, roi, ('出賽', '參賽', '出賽！', '參賽！'))


# 旧首锚包含其他赛事的 EXTREME 字样，HARD 必须另核赛道和排序栏。
_DECIDE = replace(LEGEND_SELECT, screen_id='legend_race.decide', anchors=LEGEND_SELECT.anchors[1:])


def _selection(ctx, page):
    if page.match.screen_id == _DECIDE.screen_id:
        track = ctx.engine.ocr_roi_text(page.frame, RACE_INFO_ROI, only_rec=True) or ''
        order = ctx.engine.ocr_roi_text(page.frame, SORT_ROI, only_rec=True) or ''
        _guard(ctx, track + order)
        condition = parse_track_condition(track)
        if not condition or order not in ('升序', '降序'):
            raise _Skip('无法核验选马页赛道与排序')
        return replace(page, match=replace(page.match, screen_id=LEGEND_SELECT.screen_id)), condition
    return page, None


def _enter(ctx):
    page = _wait(ctx, LEGEND_LIST, LEGEND_CHALLENGE_HUB, LEGEND_RACE_HUB, COMMON_HOME)

    if page.match.screen_id == COMMON_HOME.screen_id:
        page = _tap(ctx, page, (545, 1215), LEGEND_RACE_HUB, danger=True)
    for hub in (LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB):
        if page.match.screen_id == hub.screen_id:
            pos, target = _hub_target(ctx, page)
            page = _tap(ctx, page, pos, target)
    return page


def _race(ctx, settings, verified, payload):
    page = _enter(ctx)
    if page.match.screen_id == 'legend_race.summary':
        _authorize(settings, verified or ctx.allow_unverified is True)
        payload['ticket_spent'] = True
        stage = _settlement(ctx, page.frame, 'race', payload)
        _wait(ctx, LEGEND_LIST, COMMON_HOME, LEGEND_CHALLENGE_HUB, playback=payload, initial_stage=stage)
        return '已接管完成传奇竞赛赛果领奖'
    failed = list(dict.fromkeys(n.strip() for n in settings['failed_skip'].split(',') if n.strip()))
    if isinstance(page.match, _PreLineup):
        if settings['dry_run']:
            raise _Skip('dry_run 拦截：检测到传奇竞赛未扣券出赛名单，确认前停手')
        _authorize(settings, verified or ctx.allow_unverified is True)
        name = page.match.title
        payload['pre_lineup'] = name
        _click(ctx, (360, 1173), page.match.screen_id)
        page = _wait(ctx, LEGEND_RESULT, playback=payload, allow_item_confirm=True)
        _complete(ctx, page, name, failed, payload, payload, resumed=False)
        return
    if page.match.screen_id == 'legend_race.resume':
        name = ctx.engine.ocr_roi_text(page.frame, RESUME_RACE_ROI, only_rec=True)
        _guard(ctx, name or '')
        payload['resumed_race'] = name
        if settings['dry_run']:
            raise _Skip('dry_run 拦截：检测到传奇竞赛中断存档，续赛前停手')
        _authorize(settings, verified or ctx.allow_unverified is True)
        if not name or not name.strip():
            raise _Skip('中断赛事名不可读')
        payload['ticket_spent'] = True
        _click(ctx, (518, 834), page.match.screen_id)
        page = _wait(ctx, LEGEND_SELECT, LEGEND_RESULT, playback=payload)
        page = _finish(ctx, page, settings, verified, name, failed, payload, resumed=True)
        if not page or page.match.screen_id == COMMON_HOME.screen_id or ('alert' in payload and 'lost_target' not in payload):
            return '已接管完成传奇竞赛中断存档'
    try:
        _ticket(ctx, page)
    except _Skip:
        if 'resumed_race' in payload:
            return '已接管完成传奇竞赛中断存档'
        raise
    _challenge(ctx, page, settings, verified, failed, payload)


def _challenge(ctx, page, settings, verified, failed, payload):
    had_failed = bool(failed)
    name, pos, cursor, page = _target(ctx, page, settings, failed)
    # 详情与普通每日竞赛共用模板，必须从双锚点传奇列表进入。
    page = _tap(ctx, page, pos, LEGEND_ENTRY, LEGEND_SELECT)
    from_opponent = page.match.screen_id == 'legend_race.opponent'
    modal = False
    if from_opponent:
        _authorize(settings, verified or ctx.allow_unverified is True)
        page = _tap(ctx, page, (145, 686), LEGEND_ENTRY, LEGEND_SELECT)
    if page.match.screen_id == LEGEND_ENTRY.screen_id:
        visible = _ticket(ctx, page, from_opponent=from_opponent)
        _authorize(settings, verified or ctx.allow_unverified is True)
        if visible:
            roi = (150, 1010, 440, 78)
            pos = _locate(_items(ctx, page, roi), roi, ('出賽', '參賽', '出賽！', '參賽！'))
            # 这里可能直达结算，超时无法证明未扣券，不能自动重试。
            try:
                page = _tap(ctx, page, pos, LEGEND_SELECT, LEGEND_RESULT)
            except NavigationTimeoutError as exc:
                raise s.NavigationStop(str(exc), spent=True) from exc
        else:
            pos = _modal_button(ctx, page)
            modal = True
            page = _tap(ctx, page, pos, LEGEND_SELECT, _DECIDE, danger=1090 <= pos[1] <= 1265)
    if had_failed and not failed:
        payload['cleared_failed_skip'] = True
    completed = _finish(ctx, page, settings, verified, name, failed, payload, resumed=False,
                        from_opponent=from_opponent, modal=modal)
    if cursor is not None and completed and not ('alert' in payload and payload['alert']['level'] == 'error'):
        payload['sequence_cursor'] = cursor
        payload.setdefault('persist_settings', {})['sequence_cursor'] = cursor


def _finish(ctx, page, settings, verified, name, failed, payload, *, resumed, from_opponent=False, modal=False):
    playback = payload if resumed else {}
    page, condition = _selection(ctx, page)
    if page.match.screen_id == LEGEND_SELECT.screen_id:
        _ticket(ctx, page, resumed=resumed, from_opponent=from_opponent, modal=modal)
        _authorize(settings, verified or ctx.allow_unverified is True)
        outcome = select_best_runner(ctx, condition=condition, asserted_screen=LEGEND_SELECT.screen_id)
        if outcome.status != SelectorStatus.SELECTED:
            payload['alert'] = dict(level='error', message='每日传奇竞赛：'+outcome.reason+'，请检查阵容')
            return
        targets = (LEGEND_SELECT, _DECIDE) if modal else (LEGEND_SELECT,)
        page, current = _selection(ctx, ctx.navigator.wait_for_screen(targets, runtime_root=ctx.runtime_root))
        if current and current != outcome.condition:
            raise _Skip('选马后赛道条件变更')
        _ticket(ctx, page, resumed=resumed, from_opponent=from_opponent, modal=modal)
        _click(ctx, (360, 1080), page.match.screen_id)
        try:
            page = _wait(ctx, LEGEND_RESULT, playback=playback, allow_item_confirm=not resumed)
        finally:
            if 'ticket_spent' in playback or 'lineup' in playback:
                payload['ticket_spent'] = True
    return _complete(ctx, page, name, failed, payload, playback, resumed=resumed)


def _complete(ctx, page, name, failed, payload, playback, *, resumed):
    payload['ticket_spent'] = True
    name = payload['resumed_race'] if resumed else name
    if page.match.screen_id in (LEGEND_LIST.screen_id, COMMON_HOME.screen_id, LEGEND_CHALLENGE_HUB.screen_id):
        _result(ctx, playback['outcome'], name, failed, payload)
        if resumed:
            payload['resumed_win'] = playback['outcome'] == 'WIN'
        return page
    text = ctx.engine.ocr_roi_text(page.frame, (50, 110, 620, 390), only_rec=False)
    _guard(ctx, text or '')
    _result(ctx, text, name, failed, payload)
    return _tap(ctx, page, (361, 1182), LEGEND_LIST, COMMON_HOME, danger=True)


def _authorize(settings, verified):
    if settings['dry_run']:
        raise _Skip('dry_run 拦截：已核验免费传奇券，出赛确认前停手')
    if verified is not True or not settings['enabled']:
        raise _Skip('未验证或未启用，禁止出赛')


def run_legend_race(ctx, *, plugin=None):
    plugin = plugin or LegendRacePlugin()
    settings = plugin.validate_settings(ctx.settings)
    start = ctx.navigator.reset_perf()
    payload = {}
    original = ctx.navigator.redline_specs
    ctx.navigator.redline_specs = tuple(dict.fromkeys((*COMMON_REDLINE_SPECS, *original)))
    try:
        reason = _race(ctx, settings, plugin.verified, payload) or '每日传奇竞赛已结束'
        status = TaskStatus.SUCCESS
        if 'alert' in payload and payload['alert']['level'] == 'error':
            status, reason = TaskStatus.NEEDS_REVIEW, payload['alert']['message']
    except _Skip as exc:
        status = TaskStatus.NEEDS_REVIEW if 'ticket_spent' in payload else TaskStatus.SKIPPED
        reason = str(exc)
    except RedlineViolationError as exc:
        status, reason = TaskStatus.BLOCKED_REDLINE, str(exc)
    except s.NavigationStop as exc:
        status, reason = exc.status, str(exc)
        if status == TaskStatus.RECOVERABLE and 'ticket_spent' in payload:
            status = TaskStatus.NEEDS_REVIEW
    except NavigationTimeoutError as exc:
        status = TaskStatus.NEEDS_REVIEW if 'ticket_spent' in payload or 'pre_lineup' in payload else TaskStatus.RECOVERABLE
        reason = str(exc)
    finally:
        ctx.navigator.redline_specs = original
    perf = ctx.navigator.snapshot_perf(start)
    ctx.log(perf.format_line(ctx.task_id))
    reset = next_game_day_reset(now_local()) if status in (TaskStatus.SUCCESS, TaskStatus.SKIPPED) else None
    return TaskResult(status, reason, reset, perf=perf, payload=payload)
