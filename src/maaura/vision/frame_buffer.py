import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from maaura.core.clock import format_iso, now_local
from maaura.core.paths import runtime_paths


@dataclass(frozen=True, slots=True)
class BufferedFrame:
    index: int
    captured_at: str
    tag: str
    frame: np.ndarray


class FrameRingBuffer:
    def __init__(self, capacity: int = 8):
        if type(capacity) is not int or capacity < 1:
            raise ValueError(f'capacity={capacity!r}，应为正整数')
        self._items: deque[BufferedFrame] = deque(maxlen=capacity)
        self._index = 0

    def push(self, frame: np.ndarray, *, tag: str = '', copy: bool = True) -> BufferedFrame:
        """只读帧或 copy=False 时共享内存，调用方须保证底层数据不再变化。"""
        if not isinstance(frame, np.ndarray):
            raise ValueError(f'frame 类型为 {type(frame).__name__}，应为 ndarray')
        if frame.ndim != 3 or not frame.size or frame.shape[2] < 3:
            raise ValueError(f'frame.shape={frame.shape}，应为非空 H×W×C，C >= 3')
        if copy and frame.flags.writeable:
            frame = frame.copy()
            frame.flags.writeable = False
        item = BufferedFrame(self._index, format_iso(now_local()), tag, frame)
        self._items.append(item)
        self._index += 1
        return item

    def latest(self) -> BufferedFrame | None:
        return self._items[-1] if self._items else None

    def snapshot(self) -> tuple[BufferedFrame, ...]:
        return tuple(self._items)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)

    def dump_to_dir(self, reason: str, *, runtime_root: str | Path | None = None,
                    output_dir: Path | None = None) -> tuple[Path, ...]:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f'reason={reason!r}，应为非空白字符串')
        items = self.snapshot()
        if not items:
            return ()
        if output_dir is None:
            safe_reason = re.sub(r'[^\w-]+', '_', reason.strip())[:64]
            stamp = now_local().strftime('%Y%m%d_%H%M%S_%f')
            output_dir = runtime_paths(runtime_root).tmp / 'dumps' / f'{stamp}_{safe_reason}'
        output_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for item in items:
            path = output_dir / f'{item.index:06d}.png'
            Image.fromarray(item.frame[:, :, 2::-1]).save(path)
            paths.append(path)
        return tuple(paths)
