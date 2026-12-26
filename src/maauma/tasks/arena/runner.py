import time
from datetime import timedelta

from maauma.core.clock import RP_MAX, RP_RECOVERY_SECONDS, next_game_day_reset, now_local
from maauma.tasks._base import TaskResult, TaskStatus as Status
from maauma.tasks.arena import screens as s
from maauma.tasks.arena.plugin import ArenaPlugin
from maauma.vision.common_screens import COMMON_REDLINE_SPECS
from maauma.vision.redline import RedlineViolationError, check_redline_screen, check_spend_guard


def _guard(text):
    verdict = check_spend_guard(text)
    if verdict.blocked:
        raise RedlineViolationError(verdict)


def _popup(engine, frame):
    items = engine.fullscreen_ocr_fallback(frame, reason='arena_unknown')
    text = ''.join(i.text for i in items).replace(' ', '').upper()
    _guard(text)
    if any(w in text for w in ('再次', '參賽', '参赛', '使用', '消耗', '購買', '购买', '花費',
                               '花费', '兌換', '兑换', '消費', '消费', '抽取', '支付')):
        return None

    def region(left, top, right, bottom):
        return ''.join(i.text for i in items for x, y, w, h in [i.box] if i.score >= .85
                       and left <= x+w/2 <= right and top <= y+h/2 <= bottom).upper()

    body = region(200, 380, 520, 680)
    if ('日期已變更' in body or '日期已更新' in body) and region(200, 780, 520, 890) == 'OK':
        return 'arena.reset', (360, 835)
    title = region(0, 0, 720, 650)
    if ('CLASS' in title and '晉級' in title.replace('首次晉級報酬', '') and '首次晉級報酬' in text
            and region(250, 1100, 470, 1240) == '繼續'):
        return 'arena.promotion', (360, 1179)


def _tap(ctx, sid, pos):
    ctx.check_cancelled()
    ctx.engine.tap(*pos, asserted_screen=sid, allow_danger_band=1090 <= pos[1] <= 1265)
    ctx.navigator.record_step()


def _settlement(ctx, page, frame, expected):
    if page == s.ARENA_SUMMARY:
        items = ctx.engine.ocr_roi(frame, (210, 1060, 300, 100), only_rec=False)
        _guard(''.join(i.text for i in items))
        if len(items) != 1 or items[0].score < .9 or items[0].text != '繼續':
            return None
    if page != s.ARENA_WIN_DETAIL:
        return page
    # 明细图标早于按钮出现，且報酬关闭后的 LOSE 双钮页保留同一图标。
    b, g, r = map(int, frame[1225, 300])
    if g > 160 and g - max(b, r) > 40 and expected != s.ROUTE[s.ARENA_REWARD][1]:
        return page
    blue, green, red = map(int, frame[1225, 580])
    if r > 200 and g < 150 and green > 160 and green - max(blue, red) > 40:
        left = ctx.engine.ocr_roi_text(frame, (120, 1185, 160, 40), only_rec=True)
        _guard(left)
        if left in ('再次参賽', '再次參賽', '再次参赛'):
            return s.ARENA_DONE
    return None


def _wait(ctx, expected):
    started, misses, recovered = time.monotonic(), 0, False
    # 扣款后可能长时间停留在旧帧，绝不重发參賽。
    grace = 25 if expected == (s.ARENA_RESULT,) else 1.5
    if s.ARENA_REWARD in expected or s.ARENA_RACE_END in expected or s.ARENA_WIN_DETAIL in expected:
        grace = 20
    # 实机切入大厅会先黑屏再 Connecting，过早调用一次性兜底会把加载帧判为迷路。
    if expected in ((s.ARENA_RACE,), (s.ARENA_LOBBY,), (s.ARENA_ENTRY,), (s.ARENA_ITEM_SELECT,)) or s.ARENA_SELECT in expected:
        grace = 20
    while time.monotonic() - started < grace + 8:
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag='arena')
        hit = ctx.engine.match(frame, expected, redline_specs=COMMON_REDLINE_SPECS)
        if hit is not None:
            verdict = check_redline_screen(hit.screen_id)
            if verdict.blocked:
                raise RedlineViolationError(verdict)
            page = next(p for p in expected if p.screen_id == hit.screen_id)
            if ready := _settlement(ctx, page, frame, expected):
                return ready, frame
        misses += 1
        if not recovered and ctx.navigator.should_trigger_l3(misses, time.monotonic() - started, min_elapsed_s=grace):
            popup = _popup(ctx.engine, frame)
            if not popup:
                break
            _tap(ctx, *popup)
            recovered = True
        time.sleep(.15)
    raise TimeoutError('无法确认竞技场后继屏')


