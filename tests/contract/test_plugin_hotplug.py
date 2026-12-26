import json
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen

from maauma.scheduler.store import SchedulerStore
from maauma.tasks.registry import get_plugin, list_plugins
from maauma.webui.routes import WebApi
from maauma.webui.server import WebUIServer


class PluginHotplugTests(unittest.TestCase):
    def test_removal_archives_settings_and_state_without_affecting_home(self):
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

            api = WebApi(runtime_root=root, plugins=(get_plugin('home'),))
            api.store.load()
            after = json.loads(old.path.read_text(encoding='utf-8'))
            for key in ('tasks', 'task_states'):
                self.assertEqual(after[key], {'home': before[key]['home']})
                self.assertEqual(after['_orphaned']['daily_gifts'][key], before[key]['daily_gifts'])

            server = WebUIServer(api, port=0).start()
            try:
                with urlopen(server.url + '/api/state', timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    state = json.load(response)
                self.assertEqual([p['id'] for p in state['plugins']], ['home'])
                home = state['plugins'][0]
                self.assertEqual(home['settings'], before['tasks']['home'])
                self.assertEqual(home['state'], before['task_states']['home'])
            finally:
                server.stop()
