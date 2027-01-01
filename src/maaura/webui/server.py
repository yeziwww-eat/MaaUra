import json
import mimetypes
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty
from threading import Event, Thread
from urllib.parse import unquote, urlsplit

from maaura.core.device_lease import DeviceLeaseError
from maaura.webui.sse import encode, format_sse

DEFAULT_PORT = 8765
STATIC = Path(__file__).with_name('static').resolve()

@dataclass(frozen=True)
class BinaryResponse:
    data: bytes
    mime: str
    filename: str | None = None


class _Handler(BaseHTTPRequestHandler):
    timeout = 15

    def respond(self, status, data, mime='application/json', filename=None):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(data)

    def stream(self):
        hub = self.server.api.hub
        client = hub.subscribe()
        try:
            self.respond(200, format_sse('snapshot', self.server.api.state()), 'text/event-stream')
            while not self.server.done.is_set():
                try:
                    message = client.get(timeout=10)
                except Empty:
                    message = format_sse()
                if message is None:
                    break
                self.wfile.write(message)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            hub.unsubscribe(client)

    def do_GET(self):
        try:
            url = urlsplit(self.path)
            path, body = unquote(url.path), None
            if self.command == 'POST':
                if self.headers.get_content_type() != 'application/json':
                    raise ValueError('Content-Type 应为 application/json')
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 65536:
                    raise ValueError(f'Content-Length={length} 应为 1..65536')
                body = json.loads(self.rfile.read(length).decode())
                encode(body)
                if not isinstance(body, dict):
                    raise ValueError('JSON 应为对象')
            elif path == '/api/events' and not url.query:
                return self.stream()
            elif not path.startswith('/api/'):
                rel = 'index.html' if path == '/' else path.removeprefix('/static/').lstrip('/')
                if '..' in Path(rel).parts or Path(rel).anchor:
                    return self.respond(404, encode(dict(error='静态路径非法')))
                file = (STATIC / rel).resolve()
                if file.is_relative_to(STATIC) and file.is_file():
                    return self.respond(200, file.read_bytes(), mimetypes.guess_type(file.name)[0] or 'application/octet-stream')
                return self.respond(404, encode(dict(error='静态文件不存在')))
            status, result = self.server.api.dispatch(self.command, path, url.query, body)
        except PermissionError as exc:
            # 业务拒绝只携带原因；系统文件占用不能误报为用户无权操作。
            status = 403 if exc.errno is None else 503
            result = dict(error=str(exc))
        except (ValueError, DeviceLeaseError) as exc:
            status = 409 if isinstance(exc, DeviceLeaseError) else 400
            result = dict(error=str(exc))
        if isinstance(result, BinaryResponse):
            return self.respond(status, result.data, result.mime, result.filename)
        self.respond(status, encode(result))

    do_POST = do_GET

class WebUIServer:
    def __init__(self, api, host='127.0.0.1', port=DEFAULT_PORT):
        self.http = ThreadingHTTPServer((host, port), _Handler)
        self.http.api, self.http.done = api, Event()
        address, port = self.http.server_address[:2]
        self.url = f'http://{address}:{port}'
        self.thread = Thread(target=self.http.serve_forever, args=(0.05,), daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.http.done.set()
        self.http.api.hub.close()
        if self.thread.is_alive():
            self.http.shutdown()
        self.http.server_close()
        self.http.api.runner.stop()
