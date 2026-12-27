import os
from contextlib import ExitStack
from threading import Event, Lock, Thread

from maaura.core.device_lease import DeviceLease, DeviceLeaseError, read_lease_info
from maaura.core.paths import desktop_icon_path, runtime_paths
from maaura.desktop.dialogs import (
    ensure_app_icon, ensure_netfx_runtime, evaluate_close_request, show_exit_confirm_dialog,
)
from maaura.desktop.single_instance import SingleInstanceGuard
from maaura.desktop.tray import TrayController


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
            if self.window is not None:
                self.window.destroy()
        finally:
            self.shutdown()

    def toggle_scheduler(self):
        if self._closed:
            return
        enabled = not self.api.store.load().enabled
        # WebApi.update 已在 control 锁内同步启停 runner，不能重复启停覆盖并发操作。
        self.api.update(None, {'enabled': enabled})

    def show_window(self):
        if self.window is None or self._closed:
            return
        self.window.restore()
        self.window.show()
        previous = self.window.on_top
        self.window.on_top = True
        self.window.on_top = previous

    def hide_window(self):
        self.window.hide()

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
            cleanup.callback(self._finish_backend)
            cleanup.callback(self.guard.close)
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
