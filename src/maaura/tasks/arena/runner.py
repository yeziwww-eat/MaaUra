import re
import time
from datetime import timedelta
from types import SimpleNamespace

from maaura.core.clock import RP_MAX, RP_RECOVERY_SECONDS, next_game_day_reset, now_local
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.arena import screens as s
from maaura.tasks.arena.plugin import ArenaPlugin
from maaura.vision.common_screens import COMMON_RACE_SKIP, COMMON_REDLINE_SPECS, race_skip_bright
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.matcher import is_black_frame
from maaura.vision.redline import (RedlineKind, RedlineVerdict, RedlineViolationError,
                                   check_redline_screen, check_spend_guard)


def _guard(text):
    verdict = check_spend_guard(text)
    if verdict.blocked:
        raise RedlineViolationError(verdict)


SEASON = ('維持', '维持', '晉級', '晋级', '降級', '降级', '結算', '结算', '結果發表', '结果发表',
          '新賽季', '新赛季', '獲得報酬', '获得报酬', '領取完畢', '领取完毕', 'CLASS')
ADVANCE = ('繼續', '继续', '關閉', '关闭', 'OK', '確定', '确定', 'NEXT')


class _UnverifiedCost(Exception):
    pass


class _ServiceNotice(Exception):
    pass


def _popup(engine, frame, items, *, entering, retry_card):
    text = ''.join(i.text for i in items).replace(' ', '').upper()
    _guard(text)
    if any(w in text for w in ('再次', '參賽', '参赛', '使用', '消耗', '購買', '购买', '花費',
                               '花费', '兌換', '兑换', '消費', '消费', '抽取', '支付', '回復', '回复',
                               '寶石', '宝石', '道具', '取消', '刪除', '删除', '放棄', '放弃', '重置')):
        return None

    number = r'(?:\d+|\d{1,3}(?:,\d{3})+)'
    if (any(i.score >= .90 and 320 <= i.box[1] <= 520 and
            i.text.strip().rstrip('！!') in ('更新高分紀錄', '更新高分纪录') for i in items)
            and any(i.score >= .90 and 460 <= i.box[1] <= 720 and
                    re.fullmatch(rf'(?:{number}pt|第{number}名)', i.text.replace(' ', ''), re.I) for i in items)):
        return 'arena.high_score', (360, 640)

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
    if not entering:
        return None
    buttons = [(x+w//2, y+h//2, i.score) for i in items for x, y, w, h in [i.box]
               if i.text.strip().upper() in ADVANCE and 0 <= x+w//2 < 720 and 640 <= y+h//2 <= 1240]
    if buttons:
        if len(buttons) == 1 and buttons[0][2] >= .90 and any(word in text for word in SEASON):
            return 'arena.season', buttons[0][:2]
        return None
    # 「降級區間內」也出现在普通入口卡片；只有同帧竞赛标题和唯一入口同时可见才可补点。
    if retry_card and not any(w in text for w in (*ADVANCE, '取消', '確認', '确认')):
        hit = engine.match(frame, (s.ARENA_RACE,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.screen_id == s.ARENA_RACE.screen_id:
            points = _card_points(items)
            if len(points) == 1:
                return hit.screen_id, points[0]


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
    single, dual = s.detail_buttons(frame)
    if single and expected != s.ROUTE[s.ARENA_REWARD][1]:
        return page
    if dual:
        left = ctx.engine.ocr_roi_text(frame, (120, 1185, 160, 40), only_rec=True)
        _guard(left)
        if left in ('再次参賽', '再次參賽', '再次参赛'):
            return s.ARENA_DONE
    return None


def _match(ctx, frame, candidates):
    hit = ctx.engine.match(frame, candidates, redline_specs=COMMON_REDLINE_SPECS)
    if hit is not None and (verdict := check_redline_screen(hit.screen_id)).blocked:
        raise RedlineViolationError(verdict)
    return hit


def _local_page(engine, frame, expected):
    def anchor(roi, label, *alternatives, detect=False):
        items = engine.ocr_roi(frame, roi, only_rec=not detect)
        _guard(''.join(i.text for i in items))
        if detect:
            return any(i.score >= .90 and label in i.text for i in items)
        return len(items) == 1 and items[0].score >= .90 and items[0].text in (label, *alternatives)

    # 金字星光会干扰模板，先排除再次參賽双钮页，再核实标题与按钮文字。
    if s.ARENA_REWARD in expected:
        if (s.reward_bright(frame)
                and anchor((200, 80, 320, 95), '勝利報酬', '胜利报酬')
                and anchor((290, 1148, 140, 56), '繼續', '继续')):
            return s.ARENA_REWARD

    # 飘云会遮住标题背景，必须同时核实左上角场名；结果按钮避开左侧闪光奖台。
    if (s.ARENA_SELECT in expected and anchor((260, 185, 200, 50), '選擇對戰對手')
            and anchor((10, 155, 220, 55), '隊伍競技場', detect=True)):
        return s.ARENA_SELECT
    if s.ARENA_RESULT in expected and anchor((265, 1140, 225, 76), '觀看所有競賽結果'):
        return s.ARENA_RESULT
    return None


def _grace(expected):
    # 扣款后可能长时间停留在旧帧，绝不重发參賽。
    if expected == (s.ARENA_RESULT,):
        return 25
    if s.ARENA_SUMMARY in expected or s.ARENA_WIN in expected:
        return 35  # 五场滚动和礼盒动画实测超过 20 秒，须等「繼續」淡入。
    # 实机切入大厅会先黑屏再 Connecting，过早调用一次性兜底会把加载帧判为迷路。
    if expected in ((s.ARENA_RACE,), (s.ARENA_LOBBY,), (s.ARENA_ENTRY,), (s.ARENA_ITEM_SELECT,)):
        return 20
    if any(p in expected for p in (s.ARENA_SELECT, s.ARENA_REWARD, s.ARENA_RACE_END, s.ARENA_WIN_DETAIL)):
        return 20
    return 1.5


def _probe(ctx, frame, entering, retry_card):
    items = ctx.engine.fullscreen_ocr_fallback(frame, reason='arena_unknown')
    if popup := _popup(ctx.engine, frame, items, entering=entering, retry_card=retry_card):
        return popup
    # 分类器没有 items 参数，仅在本帧复用 OCR，不改写常驻引擎。
    cached = SimpleNamespace(match=ctx.engine.match, fullscreen_ocr_fallback=lambda *a, **kw: items)
    decision = classify_unknown_screen(frame, engine=cached, redline_specs=COMMON_REDLINE_SPECS,
                                       runtime_root=ctx.runtime_root)
    if decision.action == 'abort_redline':
        reason = decision.reason
        kind = RedlineKind.REFILL_ASK_USER if '药' in reason or '恢复' in reason else RedlineKind.GEM_SPEND_FORBIDDEN
        raise RedlineViolationError(RedlineVerdict(True, kind, (reason,), reason))
    if decision.action == 'service_notice':
        raise _ServiceNotice(decision.service_kind)
    pos = decision.target_pos
    labels = [i.text.strip().upper() for i in items]
    if (decision.action == 'tap_dismiss' and pos and 0 <= pos[0] < frame.shape[1] and 0 <= pos[1] < 1090
            and sum(label in (*ADVANCE, '取消', '確認', '确认', '返回') for label in labels) <= 1
            and not any(w in ''.join(labels) + decision.matched_label
                        for w in ('再次', '参赛', '參賽', '购买', '購', '消耗', '使用', '道具'))):
        ctx.log(f'竞技场清障 {decision.matched_label} 样本={decision.sample_path}')
        return 'arena.fallback', pos
    if decision.action != 'wait':
        raise TimeoutError(f'竞技场未知弹窗停手：{decision.reason}')


def _scope(expected, skips, retry_select_pos):
    retry, retry_at = None, 4.0
    if expected == (s.ARENA_RACE,):
        retry = s.COMMON_HOME, s.ROUTE[s.COMMON_HOME][0]
    elif expected == (s.ARENA_SELECT, s.ARENA_ENTRY):
        retry = s.ARENA_LOBBY, (360, 843)
    elif expected == (s.ARENA_ENTRY,) and retry_select_pos is not None:
        retry = s.ARENA_SELECT, retry_select_pos
    candidates = expected
    if skips is not None:
        # 再次參賽双钮页可能只有明细锚点，优先排除这两类终态。
        terminal = (*s.DONE, s.ARENA_WIN_DETAIL)
        candidates = (*(p for p in expected if p in terminal), COMMON_RACE_SKIP,
                      *(p for p in expected if p not in terminal))
    return candidates, retry, retry_at


def _known(ctx, hit, frame, expected, skips):
    if hit.screen_id == COMMON_RACE_SKIP.screen_id:
        if len(skips) < 10 and (not skips or time.monotonic() - skips[-1] >= .6) and race_skip_bright(frame):
            _tap(ctx, hit.screen_id, (561, 1223))
            skips.append(time.monotonic())
        return None
    page = next(p for p in expected if p.screen_id == hit.screen_id)
    return _settlement(ctx, page, frame, expected)


def _retry(ctx, frame, source, pos):
    anchor = _match(ctx, frame, (source,))
    if not (anchor and anchor.screen_id == source.screen_id) and _local_page(ctx.engine, frame, (source,)) != source:
        return False
    _tap(ctx, source.screen_id, pos)
    return True


def _wait(ctx, expected, skips=None, *, retry_select_pos=None):
    candidates, retry, retry_at = _scope(expected, skips, retry_select_pos)
    started, misses, popups = time.monotonic(), 0, 0
    entering = expected == (s.ARENA_LOBBY,)
    settling = any(page in expected for page in (s.ARENA_WIN_DETAIL, s.ARENA_REWARD, *s.DONE))
    popup_limit = 3 if entering else 2 if settling else 1
    retry_card = entering
    grace = _grace(expected)
    strict = expected in ((s.ARENA_ITEM_SELECT,), (s.ARENA_RESULT,))
    probe_at = local_at = 1.5
    interval = .06 if skips is not None else .15
    while time.monotonic() - started < grace + 8:
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag='arena')
        hit = _match(ctx, frame, candidates)
        if hit is not None:
            misses = 0
            if ready := _known(ctx, hit, frame, expected, skips):
                return ready, frame, False
            time.sleep(interval)
            continue
        elapsed = time.monotonic() - started
        if not misses:
            unknown_since = elapsed
        misses += 1
        probe = (popups < popup_limit and elapsed >= probe_at
                 and ctx.navigator.should_trigger_l3(misses, elapsed-unknown_since))
        if probe:
            black = frame.ndim != 3 or is_black_frame(frame)
            probe = elapsed >= grace or (not strict and (entering or not black))
        if elapsed >= local_at or probe:
            if page := _local_page(ctx.engine, frame, expected):
                return page, frame, True
            local_at = elapsed + 1
        if retry and elapsed >= retry_at:
            if _retry(ctx, frame, *retry):
                retry = None
                misses = 0
                continue
            retry_at = elapsed + 1
        if probe:
            if strict:
                ctx.navigator.inspect_unknown_l3(frame, reason='arena_commit', runtime_root=ctx.runtime_root)
                break
            popup = _probe(ctx, frame, entering, retry_card)
            retry_card = False
            if popup:
                _tap(ctx, *popup)
                if popup[0] != s.ARENA_RACE.screen_id:
                    popups += 1
                started, misses = time.monotonic(), 0
                local_at = probe_at = 1.5
            elif black and elapsed >= grace and grace > 1.5:
                break
            else:
                misses = 0
                probe_at = max(grace, elapsed + 3) if black else elapsed + 1.5
        time.sleep(interval)
    raise TimeoutError('无法确认竞技场后继屏')


def _card_points(items):
    # 新赛季标签靠近卡片下边缘，向上偏移至卡面中心。
    return [(x+w//2, y+h//2 - (70 if 900 <= y+h//2 <= 950 else 0))
            for i in items for x, y, w, h in [i.box] if i.score >= .9
            and i.text in ('隊伍競技場', '队伍竞技场') and 10 <= x+w//2 < 710 and 232 <= y+h//2 < 1032]


def _entrance(ctx, frame):
    # 标题可能先于入口卡片到位，空识别只重采一帧，不重发导航。
    for attempt in range(2):
        if attempt:
            _, frame, _ = _wait(ctx, (s.ARENA_RACE,))
        items = ctx.engine.ocr_roi(frame, (10, 232, 700, 800), only_rec=False)
        _guard(''.join(i.text for i in items))
        points = _card_points(items)
        if len(points) == 1:
            return points[0]
        if points:
            break
    raise TimeoutError('未唯一定位隊伍競技場入口')


def _estimate(ctx, page, frame):
    now = now_local()
    if page == s.COMMON_HOME and (rp := ctx.engine.read_rp(frame)) is not None:
        if rp[1] != RP_MAX or not 0 <= rp[0] <= RP_MAX:
            return None
        ctx.ledger.observe_rp(rp[0], now=now, maximum=rp[1])
    return ctx.ledger.estimate_rp(now)


def run_arena(ctx):
    cfg, nav = ArenaPlugin().validate_settings(ctx.settings), ctx.navigator
    started = nav.reset_perf()
    planned = completed = spent = 0
    skips, spend_attempted = None, False
    reserve = cfg['reserve_rp']

    def finish(status, reason, retry=None):
        perf = nav.snapshot_perf(started)
        ctx.log(perf.format_line('arena'))
        return TaskResult(status, reason, retry, spent_rp=spent, perf=perf,
                          payload=dict(planned=planned, completed=completed))

    try:
        page, frame, local = _wait(ctx, (*s.START, s.ARENA_SUMMARY))
        resumed = spend_attempted = page == s.ARENA_SUMMARY
        if resumed:
            planned = 1
        else:
            estimate = _estimate(ctx, page, frame)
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
                if resumed:
                    return finish(Status.SUCCESS, '竞技场残局结算完成')
                next_run = retry if available - completed <= reserve else next_game_day_reset(now_local())
                return finish(Status.SUCCESS, '竞技场完成', next_run)
            pos, expected = s.ROUTE[page]
            if page == s.ARENA_RACE:
                pos = _entrance(ctx, frame)
            elif page == s.ARENA_SELECT:
                pos = s.OPPONENTS[cfg['opponent_slot']]
            elif page == s.ARENA_ITEM_SELECT:
                if resumed:
                    return finish(Status.NEEDS_REVIEW, '续结模式禁止二次消费')
                if cfg['dry_run']:
                    return finish(Status.SKIPPED, 'dry_run 拦截：已到达選擇道具页，扣 RP 前停手')
                if cfg['enabled'] is not True or not (ArenaPlugin.verified is True or ctx.allow_unverified is True):
                    return finish(Status.SKIPPED, '未验收或未启用，禁止扣 RP')
                _confirm(ctx, reserve + spent + 1, frame)
                spend_attempted = True
            elif page == s.ARENA_RESULT:
                skips = []
                spent += 1  # 结果页已经确认扣款，即使后续结算中断也要上报调度器。
            elif page == s.ARENA_REWARD and local:
                pos = (360, 1175)
            elif page in s.DONE:
                skips = None
                completed += 1
            _tap(ctx, page.screen_id, pos)
            page, frame, local = _wait(ctx, expected, skips, retry_select_pos=pos if page == s.ARENA_SELECT else None)
        raise TimeoutError('竞技场步骤超限')
    except (_ServiceNotice, TimeoutError, RedlineViolationError, _UnverifiedCost) as exc:
        return finish(_stop(ctx, exc, spend_attempted or spent > 0), str(exc))


def _stop(ctx, exc, attempted):
    try:
        ctx.engine.dump_failure_frames('arena_stop', runtime_root=ctx.runtime_root)
    except OSError as error:
        ctx.log(f'竞技场留证失败：{error}')
    if isinstance(exc, RedlineViolationError):
        return Status.BLOCKED_REDLINE
    if isinstance(exc, _ServiceNotice):
        if str(exc) == 'common.maintenance':
            return Status.MAINTENANCE
        if str(exc) == 'common.app_update':
            return Status.APP_UPDATE_REQUIRED
    if isinstance(exc, (TimeoutError, _ServiceNotice)) and not attempted:
        return Status.RECOVERABLE
    return Status.NEEDS_REVIEW


def _confirm(ctx, need, frame):
    # 整个按钮有两行，纯识别会返回空串；同帧分行核验操作与费用。
    text = ctx.engine.ocr_roi_text(frame, (460, 878, 100, 39), only_rec=True)
    cost = ctx.engine.ocr_roi_text(frame, (448, 915, 130, 31), only_rec=True)
    _guard(text + cost)
    if text.strip() not in ('參賽！', '參賽!', '參賽') or cost.replace(' ', '') != '消耗RP1':
        raise _UnverifiedCost('未确认參賽按钮或消耗 RP 1')
    if not ctx.ledger.has_enough_rp(need, now=now_local()):
        raise _UnverifiedCost('未确认 RP 余额')
