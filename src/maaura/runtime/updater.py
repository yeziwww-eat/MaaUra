"""离线可验的代码更新；安装期间调用方须独占安装目录。"""
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

from maaura.core.paths import runtime_paths

DEFAULT_GITHUB_REPO = 'yeziwww-eat/MaaUra'
DEFAULT_UPDATE_TIMEOUT_S = 8.0
_FILES = {'README.md', 'LICENSE', 'THIRD_PARTY.md', 'requirements.txt', 'pyproject.toml', 'MaaUra.exe'}
_DIRS = {'src', 'docs', 'scripts', 'assets'}
_BLOCKED = ('.png', '.jpg', '.jpeg', '.onnx', '.sqlite', '.sqlite3', '.lock', '.pid', '.local.json')
_HEX = r'[0-9a-fA-F]{64}'


class UpdateError(RuntimeError):
    """更新失败。"""


class UpdateIntegrityError(UpdateError):
    """更新包摘要无效。"""


class UpdateSecurityError(UpdateError):
    """安装目标越界。"""


@dataclass(frozen=True)
class UpdateCheckResult:
    ok: bool
    current_version: str
    latest_version: str = ''
    has_update: bool = False
    download_url: str = ''
    sha256: str = ''
    release_url: str = ''
    notes: str = ''
    error: str = ''


@dataclass(frozen=True)
class UpdateApplyResult:
    applied_files: tuple[str, ...]
    backup_dir: Path
    skipped_root_prefix: str = ''


def parse_version(raw: str) -> tuple[tuple[int, ...], int, str]:
    match = re.fullmatch(r'[vV]?(\d+\.\d+\.\d+)(?:-([\w-]+(?:\.[\w-]+)*))?', raw, re.ASCII) if isinstance(raw, str) else None
    if not match:
        raise ValueError(f'version={raw!r}，期望 vX.Y.Z[-预发布标识]')
    suffix = match[2] or ''
    return tuple(map(int, match[1].split('.'))), int(not suffix), suffix


def _prerelease_key(suffix: str) -> tuple[tuple[int, int, str], ...]:
    """SemVer 预发布优先级：数字标识符按数值比较且低于字母标识符，缺段更低。"""
    return tuple((0, int(part), '') if part.isdigit() else (1, 0, part)
                 for part in suffix.split('.'))


def is_newer_version(current: str, latest: str) -> bool:
    current, latest = parse_version(current), parse_version(latest)
    if current[:2] != latest[:2]:
        return latest[:2] > current[:2]
    # 预发布标识须按 '.' 逐段比较：整串字典序会把 alpha.10 误判小于 alpha.9。
    return _prerelease_key(latest[2]) > _prerelease_key(current[2])


def _fetch(url, timeout):
    if not url.startswith('https://'):
        raise ValueError(f'更新地址必须使用 HTTPS: {url!r}')
    with urlopen(Request(url, headers={'User-Agent': 'MaaUra-Updater'}), timeout=timeout) as response:
        if response.status != 200:
            raise UpdateError(f'HTTP {response.status}')
        return response.read(2 ** 20).decode('utf-8')


def check_for_update(current_version: str, *, repo: str = DEFAULT_GITHUB_REPO,
                     timeout_s: float = DEFAULT_UPDATE_TIMEOUT_S, http_get=None) -> UpdateCheckResult:
    """注入的 http_get(url, timeout) 返回文本或字节，非成功状态须抛错。"""
    get = http_get or _fetch
    try:
        if not 0 < timeout_s < float('inf'):
            raise ValueError(f'timeout_s={timeout_s!r}，期望有限正数')
        release = json.loads(get(f'https://api.github.com/repos/{repo}/releases/latest', timeout_s))
        latest = release['tag_name']
        newer = is_newer_version(current_version, latest)
        notes = release.get('body') or ''
        assets = {a['name']: a['browser_download_url'] for a in release.get('assets', [])}
        packages = [name for name in assets if name.lower().endswith('.zip')]
        name = min(packages, key=lambda n: 'portable' not in n.lower(), default='')
        checksum = assets.get(name + '.sha256') or assets.get(name[:-4] + '.sha256')
        text = get(checksum, timeout_s) if checksum else notes
        if isinstance(text, bytes):
            text = text.decode('utf-8')
        hashes = re.findall(rf'\b{_HEX}\b', text)
        digest = hashes[0].lower() if len(hashes) == 1 else ''
        return UpdateCheckResult(True, current_version, latest, newer, assets.get(name, ''), digest,
                                 release.get('html_url', ''), notes)
    except (OSError, HTTPException, UpdateError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        return UpdateCheckResult(False, current_version, error=str(exc))


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected_sha256: str) -> str:
    if not isinstance(expected_sha256, str) or not re.fullmatch(_HEX, expected_sha256):
        raise UpdateIntegrityError('expected_sha256 必须为 64 位十六进制')
    actual = compute_sha256(path)
    if not hmac.compare_digest(actual, expected_sha256.lower()):
        raise UpdateIntegrityError(f'SHA-256 不匹配: {actual}')
    return actual


