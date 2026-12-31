import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
from threading import Event, Thread, current_thread
from typing import Literal


def build_tray_menu_spec(scheduler_enabled: bool) -> list[dict[str, str]]:
    return [dict(id='toggle_scheduler', label='暂停挂机' if scheduler_enabled else '继续挂机'),
            dict(id='show_main', label='显示主界面'), dict(id='exit_now', label='退出')]


class _IconData(c.Structure):
    # 只需 V1 的消息、图标与提示字段，避免依赖新版结构体的填充布局。
    _fields_ = [('size', w.DWORD), ('hwnd', w.HWND), ('uid', w.UINT), ('flags', w.UINT),
                ('message', w.UINT), ('icon', w.HICON), ('tip', w.WCHAR * 64)]


_CALLBACK, _STOP = 0x8001, 0x8002
_PROC = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_user = c.WinDLL('user32', use_last_error=True)
_notify = c.WinDLL('shell32', use_last_error=True).Shell_NotifyIconW
_notify.argtypes = (w.DWORD, c.POINTER(_IconData))


def _bind(name, result, *args):
    function = getattr(_user, name)
    function.argtypes, function.restype = args, result


_bind('CreateWindowExW', w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int,
      c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
_bind('SetWindowLongPtrW', c.c_void_p, w.HWND, c.c_int, c.c_void_p)
_bind('CallWindowProcW', c.c_ssize_t, c.c_void_p, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_bind('LoadImageW', w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, c.c_int, c.c_int, w.UINT)
_bind('CreatePopupMenu', w.HMENU)
_bind('AppendMenuW', w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
_bind('TrackPopupMenuEx', w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int, w.HWND, w.LPVOID)
_bind('DestroyMenu', w.BOOL, w.HMENU)
_bind('DestroyWindow', w.BOOL, w.HWND)
_bind('DestroyIcon', w.BOOL, w.HICON)
_bind('SetForegroundWindow', w.BOOL, w.HWND)
_bind('PostMessageW', w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_bind('DispatchMessageW', c.c_ssize_t, c.POINTER(w.MSG))
_bind('RegisterWindowMessageW', w.UINT, w.LPCWSTR)


class TrayController:
    def __init__(self, icon_path: Path, *, scheduler_enabled, on_toggle_scheduler, on_show,
                 on_exit_immediately):
        self.icon_path = icon_path
        self.enabled = scheduler_enabled
        self.actions = dict(toggle_scheduler=on_toggle_scheduler, show_main=on_show,
                            exit_now=on_exit_immediately)
        self._ready, self._stopping = Event(), Event()
        self._thread = self._hwnd = self._error = None

    def dispatch_click(self, button: Literal['left', 'right']):
        if button == 'left':
            return self.dispatch_menu_action('show_main')
        if button == 'right':
            return build_tray_menu_spec(self.enabled())
        raise ValueError(f'button={button!r}，期望 left 或 right')

    def dispatch_menu_action(self, action_id: str):
        self.actions[action_id]()

    def start(self):
        self._thread = Thread(target=self._loop, daemon=True, name='MaaUraTray')
        self._thread.start()
        if not self._ready.wait(timeout=3.0):
            self.stop()
            raise TimeoutError('系统托盘初始化超时')
        if self._error:
            raise self._error

    def stop(self):
        self._stopping.set()
        if self._hwnd:
            _user.PostMessageW(self._hwnd, _STOP, 0, 0)
        if self._thread and current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

    def _popup(self, items):
        menu = _user.CreatePopupMenu()
        if not menu:
            raise c.WinError(c.get_last_error())
        try:
            for index, item in enumerate(items, 1):
                if not _user.AppendMenuW(menu, 0, index, item['label']):
                    raise c.WinError(c.get_last_error())
            pos = w.POINT()
            _user.GetCursorPos(c.byref(pos))
            _user.SetForegroundWindow(self._hwnd)
            choice = _user.TrackPopupMenuEx(menu, 0x100, pos.x, pos.y, self._hwnd, None)
            _user.PostMessageW(self._hwnd, 0, 0, 0)
        finally:
            _user.DestroyMenu(menu)
        if choice:
            # 销毁主窗会同步回调关闭钩子，不允许托盘消息线程反向等待它。
            Thread(target=self.dispatch_menu_action, args=(items[choice - 1]['id'],), daemon=True).start()

    def _proc(self, hwnd, msg, wp, lp):
        if msg == self._taskbar_created:
            if self._data is not None and not self._stopping.is_set():
                _notify(0, c.byref(self._data))
            return 0
        if msg == _STOP:
            _user.EndMenu()
            _user.PostQuitMessage(0)
            return 0
        if msg == _CALLBACK:
            if lp == 0x0202:
                Thread(target=self.dispatch_click, args=('left',), daemon=True).start()
            elif lp == 0x0205:
                self._popup(self.dispatch_click('right'))
            return 0
        return _user.CallWindowProcW(self._previous, hwnd, msg, wp, lp)

    def _loop(self):
        proc = _PROC(self._proc)
        icon = self._data = None
        try:
            self._taskbar_created = _user.RegisterWindowMessageW('TaskbarCreated')
            if not self._taskbar_created:
                raise c.WinError(c.get_last_error())
            self._hwnd = _user.CreateWindowExW(0, 'STATIC', 'MaaUra', 0, 0, 0, 0, 0,
                                                None, None, None, None)
            if not self._hwnd:
                raise c.WinError(c.get_last_error())
            self._previous = _user.SetWindowLongPtrW(self._hwnd, -4, proc)
            if not self._previous:
                raise c.WinError(c.get_last_error())
            icon = _user.LoadImageW(None, str(self.icon_path), 1, 0, 0, 0x50)
            if not icon:
                raise c.WinError(c.get_last_error())
            self._data = _IconData(c.sizeof(_IconData), self._hwnd, 1, 7, _CALLBACK, icon, 'MaaUra')
            if not _notify(0, c.byref(self._data)):
                raise OSError('无法添加系统托盘图标')
            self._ready.set()
            msg = w.MSG()
            while not self._stopping.is_set() and _user.GetMessageW(c.byref(msg), None, 0, 0) > 0:
                _user.TranslateMessage(c.byref(msg))
                _user.DispatchMessageW(c.byref(msg))
        except OSError as exc:
            self._error = exc
        finally:
            if self._data is not None:
                _notify(2, c.byref(self._data))
                self._data = None
            if self._hwnd:
                _user.DestroyWindow(self._hwnd)
                self._hwnd = None
            if icon:
                _user.DestroyIcon(icon)
            self._ready.set()
