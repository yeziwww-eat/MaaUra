import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal

EXIT_CONFIRM_TEXT = '确认要退出 MaaUra 吗？当前程序会停止，可以在设置选择点击退出时最小化到托盘。'
_runtime_lock = Lock()


def ensure_netfx_runtime() -> None:
    with _runtime_lock:
        # 外接硬盘或下载目录的 DLL 会被 .NET 4.8 以 0x80131515 拒载，必须早于 CLR 初始化。
        os.environ.setdefault('COMPlus_LoadFromRemoteSources', '1')
        import pythonnet
        if pythonnet.get_runtime_info() is None:
            pythonnet.load('netfx')


@dataclass(frozen=True, slots=True)
class CloseDecision:
    action: Literal['tray', 'exit', 'cancel']
    persist_disable_confirm: bool = False


def evaluate_close_request(close_action: str, confirm_on_exit: bool,
                           ask_confirm: Callable[[str], tuple[bool, bool]]) -> CloseDecision:
    if close_action == 'tray':
        return CloseDecision('tray')
    if close_action != 'exit':
        raise ValueError(f'close_action={close_action!r}，期望 exit 或 tray')
    if not confirm_on_exit:
        return CloseDecision('exit')
    confirmed, disable = ask_confirm(EXIT_CONFIRM_TEXT)
    return CloseDecision('exit', bool(disable)) if confirmed else CloseDecision('cancel')


def show_exit_confirm_dialog(message: str = EXIT_CONFIRM_TEXT) -> tuple[bool, bool]:
    ensure_netfx_runtime()
    import clr
    clr.AddReference('System.Drawing')
    clr.AddReference('System.Windows.Forms')
    from System.Drawing import Size
    from System.Windows import Forms as ui

    form = ui.Form()
    try:
        form.Text = '退出确认'
        form.ClientSize = Size(420, 148)
        form.StartPosition = ui.FormStartPosition.CenterScreen
        form.FormBorderStyle = ui.FormBorderStyle.FixedDialog
        form.MinimizeBox = form.MaximizeBox = form.ShowInTaskbar = False
        form.TopMost = True
        label, check = ui.Label(), ui.CheckBox()
        label.Text, check.Text = message, '不再提示'
        label.SetBounds(20, 20, 380, 50)
        check.SetBounds(20, 70, 160, 24)
        form.Controls.Add(label)
        form.Controls.Add(check)
        cancel, confirm = ui.Button(), ui.Button()
        for button, x, text, result in ((cancel, 204, '取消', ui.DialogResult.Cancel),
                                        (confirm, 306, '确认退出', ui.DialogResult.OK)):
            button.Text, button.DialogResult = text, result
            button.SetBounds(x, 102, 94, 32)
            form.Controls.Add(button)
        form.CancelButton = cancel
        return form.ShowDialog() == ui.DialogResult.OK, bool(check.Checked)
    finally:
        form.Dispose()


def ensure_app_icon(path: Path) -> Path:
    from PIL import Image, ImageDraw
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new('RGBA', (192, 192))
    pen = ImageDraw.Draw(image)
    pen.rounded_rectangle((4, 4, 187, 187), radius=45, fill='#50C5A1')
    pen.line([(46, 145), (46, 49), (96, 114), (146, 49), (146, 145)],
             fill='white', width=21, joint='curve')
    image.save(path, format='ICO', sizes=[(s, s) for s in (16, 32, 48)])
    return path
