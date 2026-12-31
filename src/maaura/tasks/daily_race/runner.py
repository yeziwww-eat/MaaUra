import re
import time
from dataclasses import replace

from maaura.core.clock import next_game_day_reset, now_local
from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.daily_race import screens as s
from maaura.runtime.race_selector import SelectorStatus, select_best_runner
from maaura.tasks.daily_race.plugin import DailyRacePlugin, downgrade_difficulty
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import is_black_frame
from maaura.vision.navigator import NavigationTimeoutError, Navigator, WaitOutcome
from maaura.vision.redline import (RedlineViolationError,
                                   check_gem_screen, check_redline_screen, check_spend_guard)

POPUPS = (s.DATE_CHANGED, s.DAILY_SALE_POPUP)
ENTRY_BUTTON = (410, 1145, 220, 72)
ENTRY_CHARS = str.maketrans('參併馬', '参并马')
FINAL_BUTTON = (460, 800, 112, 38)


def _read(ctx, frame, roi):
    text = ctx.engine.ocr_roi_text(frame, roi, only_rec=True)
    text = '' if text is None else text.strip()
    verdict = check_spend_guard(text)
    if verdict.blocked:
        try:
            ctx.engine.dump_failure_frames('redline_ticket', runtime_root=ctx.runtime_root)
        except OSError as exc:
            raise RedlineViolationError(verdict) from exc
        raise RedlineViolationError(verdict)
    return text


def _tickets(ctx, frame, settings, plugin):
    held, cost = [_read(ctx, frame, roi) for roi in s.TICKET_ROIS]
    # 小字斜线常被读作 1，禁止直接把 616 替换为 6/6。
    if re.fullmatch(r'\d1\d', held):
        left, right, batch, label = [_read(ctx, frame, roi) for roi in (
            (369, 704, 25, 26), (410, 704, 23, 26), (303, 624, 112, 48), (466, 840, 66, 25))]
        if not (left == right == cost and batch.replace('／', '/') == f'{left}/{right}' and label == '消耗'):
            return Status.SKIPPED, '免费票不足或票数不可读'
        held = batch
    # 只接受同数满票分式，避免把部分余票或箭头后的预估余额当作可用票。
    count = re.fullmatch(r'([1-9][0-9]?)(?:\s*[/／]\s*\1)?', held)
    if not count or not re.fullmatch('[1-9][0-9]?', cost) or int(cost) > int(count[1]):
        return Status.SKIPPED, '免费票不足或票数不可读'
    if settings['dry_run']:
        return Status.SKIPPED, 'dry_run 拦截：已核验每日免费票，参赛确认前停手'
    if not settings['enabled'] or not (plugin.verified is True or ctx.allow_unverified is True):
        return Status.SKIPPED, '插件未验证或未启用'
    if _read(ctx, frame, FINAL_BUTTON).rstrip('!！') not in ('OK', '確認', '參賽', '一併參賽'):
        return Status.NEEDS_REVIEW, '未核实参赛按钮'


def _entry_button(ctx, nav, frame):
    hit = ctx.engine.match(frame, (s.ENTRY_RACE_BUTTON, s.ENTRY_BUTTON_LAYOUT), redline_specs=nav.redline_specs)
    if hit:
        _guard_match(ctx, nav, hit)
        # 灰化按钮仍能读出参赛文字，不能让文字旁路绕过颜色否决。
        if hit.screen_id == s.ENTRY_BUTTON_LAYOUT.screen_id:
            return None
        return s.center(hit.matched_roi)
    label = normalize_for_match(_read(ctx, frame, ENTRY_BUTTON)).translate(ENTRY_CHARS)
    if label.rstrip('!！') in ('参赛', '一并参赛', '选择赛马娘'):
        return s.center(ENTRY_BUTTON)


def _items(ctx, frame, roi):
    items = ctx.engine.ocr_roi(frame, roi, only_rec=False)
    verdict = check_spend_guard(' '.join(i.text for i in items))
    if verdict.blocked:
        raise RedlineViolationError(verdict)
    return [i for i in items if i.score >= .9]


def _summary(ctx, frame, difficulty, payload):
    loss = r'LOSE|[敗败]北|未[達达]成第1名|(?<!\d)(?:[2-9]|1[0-8])[名着]'
    if not any(re.search(loss, ''.join(i.text.split()), re.I) for i in _items(ctx, frame, s.SUMMARY_RANKS)):
        return
    lower = downgrade_difficulty(difficulty)
    if lower:
        message = f'每日竞赛 {difficulty.upper()} 跑输，已自动降级为 {lower.upper()} 继续挂机（可随时在配置改回）'
        payload.update(downgraded_from=difficulty, downgraded_to=lower, persist_settings={'difficulty': lower})
    else:
        message = '每日竞赛 NORMAL 跑输，请检查阵容'
    payload['alert'] = dict(level='warning' if lower else 'error', message=message)


