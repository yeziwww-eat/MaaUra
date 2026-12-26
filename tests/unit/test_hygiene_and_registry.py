"""L1 卫生门禁与任务注册表基础契约测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from maauma.cli.hygiene import check_workspace
from maauma.tasks.registry import get_plugin, plugin_ids


class HygieneGateTests(unittest.TestCase):
    def test_current_workspace_is_clean(self) -> None:
        violations = check_workspace()
        self.assertEqual(violations, [], msg="\n".join(v.format() for v in violations))

    def test_blocks_cross_plugin_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a_dir = root / "src" / "maauma" / "tasks" / "alpha"
            b_dir = root / "src" / "maauma" / "tasks" / "beta"
            a_dir.mkdir(parents=True)
            b_dir.mkdir(parents=True)
            (a_dir / "runner.py").write_text(
                "from maauma.tasks.beta.helper import foo\n", encoding="utf-8"
            )
            rules = {v.rule for v in check_workspace(root)}
            self.assertIn("CROSS_PLUGIN_IMPORT", rules)

    def test_blocks_core_importing_concrete_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sched = root / "src" / "maauma" / "scheduler"
            sched.mkdir(parents=True)
            (sched / "loop.py").write_text(
                "from maauma.tasks.train.start import run\n", encoding="utf-8"
            )
            rules = {v.rule for v in check_workspace(root)}
            self.assertIn("CORE_IMPORTS_PLUGIN", rules)

    def test_blocks_ast_exec_test_and_root_trash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "_out_check.txt").write_text("trash", encoding="utf-8")
            tests = root / "tests" / "unit"
            tests.mkdir(parents=True)
            (tests / "test_bad.py").write_text(
                "import ast\nt = ast.parse('x=1')\nexec('y=2')\n", encoding="utf-8"
            )
            rules = {v.rule for v in check_workspace(root)}
            self.assertIn("WORKSPACE_TRASH", rules)
            self.assertIn("AST_EXEC_TEST", rules)

    def test_registry_fails_fast_on_unknown_plugin(self) -> None:
        self.assertEqual(plugin_ids(), ('home', 'daily_gifts', 'train', 'arena'))
        with self.assertRaises(KeyError):
            get_plugin("nonexistent")


if __name__ == "__main__":
    unittest.main()
