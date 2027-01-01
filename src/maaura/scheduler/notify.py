import base64
import ctypes as c
import hmac
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from threading import Event, RLock, Thread
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.paths import runtime_paths

_EVENTS = ('redline', 'degraded', 'app_update', 'maintenance', 'race_degrade', 'key_finished')
_TYPES = ('generic', 'feishu', 'dingtalk', 'wecom')


def notify_config_path(runtime_root=None):
    return runtime_paths(runtime_root).config / 'notify.local.json'


def mask_secret_url(url: str) -> str:
    if not url:
        return ''
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
                or '#' in url or '\\' in url or any(ch.isspace() or ord(ch) < 32 for ch in url)):
            raise ValueError
        _ = parts.port
    except ValueError:
        raise ValueError('webhook_url 应为空或有效 HTTP(S) 地址，不允许用户信息或片段') from None
    suffix = url[-4:] if len(parts.path + parts.query) > 5 else ''
    return f'{parts.scheme}://{parts.hostname}/…{suffix}'


@dataclass
class NotifyConfig:
    schema_version: int = 1
    desktop_enabled: bool = True
    webhook_enabled: bool = False
    webhook_type: str = 'generic'
    webhook_url: str = field(default='', repr=False)
    webhook_secret: str = field(default='', repr=False)
    events: dict[str, bool] = field(default_factory=lambda: dict.fromkeys(_EVENTS, True))

    def to_redacted_dict(self) -> dict:
        return dict(desktop_enabled=self.desktop_enabled, webhook_enabled=self.webhook_enabled,
                    webhook_type=self.webhook_type, has_webhook_url=bool(self.webhook_url),
                    webhook_url_masked=mask_secret_url(self.webhook_url),
                    has_webhook_secret = bool(self.webhook_secret), events=self.events.copy())


def _validated(data, base=None):
    values = asdict(base or NotifyConfig())
    if not isinstance(data, dict) or data.keys() - values.keys():
        raise ValueError('通知配置应为对象且不能包含未知字段')
    for key, value in data.items():
        if base and value is None and key in ('webhook_url', 'webhook_secret'):
            continue
        if type(value) is not type(values[key]):
            raise ValueError(f'{key} 应为 {type(values[key]).__name__}')
        if key == 'events':
            if any(k not in _EVENTS or type(v) is not bool for k, v in value.items()):
                raise ValueError(f'events 仅允许 {_EVENTS} 的布尔开关')
            values[key].update(value)
        else:
            values[key] = value
    cfg = NotifyConfig(**values)
    if cfg.schema_version != 1 or cfg.webhook_type not in _TYPES:
        raise ValueError(f'schema_version 应为 1，webhook_type 应为 {_TYPES}')
    mask_secret_url(cfg.webhook_url)
    return cfg


class NotifyConfigStore:
    def __init__(self, runtime_root=None):
        self.path, self.lock = notify_config_path(runtime_root), RLock()

    def load(self):
        with self.lock:
            try:
                data, _ = read_json_with_backup(self.path)
            except FileNotFoundError:
                return NotifyConfig()
            return _validated(data)

    def save(self, cfg):
        with self.lock:
            write_json_atomic(self.path, asdict(_validated(asdict(cfg))), keep_backup=False)

    def update(self, patch):
        with self.lock:
            cfg = _validated(patch, self.load())
            self.save(cfg)
            return cfg


def build_webhook_payload(webhook_type, title, body, *, event_category, level, secret='', timestamp=None):
    ts = int(time.time() if timestamp is None else timestamp)
    text = f'[{title}] {body}'
    if webhook_type == 'generic':
        return '', dict(app='MaaUra', category=event_category, level=level, title=title, message=body, ts=ts)
    if webhook_type not in _TYPES:
        raise ValueError(f'webhook_type 应为 {_TYPES}')
    if webhook_type == 'feishu':
        data = dict(msg_type='text', content=dict(text=text))
        if secret:
            digest = hmac.digest(f'{ts}\n{secret}'.encode(), b'', 'sha256')
            data.update(timestamp=str(ts), sign=base64.b64encode(digest).decode())
        return '', data
    query = ''
    if webhook_type == 'dingtalk' and secret:
        ms = ts * 1000
        digest = hmac.digest(secret.encode(), f'{ms}\n{secret}'.encode(), 'sha256')
        query = urlencode(dict(timestamp=ms, sign=base64.b64encode(digest)))
    return query, dict(msgtype='text', text=dict(content=text))


def classify_notification(kind: str, payload: dict):
    message = payload.get('message') or payload.get('reason') or payload.get('maintenance_reason') or kind
    task = payload.get('task_id')
    body = f'{task}：{message}' if task else message
    if kind == 'finished':
        kind = payload['status']
        if kind in ('success', 'waiting'):
            return 'key_finished', 'info', '任务完成' if kind == 'success' else '任务等待中', body
        if kind == 'maintenance':
            return None
    if kind == 'blocked_redline' or (kind == 'error' and message.startswith('触发红线保护')):
        return 'redline', 'error', '安全红线拦停', body
    if kind in ('needs_review', 'failed', 'degraded') or (kind == 'error' and ' 已暂停：' in message):
        return 'degraded', 'error', '任务已暂停，请检查', body
    if kind == 'error' and '应用商店更新客户端' in message:
        kind = 'app_update_required'
    if kind == 'app_update_required':
        return 'app_update', 'error', '客户端必须更新', body
    if kind == 'maintenance' and payload.get('maintenance_attempts', 1) == 1:
        return 'maintenance', 'warning', '官服维护中', body
    if kind == 'maintenance_cleared':
        return 'maintenance', 'info', '官服恢复', '维护结束，恢复调度'
    if kind in ('warning', 'error'):
        return 'race_degrade', kind, '任务告警', body
    return None


