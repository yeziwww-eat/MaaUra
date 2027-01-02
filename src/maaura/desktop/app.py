import os
import sys
from contextlib import ExitStack
from threading import Event, Lock, Thread

from maaura.core.device_lease import DeviceLease, DeviceLeaseError, read_lease_info
from maaura.core.paths import desktop_icon_path, runtime_paths
from maaura.desktop.dialogs import (
    ensure_app_icon, ensure_netfx_runtime, evaluate_close_request, show_exit_confirm_dialog,
)
from maaura.desktop.single_instance import SingleInstanceGuard
from maaura.desktop.tray import TrayController


def _winforms_form(window):
    uid = getattr(window, 'uid', None)
    backend = sys.modules.get('webview.platforms.winforms')
    if type(uid) is str and backend is not None:
        form = backend.BrowserView.instances.get(uid)
        if form is not None:
            return form
    # 不为其他后端初始化 CLR，也不能把 Mock 动态生成的 BeginInvoke 当作原生方法。
    forms = sys.modules.get('System.Windows.Forms')
    if forms is not None:
        native = getattr(window, 'native', None)
        if issubclass(type(native), forms.Form) and callable(native.BeginInvoke):
            return native
    return None


class DesktopApp:
    def __init__(self, runtime_root=None, port=8765, *, api=None, engine=None, server=None,
                 window=None, tray=None, guard=None, ask_confirm=show_exit_confirm_dialog,
                 webview=None):
        self.root, self.port = runtime_root, port
        self.api, self.engine, self.server = api, engine, server
        self.window, self.tray, self.webview = window, tray, webview
        self.guard = guard or SingleInstanceGuard(runtime_root)
        self._ask_confirm = ask_confirm
        self._allow_close = self._closed = False
        self._lock, self._finished = Lock(), Event()

    def handle_window_closing(self) -> bool:
        if self._allow_close:
            return True
        cfg = self.api.store.load()
        decision = evaluate_close_request(cfg.close_action, cfg.confirm_on_exit, self._ask_confirm)
        if decision.action == 'tray':
            self.hide_window()
            return False
        if decision.action == 'cancel':
            return False
        if decision.persist_disable_confirm:
            try:
                self.api.update(None, {'confirm_on_exit': False})
            except DeviceLeaseError:
                # 任务结算占用配置写锁时，不能让 WebView 将回调异常当成允许关闭。
                return False
        self._allow_close = True
        self.shutdown()
        return True

    def request_exit_immediately(self):
        self._allow_close = True
        try:
            if self.window is None:
                return
            form = _winforms_form(self.window)
            if form is None:
                self.window.destroy()
                return
            from System import Action

            def _close():
                if not form.IsDisposed:
                    form.Close()
                    browser = getattr(form, 'browser', None)
                    semaphore = getattr(browser, 'js_result_semaphore', None)
                    if semaphore is not None:
                        semaphore.release()

            form.BeginInvoke(Action(_close))
        finally:
            self.shutdown()

    def toggle_scheduler(self):
        if self._closed:
            return
        enabled = not self.api.store.load().enabled
        self.api.update_scheduler({'enabled': enabled})

    def show_window(self):
        if self.window is None or self._closed:
            return
        form = _winforms_form(self.window)
        if form is None:
            self.window.restore()
            self.window.show()
            return
        from System import Action
        from System.Windows.Forms import FormWindowState

        # pythonnet 属性写入持有 GIL，跨线程设置 TopMost 会与 UI 的 Python 回调互锁。
        def _present():
            if form.IsDisposed:
                return
            if form.WindowState == FormWindowState.Minimized:
                form.WindowState = FormWindowState.Normal
            form.Show()
            previous = form.TopMost
            form.TopMost = True
            form.TopMost = previous
            form.Activate()

        form.BeginInvoke(Action(_present))

    def hide_window(self):
        if self.window is None or self._closed:
            return
        form = _winforms_form(self.window)
        if form is None:
            self.window.hide()
        elif form.InvokeRequired:
            from System import Action
            form.BeginInvoke(Action(form.Hide))
        else:
            form.Hide()

    def _start_backend(self):
        if self.api is None:
            from maaura.vision.common_screens import COMMON_REDLINE_SPECS
            from maaura.vision.engine import VisionEngine
            from maaura.vision.navigator import Navigator
            from maaura.webui import WebApi
            self.engine = self.engine or VisionEngine()
            nav = Navigator(self.engine, redline_specs=COMMON_REDLINE_SPECS)
            self.api = WebApi(runtime_root=self.root, engine=self.engine, navigator=nav)
        if self.server is None:
            from maaura.webui import WebUIServer
            self.server = WebUIServer(self.api, port=self.port)
        self.server.start()
        if self.api.store.load().enabled:
            self.api.runner.start()

    def run(self) -> int:
        if not self.guard.acquire(on_activate=self.show_window):
            return 0
        try:
            icon = ensure_app_icon(desktop_icon_path(self.root))
            self._start_backend()
            self.tray = self.tray or TrayController(
                icon, scheduler_enabled=lambda: self.api.store.load().enabled,
                on_toggle_scheduler=self.toggle_scheduler, on_show=self.show_window,
                on_exit_immediately=self.request_exit_immediately)
            self.tray.start()
            if self.webview is None:
                ensure_netfx_runtime()
                import webview
                self.webview = webview
            if self._allow_close:
                return 0
            self.window = self.window or self.webview.create_window(
                'MaaUra', self.server.url, width=1320, height=840, min_size=(960, 640))
            self.window.events.closing += self.handle_window_closing
            profile = runtime_paths(self.root).tmp / 'webview2_profile'
            self.webview.start(gui='edgechromium', storage_path=str(profile), private_mode=False)
            return 0
        finally:
            self.shutdown()

    def _release_device(self):
        if self.engine is None:
            return
        info = read_lease_info(runtime_root=self.root)
        if info and info.pid == os.getpid():
            lease = DeviceLease(info.owner, runtime_root=self.root)
            lease.info = info
            lease.release()

    def _stop_backend(self):
        with ExitStack() as cleanup:
            if self.engine is not None:
                cleanup.callback(self.engine.close)
            if self.server is not None:
                cleanup.callback(self.server.stop)
            if self.api is not None:
                self.api.runner.cancel_current()

    def shutdown(self):
        with self._lock:
            closing = self._closed
            self._closed = True
        if closing:
            if not self._finished.wait(timeout=23.0):
                raise TimeoutError('等待桌面清理超时')
            return
        with ExitStack() as cleanup:
            cleanup.callback(self._finished.set)
            cleanup.callback(self.guard.close)
            cleanup.callback(self._finish_backend)
            if self.tray is not None:
                self.tray.stop()

    def _finish_backend(self):
        # HTTP shutdown 与底层引擎释放不保证及时返回，超时不能抢删尚在使用的设备锁。
        errors = []

        def stop():
            try:
                self._stop_backend()
            except Exception as exc:
                errors.append(exc)

        worker = Thread(target=stop, daemon=True)
        worker.start()
        worker.join(timeout=18.0)
        if worker.is_alive():
            raise TimeoutError('桌面后端关闭超时')
        if errors:
            raise errors[0]
        if self.api is None or self.api.runner.current_task_id is None:
            self._release_device()
