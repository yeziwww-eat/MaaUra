import re
import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import numpy as np

from maaura.core.clock import now_local
from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.runtime.power import AwakeGuard as AwakeGuard
from maaura.tasks._base import TaskStatus
from maaura.vision.common_screens import (COMMON_APP_UPDATE, COMMON_DATA_DOWNLOAD, COMMON_DATE_CHANGED,
                                          COMMON_HOME, COMMON_MAINTENANCE, COMMON_REDLINE_SPECS)
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.maintenance import (DATE_ACTIONS, detect_maintenance_or_update, find_dialog_action_button,
                                       is_download_progress_screen, is_title_screen, unsafe_download)
from maaura.core.text_norm import normalize_for_match
from maaura.vision.redline import (DANGER_Y_MIN, GEM_SPEND_VERBS, RedlineKind, RedlineVerdict, RedlineViolationError,
                                   check_redline_screen, check_spend_guard)

T = TypeVar('T')

class TaskCancelledError(RuntimeError):
    pass

def run_with_reconnect_retry(fn: Callable[[], T], *, engine: Any, max_retries: int = 1,
                             retry_delay_s: float = 0.5, sleep_fn: Callable[[float], None] = time.sleep) -> T:
    if type(max_retries) is not int or max_retries < 0:
        raise ValueError(f'max_retries={max_retries!r}，期望非负整数')
    for _ in range(max_retries):
        try:
            return fn()
        except (DeviceConnectionError, JobTimeoutError, OSError):
            engine.close()
            sleep_fn(retry_delay_s)
    return fn()


@dataclass(frozen=True, slots=True)
class HardRecoveryResult:
    ok: bool
    reason: str
    tp: tuple[int, int] | None = None
    rp: tuple[int, int] | None = None
    status: TaskStatus | None = None


RecoveryOutcome = HardRecoveryResult


def _dismiss_date_changed(engine, frame) -> bool:
    point = find_dialog_action_button(engine, frame, DATE_ACTIONS)
    if not point:
        return False
    engine.tap(*point, asserted_screen=COMMON_DATE_CHANGED, allow_danger_band=False)
    return True


def wait_data_download(engine, frame, expected, redlines, check, sleep_fn, monotonic_fn, timeout_s=600.0):
    def stop(reason, status=TaskStatus.BLOCKED_REDLINE):
        return None, RecoveryOutcome(False, reason, status=status)

    items = engine.fullscreen_ocr_fallback(frame, reason='资料下载确认前复核')
    text = ''.join(i.text for i in items)
    if (guard := check_spend_guard(text)).blocked:
        raise RedlineViolationError(guard)
    if not text or unsafe_download(text):
        return stop('资料下载复核未通过，停手询问用户')
    point = find_dialog_action_button(engine, frame, ('确定', 'ok', '下载'))
    if not point:
        return stop('无法唯一定位资料下载按钮')
    check()
    engine.tap(*point, asserted_screen=COMMON_DATA_DOWNLOAD, allow_danger_band=False)
    last_change = monotonic_fn()
    deadline = last_change + timeout_s
    dismissed = False
    while monotonic_fn() < deadline:
        for _ in range(8):
            check()
            sleep_fn(min(.25, max(0, deadline - monotonic_fn())))
        check()
        previous, frame = frame, engine.capture(tag='data_download')
        hit = engine.match(frame, expected, redline_specs=redlines)
        if hit:
            if hit.is_redline:
                raise RedlineViolationError(check_redline_screen(hit.screen_id))
            return frame, None
        notice = detect_maintenance_or_update(engine, frame)
        if notice == COMMON_APP_UPDATE:
            return stop('客户端需要前往商店更新', TaskStatus.APP_UPDATE_REQUIRED)
        if notice == COMMON_MAINTENANCE:
            return stop('官服维护中', TaskStatus.MAINTENANCE)
        if notice == COMMON_DATA_DOWNLOAD and find_dialog_action_button(engine, frame, ('确定', 'ok', '下载')):
            return stop('下载确认框仍在，避免重复点击', TaskStatus.MAINTENANCE)
        if notice == COMMON_DATE_CHANGED:
            check()
            if not dismissed and _dismiss_date_changed(engine, frame):
                dismissed = True
                deadline = monotonic_fn() + timeout_s
            continue
        if dismissed:
            return frame, None
        # 只有逐像素完全一致才可能卡死；静态进度页也不允许重启。
        if not np.array_equal(previous, frame):
            last_change = monotonic_fn()
        elif monotonic_fn() - last_change >= 90:
            items = engine.fullscreen_ocr_fallback(frame, reason='下载静止90秒复核')
            text = ''.join(i.text for i in items)
            if (guard := check_spend_guard(text)).blocked:
                raise RedlineViolationError(guard)
            if text and not is_download_progress_screen(text):
                return frame, None
            last_change = monotonic_fn()
    # 调度器仅对维护等待和强更免除失败与熔断计数。
    return stop('资料下载等待超时，保留现场稍后复查', TaskStatus.MAINTENANCE)