def _route(settings):
    difficulty = s.DAILY_DIFFICULTY
    extreme, hard = difficulty.alternatives
    if settings['difficulty'] != 'extreme':
        difficulty = replace(difficulty, anchors=(hard,), alternatives=())
    else:
        difficulty = replace(difficulty, alternatives=(extreme,))
    event = s.DAILY_EVENTS.anchors[int(settings['event'] == 'jupiter')]
    transitions = {COMMON_HOME: ((545, 1215), (s.RACE_HUB,)),
                   s.RACE_HUB: (None, (s.DAILY_HUB, s.DAILY_EVENTS)),
                   s.DAILY_HUB: (None, (s.DAILY_EVENTS,)),
                   s.DAILY_EVENTS: (s.center(event.roi), (difficulty,)),
                   difficulty: (None, (s.DAILY_ENTRY,)),
                   s.DAILY_ENTRY: (None, (s.DAILY_SELECT, s.DAILY_BATCH_CONFIRM)),
                   s.DAILY_SELECT: (None, (s.DAILY_BATCH_CONFIRM, s.DAILY_ENTRY)),
                   s.DAILY_BATCH_CONFIRM: (s.center(FINAL_BUTTON), (s.DAILY_SUMMARY,)),
                   s.DAILY_SUMMARY: (None, (s.DAILY_DIFFICULTY, s.DIFFICULTY_LAYOUT, s.DAILY_EVENTS,
                                            s.DAILY_HUB, COMMON_HOME))}
    return difficulty, transitions


class _NoTickets(Exception):
    pass


class _ReviewRequired(Exception):
    pass


def _guard_match(ctx, nav, hit):
    verdict = check_redline_screen(hit.screen_id)
    if not verdict.blocked and (hit.is_redline or any(t.screen_id == hit.screen_id for t in nav.redline_specs)):
        raise _ReviewRequired(f'未核实的危险模板：{hit.screen_id}')
    if verdict.blocked:
        try:
            ctx.engine.dump_failure_frames('redline_daily', runtime_root=ctx.runtime_root)
        except OSError as exc:
            raise RedlineViolationError(verdict) from exc
        raise RedlineViolationError(verdict)


def _wait(ctx, nav, expected, current=None, pos=None):
    retry = current in (COMMON_HOME, s.RACE_HUB, s.DAILY_HUB, s.DAILY_EVENTS, s.DAILY_SELECT) or (
        current is not None and current.screen_id == s.DAILY_DIFFICULTY.screen_id and pos[1] < 929)
    candidates = (*expected, current) if retry else expected
    check_layout = s.DIFFICULTY_LAYOUT not in expected and (
        s.DAILY_HUB in expected or any(t.screen_id == s.DAILY_DIFFICULTY.screen_id for t in candidates))
    if check_layout:
        candidates = (*candidates, s.DIFFICULTY_LAYOUT)
    started = time.monotonic()
    deadline = started + 8
    misses = attempts = dismissals = 0
    while time.monotonic() < deadline:
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag='daily_race')
        attempts += 1
        hit = ctx.engine.match(frame, candidates, redline_specs=nav.redline_specs)
        now = time.monotonic()
        if hit:
            _guard_match(ctx, nav, hit)
            if check_layout and hit.screen_id == s.DIFFICULTY_LAYOUT.screen_id:
                _check_empty(ctx, frame, s.DIFFICULTY_TICKETS)
                hit = None
            elif hit.screen_id == s.DAILY_HUB.screen_id and s.DIFFICULTY_LAYOUT not in expected:
                _check_empty(ctx, frame, s.HUB_TICKETS)
        if hit:
            if not current or hit.screen_id != current.screen_id:
                return WaitOutcome(hit, frame, attempts, now-started)
            misses = 0
            if retry and now-started >= 3:
                ctx.check_cancelled()
                ctx.engine.tap(*pos, asserted_screen=current.screen_id, allow_danger_band=1090 <= pos[1] <= 1265)
                nav.record_step()
                retry = False
        else:
            if not misses:
                since = now
            misses += 1
            if frame is not None and nav.should_trigger_l3(misses, now-since):
                if current and current.screen_id == s.DAILY_DIFFICULTY.screen_id:
                    sale = _cancel_out_of_tickets(ctx, frame)
                    if sale:
                        raise _NoTickets
                    if sale is None:
                        nav.inspect_unknown_l3(frame, reason='daily_sale', runtime_root=ctx.runtime_root)
                        break
                if dismissals >= 3:
                    break
                if s.probe_dialog(ctx, nav, frame) == 'dismissed':
                    dismissals += 1
                    deadline = time.monotonic() + 8
                misses = 0
        time.sleep(.15)
    paths = ctx.engine.dump_failure_frames('timeout', runtime_root=ctx.runtime_root)
    raise NavigationTimeoutError(tuple(t.screen_id for t in expected), tuple(paths))


