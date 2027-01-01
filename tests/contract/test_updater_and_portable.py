"""便携包与安装器共享同一份离线分发契约。"""
import ctypes
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

from maaura.runtime import (
    UpdateIntegrityError, UpdateSecurityError, apply_update_zip, check_for_update,
    is_newer_version, parse_version, verify_sha256,
)
from maaura.runtime.updater import compute_sha256


class UpdateContract(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'install'
        self.package = self.base / 'update.zip'
        self.protected = {
            '.runtime/config/scheduler.json': b'{"enabled":false}',
            '.runtime/state/stats.sqlite3': b'\x00\xffdatabase',
            'assets/templates/common/a.png': b'\x89PNG',
        }
        for rel, content in {**self.protected, 'src/main.py': b'old'}.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def check_protected(self):
        for rel, content in self.protected.items():
            self.assertEqual((self.root / rel).read_bytes(), content)

    def package_files(self, *names):
        with zipfile.ZipFile(self.package, 'w') as archive:
            for name in names:
                archive.writestr(name, b'new')
        return hashlib.sha256(self.package.read_bytes()).hexdigest()

    def test_versions(self):
        for old, new in [('2.0.0-dev', '2.0.0'), ('2.0.0', '2.0.1'), ('2.0.9', 'v2.1.0'),
                         ('2.1.0-rc1', '2.1.0')]:
            self.assertTrue(is_newer_version(old, new))
            self.assertFalse(is_newer_version(new, old))
        # SemVer：预发布标识按 '.' 逐段比较，数字段按数值而非字典序。
        for old, new in [('2.0.0-alpha.9', '2.0.0-alpha.10'), ('2.0.0-alpha', '2.0.0-alpha.1'),
                         ('2.0.0-alpha.1', '2.0.0-alpha.beta'), ('2.0.0-rc.2', '2.0.0-rc.10'),
                         ('2.0.0-dev', '2.0.0-rc1')]:
            self.assertTrue(is_newer_version(old, new))
            self.assertFalse(is_newer_version(new, old))
        self.assertFalse(is_newer_version('2.0.0-rc.1', '2.0.0-rc.1'))
        for invalid in ('', 'v2.x.1', '2..0', '2.0.0-', 'abc'):
            with self.assertRaises(ValueError):
                parse_version(invalid)

    def test_release(self):
        digest = 'AB' * 32
        url = 'https://example.invalid/app.zip'
        release = {'tag_name': 'v2.0.1', 'body': 'notes', 'html_url': 'https://example.invalid',
                   'assets': [{'name': 'app.zip' + s, 'browser_download_url': url + s} for s in ('', '.sha256')]}
        get = Mock(side_effect=[json.dumps(release), f'{digest}  app.zip\n'.encode()])
        result = check_for_update('2.0.0', http_get=get)
        self.assertTrue(result.ok and result.has_update)
        self.assertEqual((result.download_url, result.sha256), (url, digest.lower()))
        self.assertEqual(get.call_args_list[0].args, ('https://api.github.com/repos/yeziwww-eat/MaaUra/releases/latest', 8.0))
        get.assert_called_with(url + '.sha256', 8.0)
        release['assets'].pop()
        release['body'] = 'SHA-256: ' + digest
        result = check_for_update('2.0.1', http_get=Mock(return_value=json.dumps(release)))
        self.assertTrue(result.ok)
        self.assertFalse(result.has_update)
        self.assertEqual(result.sha256, digest.lower())

    def test_offline(self):
        for response in (OSError('offline'), TimeoutError('timeout'), HTTPError('url', 503, 'down', {}, None), '{', '[]'):
            with self.subTest(response=response):
                result = check_for_update('2.0.0', http_get=Mock(side_effect=[response]))
                self.assertFalse(result.ok)
                self.assertFalse(result.has_update)
                self.assertTrue(result.error)

    def test_integrity(self):
        digest = self.package_files('src/main.py')
        self.assertEqual(verify_sha256(self.package, digest.upper()), digest)
        for bad in ('xyz', '0' * 64):
            with self.assertRaises(UpdateIntegrityError):
                apply_update_zip(self.package, bad, self.root)
        self.assertEqual((self.root / 'src/main.py').read_bytes(), b'old')
        self.assertFalse((self.root / '.runtime/tmp').exists())
        self.check_protected()

    def test_reject_before_writing(self):
        link = zipfile.ZipInfo('src/link')
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for name in ('../evil.txt', 'src/../../evil.txt', 'C:/evil.txt', '/abs', '\\abs', link,
                     *self.protected, 'assets/resource/model/ocr/a.onnx', 'assets/resource/image/a.txt',
                     'py_libs/foo.py', 'config.local.json', 'src/CONFIG.LOCAL.JSON', 'src/.git/a',
                     'src/.runtime/', 'src/picture.JPG', 'src/a:stream', 'src/MAIN.py', 'other.txt'):
            with self.subTest(name=name):
                digest = self.package_files('src/main.py', name)
                with self.assertRaises(UpdateSecurityError):
                    apply_update_zip(self.package, digest, self.root)
                self.assertEqual((self.root / 'src/main.py').read_bytes(), b'old')
                self.assertFalse((self.base / 'evil.txt').exists())
                self.assertFalse((self.root / '.runtime/tmp').exists())
                self.check_protected()

    def test_wrapped_protected_prefix(self):
        for name in ('.runtime/src/main.py', 'py_libs/docs/a.md', 'bundle/src/.runtime/a', '.git/src/main.py'):
            with self.assertRaises(UpdateSecurityError):
                apply_update_zip(self.package, self.package_files(name), self.root)
        self.check_protected()

    def test_install(self):
        prefix = 'MaaUra-v2.0.1/'
        digest = self.package_files(prefix, prefix + 'src/main.py', prefix + 'assets/examples/rules.json')
        result = apply_update_zip(self.package, digest, self.root)
        self.assertEqual(result.skipped_root_prefix, prefix)
        self.assertEqual(result.applied_files, ('src/main.py', 'assets/examples/rules.json'))
        self.assertEqual((result.backup_dir / 'src/main.py').read_bytes(), b'old')
        for name in result.applied_files:
            self.assertEqual((self.root / name).read_bytes(), b'new')
        self.check_protected()

    def test_rollback(self):
        def fail_second(path, data):
            path.write_bytes(data)
            if path.name == 'added.py':
                raise OSError('disk full')

        digest = self.package_files('src/main.py', 'src/added.py')
        with self.assertRaisesRegex(OSError, 'disk full'):
            apply_update_zip(self.package, digest, self.root, file_writer=fail_second)
        self.assertEqual((self.root / 'src/main.py').read_bytes(), b'old')
        self.assertFalse((self.root / 'src/added.py').exists())
        self.check_protected()

    def build(self, shell, script, output):
        result = subprocess.run([shell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                                 '-OutputDir', str(output)], cwd=self.base, timeout=90, encoding='utf-8',
                                errors='replace', capture_output=True, text=True,
                                env={**os.environ, 'PSModulePath': ''},
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            self.fail(f'{shell} exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}')

    def test_windows_powershell_short_path(self):
        fixture = self.base / 'minimal checkout'
        for folder in ('src/__pycache__', 'assets/examples', 'docs/empty', 'scripts'):
            (fixture / folder).mkdir(parents=True)
        for name in ('README.md', 'LICENSE', 'THIRD_PARTY.md', 'requirements.txt', 'src/__pycache__/a.pyc'):
            (fixture / name).touch()
        (fixture / 'pyproject.toml').write_text('version = "1.2.3"', encoding='utf-8-sig')
        script = fixture / 'scripts/build_portable.ps1'
        shutil.copyfile(Path(__file__).resolve().parents[2] / 'scripts/build_portable.ps1', script)
        parent = self.base / 'long parent directory'
        parent.mkdir()
        # 禁用 8.3 的卷会原样返回长路径，仍执行 5.1 空目录与缺省 exe 回归。
        short = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(parent), short, len(short))
        self.assertTrue(0 < length < len(short))
        self.assertTrue(parent.samefile(short.value))
        self.build('powershell', script, Path(short.value) / 'missing/portable dist')
        output = parent / 'missing/portable dist'
        self.assertTrue((output / 'MaaUra-v1.2.3-portable/docs/empty').is_dir())
        package = output / 'MaaUra-v1.2.3-portable.zip'
        digest, filename = package.with_suffix('.zip.sha256').read_text(encoding='ascii').split()
        self.assertEqual(filename, package.name)
        self.assertEqual(verify_sha256(package, digest), digest)
        with zipfile.ZipFile(package) as archive:
            self.assertIn('MaaUra-v1.2.3-portable/scripts/build_portable.ps1', archive.namelist())
            self.assertFalse(any(name.endswith(('.exe', '.pyc')) for name in archive.namelist()))

    def test_portable_roundtrip(self):
        script = Path(__file__).resolve().parents[2] / 'scripts/build_portable.ps1'
        output = self.base / 'portable dist'
        self.build(shutil.which('pwsh') or shutil.which('powershell') or 'powershell', script, output)
        package, = output.glob('MaaUra-v*-portable.zip')
        self.assertTrue(package.with_suffix('').is_dir())
        digest, filename = package.with_suffix('.zip.sha256').read_text(encoding='ascii').split()
        self.assertEqual(filename, package.name)
        self.assertEqual(compute_sha256(package), digest)
        with zipfile.ZipFile(package) as archive:
            for name in archive.namelist():
                self.assertNotRegex(name.lower(), r'(^|/)(\.runtime|py_libs|__pycache__|\.git)(/|$)|\.(py[cod]|png|jpe?g|onnx|local\.json|sqlite3?)$')
        result = apply_update_zip(package, digest, self.root)
        self.assertIn('src/maaura/runtime/updater.py', result.applied_files)
        self.assertEqual((self.root / 'scripts/build_portable.ps1').read_bytes(), script.read_bytes())
        self.check_protected()
