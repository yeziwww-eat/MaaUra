from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.paths import runs_path


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    task_id: str
    started_at: str
    finished_at: str
    status: str
    reason: str
    next_run: str | None
    spent_tp: int
    spent_rp: int
    perf_line: str = ''
    payload: dict[str, Any] = field(default_factory=dict)

class RunsStore:
    def __init__(self, path: Path | None = None, *, runtime_root: str | Path | None = None,
                 max_records: int = 200):
        if type(max_records) is not int or max_records < 1:
            raise ValueError(f'max_records={max_records!r}，期望正整数')
        self.path = path if path is not None else runs_path(runtime_root)
        self.max_records = max_records

    def append(self, record: RunRecord) -> None:
        records = (record, *self.list_recent(self.max_records - 1))
        write_json_atomic(self.path, [asdict(item) for item in records])

    def list_recent(self, limit: int = 50, *, task_id: str | None = None) -> tuple[RunRecord, ...]:
        if type(limit) is not int or limit < 0:
            raise ValueError(f'limit={limit!r}，期望非负整数')
        try:
            rows, _ = read_json_with_backup(self.path)
        except FileNotFoundError:
            return ()
        if not isinstance(rows, list):
            raise ValueError(f'{self.path} 期望记录列表，实际为 {type(rows).__name__}')
        records = (RunRecord(**row) for row in rows[:self.max_records])
        return tuple(r for r in records if task_id is None or r.task_id == task_id)[:limit]
