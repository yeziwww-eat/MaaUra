"""仅处理官方直装渠道的强制更新；覆盖安装时由 Android 核验签名。"""
import ipaddress
import os
import re
import subprocess
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from maaura.core.paths import runtime_paths
from maaura.core.region import RegionProfile, get_region
from maaura.runtime.recovery import TaskCancelledError
from maaura.vision.common_screens import COMMON_APP_UPDATE
from maaura.vision.maintenance import find_dialog_action_button
from maaura.vision.redline import check_gem_screen, check_spend_guard


class ApkUpdateError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ApkUpdateResult:
    ok: bool
    reason: str
    url: str = ''
    old_version: int | None = None
    new_version: int | None = None


def _profile(region):
    profile = region if isinstance(region, RegionProfile) else get_region(region)
    if not profile.official_apk_hosts:
        raise ValueError(f'{profile.label}尚无官方 APK 白名单，请手动更新')
    return profile


def validate_official_apk_url(url: str, region: RegionProfile | str) -> str:
    profile = _profile(region)
    if not isinstance(url, str) or re.search(r'[\s\x00-\x1f\x7f-\x9f\\]', url):
        raise ValueError('APK 地址含非法字符')
    parts = urlsplit(url)
    host, path = parts.hostname, unquote(parts.path)
    if (parts.scheme != 'https' or not host or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443) or parts.netloc.lower() not in (host, host + ':443')):
        raise ValueError('APK 地址必须为无凭据的 HTTPS 默认端口')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if host not in profile.official_apk_hosts:
            raise ValueError('APK 域名不在官方白名单') from None
    else:
        raise ValueError('APK 地址禁止使用 IP')
    if ('..' in path or re.search(r'[\s\x00-\x1f\x7f\\%]', path) or not parts.path.lower().endswith('.apk')
            or len(path.rsplit('/', 1)[-1]) <= 4):
        raise ValueError('APK 路径非法，期望有效的 .apk 文件名')
    return parts._replace(netloc=host, fragment='').geturl()


def _links(text, region):
    for line in text.splitlines():
        if not re.search(r'\b(?:ACTION_VIEW|android\.intent\.action\.VIEW)\b', line):
            continue
        for url in re.findall(r'(?i)(?<![\w/?&])https://[^\s<>"\']+', line):
            try:
                yield validate_official_apk_url(url.rstrip('}]),;'), region)
            except ValueError:
                continue


def extract_official_apk_url(text: str, region: RegionProfile | str) -> str | None:
    matches = list(_links(text, region))
    return matches[-1] if matches else None


_LOG = ('logcat', '-d', '-s', 'ActivityTaskManager:I', 'ActivityManager:I')
_BROWSERS = {'com.android.chromium', 'com.android.chrome', 'com.android.browser', 'org.chromium.chrome',
             'com.microsoft.emmx', 'org.mozilla.firefox'}