def _check_empty(ctx, frame, roi):
    if re.fullmatch(r'0\s*[/／]\s*6', _read(ctx, frame, roi)):
        raise _NoTickets


def _advance(ctx, nav, current, pos, expected):
    options = dict(asserted_screen=current.screen_id, runtime_root=ctx.runtime_root,
                   allow_danger_band=1090 <= pos[1] <= 1265)
    # 弹窗是切页期间的旁路候选，不能影响回主页的加载预算。
    timeout = 20 if current == s.DAILY_BATCH_CONFIRM or expected == (COMMON_HOME,) else 8
    expected = tuple(t for t in (*POPUPS, *expected) if t != current)
    if s.DAILY_SUMMARY in expected or current == s.DAILY_SALE_POPUP:
        return nav.tap_and_wait(pos, expected, timeout_s=timeout, **options)
    if timeout == 20:
        try:
            return nav.tap_and_wait(pos, expected, timeout_s=timeout, **options)
        except NavigationTimeoutError:
            return _wait(ctx, nav, expected)
    ctx.engine.tap(*pos, asserted_screen=current.screen_id, allow_danger_band=options['allow_danger_band'])
    nav.record_step()
    return _wait(ctx, nav, expected, current, pos)


def _difficulty_button(ctx, frame, difficulty):
    hits = [s.center(i.box) for i in _items(ctx, frame, s.LOWER_ROWS) if i.text.strip().lower() == difficulty]
    if len(hits) == 1 and 50 <= hits[0][0] < 260 and 929 <= hits[0][1] < 1189:
        return hits[0]


def _navigate(ctx, nav, settings, plugin, payload):
    difficulty, transitions = _route(settings)
    targets = (COMMON_HOME, s.RACE_HUB, s.DAILY_HUB)
    settled = no_tickets = False
    ctx.check_cancelled()
    hit = _wait(ctx, nav, (*POPUPS, *targets))
    for _ in range(20):
        current = next(t for t in (*POPUPS, *targets) if t.screen_id == hit.match.screen_id)
        if current in POPUPS:
            pos = s.center(current.anchors[-1].roi)
            if current == s.DAILY_SALE_POPUP and not settled and not payload['spend_attempted']:
                no_tickets = True
                targets = (s.DAILY_DIFFICULTY, s.DIFFICULTY_LAYOUT)
        elif no_tickets:
            raise _NoTickets
        elif settled:
            if current == COMMON_HOME:
                if 'alert' in payload and payload['alert']['level'] == 'error':
                    return Status.NEEDS_REVIEW, payload['alert']['message']
                return Status.SUCCESS, '每日竞赛已结算并回主页'
            pos, targets = (355, 1215), (COMMON_HOME,)
        else:
            if current == s.DAILY_BATCH_CONFIRM:
                if stop := _tickets(ctx, hit.frame, settings, plugin):
                    return stop
            settled = current == s.DAILY_SUMMARY
            pos, targets = transitions[current]
            if current == difficulty and settings['difficulty'] in ('hard', 'normal'):
                pos = _difficulty_button(ctx, hit.frame, settings['difficulty'])
            elif current == s.DAILY_SELECT:
                outcome = select_best_runner(ctx, asserted_screen=current.screen_id)
                if outcome.status != SelectorStatus.SELECTED:
                    payload['alert'] = dict(level='error', message='每日竞赛：'+outcome.reason+'，请检查阵容')
                    return Status.NEEDS_REVIEW, outcome.reason
                payload['first_card_score'] = outcome.first_card_score
                nav.wait_for_screen((current,), runtime_root=ctx.runtime_root)
                pos = s.center(current.anchors[-1].roi)
            elif current == s.DAILY_ENTRY:
                pos = _entry_button(ctx, nav, hit.frame)
            elif not pos:
                if settled:
                    _summary(ctx, hit.frame, settings['difficulty'], payload)
                pos = s.center(hit.match.matched_roi if current == difficulty else current.anchors[-1].roi)
            if not pos:
                targets = (current,)
                time.sleep(.15)
                hit = _wait(ctx, nav, (*POPUPS, current))
                continue
        ctx.check_cancelled()
        if current == s.DAILY_BATCH_CONFIRM:
            payload['spend_attempted'] = True
        hit = _advance(ctx, nav, current, pos, targets)
    paths = ctx.engine.dump_failure_frames('step_limit', runtime_root=ctx.runtime_root)
    raise NavigationTimeoutError(tuple(t.screen_id for t in targets), tuple(paths))


