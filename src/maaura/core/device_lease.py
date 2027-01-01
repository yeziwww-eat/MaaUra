import ctypes
import json
import os
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from maaura.core import paths
from maaura.core.clock import now_local


class DeviceLeaseError(RuntimeError):
    pass

@dataclass(frozen=True, slots=True)
class LeaseInfo:
    owner: str
    pid: int
    acquired_at: str
    task_id: str | None = None

def _pid_reused(kernel, handle, acquired_at: str) -> bool:
    from ctypes.wintypes import BOOL, FILETIME, HANDLE, LPFILETIME
    try:
        acquired = datetime.fromisoformat(acquired_at).timestamp()
    except (ValueError, OverflowError, OSError):
        return False
    kernel.GetProcessTimes.argtypes = (HANDLE, LPFILETIME, LPFILETIME, LPFILETIME, LPFILETIME)
    kernel.GetProcessTimes.restype = BOOL
    created, exited, system, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if not kernel.GetProcessTimes(handle, created, exited, system, user):
        return False
    # FILETIME 从 1601 年起按 100 纳秒计数；容忍两秒时钟偏差，避免误收活锁。
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return ticks / 10_000_000 - 11_644_473_600 > acquired + 2

def is_pid_alive(pid: int, *, acquired_at: str | None = None) -> bool:
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        return False
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            return False
        except PermissionError:
            return True
        return True
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPDWORD
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = (DWORD, BOOL, DWORD), HANDLE
    kernel.GetExitCodeProcess.argtypes, kernel.GetExitCodeProcess.restype = (HANDLE, LPDWORD), BOOL
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = (HANDLE,), BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        code = DWORD()
        if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
            return False
        return acquired_at is None or not _pid_reused(kernel, handle, acquired_at)
    finally:
        kernel.CloseHandle(handle)

def _check(field, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field}={value!r}，期望非空白字符串')

def read_lease_info(lock_path: Path | None = None, *, runtime_root: str | Path | None = None) -> LeaseInfo | None:
    path = lock_path or paths.device_lock_path(runtime_root)
    try:
        info = LeaseInfo(**json.loads(path.read_text(encoding='utf-8')))
    except FileNotFoundError:
        return None
    except TypeError as exc:
        raise ValueError(f'{path} 期望 LeaseInfo：{exc}') from exc
    _check('owner', info.owner)
    _check('acquired_at', info.acquired_at)
    if info.task_id is not None:
        _check('task_id', info.task_id)
    if type(info.pid) is not int or info.pid <= 0:
        raise ValueError(f'pid={info.pid!r}，期望正整数')
    return info

@contextmanager
def _guard(path):
    # 串行化检查与删除，避免两个回收者先后删掉新锁；进程崩溃也由内核释放。
    fd = None
    try:
        if os.name == 'nt':
            fd = os.open(str(path) + '.guard', os.O_CREAT | os.O_EXCL | os.O_TEMPORARY | os.O_RDWR)
        else:
            import fcntl
            fd = os.open(path.parent, os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except (FileExistsError, BlockingIOError) as exc:
        raise DeviceLeaseError(f'{path} 锁竞争') from exc
    finally:
        if fd is not None:
            os.close(fd)

class DeviceLease:
    def __init__(self, owner: str, *, lock_path: Path | None = None, runtime_root: str | Path | None = None,
                 task_id: str | None = None, pid_alive_fn: Callable[[int], bool] | None = None):
        _check('owner', owner)
        if task_id is not None:
            _check('task_id', task_id)
        self.path = lock_path or paths.device_lock_path(runtime_root)
        self.owner, self.task_id, self.alive = owner, task_id, pid_alive_fn
        self.info = None

    def acquire(self) -> LeaseInfo:
        if self.info is not None:
            raise DeviceLeaseError(f'已持锁：{self.info}')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        info = LeaseInfo(self.owner, os.getpid(), now_local().isoformat(), self.task_id)
        with _guard(self.path):
            for attempt in range(2):
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    break
                except FileExistsError as exc:
                    if attempt:
                        raise DeviceLeaseError(f'{self.path} 锁竞争') from exc
                try:
                    old = read_lease_info(self.path)
                except ValueError:
                    time.sleep(0.05)
                    old = None
                    with suppress(ValueError):
                        old = read_lease_info(self.path)
                if old and (self.alive(old.pid) if self.alive is not None else
                            is_pid_alive(old.pid, acquired_at=old.acquired_at)):
                    raise DeviceLeaseError(f'设备占用：{old}')
                self.path.unlink(missing_ok=True)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(asdict(info), stream)
                    stream.flush()
                    os.fsync(stream.fileno())
            except (OSError, ValueError, TypeError):
                with suppress(OSError):
                    self.path.unlink(missing_ok=True)
                raise
            self.info = info
            return info

    def release(self) -> None:
        if self.info is None:
            return
        for attempt in range(5):
            try:
                if self.info.pid == os.getpid() and read_lease_info(self.path) == self.info:
                    self.path.unlink(missing_ok=True)
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.03)
                continue
            except ValueError:
                # 损坏的记录不再匹配原租约，留给下次加锁时复核，避免掩盖业务异常。
                pass
            self.info = None
            return

    def __enter__(self) -> LeaseInfo:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
