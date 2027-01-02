import ctypes
import json
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PIL import Image

from maaura.core.atomic_io import write_json_atomic
from maaura.core.device_lease import DeviceLease
from maaura.core.paths import desktop_icon_path, desktop_lock_path, device_lock_path
from maaura.desktop import run_check
from maaura.desktop.app import DesktopApp
from maaura.desktop.dialogs import EXIT_CONFIRM_TEXT, ensure_app_icon, evaluate_close_request
from maaura.desktop.single_instance import SingleInstanceGuard
from maaura.desktop.tray import TrayController
from maaura.webui import WebApi


def _run_sta(window, ready, tick, shown):
    from System.Windows.Forms import Application, Form, Timer

    form = window.native = Form()
    form.Opacity = 0
    form.ShowInTaskbar = False
    form.Show()
    form.Hide()

    def visible(sender, event):
        if sender.Visible:
            shown.append(monotonic())

    form.VisibleChanged += visible
    form.FormClosed += lambda *_: Application.ExitThread()
    timer = Timer()
    timer.Interval = 20
    timer.Tick += lambda *_: tick.set()
    timer.Start()
    ready.set()
    try:
        Application.Run()
    finally:
        timer.Dispose()
        form.Dispose()


def exercise_winforms():
    from maaura.desktop.dialogs import ensure_netfx_runtime
    ensure_netfx_runtime()
    import clr
    clr.AddReference('System.Windows.Forms')
    from System.Threading import ApartmentState, Thread as StaThread, ThreadStart

    check = unittest.TestCase()
    window = SimpleNamespace(uid='test')
    ready, stop = Event(), Event()
    tick, shown, beats = Event(), [], []
    sta = StaThread(ThreadStart(lambda: _run_sta(window, ready, tick, shown)))
    sta.SetApartmentState(ApartmentState.STA)
    sta.IsBackground = True
    app = DesktopApp(window=window, guard=Mock())

    def heartbeat():
        while not stop.wait(timeout=0.005):
            beats.append(monotonic())

    def wake():
        for _ in range(50):
            app.hide_window()
            app.show_window()
            # WM_TIMER 比投递消息优先级低，逐次交错才能保证两种回调都参与压测。
            tick.clear()
            if not tick.wait(timeout=1):
                return

    pulse = Thread(target=heartbeat, daemon=True)
    worker = Thread(target=wake, daemon=True)
    sta.Start()
    try:
        check.assertTrue(ready.wait(timeout=5))
        start = monotonic()
        pulse.start()
        worker.start()
        worker.join(timeout=12)
        check.assertFalse(worker.is_alive())
    finally:
        # 断言失败也要先退出消息循环，否则 pythonnet 卸载时可能与 STA 互等 GIL。
        try:
            app.request_exit_immediately()
        finally:
            try:
                check.assertTrue(sta.Join(3000))
            finally:
                stop.set()
                if pulse.ident is not None:
                    pulse.join(timeout=1)
    check.assertFalse(pulse.is_alive())
    check.assertEqual(len(shown), 50)
    check.assertLess(shown[-1] - start, 12)
    check.assertTrue(tick.is_set())
    samples = [start, *beats, monotonic()]
    check.assertGreater(len(beats), 1)
    gap = max(b - a for a, b in zip(samples, samples[1:]))
    check.assertLess(gap, 0.5)
    print(f'STA shows={len(shown)} elapsed={shown[-1]-start:.3f}s beats={len(beats)} max_gap={gap:.3f}s')