def _cancel_out_of_tickets(ctx, frame) -> bool | None:
    rois = ((210, 385, 300, 60), (210, 585, 300, 45), (110, 800, 180, 65))
    groups = [ctx.engine.ocr_roi(frame, roi, only_rec=True) for roi in rois]
    text = normalize_for_match(''.join(item.text for group in groups for item in group))
    for guard in (check_gem_screen, check_spend_guard):
        if (verdict := guard(text)).blocked:
            raise RedlineViolationError(verdict)
    # 三个紧框均不含底栏，不能因花费动词漏识而放过付费或转蛋提示。
    for word in ('宝石', '有偿', '转蛋', '彩虹结晶'):
        if word in text:
            raise _ReviewRequired(f'购券弹窗含{word}')
    # 疑似购券但锚点不全时只诊断，不让通用兜底点到 OK。
    white = frame.ndim == 3 and (frame[800:860, 80:320, :3].min(axis=2) > 215).mean() > .70
    if not text and white and is_black_frame(frame):
        return None
    if not any(w in text for w in ('购买', '竞赛券', '票券不足')):
        return False
    if not all(len(group) == 1 and group[0].score >= .90 for group in groups):
        return None
    title, body, cancel = (normalize_for_match(group[0].text) for group in groups)
    if title != '购买每日竞赛券' or '每日竞赛券不足' not in body or cancel != '取消':
        return None
    if not white:
        return None
    ctx.check_cancelled()
    ctx.engine.tap(200, 832, asserted_screen='daily_race.no_tickets_cancel', allow_danger_band=False)
    return True


def run_daily_race(ctx):
    plugin = DailyRacePlugin()
    settings = plugin.validate_settings(ctx.settings)
    nav = ctx.navigator
    if not set(COMMON_REDLINE_SPECS).issubset(nav.redline_specs):
        nav = Navigator(ctx.engine, redline_specs=(*COMMON_REDLINE_SPECS, *nav.redline_specs))
    started = nav.reset_perf()
    payload = dict(spend_attempted=False)
    try:
        try:
            status, reason = _navigate(ctx, nav, settings, plugin, payload)
        except NavigationTimeoutError as exc:
            status = Status.NEEDS_REVIEW if payload['spend_attempted'] else Status.RECOVERABLE
            reason = str(exc)
            if payload['spend_attempted'] and exc.expected[-1] == s.DAILY_SUMMARY.screen_id:
                frame = ctx.engine.capture(tag='daily_race_unknown')
                red = ctx.engine.match(frame, (), redline_specs=nav.redline_specs)
                if red:
                    _guard_match(ctx, nav, red)
                nav.inspect_unknown_l3(frame, reason='daily_race_unknown', runtime_root=ctx.runtime_root)
    except _ReviewRequired as exc:
        status, reason = Status.NEEDS_REVIEW, str(exc)
    except _NoTickets:
        status, reason = Status.SKIPPED, '今日每日竞赛免费券已用完'
    except s.ServiceNotice as exc:
        reason = str(exc)
        status = Status.NEEDS_REVIEW if payload['spend_attempted'] else Status.RECOVERABLE
        if reason == 'common.maintenance':
            status = Status.MAINTENANCE
        elif reason == 'common.app_update':
            status = Status.APP_UPDATE_REQUIRED
    except RedlineViolationError as exc:
        status, reason = Status.BLOCKED_REDLINE, str(exc)
    perf = nav.snapshot_perf(started)
    ctx.log(perf.format_line(plugin.id))
    reset = next_game_day_reset(now_local()) if status in (Status.SUCCESS, Status.SKIPPED) else None
    return ctx.make_result(status, reason, next_run=reset, perf=perf, payload=payload)
