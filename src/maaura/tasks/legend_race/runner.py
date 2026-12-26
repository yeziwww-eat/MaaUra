import re
import time
from dataclasses import replace

from maaura.core.clock import next_game_day_reset, now_local
from maaura.core.text_norm import normalize_for_match
from maaura.runtime.race_selector import SelectorStatus, select_best_runner
from maaura.tasks._base import TaskResult, TaskStatus
from maaura.tasks.legend_race.plugin import LegendRacePlugin
from maaura.tasks.legend_race.screens import (
    DAILY_CARD, RESUME_BTN_ROI, RESUME_RACE_ROI, RESUME_TITLE_ROI,
    DATE_CHANGED, LEGEND_CHALLENGE_HUB, LEGEND_ENTRY, LEGEND_LIST, LEGEND_RACE_HUB, LEGEND_RESULT, LEGEND_SELECT,
)
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maaura.vision.matcher import MatchResult
from maaura.vision.navigator import NavigationTimeoutError, WaitOutcome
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


def _ticket(ctx, page, *, resumed=False):
    roi = (360, 210, 340, 50) if page.match.screen_id == LEGEND_LIST.screen_id else (330, 956, 360, 54)
    text = ctx.engine.ocr_roi_text(page.frame, roi, only_rec=True)
    _guard(ctx, text or '')
    if resumed:
        return
    if not text:
        raise _Skip('免费传奇券不可读')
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


def _hub_match(ctx, frame, *specs):
    hit = ctx.engine.match(frame, specs, redline_specs=ctx.navigator.redline_specs)
    if hit and hit.is_redline:
        ctx.engine.dump_failure_frames('legend_redline', runtime_root=ctx.runtime_root)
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


def _is_resume_dialog(ctx, frame):
    title = ctx.engine.ocr_roi_text(frame, RESUME_TITLE_ROI, only_rec=True) or ''
    _guard(ctx, title)
    if '继续竞赛' not in _label(title):
        return None
    buttons = ctx.engine.ocr_roi(frame, RESUME_BTN_ROI, only_rec=False)
    _guard(ctx, ' '.join(i.text for i in buttons))
    hits = [i for i in buttons if _label(i.text) == '继续']
    if len(hits) != 1 or hits[0].score < .9:
        return None
    _locate(hits, RESUME_BTN_ROI, ('继续',))
    return MatchResult('legend_race.resume', hits[0].score, RESUME_BTN_ROI, 1, False)


def _click(ctx, pos, screen):
    ctx.check_cancelled()
    ctx.engine.tap(*pos, asserted_screen=screen, allow_danger_band=1090 <= pos[1] <= 1265)
    ctx.navigator.record_step()


def _wait(ctx, *targets, playback=False):
    started = time.perf_counter()
    last = None
    for attempt in range(1, 101):
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag='legend_race')
        hit = _hub_match(ctx, frame, DATE_CHANGED, *targets)
        if hit and hit.screen_id == DATE_CHANGED.screen_id:
            raise _Skip('日期已变更，停止本轮')
        if not hit and not playback:
            hit = _is_resume_dialog(ctx, frame)
        if hit:
            return WaitOutcome(hit, frame, attempt, time.perf_counter() - started)
        if playback:
            # 限于演出底部，避免把尚未消失的存档「繼續」再次点击。
            roi = (180, 1090, 540, 155)
            items = ctx.engine.ocr_roi(frame, roi, only_rec=False)
            _guard(ctx, ' '.join(i.text for i in items))
            labels = tuple(map(_label, ('觀看結果', '观看结果', '快進', '快进', '继续')))
            if len(items) == 1 and items[0].score >= .9:
                label = _label(items[0].text)
                if label in labels and label != last:
                    _click(ctx, _locate(items, roi, labels), 'legend_race.playback')
                    last = label
        if time.perf_counter() - started >= 15:
            break
        time.sleep(.15)
    raise NavigationTimeoutError(tuple(t.screen_id for t in targets), ())


