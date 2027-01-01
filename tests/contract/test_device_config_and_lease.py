import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import DEFAULT, patch

from maaura.core import device_config as cfg
from maaura.core import paths
from maaura.core.device_lease import DeviceLease, DeviceLeaseError, is_pid_alive, read_lease_info

RAW = dict(schema_version=1, adb_executable='adb.exe', instance_index=2, adb_address='localhost:17555')

class DeviceContract(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_config(self):
        path = paths.device_config_path(self.root)
        self.assertRaises(FileNotFoundError, cfg.load_device_config, runtime_root=self.root)
        path.parent.mkdir()
        for bad in (b'{', b'\xff'):
            path.write_bytes(bad)
            self.assertRaisesRegex(ValueError, path.name, cfg.load_device_config, path)
        path.write_text(json.dumps(RAW), encoding='utf-8')
        self.assertEqual(cfg.resolve_adb_address(cfg.load_device_config(runtime_root=self.root)), RAW['adb_address'])
        for field, bad in [('schema_version', True), ('schema_version', 2), ('adb_executable', ' '),
                           ('instance_index', False), ('instance_index', -1), ('mumu_manager_executable', ''),
                           ('adb_address', None), ('adb_address', ':2'), ('adb_address', 'host:65536')]:
            with self.subTest(field=field, bad=bad), self.assertRaisesRegex(ValueError, field):
                cfg.parse_device_config(RAW | {field: bad})

    @patch('subprocess.run')
    def test_manager(self, run):
        config = cfg.parse_device_config(dict(RAW, adb_address=None, mumu_manager_executable='manager.exe'))
        data = dict(adb_host_ip='localhost', adb_port=17555)
        for payload in [data, {'2': data}]:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(payload))
            self.assertEqual(cfg.resolve_adb_address(config), RAW['adb_address'])
        run.assert_called_with(['manager.exe', 'info', '-v', '2'], capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=10.0, check=False,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        for code, text in [(1, json.dumps(data)), (0, '?'), (0, '{"adb_host_ip":"host"}'),
                           (0, '{"adb_port":1}'), (0, json.dumps(dict(data, adb_port=65536)))]:
            run.return_value = subprocess.CompletedProcess([], code, text)
            self.assertRaises(RuntimeError, cfg.resolve_adb_address, config)

    def test_pid(self):
        self.assertTrue(is_pid_alive(os.getpid()))
        self.assertEqual(list(map(is_pid_alive, (0, -1, True))), [False] * 3)

    def test_lease(self):
        first = DeviceLease('first', runtime_root=self.root, task_id='task')
        with first as info:
            self.assertEqual(read_lease_info(runtime_root=self.root), info)
            self.assertRaises(DeviceLeaseError, first.acquire)
            with self.assertRaisesRegex(DeviceLeaseError, 'first'):
                DeviceLease('other', runtime_root=self.root, pid_alive_fn=lambda pid: True).acquire()
            second = DeviceLease('second', runtime_root=self.root, pid_alive_fn=lambda pid: False)
            new = second.acquire()
        self.assertEqual(read_lease_info(runtime_root=self.root), new)
        second.release()
        second.release()
        self.assertIsNone(read_lease_info(runtime_root=self.root))

    def test_release_retries_and_retains_identity_on_failure(self):
        lease = DeviceLease('owner', runtime_root=self.root)
        info = lease.acquire()
        with patch.object(Path, 'unlink', side_effect=PermissionError) as blocked:
            with self.assertRaises(PermissionError):
                lease.release()
            self.assertEqual(blocked.call_count, 5)
        self.assertIs(lease.info, info)
        self.assertEqual(read_lease_info(lease.path), info)
        with patch.object(Path, 'unlink', wraps=lease.path.unlink, side_effect=[PermissionError(), DEFAULT]) as retry:
            lease.release()
            self.assertEqual(retry.call_count, 2)
        self.assertFalse(lease.path.exists())
        self.assertIsNone(lease.info)

    @unittest.skipUnless(os.name == 'nt', 'Windows 进程创建时间')
    def test_reused_pid_reclaims_stale_lock(self):
        path = self.root / 'lock'
        old = dict(owner='old', pid=os.getpid(), acquired_at='2000-01-01T00:00:00+00:00')
        path.write_text(json.dumps(old), encoding='utf-8')
        with DeviceLease('new', lock_path=path) as info:
            self.assertEqual(read_lease_info(path), info)
            with self.assertRaises(DeviceLeaseError):
                DeviceLease('other', lock_path=path).acquire()

    def test_corrupt(self):
        path = self.root / 'lock'
        lease = DeviceLease('repair', lock_path=path)
        with self.assertRaisesRegex(RuntimeError, '业务异常'), lease:
            path.write_bytes(b'{')
            raise RuntimeError('业务异常')
        self.assertEqual(path.read_bytes(), b'{')
        self.assertRaises(ValueError, read_lease_info, path)
        with lease as info:
            self.assertEqual(read_lease_info(path), info)
        self.assertFalse(path.exists())
