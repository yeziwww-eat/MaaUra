import ctypes as c
import hashlib
import json
import os
import secrets
import socket
import time
from ctypes import wintypes as w
from threading import Thread

from maaura.core.atomic_io import write_json_atomic
from maaura.core.device_lease import is_pid_alive
from maaura.core.paths import desktop_lock_path, runtime_paths

_LOOPBACK = '127.0.0.1'
_kernel = c.WinDLL('kernel32', use_last_error=True)
_kernel.CreateMutexW.argtypes = (w.LPVOID, w.BOOL, w.LPCWSTR)
_kernel.CreateMutexW.restype = w.HANDLE
_kernel.CloseHandle.argtypes = (w.HANDLE,)


class SingleInstanceGuard:
    def __init__(self, runtime_root=None):
        root = runtime_paths(runtime_root).root.resolve()
        key = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()[:12]
        self.name = rf'Local\MaaUraDesktop_{key}'
        self.path = desktop_lock_path(root)
        self._handle = self._listener = self._thread = None

    def acquire(self, on_activate) -> bool:
        if self._handle:
            raise RuntimeError('当前守卫已持锁')
        deadline = time.monotonic() + 1.5
        while True:
            # 以命名对象的句柄寿命为锁，避免关闭回调跨线程 ReleaseMutex 失败。
            handle = _kernel.CreateMutexW(None, False, self.name)
            error = c.get_last_error()
            if not handle:
                raise c.WinError(error)
            if error != 183:
                self._handle = handle
                break
            _kernel.CloseHandle(handle)
            try:
                info = json.loads(self.path.read_text(encoding='utf-8'))
                if is_pid_alive(info['pid']):
                    self._activate(info)
                    return False
            except FileNotFoundError:
                pass
            # 首实例可能尚未发布端口，或旧进程正在释放最后一个句柄。
            if time.monotonic() >= deadline:
                raise TimeoutError(f'桌面实例未就绪：{self.path}')
            time.sleep(0.03)
        try:
            self.path.unlink(missing_ok=True)
            listener = self._listener = socket.socket()
            listener.bind((_LOOPBACK, 0))
            listener.listen(4)
            listener.settimeout(0.15)
            token = secrets.token_hex(16)
            thread = Thread(target=self._serve, args=(listener, token, on_activate), daemon=True)
            thread.start()
            self._thread = thread
            info = dict(pid=os.getpid(), port=listener.getsockname()[1], token=token)
            write_json_atomic(self.path, info, keep_backup=False)
            return True
        finally:
            if self._thread is None or not self.path.exists():
                self.close()

    @staticmethod
    def _activate(info):
        port, token = info['port'], info['token']
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f'port={port!r}，期望 1..65535')
        if not isinstance(token, str) or len(token) != 32 or len(bytes.fromhex(token)) != 16:
            raise ValueError('token 期望 16 字节十六进制串')
        with socket.create_connection((_LOOPBACK, port), timeout=1.5) as client:
            client.sendall(f'SHOW {token}\n'.encode())
            with client.makefile('rb') as stream:
                if stream.readline(4) != b'OK\n':
                    raise ConnectionError('桌面唤醒未获确认')

    @staticmethod
    def _serve(listener, token, callback):
        expected = f'SHOW {token}\n'.encode()
        while listener.fileno() != -1:
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if listener.fileno() == -1:
                    return
                raise
            with client:
                client.settimeout(1.0)
                try:
                    with client.makefile('rb') as stream:
                        if not secrets.compare_digest(stream.readline(39), expected):
                            continue
                    callback()
                    client.sendall(b'OK\n')
                except OSError:
                    continue

    def close(self):
        if not self._handle:
            return
        try:
            if self._listener:
                self._listener.close()
            if self._thread:
                self._thread.join(timeout=2.0)
            self.path.unlink(missing_ok=True)
        finally:
            _kernel.CloseHandle(self._handle)
            self._handle = self._listener = self._thread = None
