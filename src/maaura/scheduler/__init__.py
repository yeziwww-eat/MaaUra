"""通用任务调度器（零具体玩法硬编码，仅通过 TaskPlugin 协议交互）。"""
from maaura.scheduler.models import SchedulerConfig, TaskRuntimeState
from maaura.scheduler.notify import NotificationDispatcher, NotifyConfig, NotifyConfigStore
from maaura.scheduler.policy import SchedulePick, compute_next_state, pick_next_due_task
from maaura.scheduler.runner import SchedulerRunner
from maaura.scheduler.store import SchedulerStore

__all__ = ['NotifyConfig', 'NotifyConfigStore', 'NotificationDispatcher',
           'SchedulerConfig', 'TaskRuntimeState', 'SchedulePick', 'compute_next_state',
           'pick_next_due_task', 'SchedulerRunner', 'SchedulerStore']
