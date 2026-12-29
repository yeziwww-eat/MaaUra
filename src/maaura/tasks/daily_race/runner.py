import re
from dataclasses import replace

from maaura.core.clock import next_game_day_reset, now_local
from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.daily_race import screens as s
from maaura.runtime.race_selector import SelectorStatus, select_best_runner
from maaura.tasks.daily_race.plugin import DailyRacePlugin, downgrade_difficulty
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.navigator import NavigationTimeoutError, Navigator
from maaura.vision.redline import (RedlineKind, RedlineVerdict, RedlineViolationError,
                                   check_gem_screen, check_spend_guard)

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


def _entry_button(ctx, frame):
    hit = ctx.engine.match(frame, (s.ENTRY_RACE_BUTTON,), redline_specs=COMMON_REDLINE_SPECS)
    if hit and hit.is_redline:
        raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN,
                                                  (hit.screen_id,), hit.screen_id))
    if hit:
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
                   s.DAILY_SUMMARY: (None, (s.DAILY_DIFFICULTY, s.DAILY_EVENTS, s.DAILY_HUB, COMMON_HOME))}
    return difficulty, transitions


def _advance(ctx, nav, current, pos, expected):
    options = dict(asserted_screen=current.screen_id, runtime_root=ctx.runtime_root,
                   allow_danger_band=1090 <= pos[1] <= 1265)
    # 弹窗是切页期间的旁路候选，不能影响回主页的加载预算。
    timeout = 20 if current == s.DAILY_BATCH_CONFIRM or expected == (COMMON_HOME,) else 8
    expected = tuple(t for t in (*POPUPS, *expected) if t != current)
    if current != s.DAILY_SELECT:
        return nav.tap_and_wait(pos, expected, timeout_s=timeout, **options)
    try:
        return nav.tap_and_wait(pos, expected, timeout_s=4, **options)
    except NavigationTimeoutError:
        fresh = nav.wait_for_screen((*expected, current), timeout_s=1, runtime_root=ctx.runtime_root)
        if fresh.match.screen_id != current.screen_id:
            return fresh
        ctx.check_cancelled()
        return nav.tap_and_wait(pos, expected, timeout_s=4, **options)


def _navigate(ctx, nav, settings, plugin, payload):
    difficulty, transitions = _route(settings)
    targets = (COMMON_HOME, s.RACE_HUB, s.DAILY_HUB)
    settled = False
    ctx.check_cancelled()
    hit = nav.wait_for_screen((*POPUPS, *targets), runtime_root=ctx.runtime_root)
    for _ in range(20):
        current = next(t for t in (*POPUPS, *targets) if t.screen_id == hit.match.screen_id)
        if current in POPUPS:
            pos = s.center(current.anchors[-1].roi)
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
                hits = [s.center(i.box) for i in _items(ctx, hit.frame, s.LOWER_ROWS)
                        if i.text.strip().lower() == settings['difficulty']]
                if len(hits) != 1 or not (50 <= hits[0][0] < 260 and 929 <= hits[0][1] < 1189):
                    return Status.NEEDS_REVIEW, '未核实难度按钮'
                pos = hits[0]
            elif current == s.DAILY_SELECT:
                outcome = select_best_runner(ctx, asserted_screen=current.screen_id)
                if outcome.status != SelectorStatus.SELECTED:
                    payload['alert'] = dict(level='error', message='每日竞赛：'+outcome.reason+'，请检查阵容')
                    return Status.NEEDS_REVIEW, outcome.reason
                payload['first_card_score'] = outcome.first_card_score
                nav.wait_for_screen((current,), runtime_root=ctx.runtime_root)
                pos = s.center(current.anchors[-1].roi)
            elif current == s.DAILY_ENTRY:
                pos = _entry_button(ctx, hit.frame)
                if not pos:
                    return Status.NEEDS_REVIEW, '未核实竞赛详情按钮'
            elif not pos:
                if settled:
                    _summary(ctx, hit.frame, settings['difficulty'], payload)
                pos = s.center(hit.match.matched_roi if current == difficulty else current.anchors[-1].roi)
        ctx.check_cancelled()
        if current == s.DAILY_BATCH_CONFIRM:
            payload['spend_attempted'] = True
        hit = _advance(ctx, nav, current, pos, targets)
    return Status.NEEDS_REVIEW, '每日竞赛超出步数上限'


def _cancel_out_of_tickets(ctx, frame) -> bool:
    rois = ((210, 385, 300, 60), (210, 585, 300, 45), (110, 800, 180, 65))
    groups = [ctx.engine.ocr_roi(frame, roi, only_rec=True) for roi in rois]
    text = normalize_for_match(''.join(item.text for group in groups for item in group))
    verdict = check_gem_screen(text)
    if verdict.blocked:
        raise RedlineViolationError(verdict)
    # 三个紧框均不含底栏，不能因花费动词漏识而放过付费或转蛋提示。
    for word in ('宝石', '有偿', '转蛋', '彩虹结晶'):
        if word in text:
            kind = RedlineKind.GACHA_FORBIDDEN if word == '转蛋' else RedlineKind.GEM_SPEND_FORBIDDEN
            raise RedlineViolationError(RedlineVerdict(True, kind, (word,), f'购券弹窗含{word}'))
    if not all(len(group) == 1 and group[0].score >= .90 for group in groups):
        return False
    title, body, cancel = (normalize_for_match(group[0].text) for group in groups)
    if title != '购买每日竞赛券' or '每日竞赛券不足' not in body or cancel != '取消':
        return False
    if not (frame[800:860, 80:320, :3].min(axis=2) > 215).mean() > .70:
        return False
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
            frame = ctx.engine.capture(tag='daily_race_unknown')
            red = ctx.engine.match(frame, (), redline_specs=nav.redline_specs)
            if red:
                status, reason = Status.BLOCKED_REDLINE, red.screen_id
                try:
                    ctx.engine.dump_failure_frames('redline_unknown', runtime_root=ctx.runtime_root)
                except OSError as error:
                    ctx.log(f'红线留证失败：{error}')
            elif not payload['spend_attempted'] and _cancel_out_of_tickets(ctx, frame):
                status, reason = Status.SKIPPED, '今日每日竞赛免费券已用完'
            else:
                nav.inspect_unknown_l3(frame, reason='daily_race_unknown', runtime_root=ctx.runtime_root)
                status = Status.NEEDS_REVIEW if payload['spend_attempted'] else Status.RECOVERABLE
                reason = str(exc)
    except RedlineViolationError as exc:
        status, reason = Status.BLOCKED_REDLINE, str(exc)
    perf = nav.snapshot_perf(started)
    ctx.log(perf.format_line(plugin.id))
    reset = next_game_day_reset(now_local()) if status in (Status.SUCCESS, Status.SKIPPED) else None
    return ctx.make_result(status, reason, next_run=reset, perf=perf, payload=payload)