def _tap(ctx, page, pos, *targets, danger=False):
    ctx.check_cancelled()
    outcome = ctx.navigator.tap_and_wait(pos, (DATE_CHANGED, *targets), asserted_screen=page.match.screen_id,
                                         allow_danger_band=danger, timeout_s=15, runtime_root=ctx.runtime_root)
    if outcome.match.screen_id == DATE_CHANGED.screen_id:
        raise _Skip('日期已变更，停止本轮')
    return outcome


def _race(ctx, settings, verified, payload):
    page = _wait(ctx, LEGEND_LIST, LEGEND_CHALLENGE_HUB, LEGEND_RACE_HUB, COMMON_HOME)

    if page.match.screen_id == COMMON_HOME.screen_id:
        page = _tap(ctx, page, (545, 1215), LEGEND_RACE_HUB, danger=True)
    for hub in (LEGEND_RACE_HUB, LEGEND_CHALLENGE_HUB):
        if page.match.screen_id == hub.screen_id:
            pos, target = _hub_target(ctx, page)
            if target == LEGEND_LIST:
                _click(ctx, pos, page.match.screen_id)
                page = _wait(ctx, LEGEND_LIST)
            else:
                page = _tap(ctx, page, pos, target, danger=1090 <= pos[1] <= 1265)
    failed = list(dict.fromkeys(n.strip() for n in settings['failed_skip'].split(',') if n.strip()))
    if page.match.screen_id == 'legend_race.resume':
        name = ctx.engine.ocr_roi_text(page.frame, RESUME_RACE_ROI, only_rec=True)
        _guard(ctx, name or '')
        payload['resumed_race'] = name
        if settings['dry_run']:
            raise _Skip('dry_run 拦截：检测到传奇竞赛中断存档，续赛前停手')
        _authorize(settings, verified or ctx.allow_unverified is True)
        if not name or not name.strip():
            raise _Skip('中断赛事名不可读')
        _click(ctx, (518, 834), page.match.screen_id)
        page = _wait(ctx, LEGEND_SELECT, LEGEND_RESULT, playback=True)
        page = _finish(ctx, page, settings, verified, name, failed, payload, resumed=True)
        if not page or page.match.screen_id == COMMON_HOME.screen_id or ('alert' in payload and 'lost_target' not in payload):
            return '已接管完成传奇竞赛中断存档'
    try:
        _ticket(ctx, page)
    except _Skip:
        if 'resumed_race' in payload:
            return '已接管完成传奇竞赛中断存档'
        raise
    had_failed = bool(failed)
    name, pos = _target(ctx, page, settings, failed)
    # 详情与普通每日竞赛共用模板，必须从双锚点传奇列表进入。
    page = _tap(ctx, page, pos, LEGEND_ENTRY, LEGEND_SELECT)
    if page.match.screen_id == LEGEND_ENTRY.screen_id:
        _ticket(ctx, page)
        _authorize(settings, verified or ctx.allow_unverified is True)
        roi = (150, 1010, 440, 78)
        pos = _locate(_items(ctx, page, roi), roi, ('出賽', '參賽', '出賽！'))
        page = _tap(ctx, page, pos, LEGEND_SELECT, LEGEND_RESULT)
    if had_failed and not failed:
        payload['cleared_failed_skip'] = True
    _finish(ctx, page, settings, verified, name, failed, payload, resumed=False)


def _finish(ctx, page, settings, verified, name, failed, payload, *, resumed):
    if page.match.screen_id == LEGEND_SELECT.screen_id:
        _ticket(ctx, page, resumed=resumed)
        _authorize(settings, verified or ctx.allow_unverified is True)
        outcome = select_best_runner(ctx, asserted_screen=LEGEND_SELECT.screen_id)
        if outcome.status != SelectorStatus.SELECTED:
            payload['alert'] = dict(level='error', message='每日传奇竞赛：'+outcome.reason+'，请检查阵容')
            return
        page = ctx.navigator.wait_for_screen((LEGEND_SELECT,), runtime_root=ctx.runtime_root)
        _ticket(ctx, page, resumed=resumed)
        if resumed:
            _click(ctx, (360, 1080), page.match.screen_id)
            page = _wait(ctx, LEGEND_RESULT, playback=True)
        else:
            page = _tap(ctx, page, (360, 1080), LEGEND_RESULT)
    _result(ctx, page, name, failed, payload)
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
