import hashlib
import io
import json
import os
import platform
import re
import zipfile
from importlib import metadata
from pathlib import Path

from maaura import __version__
from maaura.core.atomic_io import read_json_with_backup
from maaura.core.clock import now_local
from maaura.core.paths import (
    project_root,
    runs_path,
    runtime_paths,
    scheduler_config_path,
    task_state_path,
    templates_dir,
)

_PRIVATE = re.compile(r'secret|token|key|webhook_url|password|user(?:_?name)?|authorization|cookie', re.I)
_URL = re.compile(r'https?:(?:\\?/){2}[^\s"<>]*', re.I)
_PROFILE = re.compile(r'([a-z]:[\\/]+users[\\/]+)[^\\/"\r\n]+', re.I)
_DRIVE = re.compile(r'[a-z]:[\\/]+[^"\r\n]*', re.I)
_ASSIGN = re.compile(rf'''(?i)([\w.-]*(?:{_PRIVATE.pattern})[\w.-]*["']?\s*[:=]\s*)'''
                     r'''("(?:\\.|[^"\\])*"|'[^']*'|[^,;\s}]+)''')


def sanitize_text(text: str) -> str:
    text = _URL.sub('<REDACTED_URL>', text)
    text = re.sub(r'(?i)\bBearer\s+[^\s,;"\']+', '<REDACTED>', text)
    text = _ASSIGN.sub(r'\1"<REDACTED>"', text)
    text = _PROFILE.sub(r'\1<USER>', text)
    return _DRIVE.sub(lambda m: m[0] if _PROFILE.match(m[0]) else '<PATH>', text)


def sanitize_obj(obj):
    if isinstance(obj, dict):
        return {sanitize_text(k): '<REDACTED>' if _PRIVATE.search(k) else sanitize_obj(v)
                for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [sanitize_obj(v) for v in obj]
    return sanitize_text(obj) if isinstance(obj, str) else obj


def _head(root):
    git = root / '.git'
    try:
        head = (git / 'HEAD').read_text(encoding='ascii').strip()
        if head.startswith('ref: refs/') and '..' not in head:
            head = (git / head[5:]).read_text(encoding='ascii').strip()
    except (OSError, UnicodeError):
        return None
    return head[:8] if re.fullmatch('[0-9a-f]{40,64}', head) else None


def _versions():
    result = {}
    for package in ('numpy', 'pillow', 'maafw'):
        try:
            result[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            result[package] = None
    return result


def _templates(root):
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve()):
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            files[path.relative_to(root).as_posix()] = dict(size=path.stat().st_size, sha256=digest)
    return files


def _read(path, default):
    try:
        return read_json_with_backup(path)[0]
    except FileNotFoundError:
        return default


def _encode(obj, secret, *, trace=False):
    # 日志里可能复述未标注的加签密钥；最终输出连匿名用户目录的盘符也不保留。
    username = os.environ.get('USERNAME') or os.environ.get('USER')

    def scrub(value):
        if isinstance(value, dict):
            return {scrub(k): scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [scrub(v) for v in value]
        if isinstance(value, str):
            value = _DRIVE.sub('<PATH>', value)
            value = re.sub(r'(?i)/(?:home|users)/[^/\r\n]+', '/<USER>', value)
            if username:
                value = re.sub(rf'(?<!\w){re.escape(username)}(?!\w)', '<USER>', value, flags=re.I)
            if secret and secret in value:
                return '<REDACTED>'
        return value

    safe = scrub(obj)
    text = '\n'.join(safe) if trace else json.dumps(safe, ensure_ascii=False, allow_nan=False, indent=2)
    if _URL.search(text) or _DRIVE.search(text):
        raise ValueError('诊断包脱敏核查失败')
    return text


def build_diagnostics_zip(*, runtime_root=None, templates_root=None, repo_root=None) -> tuple[bytes, str]:
    # 追踪模块复用本模块的文本脱敏器，延迟导入避免初始化环。
    from maaura.runtime.trace_log import TraceLogger

    root = project_root() if repo_root is None else Path(repo_root)
    templates = templates_dir(root) if templates_root is None else Path(templates_root)
    now = now_local()
    notify = _read(runtime_paths(runtime_root).config / 'notify.local.json', {})
    switches = {k: notify[k] for k in ('desktop_enabled', 'webhook_enabled') if type(notify.get(k)) is bool}
    switches['events'] = {sanitize_text(k): v for k, v in notify.get('events', {}).items() if type(v) is bool}
    runs = _read(runs_path(runtime_root), [])[:30]
    entries = {
        'manifest.json': dict(version=__version__, python=platform.python_version(), os=platform.platform(),
                              git_head=_head(root), dependencies=_versions(), timestamp=now.isoformat()),
        'config_sanitized.json': _read(scheduler_config_path(runtime_root), {}),
        'task_state_sanitized.json': _read(task_state_path(runtime_root), {}),
        'recent_trace.txt': TraceLogger(runtime_root=runtime_root).recent_lines(limit=50),
        'notify_sanitized.json': switches,
        'recent_runs.json': [{k: v for k, v in row.items() if k != 'payload'} for row in runs],
        'templates_sha256.json': _templates(templates),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            # key_finished 是事件开关而非密钥，通知仅保留已筛过的布尔值。
            safe = data if data is switches else sanitize_obj(data)
            archive.writestr(name, _encode(safe, notify.get('webhook_secret'), trace=name == 'recent_trace.txt'))
    return buffer.getvalue(), f'maaura-diag-{now:%Y%m%d-%H%M%S}.zip'