def _entrance(ctx, frame):
    # 标题可能先于入口卡片到位，空识别只重采一帧，不重发导航。
    for attempt in range(2):
        if attempt:
            _, frame = _wait(ctx, (s.ARENA_RACE,))
        items = ctx.engine.ocr_roi(frame, (10, 232, 700, 800), only_rec=False)
        _guard(''.join(i.text for i in items))
        points = [(x+w//2, y+h//2) for i in items for x, y, w, h in [i.box]
                  if i.score >= .9 and i.text in ('隊伍競技場', '队伍竞技场')]
        if len(points) == 1 and 232 <= points[0][1] < 1032:
            return points[0]
        if points:
            break
    raise TimeoutError('未唯一定位隊伍競技場入口')


def run_arena(ctx):
    cfg, nav = ArenaPlugin().validate_settings(ctx.settings), ctx.navigator
    started = nav.reset_perf()
    planned = completed = spent = 0
    reserve = cfg['reserve_rp']

    def finish(status, reason, retry=None):
        perf = nav.snapshot_perf(started)
        ctx.log(perf.format_line('arena'))
        return TaskResult(status, reason, retry, spent_rp=spent, perf=perf,
                          payload=dict(planned=planned, completed=completed))

    try:
        page, frame = _wait(ctx, s.START)
        now = now_local()
        if page == s.COMMON_HOME and (rp := ctx.engine.read_rp(frame)) is not None:
            if rp[1] != RP_MAX or not 0 <= rp[0] <= RP_MAX:
                return finish(Status.SKIPPED, 'RP 读数越界')
            ctx.ledger.observe_rp(rp[0], now=now, maximum=rp[1])
        estimate = ctx.ledger.estimate_rp(now)
        if estimate is None or not 0 <= estimate[0] <= RP_MAX:
            return finish(Status.SKIPPED, '无法读取当前 RP，fail-closed 停手')
        available, anchor = estimate
        planned = max(0, available - reserve)
        if cfg['mode'] == 'count':
            planned = min(planned, cfg['target_count'])
        retry = anchor + timedelta(seconds=RP_RECOVERY_SECONDS * (reserve + 1 - available + planned))
        if not planned:
            return finish(Status.SKIPPED, 'RP 不足', retry)
        for _ in range(16 * planned):
            if completed == planned and page in (s.ARENA_LOBBY, s.COMMON_HOME):
                next_run = retry if available - completed <= reserve else next_game_day_reset(now_local())
                return finish(Status.SUCCESS, '竞技场完成', next_run)
            pos, expected = s.ROUTE[page]
            if page == s.ARENA_RACE:
                pos = _entrance(ctx, frame)
            elif page == s.ARENA_SELECT:
                pos = s.OPPONENTS[cfg['opponent_slot']]
            elif page == s.ARENA_ITEM_SELECT:
                if cfg['dry_run']:
                    return finish(Status.SKIPPED, 'dry_run 拦截：已到达選擇道具页，扣 RP 前停手')
                if cfg['enabled'] is not True or not (ArenaPlugin.verified is True or ctx.allow_unverified is True):
                    return finish(Status.SKIPPED, '未验收或未启用，禁止扣 RP')
                _confirm(ctx, reserve + spent + 1, frame)
            elif page == s.ARENA_RESULT:
                spent += 1  # 结果页已经确认扣款，即使后续结算中断也要上报调度器。
            elif page in s.DONE:
                completed += 1
            _tap(ctx, page.screen_id, pos)
            page, frame = _wait(ctx, expected)
        raise TimeoutError('竞技场步骤超限')
    except (TimeoutError, RedlineViolationError) as exc:
        status = Status.BLOCKED_REDLINE if isinstance(exc, RedlineViolationError) else Status.NEEDS_REVIEW
        try:
            ctx.engine.dump_failure_frames('arena_stop', runtime_root=ctx.runtime_root)
        except OSError as error:
            ctx.log(f'竞技场留证失败：{error}')
        return finish(status, str(exc))


def _confirm(ctx, need, frame):
    # 整个按钮有两行，纯识别会返回空串；同帧分行核验操作与费用。
    text = ctx.engine.ocr_roi_text(frame, (460, 878, 100, 39), only_rec=True)
    cost = ctx.engine.ocr_roi_text(frame, (448, 915, 130, 31), only_rec=True)
    _guard(text + cost)
    if text.strip() not in ('參賽！', '參賽!', '參賽') or cost.replace(' ', '') != '消耗RP1':
        raise TimeoutError('未确认參賽按钮或消耗 RP 1')
    if not ctx.ledger.has_enough_rp(need, now=now_local()):
        raise TimeoutError('未确认 RP 余额')
