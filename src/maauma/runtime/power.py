import ctypes
import sys
import time
from collections.abc import Callable

from maauma.core.device import DEFAULT_PACKAGE_NAME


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


def launch_game_app(engine, *, package: str = DEFAULT_PACKAGE_NAME, wait_after_s: float = 0.5,
                    sleep_fn: Callable[[float], None] = time.sleep) -> None:
    if type(wait_after_s) not in (int, float) or not 0 <= wait_after_s < 1:
        raise ValueError(f'wait_after_s={wait_after_s!r}，期望 [0, 1) 秒')
    engine.start_app(package)
    if wait_after_s:
        sleep_fn(wait_after_s)
