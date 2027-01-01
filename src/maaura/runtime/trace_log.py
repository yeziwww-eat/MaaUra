import logging
import re
from collections import deque
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path
from threading import Lock

from maaura.core.clock import now_local
from maaura.core.paths import runtime_paths
from maaura.runtime.diag_bundle import sanitize_text


_TRACE = re.compile(r'trace-([0-9]{4}-[0-9]{2}-[0-9]{2})\.log')
_DRIVE = re.compile(r'[a-zA-Z]:[\\/]+[^"\r\n]*')


def _field(value: object) -> str:
    # 共享脱敏器保留匿名用户目录；追踪日志不保留盘符和目录结构。
    text = _DRIVE.sub('<PATH>', sanitize_text(str(value)))
    return ' '.join(text.splitlines()).replace('|', '｜')


class TraceLogger:
    def __init__(
        self, *, runtime_root: str | Path | None = None, retention_days: int = 7,
        now_fn: Callable[[], datetime] = now_local,
    ):
        if type(retention_days) is not int or retention_days < 0:
            raise ValueError(f'retention_days={retention_days!r}，期望非负整数')
        self._logs = runtime_paths(runtime_root).logs
        self._retention_days = retention_days
        self._now = now_fn
        self._lock = Lock()
        self._cleaned_day: date | None = None

    def _files(self) -> Iterator[tuple[date, Path]]:
        for path in self._logs.iterdir():
            match = _TRACE.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            try:
                day = date.fromisoformat(match[1])
            except ValueError:
                # 无效日期不能证明文件已过期。
                continue
            yield day, path

    def _rotate(self, today: date) -> None:
        if today == self._cleaned_day:
            return
        for day, path in self._files():
            if (today - day).days > self._retention_days:
                path.unlink(missing_ok=True)
        self._cleaned_day = today

    def record(
        self, *, task_id: str, module: str, action: str, outcome: str,
        elapsed_ms: int = 0, detail: str = '',
    ) -> Path | None:
        fields = (task_id, module, action, outcome, f'{elapsed_ms}ms', detail)
        body = ' | '.join(map(_field, fields))
        try:
            with self._lock:
                now = self._now()
                path = self._logs / f'trace-{now:%Y-%m-%d}.log'
                self._logs.mkdir(parents=True, exist_ok=True)
                with path.open('a', encoding='utf-8', newline='\n') as stream:
                    stream.write(f'{now.isoformat(timespec="milliseconds")} | {body}\n')
                self._rotate(now.date())
                return path
        except OSError as exc:
            logging.warning('追踪日志写入或轮转失败：%s', _field(exc))
            return None

    def recent_lines(self, *, limit: int = 100) -> list[str]:
        if type(limit) is not int or limit < 0:
            raise ValueError(f'limit={limit!r}，期望非负整数')
        if not limit:
            return []
        lines: deque[str] = deque()
        try:
            with self._lock:
                if not self._logs.exists():
                    return []
                for _, path in sorted(self._files(), reverse=True):
                    # 从最新一天倒查，保留各文件末尾仍需的行，按写入顺序返回。
                    with path.open(encoding='utf-8', errors='replace') as stream:
                        tail = deque(stream, maxlen=limit - len(lines))
                    lines.extendleft(reversed(tail))
                    if len(lines) == limit:
                        break
        except OSError as exc:
            logging.warning('追踪日志读取失败：%s', _field(exc))
        return [line.rstrip('\r\n') for line in lines]
