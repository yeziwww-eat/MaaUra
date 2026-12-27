import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

from maaura.core.clock import now_local
from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.runtime.power import AwakeGuard as AwakeGuard
from maaura.tasks._base import TaskStatus
from maaura.vision.common_screens import COMMON_APP_UPDATE, COMMON_HOME, COMMON_MAINTENANCE, COMMON_REDLINE_SPECS
from maaura.vision.maintenance import detect_maintenance_or_update
from maaura.vision.redline import RedlineViolationError, check_redline_screen, check_spend_guard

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
    return HardRecoveryResult(True, '大回退已回主页并校准账本', tp, rp)


def perform_hard_recovery(engine, ledger, *, redline_specs=COMMON_REDLINE_SPECS, home_spec=COMMON_HOME,
                          stop_wait_s=0.5, restart_pause_s=2.0, home_timeout_s=45.0, poll_s=0.25,
                          sleep_fn=time.sleep, monotonic_fn=time.monotonic, cancel_event=None) -> HardRecoveryResult:
    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError('大回退已取消')

    check()
    engine.stop_app()
    while restart_pause_s > 0:
        check()
        step = min(0.25, stop_wait_s, restart_pause_s) if stop_wait_s > 0 else min(0.25, restart_pause_s)
        sleep_fn(step)
        restart_pause_s -= step
    check()
    engine.start_app()
    start = monotonic_fn()
    deadline, fallback = start + home_timeout_s, start + 1.5
    while monotonic_fn() < deadline:
        check()
        frame = engine.capture()
        baseline = probe_baseline(engine, ledger, frame, redline_specs, home_spec)
        notice = detect_maintenance_or_update(engine, frame)
        if notice == COMMON_MAINTENANCE:
            return RecoveryOutcome(False, '官服维护中', status=TaskStatus.MAINTENANCE)
        if notice == COMMON_APP_UPDATE:
            return RecoveryOutcome(False, '客户端需要前往商店更新', status=TaskStatus.APP_UPDATE_REQUIRED)
        if baseline:
            return baseline
        if monotonic_fn() >= fallback:
            items = engine.fullscreen_ocr_fallback(frame, reason='重启后连续未命中确定性锚点')
            text = ''.join(''.join(item.text for item in items).split()).upper()
            if (guard := check_spend_guard(text)).blocked:
                raise RedlineViolationError(guard)
            if any(w in text for w in ('中斷的培育', '中斷的競賽', '繼續進行')):
                return HardRecoveryResult(True, '检测到中断续接框，保留交由目标任务接管')
            check()
            if (any(w in text for w in ('TAPTOSTART', '點選畫面', '遊戲開始'))
                    and not any(w in text for w in ('刪除', '放棄', '取消', '消耗', '購買', '確認'))
                    and monotonic_fn() < deadline):
                engine.tap(360, 640, asserted_screen='common.title')
            fallback = monotonic_fn() + 1.5
        sleep_fn(max(0, min(poll_s, 0.25, deadline - monotonic_fn())))
    return HardRecoveryResult(False, '确定性大回退超时')
