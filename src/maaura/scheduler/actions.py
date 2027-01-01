import logging
from dataclasses import replace
from datetime import timedelta
from functools import wraps
from inspect import signature
from time import monotonic

from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.core.device_lease import DeviceLease
from maaura.core.paths import runtime_paths
from maaura.runtime.recovery import (
    HardRecoveryResult,
    TaskCancelledError,
    perform_hard_recovery,
    probe_baseline,
)
from maaura.scheduler.models import TaskRuntimeState
from maaura.scheduler.policy import (
    DEFER_RETRY_LIMIT,
    GLOBAL_STOPS,
    HARD_RECOVERY_MAX_PER_TASK,
    IMMEDIATE_RETRY_LIMIT,
    clear_maintenance,
    refusal,
)
from maaura.tasks._base import (
    RecoveryMode,
    RiskLevel,
    TaskResult,
    TaskStatus,
    TaskTier,
    get_plugin_tier,
    get_recovery_mode,
    is_home_baseline,
)
from maaura.vision.common_screens import (
    COMMON_APP_UPDATE,
    COMMON_HOME,
    COMMON_MAINTENANCE,
    COMMON_REDLINE_SPECS,
)
from maaura.vision.frame_buffer import FrameRingBuffer
from maaura.vision.maintenance import detect_maintenance_or_update
from maaura.vision.redline import RedlineViolationError, check_redline_screen


def _default_maintenance_probe(engine, ledger, cancel):
    frame = engine.capture()
    baseline = probe_baseline(engine, ledger, frame)
    notice = detect_maintenance_or_update(engine, frame)
    if notice == COMMON_APP_UPDATE:
        return TaskResult(TaskStatus.APP_UPDATE_REQUIRED, '客户端需要前往商店更新')
    # 停在旧维护弹窗不代表仍在维护；重新进入比盲点确认按钮安全。
    if notice == COMMON_MAINTENANCE or not baseline:
        baseline = perform_hard_recovery(engine, ledger, cancel_event=cancel)
        if baseline.status is not None:
            return TaskResult(baseline.status, baseline.reason)
    if baseline.ok and baseline.tp is not None and baseline.rp is not None:
        return TaskResult(TaskStatus.SUCCESS, '官服已开服并同步主页')
    return TaskResult(TaskStatus.MAINTENANCE, '尚未确认主页与资源，继续等待重探')


def _maintenance_snapshot(cfg):
    return dict(maintenance_mode=cfg.maintenance_mode, maintenance_reason=cfg.maintenance_reason,
                maintenance_attempts=cfg.maintenance_attempts, maintenance_backoff_s=cfg.maintenance_backoff_s,
                maintenance_next_probe=cfg.maintenance_next_probe.isoformat() if cfg.maintenance_next_probe else None,
                maintenance_since=cfg.maintenance_since.isoformat() if cfg.maintenance_since else None)


def _dumps(runtime_root):
    try:
        root = runtime_paths(runtime_root).tmp / 'dumps'
        return {p: p.stat().st_mtime_ns for p in root.glob('*') if p.is_dir()}
    except OSError:
        logging.warning('现场截图目录不可读', exc_info=True)
        return None


def _failure_dump(runtime_root, before, ctx, key):
    if before is not None and (after := _dumps(runtime_root)):
        changed = [p for p in after if before.get(p) != after[p]]
        if changed:
            return max(changed, key=after.__getitem__)
    if ctx is None or not hasattr(ctx, 'engine') or not hasattr(ctx.engine, 'frame_buffer'):
        return None
    buffer = ctx.engine.frame_buffer
    if isinstance(buffer, FrameRingBuffer) and buffer.latest():
        try:
            paths = buffer.dump_to_dir(key, runtime_root=runtime_root)
            if paths:
                return paths[-1].parent
        except (OSError, ValueError):
            logging.warning('现场截图保存失败：%s', key, exc_info=True)
    return None


def _traced(action):
    contract = signature(action)

    @wraps(action)
    def measured(runner, *args, **kwargs):
        params = contract.bind(runner, *args, **kwargs).arguments
        key = params['plugin'].id if 'plugin' in params else params.get('key') or runner.current_task_id
        started, outcome = monotonic(), 'error'
        try:
            result = action(runner, *args, **kwargs)
            if isinstance(result, HardRecoveryResult):
                outcome = result.status or ('ok' if result.ok else 'failed')
            else:
                outcome = result.status if result is not None else 'ok'
            return result
        finally:
            runner.trace_logger.record(task_id=key or 'scheduler', module='scheduler', action=action.__name__,
                                       outcome=outcome, elapsed_ms=round((monotonic() - started) * 1000))
    return measured