class DesktopContract(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.api = WebApi(runtime_root=self.root, plugins=[])
        self.addCleanup(self.api.runner.stop)
        self.window, self.server, self.engine, self.tray = Mock(), Mock(), Mock(), Mock()
        self.ask = Mock()
        self.guard = Mock(wraps=SingleInstanceGuard(self.root))
        self.app = DesktopApp(self.root, api=self.api, window=self.window, engine=self.engine,
                              server=self.server, tray=self.tray, guard=self.guard,
                              ask_confirm=self.ask, webview=Mock())
        self.addCleanup(self.app.shutdown)

    def test_single_instance(self):
        path = desktop_lock_path(self.root)
        activate = Mock()
        first = SingleInstanceGuard(self.root)
        self.addCleanup(first.close)
        self.assertTrue(first.acquire(activate))
        info = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(info['pid'], os.getpid())
        self.assertEqual(len(info['token']), 32)
        loopback = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, 'big'))
        with socket.create_connection((loopback, info['port']), timeout=1) as client:
            client.sendall(b'SHOW wrong\n')
            self.assertEqual(client.recv(3), b'')
        activate.assert_not_called()
        second = SingleInstanceGuard(self.root / '.')
        self.addCleanup(second.close)
        self.assertFalse(second.acquire(Mock()))
        second.close()
        self.assertTrue(path.exists())
        activate.assert_called_once_with()
        first.close()
        first.close()
        self.assertFalse(path.exists())
        third = SingleInstanceGuard(self.root)
        self.addCleanup(third.close)
        self.assertTrue(third.acquire(Mock()))
        third.close()
        write_json_atomic(path, dict(info, pid=0xffffffff))
        self.assertTrue(third.acquire(Mock()))
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['pid'], os.getpid())

    def test_close_policy(self):
        self.assertEqual(EXIT_CONFIRM_TEXT, '确认要退出 MaaUra 吗？当前程序会停止，可以在设置选择点击退出时最小化到托盘。')
        with self.assertRaisesRegex(ValueError, 'close_action'):
            evaluate_close_request('unknown', True, self.ask)
        self.ask.assert_not_called()

    def test_tray_close(self):
        self.api.update(None, dict(close_action='tray'))
        self.assertFalse(self.app.handle_window_closing())
        self.window.hide.assert_called_once_with()
        self.ask.assert_not_called()
        self.server.stop.assert_not_called()

    def test_cancel_close(self):
        self.ask.return_value = (False, True)
        self.assertFalse(self.app.handle_window_closing())
        self.ask.assert_called_once_with(EXIT_CONFIRM_TEXT)
        self.assertTrue(self.api.store.load().confirm_on_exit)
        self.server.stop.assert_not_called()
        self.window.hide.assert_not_called()

    def test_confirm_keep(self):
        self.ask.return_value = (True, False)
        self.assertTrue(self.app.handle_window_closing())
        self.assertTrue(self.app.handle_window_closing())
        self.ask.assert_called_once_with(EXIT_CONFIRM_TEXT)
        self.assertTrue(self.api.store.load().confirm_on_exit)
        self.server.stop.assert_called_once_with()

    def test_confirm_disable(self):
        self.ask.return_value = (True, True)
        self.assertTrue(self.app.handle_window_closing())
        self.ask.assert_called_once_with(EXIT_CONFIRM_TEXT)
        self.assertFalse(self.api.store.load().confirm_on_exit)
        self.server.stop.assert_called_once_with()

    def test_exit_without_confirmation(self):
        self.api.update(None, dict(confirm_on_exit=False))
        self.assertTrue(self.app.handle_window_closing())
        self.ask.assert_not_called()
        self.server.stop.assert_called_once_with()

    def test_show_window_never_mutates_on_top_cross_thread(self):
        class Window:
            restore = Mock()
            show = Mock()

            @property
            def on_top(self):
                raise AssertionError('禁止跨线程访问 on_top')

        self.app.window = Window()
        self.app.show_window()
        self.app.window.restore.assert_called_once_with()
        self.app.window.show.assert_called_once_with()

    @unittest.skipUnless(os.name == 'nt', '仅 Windows 支持 WinForms')
    def test_winforms_begin_invoke_no_gil_deadlock(self):
        # GIL 互锁会令同进程的超时断言也无法执行。
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', '-c',
             'from tests.contract.test_desktop_shell import exercise_winforms; exercise_winforms()'],
            timeout=25, capture_output=True, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)
        if '-v' in sys.argv:
            print(result.stdout.strip(), file=sys.stderr)

    def test_menu_and_clicks(self):
        tray = TrayController(desktop_icon_path(self.root),
                              scheduler_enabled=lambda: self.api.store.load().enabled,
                              on_toggle_scheduler=self.app.toggle_scheduler, on_show=self.app.show_window,
                              on_exit_immediately=self.app.request_exit_immediately)
        self.api.update(None, dict(enabled=False))
        self.assertEqual(tray.dispatch_click('right'), [dict(id='toggle_scheduler', label='继续挂机'),
                         dict(id='show_main', label='显示主界面'), dict(id='exit_now', label='退出')])
        tray.dispatch_menu_action('toggle_scheduler')
        self.assertTrue(self.api.runner.is_running)
        self.assertEqual(tray.dispatch_click('right')[0]['label'], '暂停挂机')
        tray.dispatch_menu_action('toggle_scheduler')
        self.assertFalse(self.api.runner.is_running)
        self.assertFalse(self.api.store.load().enabled)
        self.assertIsNone(tray.dispatch_click('left'))
        self.window.show.assert_called_once_with()
        self.window.restore.assert_called_once_with()
        tray.dispatch_menu_action('show_main')
        self.assertEqual(self.window.show.call_count, 2)
        tray.dispatch_menu_action('exit_now')
        self.window.destroy.assert_called_once_with()
        self.server.stop.assert_called_once_with()
        self.ask.assert_not_called()

    def test_taskbar_created_restores_icon(self):
        icon = ensure_app_icon(desktop_icon_path(self.root))
        tray = TrayController(icon, scheduler_enabled=Mock(), on_toggle_scheduler=Mock(),
                              on_show=Mock(), on_exit_immediately=Mock())
        restored = Event()
        adds = []

        def notify(action, pointer):
            if action == 0:
                data = pointer._obj
                adds.append((data.hwnd, data.uid, data.icon, data.message, data.tip))
                if len(adds) == 2:
                    restored.set()
            return True

        user = ctypes.WinDLL('user32', use_last_error=True)
        message = user.RegisterWindowMessageW('TaskbarCreated')
        self.assertNotEqual(message, 0)
        with patch('maaura.desktop.tray._notify', side_effect=notify):
            tray.start()
            try:
                self.assertEqual(len(adds), 1)
                self.assertTrue(user.PostMessageW(ctypes.c_void_p(adds[0][0]), message, 0, 0))
                self.assertTrue(restored.wait(timeout=2))
                self.assertEqual(adds, [adds[0], adds[0]])
            finally:
                tray.stop()

    def test_shutdown_order(self):
        events = Mock()
        events.attach_mock(self.server.stop, 'stop_server')
        events.attach_mock(self.engine.close, 'close_engine')
        events.attach_mock(self.guard.close, 'release_guard')
        self.app.shutdown()
        self.assertEqual(events.mock_calls, [call.stop_server(), call.close_engine(), call.release_guard()])

    def test_shutdown(self):
        self.guard.acquire(self.app.show_window)
        DeviceLease('desktop-test', runtime_root=self.root).acquire()
        self.assertTrue(device_lock_path(self.root).exists())
        self.app.shutdown()
        self.app.shutdown()
        for method in (self.server.stop, self.tray.stop, self.engine.close, self.guard.close):
            method.assert_called_once_with()
        self.assertFalse(desktop_lock_path(self.root).exists())
        self.assertFalse(device_lock_path(self.root).exists())

    def test_run_backend_cleanup_on_window_error(self):
        self.window.events.closing.__iadd__ = Mock()
        self.app.webview.start.side_effect = RuntimeError('WebView2')
        with self.assertRaisesRegex(RuntimeError, 'WebView2'):
            self.app.run()
        self.server.start.assert_called_once_with()
        self.tray.start.assert_called_once_with()
        self.server.stop.assert_called_once_with()
        self.assertFalse(desktop_lock_path(self.root).exists())

    def test_offline_check_and_icon(self):
        with Image.open(ensure_app_icon(desktop_icon_path(self.root))) as image:
            self.assertEqual(image.format, 'ICO')
            self.assertEqual(image.ico.sizes(), {(16, 16), (32, 32), (48, 48)})
        result = run_check()
        self.assertIs(result['ok'], True)
        self.assertIs(result['webview2_ready'], True)
        self.assertEqual(result['pywebview_version'], '6.2.1')
        self.assertTrue(result['pythonnet_version'])