def _parts(info):
    name = info.orig_filename
    parts = name.removesuffix('/').split('/')
    if name != info.filename or stat.S_ISLNK(info.external_attr >> 16):
        raise UpdateSecurityError(name)
    for part in parts:
        if (not part or part.endswith((' ', '.')) or re.search(r'[\\:<>"|?*\x00-\x1f~]', part)
                or part.lower() in {'.runtime', 'py_libs', '.git'} or part.lower().endswith(_BLOCKED)
                or re.fullmatch(r'(?i:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])', part.split('.')[0].rstrip())):
            raise UpdateSecurityError(name)
    if re.search(r'(^|/)assets/(templates|resource/(image|model))(/|$)', name.lower()):
        raise UpdateSecurityError(name)
    return parts


def plan_archive_entries(zf: zipfile.ZipFile, install_root: Path) -> tuple[str, list[tuple[zipfile.ZipInfo, str, Path]]]:
    root = install_root.resolve()
    entries = [(info, _parts(info)) for info in zf.infolist()]
    tops = {parts[0] if len(parts) > 1 else '' for info, parts in entries if not info.is_dir()}
    if not tops:
        raise UpdateSecurityError('更新包无文件')
    top = next(iter(tops)) if len(tops) == 1 else ''
    prefix = top + '/' if top and top.lower() not in {s.lower() for s in _DIRS | _FILES} else ''
    plan, files, dirs = [], set(), set()
    for info, parts in entries:
        if prefix:
            if not info.filename.startswith(prefix):
                raise UpdateSecurityError(info.filename)
            parts = parts[1:]
            if not parts:
                continue
        rel = '/'.join(parts)
        directory = info.is_dir()
        allowed = parts[0] in _DIRS and (directory or len(parts) > 1)
        if parts[0] == 'assets':
            allowed = (directory and rel in {'assets', 'assets/examples'}) or rel.startswith('assets/examples/')
        if not allowed and (directory or rel not in _FILES):
            raise UpdateSecurityError(rel)
        target = root.joinpath(*parts)
        resolved = target.resolve()
        if resolved != target or not resolved.is_relative_to(root) or target.is_symlink():
            raise UpdateSecurityError(rel)
        key = rel.casefold()
        parents = {'/'.join(parts[:i]).casefold() for i in range(1, len(parts))}
        if files.intersection(parents | {key}) or (not directory and key in dirs):
            raise UpdateSecurityError(rel)
        dirs.update(parents)
        if directory:
            dirs.add(key)
        else:
            files.add(key)
            plan.append((info, rel, target))
    return prefix, plan


def _atomic_write(target, data):
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.tmp', delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)


def apply_update_zip(zip_path: Path, expected_sha256: str, install_root: Path, *,
                     backup_dir: Path | None = None, file_writer=None) -> UpdateApplyResult:
    digest = verify_sha256(zip_path, expected_sha256)
    root = install_root.resolve()
    snapshot = zip_path.read_bytes()
    if not hmac.compare_digest(hashlib.sha256(snapshot).hexdigest(), digest):
        raise UpdateIntegrityError('校验后更新包已改变')
    with zipfile.ZipFile(io.BytesIO(snapshot)) as archive:
        prefix, plan = plan_archive_entries(archive, root)
        tmp = runtime_paths(root / '.runtime').tmp
        backup = (backup_dir or tmp / f'update_backup_{time.time_ns()}').absolute()
        if backup != backup.resolve() or backup == root:
            raise UpdateSecurityError(str(backup))
        if backup.is_relative_to(root):
            relative = backup.relative_to(root)
            if relative.parts[0].lower() in {'.runtime', 'assets', 'py_libs', '.git'} and not backup.is_relative_to(tmp):
                raise UpdateSecurityError(str(backup))
            if any(target.is_relative_to(backup) or backup.is_relative_to(target) for _, _, target in plan):
                raise UpdateSecurityError(str(backup))
        backup.mkdir(parents=True, exist_ok=False)
        originals = {}
        for _, rel, target in plan:
            if target.exists():
                saved = backup / rel
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, saved)
                originals[target] = saved
        attempted = []
        try:
            for info, _, target in plan:
                data = archive.read(info)
                target.parent.mkdir(parents=True, exist_ok=True)
                if file_writer is None:
                    _atomic_write(target, data)
                    attempted.append(target)
                else:
                    attempted.append(target)
                    file_writer(target, data)
        except BaseException as failure:
            for target in reversed(attempted):
                try:
                    if target in originals:
                        saved = originals[target]
                        _atomic_write(target, saved.read_bytes())
                        shutil.copystat(saved, target)
                    else:
                        target.unlink(missing_ok=True)
                except OSError as recovery:
                    failure.add_note(f'回滚失败 {target}: {recovery}，备份位于 {backup}')
            raise
    return UpdateApplyResult(tuple(rel for _, rel, _ in plan), backup, prefix)
