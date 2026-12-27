import json
from argparse import ArgumentParser

from maaura.desktop import run_check
from maaura.desktop.app import DesktopApp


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
    return DesktopApp(args.runtime_dir, args.port).run()


if __name__ == '__main__':
    raise SystemExit(main())
