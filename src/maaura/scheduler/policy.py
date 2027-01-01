from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import NamedTuple

from maaura.core.clock import game_day_key, next_game_day_reset
from maaura.scheduler.models import SchedulerConfig, TaskRuntimeState
from maaura.tasks._base import RecoveryMode, RiskLevel, TaskPlugin, TaskResult, TaskStatus

PAUSED = (TaskStatus.BLOCKED_REDLINE, TaskStatus.NEEDS_REVIEW, TaskStatus.APP_UPDATE_REQUIRED)
MAINTENANCE_INITIAL_BACKOFF_S = 300
MAINTENANCE_MAX_BACKOFF_S = 1800
PRE_RESET_QUIET_S = 120
POST_RESET_GRACE_S = 5


def pre_reset_quiet_until(now: datetime) -> datetime | None:
    reset_at = next_game_day_reset(now)
    if 0 < (reset_at - now).total_seconds() <= PRE_RESET_QUIET_S:
        return reset_at + timedelta(seconds=POST_RESET_GRACE_S)
    return None


def needs_daily_reset_restart(config: SchedulerConfig, now: datetime) -> bool:
    return (config.enabled and config.daily_reset_restart and not config.maintenance_mode
            and bool(config.last_daily_restart_day) and config.last_daily_restart_day != game_day_key(now))


def next_maintenance_backoff(attempt: int) -> int:
    return min(MAINTENANCE_MAX_BACKOFF_S, MAINTENANCE_INITIAL_BACKOFF_S * 2 ** max(0, min(attempt - 1, 10)))


def enter_or_advance_maintenance(config: SchedulerConfig, now: datetime, reason: str) -> int:
    config.maintenance_mode = True
    config.maintenance_since = config.maintenance_since or now
    config.maintenance_attempts += 1
    config.maintenance_reason = reason
    delay = config.maintenance_backoff_s = next_maintenance_backoff(config.maintenance_attempts)
    config.wake_at = config.maintenance_next_probe = now + timedelta(seconds=delay)
    return delay


def clear_maintenance(config: SchedulerConfig) -> None:
    config.maintenance_mode = False
    config.maintenance_reason = ''
    config.maintenance_attempts = 0
    config.maintenance_backoff_s = MAINTENANCE_INITIAL_BACKOFF_S
    config.wake_at = config.maintenance_next_probe = config.maintenance_since = None


IMMEDIATE_RETRY_LIMIT = 2
DEFER_RETRY_LIMIT = 2
HARD_RECOVERY_MAX_PER_TASK = DEFER_RETRY_LIMIT + 1
GLOBAL_STOPS = (TaskStatus.BLOCKED_REDLINE, TaskStatus.APP_UPDATE_REQUIRED)
RETRYABLE = (TaskStatus.RECOVERABLE, TaskStatus.FAILED)
REMOVED_PREFIX = '已移出队列待更新：'

class SchedulePick(NamedTuple):
    plugin_id: str | None = None
    wake_at: datetime | None = None
    reason: str = ''

def refusal(plugin: TaskPlugin, allow_unverified=False) -> str:
    if plugin.risk_level == RiskLevel.FORBIDDEN:
        return '禁止执行(FORBIDDEN)'
    if plugin.verified is not True and allow_unverified is not True:
        return '插件未实机验收(verified=False)'
    return ''

def pick_next_due_task(plugins, config: SchedulerConfig, now: datetime) -> SchedulePick:
    if config.maintenance_mode:
        return SchedulePick(wake_at=config.maintenance_next_probe, reason='官服维护等待中')
    best = SchedulePick()
    retry = None
    rank = None
    for p in plugins:
        reason = refusal(p)
        if reason:
            if not best.plugin_id:
                best = SchedulePick(reason=reason)
            continue
        settings = config.tasks[p.id]
        state = config.task_states[p.id].for_day(now)
        if not config.enabled or settings['enabled'] is not True or state.last_status in PAUSED:
            continue
        wake = state.next_run
        if wake is None or wake <= now:
            decision = p.can_schedule(asdict(state), settings, now)
            if decision.allow:
                due = SchedulePick(p.id, now, decision.reason)
                if not state.consecutive_failures:
                    return due
                priority = (state.consecutive_failures, wake or now)
                if rank is None or priority < rank:
                    rank, retry = priority, due
                continue
            wake, reason = decision.retry_at, decision.reason
        if wake and wake > now and (best.wake_at is None or wake < best.wake_at):
            best = SchedulePick(p.id, wake, reason)
    return retry or best

def compute_next_state(state: TaskRuntimeState, result: TaskResult, now: datetime, *, retry_backoff_s=300,
                       recovery_mode=RecoveryMode.SESSION_REENTER):
    state = state.for_day(now)
    if result.status == TaskStatus.MAINTENANCE:
        return state
    if result.status in RETRYABLE and recovery_mode != RecoveryMode.SESSION_REENTER:
        result = replace(result, status=TaskStatus.NEEDS_REVIEW)
    wake, failures = result.next_run, state.consecutive_failures
    if result.status in PAUSED:
        wake = None
    elif result.status in RETRYABLE:
        failures += 1
        if failures >= HARD_RECOVERY_MAX_PER_TASK:
            wake = None
            result = replace(result, status=TaskStatus.NEEDS_REVIEW,
                             reason=REMOVED_PREFIX + result.reason.removeprefix(REMOVED_PREFIX))
        else:
            wake = now + timedelta(seconds=retry_backoff_s)
    elif result.status in (TaskStatus.SUCCESS, TaskStatus.SKIPPED):
        wake, failures = wake or next_game_day_reset(now), 0
    return replace(state, last_run=now, last_status=result.status, last_reason=result.reason,
                   daily_runs=state.daily_runs + 1, consecutive_failures=failures,
                   next_run=wake, payload=result.payload)


def clear_task_errors(cfg, key):
    state = cfg.task_states[key]
    state.consecutive_failures = 0
    if state.last_status in (*PAUSED, *RETRYABLE):
        state.last_status = state.next_run = None
        state.last_reason = ''
    cfg.alerts = [a for a in cfg.alerts if a['task_id'] != key]


def format_summary(plugin, result, end, wake):
    text = {TaskStatus.SUCCESS: '完成', TaskStatus.WAITING: '进入等待', TaskStatus.SKIPPED: '已跳过'}
    message = f'{plugin.label} {text[result.status]}'
    if result.reason and result.status != TaskStatus.SUCCESS:
        message += f'（{result.reason}）'
    details = [f'消耗 {n} {unit}' for n, unit in ((result.spent_tp, 'TP'), (result.spent_rp, 'RP')) if n > 0]
    if isinstance(result.payload, dict):
        for key, label in [('score', '评分 '), ('fans', '粉丝 +'), ('exp', '经验 +'), ('gold', '金币 +'), ('gems', '宝石 +')]:
            value = result.payload.get(key)
            if type(value) is int and value > 0:
                details.append(f'{label}{value:,}')
    if details:
        message += '，' + ' · '.join(details)
    if wake:
        message += '，下次 ' + wake.strftime('%H:%M' if wake.date() == end.date() else '%m-%d %H:%M')
    return message


def idle_wake(cfg, at, wake):
    if cfg.enabled and cfg.daily_reset_restart:
        quiet = next_game_day_reset(at) - timedelta(seconds=PRE_RESET_QUIET_S)
        return min(wake, quiet) if wake else quiet
    return wake
