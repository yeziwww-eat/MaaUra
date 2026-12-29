"""L1 卫生门禁与任务注册表基础契约测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from maaura.cli.hygiene import check_workspace
from maaura.tasks._base import RiskLevel, TaskCategory, get_plugin_category
from maaura.tasks.registry import get_plugin, plugin_ids


class HygieneGateTests(unittest.TestCase):
    def test_current_workspace_is_clean(self) -> None:
        violations = check_workspace()
        self.assertEqual(violations, [], msg="\n".join(v.format() for v in violations))

    def test_blocks_cross_plugin_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a_dir = root / "src" / "maaura" / "tasks" / "alpha"
            b_dir = root / "src" / "maaura" / "tasks" / "beta"
            a_dir.mkdir(parents=True)
            b_dir.mkdir(parents=True)
            (a_dir / "runner.py").write_text(
                "from maaura.tasks.beta.helper import foo\n", encoding="utf-8"
            )
            rules = {v.rule for v in check_workspace(root)}
            self.assertIn("CROSS_PLUGIN_IMPORT", rules)

    def test_blocks_core_importing_concrete_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sched = root / "src" / "maaura" / "scheduler"
            sched.mkdir(parents=True)
            (sched / "loop.py").write_text(
                "from maaura.tasks.train.start import run\n", encoding="utf-8"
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

    def test_registry_order_and_safe_defaults(self) -> None:
        self.assertEqual(plugin_ids(), (
            'home', 'daily_gifts', 'train', 'arena', 'daily_race',
            'legend_race', 'monthly_shop', 'nationwide_tour', 'story',
        ))
        for task_id in plugin_ids():
            with self.subTest(task_id=task_id):
                plugin = get_plugin(task_id)
                verified = task_id in ('home', 'daily_gifts', 'train', 'arena', 'monthly_shop', 'nationwide_tour', 'daily_race', 'story')
                self.assertIs(plugin.verified, verified)
                settings = plugin.default_settings()
                self.assertIs(settings['enabled'], False)
                if task_id not in ('home', 'daily_gifts'):
                    self.assertIs(settings['dry_run'], not verified)
                    legacy = settings | {'dry_run': True}
                    self.assertEqual(plugin.validate_settings(legacy), legacy)

    def test_categories_and_advanced_fields(self):
        categories = {
            'home': 'base', 'daily_gifts': 'base', 'train': 'idle', 'arena': 'idle',
            'nationwide_tour': 'idle', 'story': 'idle', 'daily_race': 'daily',
            'legend_race': 'daily', 'monthly_shop': 'monthly',
        }
        extra = {
            'home': {'max_steps', 'auto_launch', 'auto_restart_on_stuck', 'sync_resources'},
            'train': {'confirm_grace_s'}, 'legend_race': {'failed_skip', 'sequence_cursor'},
            'nationwide_tour': {'venue_seq_index'},
        }
        for task_id in plugin_ids():
            with self.subTest(task_id=task_id):
                plugin = get_plugin(task_id)
                self.assertIs(plugin.category, TaskCategory(categories[task_id]))
                self.assertIs(get_plugin_category(plugin), plugin.category)
                fields = plugin.settings_schema()
                expected = extra.get(task_id, set()) | ({'dry_run'} & plugin.default_settings().keys())
                self.assertEqual({f['key'] for f in fields if f.get('advanced') is True}, expected)
                if task_id == 'home':
                    self.assertEqual({f['key'] for f in fields} - expected, {'enabled', 'auto_official_apk_update'})

    def test_category_fallback_and_explicit_value(self):
        for risk in RiskLevel:
            expected = TaskCategory.BASE if risk == RiskLevel.READ_ONLY else TaskCategory.IDLE
            self.assertIs(get_plugin_category(SimpleNamespace(risk_level=risk)), expected)
        self.assertIs(get_plugin_category(SimpleNamespace(category='daily')), TaskCategory.DAILY)
        with self.assertRaises(ValueError):
            get_plugin_category(SimpleNamespace(category='unknown'))

    def test_registry_fails_fast_on_unknown_plugin(self) -> None:
        with self.assertRaises(KeyError):
            get_plugin("nonexistent")


if __name__ == "__main__":
    unittest.main()
