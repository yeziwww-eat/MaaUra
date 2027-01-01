"""Windows 原生桌面入口；离线自检不初始化业务服务。"""

from importlib.metadata import version
from tempfile import TemporaryDirectory

from maaura.core.paths import desktop_icon_path
from maaura.desktop.dialogs import ensure_app_icon, ensure_netfx_runtime
from maaura.desktop.single_instance import SingleInstanceGuard


def run_check() -> dict:
    ensure_netfx_runtime()
    # 自检即验证这些导入可用，故意不使用；缺任一依赖 run_check 必须失败。
    import clr  # noqa: F401
    import webview  # noqa: F401
    from Microsoft.Web.WebView2.Core import CoreWebView2Environment
    from webview.platforms import edgechromium, winforms  # noqa: F401

    ready = bool(CoreWebView2Environment.GetAvailableBrowserVersionString())
    if not ready:
        raise RuntimeError('未找到 Edge WebView2 运行时')
    with TemporaryDirectory() as root:
        ensure_app_icon(desktop_icon_path(root))
        guard = SingleInstanceGuard(root)
        try:
            if not guard.acquire(on_activate=lambda: None):
                raise RuntimeError('自检目录已有桌面实例')
        finally:
            guard.close()
    return dict(pywebview_version=version('pywebview'), pythonnet_version=version('pythonnet'),
                webview2_ready=ready, ok=True)