def _desktop(title, body):
    # 独立隐藏窗口持有气泡，避免修改常驻托盘的图标和消息回调。
    class Icon(c.Structure):
        _fields_ = [('size', c.c_uint), ('window', c.c_void_p), ('id', c.c_uint), ('flags', c.c_uint),
                    ('msg', c.c_uint), ('icon', c.c_void_p), ('tip', c.c_wchar * 128), ('state', c.c_uint),
                    ('mask', c.c_uint), ('info', c.c_wchar * 256), ('timeout', c.c_uint),
                    ('title', c.c_wchar * 64), ('level', c.c_uint)]
    user, shell = c.WinDLL('user32'), c.WinDLL('shell32').Shell_NotifyIconW
    user.CreateWindowExW.restype = user.LoadIconW.restype = c.c_void_p
    ready, sent = Event(), Event()
    def show():
        data = Icon(c.sizeof(Icon), user.CreateWindowExW(0, 'STATIC', '', 0, 0, 0, 0, 0, 0, 0, 0, 0), 1, 2 | 16)
        try:
            data.icon = user.LoadIconW(None, 32512)
            data.title, data.info, data.level = title[:63], body[:255], 1
            if data.window and shell(0, c.byref(data)):
                sent.set()
                ready.set()
                Event().wait(timeout=10)
                shell(2, c.byref(data))
        finally:
            ready.set()
            if data.window:
                user.DestroyWindow(c.c_void_p(data.window))
    Thread(target=show, daemon=True).start()
    if not ready.wait(timeout=2) or not sent.is_set():
        raise OSError('桌面通知不可用')


def _post(url, data, timeout):
    request = Request(url, json.dumps(data).encode(), {'Content-Type': 'application/json'})
    # webhook_url 在配置写入层（_validated）已校验 http/https 且禁止用户信息/空白/反斜杠。
    with urlopen(request, timeout=timeout) as response:  # nosec B310
        if not 200 <= response.status < 300:
            raise OSError('Webhook 请求失败')
        if 'app' not in data:
            # 机器人鉴权失败通常仍返回 HTTP 200，不能只看传输状态。
            reply = json.loads(response.read(65536))
            codes = [reply[k] for k in ('code', 'errcode', 'StatusCode') if k in reply]
            if not codes or any(code != 0 for code in codes):
                raise OSError('机器人拒收')


class NotificationDispatcher:
    def __init__(self, store, *, http_post=None, desktop_sender=None, timeout_s=8.0):
        self.store, self.timeout_s = store, timeout_s
        self.post, self.desktop = http_post or _post, desktop_sender or _desktop

    def _send(self, cfg, event, timeout, result):
        category, level, title, body = event
        for name, enabled in [('desktop', cfg.desktop_enabled), ('webhook', cfg.webhook_enabled)]:
            if not enabled:
                continue
            try:
                if name == 'desktop':
                    self.desktop(title, body)
                else:
                    if not cfg.webhook_url:
                        raise ValueError('缺少地址')
                    query, data = build_webhook_payload(cfg.webhook_type, title, body, event_category=category,
                                                        level=level, secret = cfg.webhook_secret)
                    suffix = ('&' if '?' in cfg.webhook_url else '?') + query if query else ''
                    self.post(cfg.webhook_url + suffix, data, timeout)
                result[name] = dict(sent=True, error='')
            except Exception as exc:
                # 非关键通知旁路：网络异常文本可能包含带签名的完整地址。
                logging.warning('%s 通知失败: %s', name, type(exc).__name__)
                result[name] = dict(sent=False, error='发送失败，请检查通道配置')

    def notify(self, kind: str, payload: dict) -> bool:
        event = classify_notification(kind, payload)
        if not event:
            return False
        cfg = self.store.load()
        if not cfg.events[event[0]] or not (cfg.desktop_enabled or cfg.webhook_enabled):
            return False
        Thread(target=self._send, args=(cfg, event, self.timeout_s, {}), daemon=True).start()
        return True

    def send_test(self, *, timeout_s=8.0) -> dict:
        cfg = self.store.load()
        event = ('test', 'info', 'MaaUra', '测试通知')
        result = {k: dict(sent=False, error='发送超时' if v else '') for k, v in
                  [('desktop', cfg.desktop_enabled), ('webhook', cfg.webhook_enabled)]}
        worker = Thread(target=self._send, args=(cfg, event, timeout_s, result), daemon=True)
        worker.start()
        worker.join(timeout=timeout_s)
        snapshot = result.copy()
        ok = any(r['sent'] for r in snapshot.values()) and not any(r['error'] for r in snapshot.values())
        return dict(ok=ok, **snapshot)
