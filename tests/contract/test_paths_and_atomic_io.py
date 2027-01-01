import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from maaura.core import paths
from maaura.core.atomic_io import (
    backup_path_for,
    read_json_with_backup,
    write_json_atomic,
    write_text_atomic,
)


class StorageContract(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "state.json"
        self.backup = backup_path_for(self.path)
        env = patch.dict(os.environ, MAAURA_RUNTIME_DIR=str(self.root / "run"))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MAA_DEVICE_CONFIG", None)

    def test_layout(self):
        run = self.root / "run"
        layout = paths.runtime_paths()
        self.assertEqual(layout.root, run)
        self.assertFalse(run.exists())
        layout.ensure_dirs()
        layout.ensure_dirs()
        for name in ("config", "state", "logs", "locks", "shots", "tmp"):
            self.assertTrue((run / name).is_dir())
        self.assertEqual(paths.device_config_path(), run / "config/device.local.json")
        self.assertEqual(paths.scheduler_config_path(), run / "config/scheduler.json")
        self.assertEqual(paths.ledger_path(), run / "state/resource_ledger.json")
        self.assertEqual(paths.runs_path(), run / "state/runs.json")
        self.assertEqual(paths.device_lock_path(), run / "locks/device-owner.lock")
        self.assertEqual(paths.webui_pid_path(), run / "locks/webui.pid")
        self.assertEqual(paths.templates_dir(self.root), self.root / "assets/templates")
        self.assertEqual(paths.ocr_model_dir(self.root), self.root / "assets/resource/model/ocr")

    def test_precedence(self):
        os.environ["MAA_DEVICE_CONFIG"] = str(self.path)
        self.assertEqual(paths.device_config_path(), self.path)
        self.assertEqual(paths.device_config_path(self.root), self.root / "config/device.local.json")
        self.assertEqual(paths.runtime_paths(str(self.root)).root, self.root)
        del os.environ["MAAURA_RUNTIME_DIR"]
        self.assertEqual(paths.runtime_paths().root, paths.project_root() / ".runtime")

    def test_blank(self):
        for value in ("", "  \t"):
            with self.assertRaisesRegex(ValueError, "runtime_root"):
                paths.runtime_paths(value)
            for key, resolve in (("MAAURA_RUNTIME_DIR", paths.runtime_paths),
                                 ("MAA_DEVICE_CONFIG", paths.device_config_path)):
                with patch.dict(os.environ, {key: value}), self.assertRaises(ValueError) as error:
                    resolve()
                self.assertIn(f"{key}={value!r}", str(error.exception))

    def test_write(self):
        self.assertEqual(self.backup, self.root / "state.json.bak")
        self.assertEqual(write_json_atomic(self.path, ["甲"]), self.path)
        self.assertFalse(self.backup.exists())
        write_json_atomic(self.path, [2])
        self.assertEqual(self.backup.read_bytes(), '[\n  "甲"\n]\n'.encode())
        self.assertEqual(read_json_with_backup(self.path), ([2], False))
        write_text_atomic(self.path, "3", keep_backup=False)
        self.assertEqual(read_json_with_backup(self.backup), (["甲"], False))
        self.assertEqual(self.path.read_bytes(), b"3")
        self.assertCountEqual(self.root.iterdir(), [self.path, self.backup])

    def test_json_write_preserves_last_good_backup(self):
        self.backup.write_bytes(b'[ 42 ]\r\n')
        for broken in (b'{', b'\xff'):
            with self.subTest(broken=broken):
                self.path.write_bytes(broken)
                write_json_atomic(self.path, [3])
                self.assertEqual(self.backup.read_bytes(), b'[ 42 ]\r\n')
                self.assertEqual(read_json_with_backup(self.path), ([3], False))
        self.path.write_bytes(b'\xff')
        write_text_atomic(self.path, 'text')
        self.assertEqual(self.backup.read_bytes(), b'\xff')

    def test_invalid_input(self):
        with self.assertRaises(IsADirectoryError):
            write_text_atomic(self.root, "x")
        with self.assertRaises(TypeError):
            write_text_atomic(self.path, None)
        self.path.write_bytes(b"42")
        with self.assertRaises(TypeError):
            write_json_atomic(self.path, object())
        self.assertEqual(self.path.read_bytes(), b"42")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_backup_sync_failure(self):
        self.path.write_bytes(b"2")
        self.backup.write_bytes(b"1")
        with patch("os.fsync", side_effect=[None, OSError("sync failed")]):
            with self.assertRaisesRegex(OSError, "sync failed"):
                write_json_atomic(self.path, 3)
        self.assertEqual(self.path.read_bytes(), b"2")
        self.assertEqual(self.backup.read_bytes(), b"1")
        self.assertCountEqual(self.root.iterdir(), [self.path, self.backup])

    def test_recovery(self):
        with self.assertRaises(FileNotFoundError):
            read_json_with_backup(self.path)
        self.backup.write_bytes(b"false")
        self.assertEqual(read_json_with_backup(self.path), (False, True))
        for broken in (b"{", b"\xff"):
            self.path.write_bytes(broken)
            self.assertEqual(read_json_with_backup(self.path), (False, True))
            with self.assertRaises(ValueError):
                read_json_with_backup(self.path, fallback_to_backup=False)
        self.backup.write_bytes(b"[")
        with self.assertRaises(ValueError) as error:
            read_json_with_backup(self.path)
        self.assertIn(str(self.path), str(error.exception))
        self.assertIn(str(self.backup), str(error.exception))
