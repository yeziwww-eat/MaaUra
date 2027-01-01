"""CI 和反馈入口必须能在未安装项目依赖的检出中验证。"""
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
CI = '.github/workflows/ci.yml'
FORM = '.github/ISSUE_TEMPLATE/bug_report.yml'


def load(path):
    # 采用 YAML 的 JSON 子集，避免静态检查依赖额外的解析器。
    return json.loads((ROOT / path).read_text(encoding='utf-8'))


class Manifest(unittest.TestCase):
    def test_documents(self):
        for name in (CI, FORM, 'CONTRIBUTING.md', 'LICENSE', 'README.md', 'docs/runbook.md'):
            with self.subTest(name=name):
                text = (ROOT / name).read_text(encoding='utf-8')
                self.assertNotRegex(text, r'(?i)\b[a-z]:[\\/]|/(?:users|home)/[^/\s]+/|\b16416\b')
                if name.endswith('.md'):
                    self.assertTrue(text.startswith('# '))
                    self.assertIn('\n## ', text)
                    self.assertEqual(text.count('```') % 2, 0)
                    self.assertIn('python -m maaura.cli.hygiene', text)
                elif name == 'LICENSE':
                    self.assertIn('GNU GENERAL PUBLIC LICENSE', text)
                    self.assertIn('Version 3, 29 June 2007', text)

    def test_workflow(self):
        workflow = load(CI)
        self.assertEqual(set(workflow['on']), {'push', 'pull_request', 'workflow_dispatch'})
        job = workflow['jobs']['gates']
        self.assertEqual(job['runs-on'], '${{ matrix.os }}')
        self.assertEqual(set(job['strategy']['matrix']['os']), {'ubuntu-latest', 'windows-latest'})
        commands = [step['run'] for step in job['steps'] if 'run' in step]
        self.assertIn('python -m maaura.cli.hygiene', commands)
        self.assertIn('node --check src/maaura/webui/static/api.js && node --check src/maaura/webui/static/app.js', commands)
        targets = [arg for cmd in commands if cmd.startswith('python -m unittest ') for arg in cmd.split()[3:]]
        for target in targets:
            with self.subTest(target=target):
                path = target if target.endswith('.py') else '/'.join(target.split('.')[:3]) + '.py'
                self.assertRegex(path, r'^tests/(unit|contract)/test_\w+\.py$')
                self.assertTrue((ROOT / path).is_file(), path)
        self.assertTrue({'tests/unit/test_ci_manifest.py', 'tests/contract/test_redline_fuzz.py',
                         'tests.contract.test_chaos_and_year_sim.Year', 'tests/contract/test_mutation_armor.py',
                         'tests/contract/test_scheduler_contract.py', 'tests/contract/test_webui_api.py'} <= set(targets))

    def test_m13_groups(self):
        steps = load(CI)['jobs']['gates']['steps']
        groups = {step['name']: step['run'].split()[3:] for step in steps
                  if 'name' in step and 'run' in step and step['run'].startswith('python -m unittest ')}
        for group, modules in {
            'Scheduler and storage': ('unit/test_config_state_split', 'contract/test_escalation_ladder',
                                      'contract/test_m13_integration'),
            'Vision and runtime': ('unit/test_vision_guards', 'unit/test_trace_log', 'unit/test_diagnose_engine'),
        }.items():
            for module in modules:
                self.assertIn(f'tests/{module}.py', groups[group])

    def test_issue(self):
        form = load(FORM)
        self.assertTrue(form['name'] and form['description'])
        fields = {item['id']: item for item in form['body'] if item['type'] != 'markdown'}
        for key in ('version', 'region', 'emulator', 'resolution', 'steps'):
            self.assertIs(fields[key]['validations']['required'], True)
        self.assertEqual(fields['region']['attributes']['options'], ['tw', 'cn', 'jp'])
        self.assertIs(fields['privacy']['attributes']['options'][0]['required'], True)
        for term in ('720×1280', 'python -m maaura.cli.diagnostics export', 'Webhook', '账号截图'):
            self.assertIn(term, str(form))
