from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any, Callable

from maaura.runtime.ledger import ResourceLedger
from maaura.runtime.recovery import TaskCancelledError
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

    @property
    def package_name(self) -> str:
        return self.engine.package_name

    def is_cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise TaskCancelledError(self.task_id)

    def log(self, message: str) -> None:
        if self.log_sink is not None:
            self.log_sink(message)

    def make_result(self, status: TaskStatus, reason: str = '', **kwargs: Any) -> TaskResult:
        return TaskResult(status, reason, **kwargs)
