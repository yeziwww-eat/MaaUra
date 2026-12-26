import re
import time
from dataclasses import replace

from maaura.core.clock import next_game_day_reset, now_local
from maaura.core.text_norm import normalize_for_match
from maaura.runtime.race_selector import SelectorStatus, select_best_runner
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
    if not text:
        raise _Skip('免费传奇券不可读')
    _guard(ctx, text)
    if not re.fullmatch(r'(?:今日)?剩[餘余](?:次[數数][:：]?1(?:/1)?|[:：]?1/1)', ''.join(text.split())):
        raise _Skip('免费传奇券不足或无法核验')


def _items(ctx, page, roi):
    # 多行必须检测文字框，单行识别不提供可点击的行坐标。
    items = ctx.engine.ocr_roi(page.frame, roi, only_rec=False)
    _guard(ctx, ' '.join(i.text for i in items))
    return items


def _label(text):
    return normalize_for_match(text).translate(str.maketrans('戰內傳', '战内传'))


def _locate(items, roi, labels, *, first=False):
    labels = tuple(map(_label, labels))
    hits = [i for i in items if i.score >= .9 and _label(i.text) in labels]
    if not hits or (not first and len(hits) != 1):
        raise _Skip('未找到明确可用目标或按钮')
    hit = min(hits, key=lambda i: (labels.index(_label(i.text)), i.box[1]))
    x, y, w, h = hit.box
    if not (0 < w and 0 < h and roi[0] <= x < x+w <= roi[0]+roi[2]
            and roi[1] <= y < y+h <= roi[1]+roi[3]):
        raise _Skip('目标框越界')
    return x + w//2, y + h//2


def _hub_match(ctx, frame, spec):
    hit = ctx.engine.match(frame, (spec,), redline_specs=COMMON_REDLINE_SPECS)
    if hit and hit.is_redline:
        raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN,
                                                  (hit.screen_id,), hit.screen_id))
    return hit


def _hub_target(ctx, page):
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
        raise _Skip('无法核实竞赛大厅')
    items = _items(ctx, page, roi)
    return _locate(items, roi, ('每日挑戰內容',)), LEGEND_CHALLENGE_HUB


def _target(ctx, page, settings, failed):
    roi = (30, 260, 660, 705)
    items = [i for i in _items(ctx, page, roi) if i.score >= .9]
    if settings['mode'] == 'target_name':
        name = settings['target_name'].strip()
        if name in failed:
            raise _Skip('指定赛事已标记跳过')
        return name, _locate(items, roi, (name,))
    labels = ('未首通', 'NEW', '可挑戰')
    rows = []
    for badge in sorted((i for i in items if i.text.strip() in labels),
                        key=lambda i: (labels.index(i.text.strip()), i.box[1])):
        names = {i.text.strip() for i in items if abs(i.box[1]-badge.box[1]) <= 48
                 and i.text.strip() not in labels and i.text.strip()}
        if len(names) == 1:
            rows.append((names.pop(), _locate([badge], roi, labels)))
    for row in rows:
        if row[0] not in failed:
            return row
    if rows and settings['retry_skipped_on_cycle']:
        failed.clear()
        return rows[0]
    raise _Skip('未找到明确可用的未跳过赛事')


def _result(ctx, page, name, failed, payload):
    text = ctx.engine.ocr_roi_text(page.frame, (50, 110, 620, 390), only_rec=False)
    _guard(ctx, text or '')
    text = ''.join(text.split()).upper() if text else ''
    if re.search(r'LOSE|[敗败]北|(?<!\d)(?:[2-9]|1[0-8])[名着]', text):
        failed.append(name)
        message = f'每日传奇竞赛「{name}」跑输，已自动标记下次跳过（可在配置清空重试）'
        payload.update(lost_target=name, alert=dict(level='warning', message=message))
    elif not re.search(r'WIN|[勝胜]利|(?<!\d)1[名着]', text):
        payload['alert'] = dict(level='error', message='每日传奇竞赛胜负不可读，请检查赛果')
    if 'lost_target' in payload or 'cleared_failed_skip' in payload:
        payload.update(failed_skip=failed, persist_settings={'failed_skip': ','.join(failed)})


def _race(ctx, settings, verified, payload):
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
    failed = list(dict.fromkeys(n.strip() for n in settings['failed_skip'].split(',') if n.strip()))
    had_failed = bool(failed)
    name, pos = _target(ctx, page, settings, failed)
    # 详情与普通每日竞赛共用模板，必须从双锚点传奇列表进入。
    page = tap(pos, LEGEND_ENTRY, LEGEND_SELECT)
    if page.match.screen_id == LEGEND_ENTRY.screen_id:
        _ticket(ctx, page)
        _authorize(settings, verified or ctx.allow_unverified is True)
        roi = (150, 1010, 440, 78)
        pos = _locate(_items(ctx, page, roi), roi, ('出賽', '參賽', '出賽！'))
        page = tap(pos, LEGEND_SELECT, LEGEND_RESULT)
    if page.match.screen_id == LEGEND_SELECT.screen_id:
        _ticket(ctx, page)
        _authorize(settings, verified or ctx.allow_unverified is True)
        outcome = select_best_runner(ctx, asserted_screen=LEGEND_SELECT.screen_id)
        if outcome.status != SelectorStatus.SELECTED:
            payload['alert'] = dict(level='error', message='每日传奇竞赛：'+outcome.reason+'，请检查阵容')
            return
        page = nav.wait_for_screen((LEGEND_SELECT,), runtime_root=ctx.runtime_root)
        _ticket(ctx, page)
        page = tap((360, 1080), LEGEND_RESULT)
    if had_failed and not failed:
        payload['cleared_failed_skip'] = True
    _result(ctx, page, name, failed, payload)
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
    payload = {}
    original = ctx.navigator.redline_specs
    ctx.navigator.redline_specs = tuple(dict.fromkeys((*COMMON_REDLINE_SPECS, *original)))
    try:
        _race(ctx, settings, plugin.verified, payload)
        status, reason = TaskStatus.SUCCESS, '每日传奇竞赛已结束'
        if 'alert' in payload and payload['alert']['level'] == 'error':
            status, reason = TaskStatus.NEEDS_REVIEW, payload['alert']['message']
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
    return TaskResult(status, reason, reset, perf=perf, payload=payload)
