"""L1 卫生门禁与任务注册表基础契约测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from maaura.cli.hygiene import PLUGIN_OCR_BUDGET, check_workspace, count_plugin_ocr_calls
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

    def test_blocks_engine_business_hardcode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = root / 'src/maaura/vision/engine.py'
            engine.parent.mkdir(parents=True)
            for code in (
                'from maaura.vision.popup import continue_career_cancel as cancel',
                'import maaura.vision.continue_career_cancel',
                'def _is_continue_career_false_positive(): pass',
                'def match(key): return key == "common.refill_confirm"',
                *(f'title = {word!r}' for word in (
                    '继续培育', '繼續培育', '再次参赛', '再次參賽', '巡演完成', '殿堂赛马娘', '最後確認',
                )),
            ):
                with self.subTest(code=code):
                    engine.write_text(code, encoding='utf-8')
                    self.assertEqual([v.rule for v in check_workspace(root)], ['ENGINE_BUSINESS_HARDCODE'])
            engine.write_text('# 继续培育\ndef match(key): return templates[key]', encoding='utf-8')
            self.assertEqual(check_workspace(root), [])

    def test_ocr_call_ratchet(self) -> None:
        self.assertEqual(sum(PLUGIN_OCR_BUDGET.values()), 56)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / 'src/maaura/tasks'
            demo = tasks / 'demo/runner.py'
            demo.parent.mkdir(parents=True)
            call = 'ctx.engine.ocr_roi(frame)\n'
            demo.write_text(call * 4, encoding='utf-8')
            violation, = check_workspace(root)
            self.assertEqual((violation.rule, violation.path, violation.line),
                             ('OCR_CALL_RATCHET', 'src/maaura/tasks/demo', 0))
            demo.write_text(call * 3 + 'ref = ctx.engine.ocr_roi_text\n# engine.ocr_roi()', encoding='utf-8')
            self.assertEqual(count_plugin_ocr_calls(root), {'demo': 3})
            self.assertEqual(check_workspace(root), [])

    def test_registered_plugin_ocr_limits(self) -> None:
        limits = {
            'daily_gifts': 0, 'monthly_shop': 1, 'home': 2, 'daily_race': 3,
            'arena': 5, 'legend_race': 25, 'nationwide_tour': 1, 'story': 5, 'train': 14,
        }
        for plugin, limit in limits.items():
            with self.subTest(plugin=plugin), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = f'src/maaura/tasks/{plugin}'
                folder = root / path
                folder.mkdir(parents=True)
                (folder / 'runner.py').write_text('engine.ocr_roi_text(frame)\n' * limit, encoding='utf-8')
                self.assertEqual(check_workspace(root), [])
                (folder / 'extra.py').write_text('engine.fullscreen_ocr_fallback()', encoding='utf-8')
                self.assertEqual(count_plugin_ocr_calls(root), {plugin: limit + 1})
                violation, = check_workspace(root)
                self.assertEqual((violation.rule, violation.path), ('OCR_CALL_RATCHET', path))

    def test_blocks_private_redline_fabrication(self) -> None:
        self._check_plugin_gate(
            'NO_PRIVATE_REDLINE_FABRICATION',
            ('raise RedlineViolationError(RedlineVerdict(...))', 'redline.RedlineVerdict()',
             'from maaura.vision.redline import RedlineVerdict as Verdict'),
        )

    def test_blocks_direct_fallback_in_plugin(self) -> None:
        self._check_plugin_gate(
            'NO_DIRECT_FALLBACK_IN_PLUGIN',
            ('from maaura.vision.fallback import classify_unknown_screen',
             'classify_unknown_screen(frame)', 'fallback.classify_unknown_screen(frame)'),
        )

    def test_blocks_direct_diagnose_and_guards_imports_and_calls(self) -> None:
        self._check_plugin_gate(
            'NO_DIRECT_DIAGNOSE_IN_PLUGIN',
            ('from maaura.vision.diagnose import PopupDiagnoser',
             'import maaura.vision.diagnose',
             'from maaura.vision import diagnose', 'PopupDiagnoser()'),
        )
        self._check_plugin_gate(
            'NO_DIRECT_GUARDS_IN_PLUGIN',
            ('from maaura.vision.guards import LoadingGuard',
             'import maaura.vision.guards', 'from maaura.vision import guards',
             'LoadingGuard()', 'ResourceGuard()'),
        )

    def test_diagnose_and_guard_imports_are_allowed_outside_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in ('src/maaura/vision/navigator.py',
                         'src/maaura/scheduler/actions.py',
                         'src/maaura/runtime/context.py'):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('from maaura.vision import diagnose, guards\n', encoding='utf-8')
            self.assertEqual(check_workspace(root), [])

    def _check_plugin_gate(self, rule, samples) -> None:
        for plugin in (*plugin_ids(), 'alpha'):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runner = root / 'src/maaura/tasks' / plugin / 'runner.py'
                runner.parent.mkdir(parents=True)
                for code in samples:
                    with self.subTest(plugin=plugin, code=code):
                        runner.write_text(code, encoding='utf-8')
                        violations = check_workspace(root)
                        self.assertEqual([v.rule for v in violations], [rule])
                        self.assertEqual(check_workspace(root, strict_plugins=True), violations)
                runner.write_text('navigator.probe_unknown(frame)', encoding='utf-8')
                self.assertEqual(check_workspace(root, strict_plugins=True), [])

    def test_registry_order_and_safe_defaults(self) -> None:
        self.assertEqual(plugin_ids(), (
            'home', 'daily_gifts', 'train', 'arena', 'daily_race',
            'legend_race', 'monthly_shop', 'nationwide_tour', 'story',
        ))
        for task_id in plugin_ids():
            with self.subTest(task_id=task_id):
                plugin = get_plugin(task_id)
                self.assertIs(plugin.verified, True)
                settings = plugin.default_settings()
                self.assertIs(settings['enabled'], False)
                if 'dry_run' in settings:
                    self.assertIs(settings['dry_run'], False)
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
                has_dry_run = task_id not in ('home', 'daily_gifts')
                self.assertIs('dry_run' in plugin.default_settings(), has_dry_run)
                expected = extra.get(task_id, set()) | ({'dry_run'} if has_dry_run else set())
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
