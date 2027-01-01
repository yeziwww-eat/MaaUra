import os
from argparse import ArgumentParser
from pathlib import Path

from maaura.core.device_lease import is_pid_alive
from maaura.core.paths import webui_pid_path
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.engine import VisionEngine
from maaura.vision.navigator import Navigator
from maaura.webui import WebApi, WebUIServer
from maaura.webui.server import DEFAULT_PORT

PROFILE_HINT = '请用 --user-data-dir 指向运行目录下的独立浏览器 Profile，避免复用个人会话。'

def claim_pid(pid):
    pid.parent.mkdir(parents=True, exist_ok=True)
    try:
        old_pid = int(pid.read_text(encoding='utf-8'))
    except FileNotFoundError:
        pass
    except ValueError:
        pid.unlink(missing_ok=True)
    else:
        if is_pid_alive(old_pid):
            raise SystemExit(f'WebUI 已运行，PID={old_pid}')
        pid.unlink(missing_ok=True)
    with pid.open('x', encoding='utf-8') as stream:
        stream.write(str(os.getpid()))

def main():
    parser = ArgumentParser(epilog=PROFILE_HINT)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--runtime-dir', type=Path)
    args = parser.parse_args()
    pid = webui_pid_path(args.runtime_dir)
    engine = VisionEngine()
    nav = Navigator(engine, redline_specs=COMMON_REDLINE_SPECS)
    api = WebApi(runtime_root=args.runtime_dir, engine=engine, navigator=nav)
    claim_pid(pid)
    try:
        server = WebUIServer(api, args.host, args.port)
        with server.http:
            if api.view.load().enabled:
                api.runner.start()
            print(server.url, PROFILE_HINT, flush=True)
            server.http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        api.runner.stop()
        engine.close()
        pid.unlink(missing_ok=True)

if __name__ == '__main__':
    main()
