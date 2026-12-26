import time

from maauma.core.clock import now_local
from maauma.core.text_norm import normalize_for_match
from maauma.runtime.context import TaskContext
from maauma.tasks._base import TaskResult, TaskStatus
from maauma.tasks.home.screens import BACK, BACK_KEY, CLOSE, EXPECTED, REDLINES
from maauma.vision.common_screens import COMMON_GACHA, COMMON_HOME
from maauma.vision.redline import (DANGER_Y_MAX, DANGER_Y_MIN, GEM_SPEND_VERBS,
                                   check_gem_screen, check_spend_guard)


def _refresh(ctx, frame):
    now = now_local()
    if tp := ctx.engine.read_tp(frame):
        ctx.ledger.observe_tp(tp[0], maximum=tp[1], now=now)
    if rp := ctx.engine.read_rp(frame):
        ctx.ledger.observe_rp(rp[0], maximum=rp[1], now=now)


def _recover(ctx, frame):
    items = ctx.engine.fullscreen_ocr_fallback(frame, reason='home_unknown')
    text = normalize_for_match(''.join(i.text for i in items))
    for guard in (check_gem_screen, check_spend_guard):
        if (verdict := guard(text)).blocked:
            return verdict.reason, False
    if any(word in text for word in ('connecting', 'loading', '下載中', '下载中')):
        return None, True
    # 消耗 TP 或宝石的确认框也叫「確定」或「確認」，绝不能作为通用关闭项。
    buttons = [i for i in items if normalize_for_match(i.text) == '关闭' and i.score >= .9]
    ctx.check_cancelled()
    if len(buttons) == 1 and not any(v in text for v in GEM_SPEND_VERBS):
        x, y, w, h = buttons[0].box
        if w > 0 and h > 0 and 0 <= y < y + h <= DANGER_Y_MIN and 0 <= x < x + w <= 720:
            ctx.engine.tap(x + w // 2, y + h // 2, asserted_screen='home.close_ocr', allow_danger_band=False)
            return None, False
    ctx.engine.press_key(BACK_KEY)
    return None, False


def run_home(ctx: TaskContext, *, sleep_fn=time.sleep, monotonic_fn=time.monotonic) -> TaskResult:
    engine, nav = ctx.engine, ctx.navigator
    started = nav.reset_perf()

    def finish(status, reason):
        if status != TaskStatus.SUCCESS:
            try:
                engine.dump_failure_frames(f'home_{status.value}', runtime_root=ctx.runtime_root)
            except OSError as exc:
                ctx.log(f'转储失败：{exc}')
        perf = nav.snapshot_perf(started)
        ctx.log(perf.format_line(ctx.task_id))
        return ctx.make_result(status, reason, perf=perf)

    unknown = 0
    inspected = loading = escaping = False
    for _ in range(ctx.settings['max_steps']):
        ctx.check_cancelled()
        nav.record_step()
        frame = engine.capture(tag='home')
        hit = engine.match(frame, EXPECTED, redline_specs=REDLINES)
        ctx.check_cancelled()
        if hit is None:
            if not unknown:
                since = monotonic_fn()
            unknown += 1
            if not inspected and nav.should_trigger_l3(unknown, monotonic_fn() - since):
                inspected = True
                reason, loading = _recover(ctx, frame)
                if reason:
                    return finish(TaskStatus.BLOCKED_REDLINE, reason)
        else:
            unknown = 0
            inspected = loading = False
            sid = hit.screen_id
            if sid == COMMON_GACHA.screen_id:
                if not escaping:
                    engine.press_key(BACK_KEY)
                    escaping = True
            elif sid == COMMON_HOME.screen_id:
                if ctx.settings['sync_resources']:
                    _refresh(ctx, frame)
                return finish(TaskStatus.SUCCESS, '已回主页')
            elif sid in (CLOSE.screen_id, BACK.screen_id):
                x, y, w, h = hit.matched_roi
                cy = y + h // 2
                engine.tap(x + w // 2, cy, asserted_screen=sid, allow_danger_band=DANGER_Y_MIN <= cy <= DANGER_Y_MAX)
            else:
                return finish(TaskStatus.BLOCKED_REDLINE, f'{sid}：停手询问用户')
        sleep_fn(.4 if loading else .15)
    if escaping:
        return finish(TaskStatus.BLOCKED_REDLINE, '转蛋脱离未确认')
    return finish(TaskStatus.FAILED, '回主页超过最大步数')