def probe_baseline(engine, ledger, frame, redline_specs=COMMON_REDLINE_SPECS, home_spec=COMMON_HOME):
    hit = engine.match(frame, (home_spec,), redline_specs=redline_specs)
    if not hit:
        return None
    if hit.is_redline or hit.screen_id != home_spec.screen_id:
        raise RedlineViolationError(check_redline_screen(hit.screen_id))
    tp, rp, now = engine.read_tp(frame), engine.read_rp(frame), now_local()
    if tp is not None:
        ledger.observe_tp(tp[0], maximum=tp[1], now=now)
    if rp is not None:
        ledger.observe_rp(rp[0], maximum=rp[1], now=now)
    if hasattr(engine, 'read_gold_gems'):
        assets = engine.read_gold_gems(frame)
        if isinstance(assets, tuple) and len(assets) == 2 and all(type(x) is int for x in assets):
            ledger.observe_assets(gold=assets[0], gems=assets[1])
    return HardRecoveryResult(True, '大回退已回主页并校准账本', tp, rp)


def login_reward_allowed(items, text) -> bool | None:
    # 周年背景会干扰跳过模板；已见奖励正文却未通过复核时，禁止退回通用关闭逻辑。
    def _is_get(i):
        return i.score >= .9 and i.text.rstrip('!！.。').upper() == 'GET' and 950 <= i.box[1] <= 1180

    def _is_next(i):
        return i.score >= .9 and i.text.rstrip('!！.。').upper() == 'NEXT' and 950 <= i.box[1] <= 1180

    has_summary = any(i.text in ('已獲得以上內容', '已获得以上内容') for i in items)
    has_get = any(_is_get(i) for i in items)
    has_preview = any(_is_next(i) for i in items) and has_get
    if not has_summary and not has_preview:
        return None
    normalized = normalize_for_match(text)
    if any(w in normalized for w in (*GEM_SPEND_VERBS, '取消', '确定', '确认', '删除', '刪除', '放弃', '放棄')):
        return False
    if has_preview:
        return True
    return (any(i.score >= .9 and i.text in ('已獲得以上內容', '已获得以上内容')
                and 850 <= i.box[1] <= 935 for i in items)
            and (has_get
                 or any(i.score >= .9 and i.text in ('登入獎勵', '登录奖励') and i.box[1] < 260 for i in items)))


def classify_recovery_frame(engine, frame, items, redline_specs, runtime_root=None):
    # 缓存只存活到本次分类结束，不能把上帧文字用于新帧的消费判断。
    class FrameView:
        match = staticmethod(engine.match)

        @staticmethod
        def fullscreen_ocr_fallback(current, *, reason):
            if current is not frame:
                raise ValueError('恢复复核帧不一致')
            return items

    return classify_unknown_screen(frame, engine=FrameView(), redline_specs=redline_specs, runtime_root=runtime_root)


def login_close_point(items, text):
    # 只有单独关闭、奖励结算或纯跳过公告能直接关闭；其余文案须经过完整危险词检查。
    if not re.fullmatch(r'(?:公告)?skip|(?:获得宝石[×x]?\d+)?关闭', normalize_for_match(text)):
        return None
    buttons = [i for i in items if normalize_for_match(i.text) in ('关闭', 'skip')]
    if len(buttons) == 1 and buttons[0].score >= .9:
        x, y, w, h = buttons[0].box
        if 0 <= x < x+w <= 720 and 0 <= y < y+h <= DANGER_Y_MIN:
            return x+w//2, y+h//2


def _dismiss_login(engine, frame, items, text, redline_specs, check, runtime_root):
    if (allowed := login_reward_allowed(items, text)) is not None:
        if allowed:
            engine.tap(360, 640, asserted_screen='common.login_reward', allow_danger_band=False)
        return

    def unique(label, left, top, right, bottom):
        matches = [i for i in items if i.text == label]
        if len(matches) != 1 or not matches[0].score >= .9:
            return False
        x, y, w, h = matches[0].box
        return left <= x+w//2 <= right and top <= y+h//2 <= bottom

    # 促销含购买动词，只允许三锚一致时点左侧取消；危险带仅放行两锚空白公告。
    if (unique('可購買高級通行證', 340, 400, 380, 430) and unique('取消', 185, 815, 215, 850)
            and unique('購買', 500, 815, 535, 850)):
        engine.tap(200, 832, asserted_screen='common.pass_cancel', allow_danger_band=False)
    elif len(items) == 2 and unique('公告', 345, 50, 375, 80) and unique('關閉', 345, 1170, 375, 1195):
        engine.tap(360, 1181, asserted_screen='common.blank_notice', allow_danger_band=True)
    elif point := login_close_point(items, text):
        engine.tap(*point, asserted_screen='common.login_dismiss', allow_danger_band=False)
    elif isinstance(frame, np.ndarray):
        decision = classify_recovery_frame(engine, frame, items, redline_specs, runtime_root)
        if decision.action == 'abort_redline':
            raise RedlineViolationError(RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN,
                                                        (decision.reason,), decision.reason))
        if decision.action == 'service_notice':
            if decision.service_kind == COMMON_MAINTENANCE:
                return RecoveryOutcome(False, '官服维护中', status=TaskStatus.MAINTENANCE)
            if decision.service_kind == COMMON_APP_UPDATE:
                return RecoveryOutcome(False, '客户端需要前往商店更新', status=TaskStatus.APP_UPDATE_REQUIRED)
        if decision.action == 'tap_dismiss' and decision.target_pos is not None:
            check()
            engine.tap(*decision.target_pos, asserted_screen=f'common.fallback.{decision.matched_label}',
                       allow_danger_band=decision.allow_danger_band)


