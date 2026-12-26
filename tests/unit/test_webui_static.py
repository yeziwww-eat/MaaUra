import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path


STATIC = Path(__file__).resolve().parents[2] / 'src/maauma/webui/static'


class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs = []

    def handle_starttag(self, tag, attrs):
        if tag in ('link', 'script'):
            self.refs.append(dict(attrs)['src' if tag == 'script' else 'href'])


class WebUIStaticTests(unittest.TestCase):
    def test_single_entry_and_local_assets(self):
        pages = [p for p in STATIC.rglob('*') if p.suffix.lower() in ('.htm', '.html')]
        self.assertEqual(pages, [STATIC / 'index.html'])
        parser = Assets()
        parser.feed(pages[0].read_text(encoding='utf-8'))
        self.assertEqual(parser.refs, [
            './vendor/index.css', './style.css', './vendor/vue.global.prod.js',
            './vendor/index.full.min.js', './api.js', './app.js',
        ])
        for ref in parser.refs:
            self.assertTrue((STATIC / ref).is_file(), ref)

    def test_offline_and_plugin_independent(self):
        for name in ('index.html', 'api.js', 'app.js', 'style.css'):
            with self.subTest(name=name):
                text = (STATIC / name).read_text(encoding='utf-8').lower()
                self.assertNotRegex(text, r'https?://|unpkg|jsdelivr|cdnjs')
                self.assertNotRegex(text, r'daily_gifts|nationwide_tour|monthly_shop|legend_race')
        self.assertIn('settings_schema', (STATIC / 'index.html').read_text(encoding='utf-8'))

    def test_api_and_events(self):
        api = (STATIC / 'api.js').read_text(encoding='utf-8')
        for path in ('/api/state', '/api/scheduler', '/api/tasks/', '/settings', '/run', '/api/runs', '/api/events'):
            self.assertIn(path, api)
        for event in ('snapshot', 'started', 'finished', 'state_changed'):
            self.assertIn(event, api)
        app = (STATIC / 'app.js').read_text(encoding='utf-8')
        self.assertNotIn('onBeforeUnmount', app)
        self.assertIn('beforeUnmount', app)

    def test_javascript_syntax(self):
        node = shutil.which('node')
        for name in ('api.js', 'app.js'):
            with self.subTest(name=name):
                if node:
                    subprocess.run([node, '--check', str(STATIC / name)], check=True, timeout=10,
                                   encoding='utf-8', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                else:
                    text = (STATIC / name).read_text(encoding='utf-8')
                    self.assertIn('MaaApi', text)
                    for left, right in ('()', '{}', '[]'):
                        self.assertEqual(text.count(left), text.count(right))
