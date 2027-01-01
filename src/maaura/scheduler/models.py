from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from maaura.core.clock import game_day_key, game_month_key, game_week_key
from maaura.tasks._base import TaskStatus


@dataclass(slots=True)
class TaskRuntimeState:
    next_run: datetime | None = None
    last_run: datetime | None = None
    last_status: TaskStatus | None = None
    last_reason: str = ''
    consecutive_failures: int = 0
    daily_runs: int = 0
    daily_day_key: str = ''
    payload: dict[str, Any] = field(default_factory=dict)
    weekly_runs: int = 0
    weekly_key: str = ''
    monthly_runs: int = 0
    monthly_key: str = ''

    def for_day(self, now: datetime):
        day, week, month = game_day_key(now), game_week_key(now), game_month_key(now)
        changes = {}
        if self.daily_day_key != day:
            changes.update(daily_day_key=day, daily_runs=0)
        if self.weekly_key != week:
            changes.update(weekly_key=week, weekly_runs=0)
        if self.monthly_key != month:
            changes.update(monthly_key=month, monthly_runs=0)
        return replace(self, **changes) if changes else self

    for_period = for_day


@dataclass(slots=True)
class SchedulerConfig:
    schema_version: int = 1
    enabled: bool = False
    poll_interval_s: int = 30
    wake_at: datetime | None = None
    notify_enabled: bool = False
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    task_states: dict[str, TaskRuntimeState] = field(default_factory=dict)
    orphaned: dict[str, Any] = field(default_factory=dict)
    idle_action: str = 'stay_home'
    alerts: list[dict[str, Any]] = field(default_factory=list)
    close_action: str = 'exit'
    confirm_on_exit: bool = True
    maintenance_mode: bool = False
    maintenance_reason: str = ''
    maintenance_attempts: int = 0
    maintenance_backoff_s: int = 300
    maintenance_next_probe: datetime | None = None
    maintenance_since: datetime | None = None
    daily_reset_restart: bool = True
    last_daily_restart_day: str = ''
