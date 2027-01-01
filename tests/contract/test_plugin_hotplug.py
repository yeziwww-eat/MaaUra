import json
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen

from maaura.scheduler.store import SchedulerStore
from maaura.tasks.registry import list_plugins
from maaura.webui.routes import WebApi
from maaura.webui.server import WebUIServer


class PluginHotplugTests(unittest.TestCase):
    def test_removal_archives_settings_and_state_without_affecting_others(self):
        for plugin in list_plugins():
            with self.subTest(removed=plugin.id):
                self.check_removal(plugin.id)

    def check_removal(self, removed):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = SchedulerStore(list_plugins(), runtime_root=root)
            cfg = old.load()
            cfg.tasks['home']['max_steps'] = 7
            cfg.task_states['home'].daily_runs = 3
            cfg.tasks['daily_gifts']['claim_gifts'] = False
            cfg.task_states['daily_gifts'].daily_runs = 2
            old.save(cfg)
            before = json.loads(old.path.read_text(encoding='utf-8'))
            self.assertNotIn('task_states', before)
            before_state = json.loads(old.state_path.read_text(encoding='utf-8'))

            remaining = tuple(p for p in list_plugins() if p.id != removed)
            self.assertEqual(len(remaining), 8)
            api = WebApi(runtime_root=root, plugins=remaining)
            api.store.load()
            after = json.loads(old.path.read_text(encoding='utf-8'))
            self.assertNotIn('task_states', after)
            after_state = json.loads(old.state_path.read_text(encoding='utf-8'))
            for key, source, saved in [('tasks', before, after), ('task_states', before_state, after_state)]:
                self.assertEqual(saved[key], {p.id: source[key][p.id] for p in remaining})
                self.assertEqual(after['_orphaned'][removed][key], source[key][removed])

            server = WebUIServer(api, port=0).start()
            try:
                with urlopen(server.url + '/api/state', timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    state = json.load(response)
                self.assertEqual([p['id'] for p in state['plugins']], [p.id for p in remaining])
                for plugin, expected in zip(state['plugins'], remaining, strict=True):
                    self.assertEqual(plugin['settings_schema'], expected.settings_schema())
                    self.assertEqual(plugin['settings'], before['tasks'][plugin['id']])
                    self.assertEqual(plugin['state'], before_state['task_states'][plugin['id']])
            finally:
                server.stop()
