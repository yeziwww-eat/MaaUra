import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from maaura.core.clock import now_local
from maaura.runtime.ledger import ResourceLedger
from maaura.runtime.recovery import TaskCancelledError
from maaura.runtime.trace_log import TraceLogger
from maaura.tasks._base import TaskResult, TaskStatus


@dataclass(slots=True, frozen=True)
class TaskContext:
    task_id: str
    settings: dict[str, Any]
    engine: Any
    navigator: Any
    ledger: ResourceLedger
    runtime_root: Path | None = None
    cancel_event: Event | None = None
    log_sink: Callable[[str], None] | None = None
    allow_unverified: bool = False
    event_sink: Callable[[dict[str, Any]], None] | None = None
    trace_logger: TraceLogger | None = None

    def trace(self, module: str, action: str, outcome: str, *, elapsed_ms: int = 0, detail: str = '') -> None:
        if self.trace_logger is not None:
            try:
                self.trace_logger.record(task_id=self.task_id, module=module, action=action, outcome=outcome,
                                         elapsed_ms=elapsed_ms, detail=detail)
            except Exception:
                # 非关键日志旁路不能改变业务结果，也不能转发可能含敏感信息的异常文本。
                logging.warning('任务追踪写入失败')

    @property
    def package_name(self) -> str:
        return self.engine.package_name

    def is_cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise TaskCancelledError(self.task_id)

    def log(self, message: str, *, level: str = 'INFO', kind: str | None = None) -> None:
        if kind is None and message.startswith('[perf]'):
            kind, level = 'dev', 'DEBUG'
        if self.event_sink is not None:
            self.event_sink(dict(ts=now_local().isoformat(), level=level, kind='user' if kind is None else kind,
                                 task_id=self.task_id, message=message))
        if self.log_sink is not None:
            self.log_sink(message)

    def make_result(self, status: TaskStatus, reason: str = '', **kwargs: Any) -> TaskResult:
        return TaskResult(status, reason, **kwargs)