def _adb(exe, addr, timeout, run_cmd, *args):
    return (run_cmd or subprocess.run)([exe, '-s', addr, *args], timeout=timeout, capture_output=True,
                                      encoding='utf-8', errors='replace',
                                      creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def read_package_version_code(adb_executable: str, adb_address: str, package_name: str, *,
                              timeout_s: float = 8.0, run_cmd=None) -> int | None:
    result = _adb(adb_executable, adb_address, timeout_s, run_cmd, 'shell', 'dumpsys', 'package', package_name)
    match = re.search(r'\bversionCode=(\d+)\b', result.stdout)
    return int(match[1]) if not result.returncode and match else None


def capture_official_apk_url(adb_executable: str, adb_address: str, region: RegionProfile | str, *,
                             baseline_count: int = 0, timeout_s: float = 8.0, run_cmd=None) -> str | None:
    start = time.monotonic()
    log = _adb(adb_executable, adb_address, timeout_s, run_cmd, *_LOG)
    matches = list(_links(log.stdout, region))
    if not log.returncode and len(matches) > baseline_count:
        return matches[-1]
    remaining = timeout_s - (time.monotonic() - start)
    if remaining > 0:
        dump = _adb(adb_executable, adb_address, remaining, run_cmd, 'shell', 'dumpsys', 'activity', 'activities')
        if not dump.returncode:
            previous = set(matches[:baseline_count])
            fresh = [link for link in _links(dump.stdout, region) if link not in previous]
            return fresh[-1] if fresh else None


def stop_foreground_browser(adb_executable: str, adb_address: str, *, game_package: str,
                            timeout_s: float = 8.0, run_cmd=None) -> str | None:
    args = adb_executable, adb_address, timeout_s, run_cmd
    window = _adb(*args, 'shell', 'dumpsys', 'window')
    focus = re.search(r'\bmCurrentFocus=[^\n]*?[ \t]([\w.]+)/', window.stdout)
    if not window.returncode and focus and focus[1] in _BROWSERS and focus[1] != game_package:
        if not _adb(*args, 'shell', 'am', 'force-stop', focus[1]).returncode:
            return focus[1]


def install_official_apk(adb_executable: str, adb_address: str, apk_path: Path, *,
                         timeout_s: float = 180.0, run_cmd=None) -> tuple[bool, str]:
    result = _adb(adb_executable, adb_address, timeout_s, run_cmd, 'install', '-r', str(apk_path))
    if not result.returncode and 'Success' in result.stdout:
        return True, '覆盖安装成功'
    return False, '覆盖安装失败：' + (result.stderr or result.stdout).strip()[-300:]


def verify_apk_archive(apk_path: Path, *, expected_size: int | None = None) -> None:
    try:
        size = apk_path.stat().st_size
        if not size or expected_size is not None and size != expected_size:
            raise ApkUpdateError(f'APK 长度异常：收到 {size}，期望 {expected_size}')
        with zipfile.ZipFile(apk_path) as archive:
            if len(set(archive.namelist())) != len(archive.infolist()):
                raise ApkUpdateError('APK 存在重复文件名')
            names = {i.filename for i in archive.infolist() if i.file_size and not i.is_dir()}
            signatures = {n.upper() for n in names if n.startswith('META-INF/')}
            if 'AndroidManifest.xml' not in names:
                raise ApkUpdateError('APK 缺少 AndroidManifest.xml')
            if not all(any(n.endswith(ext) for n in signatures) for ext in ('.SF', ('.RSA', '.DSA', '.EC'))):
                raise ApkUpdateError('APK 缺少 META-INF 签名条目')
            if sum(i.file_size for i in archive.infolist()) > 8 * 1024**3 or archive.testzip():
                raise ApkUpdateError('APK 解压大小异常或 CRC 损坏')
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        if isinstance(exc, ApkUpdateError):
            raise
        raise ApkUpdateError(f'APK 校验失败：{exc}') from exc


def _stream(response, part, max_bytes, check, log):
    if hasattr(response.headers, 'get_all') and len(response.headers.get_all('Content-Length', [])) > 1:
        raise ApkUpdateError('APK Content-Length 重复')
    raw = response.headers.get('Content-Length')
    if raw is not None and (not re.fullmatch(r'[0-9]{1,20}', raw) or not 0 < int(raw) <= max_bytes):
        raise ApkUpdateError('APK Content-Length 非法或超过大小限制')
    length = int(raw) if raw else None
    written, milestone = 0, 1
    with part.open('xb') as output:
        while True:
            if check:
                check()
            block = response.read(256 * 1024)
            if not block:
                break
            written += len(block)
            if written > (length or max_bytes):
                raise ApkUpdateError('APK 超过下载大小限制')
            output.write(block)
            progress = written * 10 // length if length else written // (20 * 1024**2)
            while log and milestone <= progress:
                label = f'{milestone * 10}%' if length else f'{milestone * 20} MiB'
                log(f'官方 APK 下载进度：{label}')
                milestone += 1
    verify_apk_archive(part, expected_size=length)


def download_official_apk(url: str, region: RegionProfile | str, dest_dir: Path, *,
                          chunk_timeout_s: float = 30.0, max_bytes: int = 2 * 1024**3,
                          http_open=None, check_cancelled=None, log_fn=None) -> Path:
    class OfficialRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            target = validate_official_apk_url(newurl, region)
            return super().redirect_request(req, fp, code, msg, headers, target)

    request = Request(validate_official_apk_url(url, region), headers={'User-Agent': 'MaaUra-Updater'})
    opener = http_open or build_opener(OfficialRedirect()).open
    dest_dir.mkdir(parents=True, exist_ok=True)
    part = dest_dir / f'official_{uuid4().hex}.apk.part'
    apk = part.with_suffix('')
    try:
        with opener(request, timeout=chunk_timeout_s) as response:
            if hasattr(response, 'geturl'):
                validate_official_apk_url(response.geturl(), region)
            _stream(response, part, max_bytes, check_cancelled, log_fn)
        os.replace(part, apk)
        return apk
    finally:
        part.unlink(missing_ok=True)


def _capture(engine, frame, profile, adb, run_cmd, check, sleep, now, timeout):
    text = ''.join(i.text for i in engine.fullscreen_ocr_fallback(frame, reason='app_update'))
    for guard in (check_gem_screen, check_spend_guard):
        if (verdict := guard(text)).blocked:
            raise ApkUpdateError(verdict.reason)
    point = find_dialog_action_button(engine, frame, ('前往商店',))
    if not point:
        raise ApkUpdateError('未能精确定位「前往商店」，请手动更新')
    log = _adb(*adb, 8.0, run_cmd, *_LOG)
    if log.returncode:
        raise ApkUpdateError('无法读取更新前的系统日志')
    baseline = len(list(_links(log.stdout, profile)))
    check()
    engine.tap(*point, asserted_screen=COMMON_APP_UPDATE, allow_danger_band=False)
    deadline = now() + timeout
    while (remaining := deadline - now()) > 0:
        check()
        url = capture_official_apk_url(*adb, profile, baseline_count=baseline, timeout_s=min(8, remaining), run_cmd=run_cmd)
        if url:
            stop_foreground_browser(*adb, game_package=profile.package_name, run_cmd=run_cmd)
            return url
        for _ in range(4):
            check()
            sleep(max(0, min(.25, deadline - now())))
    raise ApkUpdateError('未捕获到官方直链 APK 地址（可能非官方直装渠道），请手动更新客户端')


def perform_official_apk_update(engine, dialog_frame, *, region=None, runtime_root=None, adb_info=None,
                                check_cancelled=None, log_fn=None, sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                                capture_timeout_s=15.0, http_open=None, run_cmd=None) -> ApkUpdateResult:
    url, old, new = '', None, None
    check = check_cancelled or (lambda: None)
    try:
        profile = _profile(engine.region if region is None else region)
        adb = engine.adb_connection_info() if adb_info is None else adb_info
        if not adb or not all(adb):
            raise ApkUpdateError('无可用 ADB 连接，请手动更新')
        package = profile.package_name
        check()
        old = read_package_version_code(*adb, package, run_cmd=run_cmd)
        if old is None:
            raise ApkUpdateError('无法读取当前游戏 versionCode，请手动更新')
        url = _capture(engine, dialog_frame, profile, adb, run_cmd, check, sleep_fn, monotonic_fn, capture_timeout_s)
        check()
        apk = download_official_apk(url, profile, runtime_paths(runtime_root).tmp / 'apk_update',
                                    http_open=http_open, check_cancelled=check, log_fn=log_fn)
        try:
            check()
            engine.stop_app(package)
            ok, reason = install_official_apk(*adb, apk, run_cmd=run_cmd)
            if not ok:
                raise ApkUpdateError(reason)
            new = read_package_version_code(*adb, package, run_cmd=run_cmd)
            if new is None or new <= old:
                raise ApkUpdateError(f'安装后 versionCode 未增长（{old} -> {new}），请手动检查')
            engine.start_app(package)
            for _ in range(8):
                check()
                sleep_fn(.25)
            return ApkUpdateResult(True, f'官方客户端已自动更新（{old} -> {new}）', url, old, new)
        finally:
            apk.unlink(missing_ok=True)
    except TaskCancelledError:
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ApkUpdateError) else f'官方更新失败：{exc}'
        return ApkUpdateResult(False, reason, url, old, new)
