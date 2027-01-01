"""校验便携发布包与 runtime/updater.py 热更新契约完全一致；用户也可用同一脚本离线验包。

用法（仓库内）：
    PYTHONPATH=src python scripts/validate_release.py <MaaUra-vX.Y.Z-portable.zip>

按 updater 的真实校验路径依次验证：
1. <zip>.sha256 旁车文件恰含一个 64 位十六进制摘要，且文件名与包名一致；
2. verify_sha256 复算 zip 摘要；
3. plan_archive_entries 拒绝越界/受保护条目（模板、资源图、运行态等）；
4. apply_update_zip 在模拟安装目录完成安装回环，且运行态与版权模板原样保留；
5. check_for_update 用发布资产命名解析出 zip 与摘要（模拟 GitHub release 响应）。

退出码 0 表示通过；其余非零表示对应校验失败。
"""
import json
import re
import sys
import tempfile
import zipfile
from pathlib import Path

from maaura.runtime.updater import (
    apply_update_zip,
    check_for_update,
    plan_archive_entries,
    verify_sha256,
)

_HEX = re.compile(r'[0-9a-fA-F]{64}')
_NAME = re.compile(r'^MaaUra-v(\d+\.\d+\.\d+(?:-[\w-]+(?:\.[\w-]+)*)?)-portable\.zip$')
_PROTECTED = {
    '.runtime/config/scheduler.json': b'{"enabled":false}',
    '.runtime/state/stats.sqlite3': b'\x00\xffdatabase',
    'assets/templates/common/a.png': b'\x89PNG',
}


def fail(message: str) -> int:
    print(f'FAIL: {message}', file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f'用法: python {Path(__file__).name} <MaaUra-vX.Y.Z-portable.zip>', file=sys.stderr)
        return 2
    package = Path(argv[1])
    if not _NAME.fullmatch(package.name):
        return fail(f'包名 {package.name!r} 不符合 MaaUra-vX.Y.Z[-pre]-portable.zip 命名契约')
    if not package.is_file():
        return fail(f'发布包不存在: {package}')

    # 1. 旁车摘要文件：与 check_for_update 相同的"恰好一个哈希"解析规则。
    sidecar = package.with_suffix('.zip.sha256')
    if not sidecar.is_file():
        return fail(f'缺少摘要清单 {sidecar.name}')
    text = sidecar.read_text(encoding='ascii')
    hashes = re.findall(rf'\b{_HEX.pattern}\b', text)
    if len(hashes) != 1:
        return fail(f'{sidecar.name} 应恰含一个 64 位十六进制摘要，实际 {len(hashes)} 个')
    digest = hashes[0].lower()
    token = text.split()
    if len(token) != 2 or token[1] != package.name:
        return fail(f'{sidecar.name} 应为 "<摘要>  <包名>" 且文件名与实际包一致: {token[1:]!r}')

    # 2. 复算 zip 摘要。
    try:
        actual = verify_sha256(package, digest)
    except Exception as exc:
        return fail(f'SHA-256 校验失败: {exc}')
    print(f'OK sha256 {actual} ({package.name})')

    with zipfile.ZipFile(package) as archive:
        try:
            prefix, plan = plan_archive_entries(archive, package.parent)
        except Exception as exc:
            return fail(f'归档条目未通过安全规划: {exc}')
        if not any(rel == 'src/maaura/runtime/updater.py' for _, rel, _ in plan):
            return fail('发布包缺少 src/maaura/runtime/updater.py，无法作为热更新包安装')
    if prefix:
        print(f'OK archive {len(plan)} files (root prefix stripped: {prefix})')

    # 3. 模拟安装回环：受保护运行态与版权模板必须原样保留。
    with tempfile.TemporaryDirectory(prefix='maaura_release_check_') as tmp:
        root = Path(tmp) / 'install'
        overwritten = root / 'src' / 'maaura' / '__init__.py'
        overwritten.parent.mkdir(parents=True, exist_ok=True)
        overwritten.write_bytes(b'old')
        for rel, content in _PROTECTED.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        try:
            result = apply_update_zip(package, digest, root)
        except Exception as exc:
            return fail(f'热更新安装回环失败: {exc}')
        if overwritten.read_bytes() == b'old':
            return fail(f'{overwritten.relative_to(root)} 未被更新包覆盖')
        for rel, content in _PROTECTED.items():
            if (root / rel).read_bytes() != content:
                return fail(f'受保护文件被改动: {rel}')

    # 4. 以发布资产命名模拟 release 响应，验证 check_for_update 能解析出本包与摘要。
    def fake_get(url, timeout):
        if not url.startswith('https://'):
            raise ValueError(url)
        if url.endswith('/releases/latest'):
            release = dict(tag_name=f'v{_NAME.fullmatch(package.name).group(1)}', body='notes', html_url=url,
                           assets=[dict(name=package.name + suffix,
                                        browser_download_url=f'https://example.invalid/{package.name}{suffix}')
                                   for suffix in ('', '.sha256')])
            return json.dumps(release)
        return text

    result = check_for_update('0.0.0', http_get=fake_get)
    if not (result.ok and result.has_update and result.download_url.endswith(package.name)
            and result.sha256 == digest):
        return fail(f'check_for_update 未能按发布资产命名解析: {result}')
    print(f'OK updater resolves {result.download_url} sha256={result.sha256}')
    print(f'PASS: {package.name} 与 runtime/updater.py 热更新契约一致')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
