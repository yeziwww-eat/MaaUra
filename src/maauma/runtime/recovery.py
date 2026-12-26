import ctypes
import sys
import time
from typing import Any, Callable, TypeVar

from maauma.core.device import DeviceConnectionError, JobTimeoutError

T = TypeVar('T')

class TaskCancelledError(RuntimeError):
    pass

class AwakeGuard:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled and sys.platform == 'win32'

    def __enter__(self):
        if self.enabled and not ctypes.windll.kernel32.SetThreadExecutionState(0x80000001):
            raise OSError('无法设置系统保活')
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.enabled:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)

def run_with_reconnect_retry(fn: Callable[[], T], *, engine: Any, max_retries: int = 1,
                             retry_delay_s: float = 0.5, sleep_fn: Callable[[float], None] = time.sleep) -> T:
    if type(max_retries) is not int or max_retries < 0:
        raise ValueError(f'max_retries={max_retries!r}，期望非负整数')
    for _ in range(max_retries):
        try:
            return fn()
        except (DeviceConnectionError, JobTimeoutError, OSError):
            engine.close()
            sleep_fn(retry_delay_s)
    return fn()