@_traced
def action_pause_scheduler(runner, cfg, key, result):
    if result.status not in GLOBAL_STOPS:
        raise ValueError(f'不可全局暂停：{result.status}')
    reason = result.reason
    cfg.enabled = False
    runner._stop.set()
    runner._wake.set()
    if result.status == TaskStatus.BLOCKED_REDLINE:
        message = f'触发红线保护已停止调度：{reason}'
        runner._alert(cfg, key, 'error', message)
        runner._log(key, message, level='ERROR')
        return
    runner._log(key, f'检测到客户端强更已停止调度：{reason}', level='ERROR')
    clear_maintenance(cfg)
    hint = '请前往应用商店更新客户端后再恢复挂机'
    if any(a['level'] == 'error' and a['message'].endswith(hint) for a in cfg.alerts):
        runner._save(cfg)
    else:
        runner._alert(cfg, key, 'error', f'{reason or "客户端强制更新"}；{hint}')


@_traced
def action_defer_task(runner, cfg, plugin, result):
    state = cfg.task_states[plugin.id]
    runner._save_result(cfg, plugin, result.payload)
    runner._log(plugin.id, f'{plugin.label} 异常，已退避排后让位给健康任务'
                f'（第 {state.consecutive_failures}/{DEFER_RETRY_LIMIT} 次）：{result.reason}，'
                f'下次 {state.next_run:%H:%M}', level='WARNING')


@_traced
def action_remove_from_queue(runner, cfg, plugin, result, before, ctx):
    key = plugin.id
    message = f'{plugin.label} 已暂停：{result.reason}'
    if path := _failure_dump(runner.store.runtime_root, before, ctx, key):
        message += f'（现场截图：{path}）'
    runner._log(key, message, level='ERROR')
    alert = runner._save_result(cfg, plugin, result.payload, error=message)
    if cfg.task_states[key].consecutive_failures >= HARD_RECOVERY_MAX_PER_TASK:
        runner._emit('alert', alert)


@_traced
def action_diagnose_recover(runner, engine, cancel, *, daily=False):
    if cancel.is_set():
        raise TaskCancelledError('已取消恢复')
    if runner._recover is not None:
        return runner._recover(engine, runner.ledger, cancel_event=cancel)
    options = {'home_timeout_s': 90.0} if daily else {}
    return perform_hard_recovery(engine, runner.ledger, cancel_event=cancel, **options)


@_traced
def action_retry_now(runner, plugin, ctx, cancel, result, attempt):
    runner._log(plugin.id, f'{plugin.label} 异常（{result.reason}），正在重启游戏重试'
                f'（第 {attempt}/{IMMEDIATE_RETRY_LIMIT} 次）', level='WARNING')
    try:
        recovery = action_diagnose_recover(runner, ctx.engine, cancel)
    except (DeviceConnectionError, JobTimeoutError) as exc:
        return replace(result, reason=str(exc))
    if recovery.status in (*GLOBAL_STOPS, TaskStatus.MAINTENANCE):
        return replace(result, status=recovery.status, reason=recovery.reason)
    if cancel.is_set():
        raise TaskCancelledError(plugin.id)
    return None if recovery.ok else replace(result, reason=recovery.reason)