def _restart(engine, check, restart_pause_s, stop_wait_s, sleep_fn):
    check()
    engine.stop_app()
    while restart_pause_s > 0:
        check()
        step = min(0.25, stop_wait_s, restart_pause_s) if stop_wait_s > 0 else min(0.25, restart_pause_s)
        sleep_fn(step)
        restart_pause_s -= step
    check()
    engine.start_app()


def _recovery_text(items):
    # 加载漫画台词可能提到消费，只有底部高置信加载标识才能排除这一帧。
    if any('loading' in i.text.lower() and i.score >= .9 and i.box[1] >= 1180 for i in items):
        return None
    text = ''.join(''.join(item.text for item in items).split()).upper()
    if (guard := check_spend_guard(text)).blocked:
        raise RedlineViolationError(guard)
    return text


def perform_hard_recovery(engine, ledger, *, redline_specs=COMMON_REDLINE_SPECS, home_spec=COMMON_HOME,
                          stop_wait_s=0.5, restart_pause_s=2.0, home_timeout_s=90.0, poll_s=0.25,
                          sleep_fn=time.sleep, monotonic_fn=time.monotonic, cancel_event=None,
                          runtime_root=None) -> HardRecoveryResult:
    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError('大回退已取消')

    _restart(engine, check, restart_pause_s, stop_wait_s, sleep_fn)
    start = monotonic_fn()
    deadline, fallback = start + home_timeout_s, start + 1.5
    dismissed = title_extended = False
    last_title_tap = float('-inf')
    while monotonic_fn() < deadline:
        check()
        frame = engine.capture()
        baseline = probe_baseline(engine, ledger, frame, redline_specs, home_spec)
        notice = detect_maintenance_or_update(engine, frame)
        if notice == COMMON_DATE_CHANGED:
            check()
            if not dismissed and _dismiss_date_changed(engine, frame):
                dismissed = True
                deadline, fallback = monotonic_fn() + home_timeout_s, monotonic_fn() + 1.5
            sleep_fn(min(poll_s, .25))
            continue
        if notice == COMMON_MAINTENANCE:
            return RecoveryOutcome(False, '官服维护中', status=TaskStatus.MAINTENANCE)
        if notice == COMMON_APP_UPDATE:
            return RecoveryOutcome(False, '客户端需要前往商店更新', status=TaskStatus.APP_UPDATE_REQUIRED)
        if notice == COMMON_DATA_DOWNLOAD:
            frame, outcome = wait_data_download(engine, frame, (home_spec,), redline_specs,
                                                check, sleep_fn, monotonic_fn)
            if outcome:
                return outcome
            deadline, fallback = monotonic_fn() + home_timeout_s, monotonic_fn() + 1.5
            baseline = probe_baseline(engine, ledger, frame, redline_specs, home_spec)
        if baseline:
            return baseline
        if monotonic_fn() >= fallback:
            items = engine.fullscreen_ocr_fallback(frame, reason='重启后连续未命中确定性锚点')
            if (text := _recovery_text(items)) is None:
                fallback = monotonic_fn() + 1.5
                sleep_fn(max(0, min(poll_s, .25, deadline - monotonic_fn())))
                continue
            if any(w in text for w in ('中斷的培育', '中斷的競賽', '繼續進行')):
                return HardRecoveryResult(True, '检测到中断续接框，保留交由目标任务接管')
            check()
            now = monotonic_fn()
            if now < deadline:
                if is_title_screen(items, text):
                    if now - last_title_tap >= 8.0:
                        engine.tap(360, 640, asserted_screen='common.title', allow_danger_band=False)
                        last_title_tap = now
                    if not title_extended:
                        deadline = min(start + home_timeout_s + 30.0, max(deadline, monotonic_fn() + 45.0))
                        title_extended = True
                elif outcome := _dismiss_login(engine, frame, items, text, redline_specs, check, runtime_root):
                    return outcome
            fallback = monotonic_fn() + 1.5
        sleep_fn(max(0, min(poll_s, 0.25, deadline - monotonic_fn())))
    return HardRecoveryResult(False, '确定性大回退超时')
