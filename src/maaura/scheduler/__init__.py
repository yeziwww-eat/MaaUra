"""通用任务调度器（零具体玩法硬编码，仅通过 TaskPlugin 协议交互）。"""
from maaura.scheduler.models import SchedulerConfig, TaskRuntimeState
from maaura.scheduler.policy import (SchedulePick, compute_next_state, pick_next_due_task,
                                     prune_recovery_timestamps, record_hard_recovery)
from maaura.scheduler.runner import SchedulerRunner
from maaura.scheduler.store import SchedulerStore
from maaura.scheduler.notify import NotifyConfig, NotifyConfigStore, NotificationDispatcher

__all__ = ['NotifyConfig', 'NotifyConfigStore', 'NotificationDispatcher',
           'SchedulerConfig', 'TaskRuntimeState', 'SchedulePick', 'compute_next_state',
           'pick_next_due_task', 'SchedulerRunner', 'SchedulerStore',
           'prune_recovery_timestamps', 'record_hard_recovery']
