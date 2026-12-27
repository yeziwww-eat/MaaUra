import json
import traceback
from argparse import ArgumentParser

from maaura.core.paths import runtime_paths
from maaura.desktop import run_check
from maaura.desktop.app import DesktopApp


def _report_fatal(exc: BaseException, runtime_dir: str | None) -> None:
    # pythonw.exe 无 stderr 窗口，启动异常若不落盘且不弹窗会导致双击后彻底静默消失。
    log_path = runtime_paths(runtime_dir).logs / 'desktop_crash.log'
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(traceback.format_exc(), encoding='utf-8')
    except OSError:
        pass
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None,
            f'MaaUra 启动失败：{exc}\n\n详细堆栈已写入：\n{log_path}',
            'MaaUra 启动错误',
            0x10,
        )
    except Exception:
        pass


def main() -> int:
    parser = ArgumentParser(description='MaaUra Windows 桌面应用')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--runtime-dir')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error(f'port={args.port}，期望 1..65535')
    if args.check:
        print(json.dumps(run_check()), flush=True)
        return 0
    try:
        return DesktopApp(args.runtime_dir, args.port).run()
    except Exception as exc:
        _report_fatal(exc, args.runtime_dir)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