def _daily_recovery(runner, engine, cancel):
    buffer = engine.frame_buffer if hasattr(engine, 'frame_buffer') else None
    previous = buffer.latest() if isinstance(buffer, FrameRingBuffer) else None
    outcome = action_diagnose_recover(runner, engine, cancel, daily=True)
    # 续接弹窗也可能恢复成功，只读本次恢复新增且确认为主页的缓存帧。
    if (outcome.ok and not cancel.is_set() and isinstance(buffer, FrameRingBuffer)
            and hasattr(engine, 'read_gold_gems') and (latest := buffer.latest()) and latest is not previous):
        hit = engine.match(latest.frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            return HardRecoveryResult(False, hit.screen_id, status=TaskStatus.BLOCKED_REDLINE)
        if hit and hit.screen_id == COMMON_HOME.screen_id:
            assets = engine.read_gold_gems(latest.frame)
            if assets is not None:
                runner.ledger.observe_assets(gold=assets[0], gems=assets[1])
    return outcome


def is_baseline(plugins, plugin):
    if any(is_home_baseline(p) for p in plugins):
        return is_home_baseline(plugin)
    # 仅兼容未声明归位能力的旧注册表；只读业务也可能停留在子页。
    return plugin.risk_level == RiskLevel.READ_ONLY and get_plugin_tier(plugin) == TaskTier.CORE_SAFE


def _at_home(runner, engine):
    frame = engine.capture(tag='scheduler.isolation')
    hit = engine.match(frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
    if hit and hit.is_redline:
        raise RedlineViolationError(check_redline_screen(hit.screen_id))
    if hit and hit.screen_id == COMMON_HOME.screen_id:
        runner._needs_home_reset = False
        return True
    return False


@_traced
def action_return_home(runner, plugin, ctx, cfg, now, cancel):
    home_plugin = is_baseline(runner.store.plugins.values(), plugin)
    # 业务成功也可能停留在子页，同一任务续跑则保留现场。
    switching = runner._last_business_id is not None and runner._last_business_id != plugin.id
    retrying = cfg.task_states[plugin.id].consecutive_failures > 0
    if not retrying and (home_plugin or not (runner._needs_home_reset or switching)):
        return None
    if not hasattr(ctx.engine, 'capture') or not hasattr(ctx.engine, 'match'):
        return None
    if cancel.is_set():
        raise TaskCancelledError(plugin.id)
    terminal = (*GLOBAL_STOPS, TaskStatus.MAINTENANCE)
    try:
        if _at_home(runner, ctx.engine):
            return None
        baseline = next((p for p in runner.store.plugins.values() if p.id != plugin.id
                         and is_baseline(runner.store.plugins.values(), p) and not refusal(p)
                         and get_recovery_mode(p) == RecoveryMode.SESSION_REENTER
                         and cfg.task_states[p.id].last_status not in GLOBAL_STOPS
                         and cfg.task_states[p.id].consecutive_failures == 0), None)
        if baseline:
            settings = baseline.default_settings() | cfg.tasks[baseline.id] | {'enabled': True}
            if 'max_steps' in settings:
                settings['max_steps'] = max(int(settings['max_steps']), 60)
            probe = runner.context_factory(baseline.id, settings, TaskRuntimeState())
            result = baseline.run(runner._bind_context(probe, cancel))
            if result.status in terminal:
                return TaskResult(result.status, result.reason)
            if _at_home(runner, ctx.engine):
                return None
        # 隔离恢复不占用尚未启动的任务的重试和熔断额度。
        outcome = action_diagnose_recover(runner, ctx.engine, cancel)
        if outcome.status in terminal:
            return TaskResult(outcome.status, outcome.reason)
        if _at_home(runner, ctx.engine):
            return None
        reason = outcome.reason
    except (RedlineViolationError, TaskCancelledError):
        raise
    except Exception as exc:
        logging.exception('前置清场异常，未启动任务：%s', plugin.id)
        reason = str(exc)
    # 尚未重入任务，不能把清场失败当成业务跳过清零连败。
    status = TaskStatus.WAITING if cfg.task_states[plugin.id].consecutive_failures else TaskStatus.SKIPPED
    return TaskResult(status, f'隔离未确认主页，暂缓启动：{reason}',
                      now + timedelta(seconds=30))


def _close_idle(runner, cfg, at):
    if not cfg.enabled or cfg.idle_action != 'close_game' or runner._game_closed_idle:
        return
    if not runner._has_touched_game and not (cfg.wake_at and cfg.wake_at > at):
        return
    try:
        with DeviceLease('scheduler', runtime_root=runner.store.runtime_root, task_id='idle_close'):
            ctx = runner.context_factory('idle', {}, TaskRuntimeState())
            if not hasattr(ctx.engine, 'stop_app'):
                return
            ctx.engine.stop_app()
            runner._game_closed_idle = runner._needs_home_reset = True
    except (DeviceConnectionError, JobTimeoutError, OSError) as exc:
        runner._log(None, f'空闲关闭游戏失败：{exc}', level='WARNING')
        return
    wake = f'，下次唤醒 {cfg.wake_at:%H:%M}' if cfg.wake_at else ''
    runner._log(None, f'队列空闲，已关闭游戏省电{wake}')
