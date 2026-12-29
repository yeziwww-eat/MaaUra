import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path


STATIC = Path(__file__).resolve().parents[2] / 'src/maaura/webui/static'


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
        self.assertEqual(parser.refs.pop(0), 'data:,')
        self.assertEqual(parser.refs, [
            './vendor/index.css', './style.css', './vendor/vue.global.prod.js',
            './vendor/index.full.min.js', './api.js', './ledger_fx.js', './app.js',
        ])
        for ref in parser.refs:
            self.assertTrue((STATIC / ref).is_file(), ref)

    def test_drawer_multi_select(self):
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        group = '''<el-checkbox-group v-else-if="f.type==='multi_select'" v-model="draft[f.key]"'''
        self.assertLess(html.index(group), html.index('<el-select v-else-if='))
        self.assertIn('<el-checkbox v-for="o in f.options" :key="o.value" :value="o.value" :label="o.value"', html)

    def test_offline_and_plugin_independent(self):
        for name in ('index.html', 'api.js', 'ledger_fx.js', 'app.js', 'style.css'):
            with self.subTest(name=name):
                text = (STATIC / name).read_text(encoding='utf-8').lower()
                self.assertNotRegex(text, r'https?://|unpkg|jsdelivr|cdnjs')
                self.assertNotRegex(text, r'daily_gifts|nationwide_tour|monthly_shop|legend_race')
                self.assertNotRegex(text, r'\b(train|arena|story)\b')
                self.assertLessEqual(len(text.splitlines()), 220 if name == 'ledger_fx.js' else 420)
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        app = (STATIC / 'app.js').read_text(encoding='utf-8')
        self.assertIn('f in visibleSchema', html)
        for token in ('selected.settings_schema.filter', 'this.devMode || (!f.advanced', "f.key !== 'dry_run'",
                      'const settings = {...this.draft}', 'saveTaskSettings(p.id, settings)',
                      "l.kind !== 'dev'", "l.level !== 'DEBUG'", 'p.category === category'):
            self.assertIn(token, app)
        self.assertIn("base: '基础任务', idle: '挂机任务', daily: '每日任务', monthly: '每月任务'", app)
        self.assertEqual([s.split('"')[0] for s in html.split('<el-table-column label="')[1:]],
                         ['时间', '任务', '终态', '耗时'])
        self.assertEqual(html.count('<el-table-column'), 4)
        for token in ('scheduler.alerts', 'degraded', '今日运行概览', '最近执行', '复位', 'railOpen',
                      'drawer-head-info', 'card-desc', 'field-help', '详情说明', '已知晓', '解除降级'):
            self.assertNotIn(token, html)

    def test_api_and_events(self):
        api = (STATIC / 'api.js').read_text(encoding='utf-8')
        for path in ('/api/state', '/api/scheduler', '/api/tasks/', '/settings', '/run', '/api/runs', '/api/events'):
            self.assertIn(path, api)
        self.assertNotIn('degraded', api)
        for path in ('/reset', '/api/scheduler/cancel', '/api/ledger/calibrate',
                     '/api/alerts/dismiss', '/api/logs', '/api/ledger/stats?period=', '/api/ledger/reveal'):
            self.assertIn(path, api)
        for event in ('snapshot', 'started', 'finished', 'state_changed', 'daily_reset_completed', "'log'"):
            self.assertIn(event, api)
        app = (STATIC / 'app.js').read_text(encoding='utf-8')
        self.assertNotIn('onBeforeUnmount', app)
        self.assertIn('beforeUnmount', app)
        self.assertIn('localStorage', app)
        self.assertIn('full_ocr=', app)
        fx = (STATIC / 'ledger_fx.js').read_text(encoding='utf-8')
        for token in ('MaaLedgerFx', 'animateSlots', 'playGemCelebration'):
            self.assertIn(token, fx)
            self.assertIn(token, app)
        for key in ('dev_mode', 'reduce_motion'):
            self.assertIn(f"localStorage.getItem('{key}') === '1'", app)
            self.assertIn(f"localStorage.setItem('{key}'", app)
        self.assertIn('[data-theme="dark"]', (STATIC / 'style.css').read_text(encoding='utf-8'))
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        for token in ('el-drawer', 'el-table', '保存并运行', '紧急停止', '校准 TP/RP', '自动滚动', '清空',
                      '看看现在', '开发者视图', '简化账本开箱动效', '队列中', '等待中', '运行中',
                      '队列空闲时', 'schedule({idle_action: $event})', 'stay_home', 'close_game',
                      '''class="log-rail" v-if="page==='overview'"'''):
            self.assertIn(token, html)

    def test_desktop_breakpoints(self):
        css = (STATIC / 'style.css').read_text(encoding='utf-8')
        self.assertIn('html, body { overflow-x: hidden;', css)
        for width in (1280, 1080, 820):
            self.assertIn(f'@media (max-width: {width}px)', css)
        desktop, narrow = css.split('@media (max-width: 1280px)')
        for rule in ('height: 100vh; overflow: hidden;', '.workspace { height: 100vh; overflow: hidden;',
                     '.body-split { flex: 1; min-height: 0; overflow: hidden;', '.body-split.has-log',
                     '.main-col { height: 100%; overflow-y: auto;', '.log-rail { min-height: 0; overflow: hidden;',
                     '.rail-stream { flex: 1; min-height: 0; overflow-y: auto;', 'repeat(4, minmax(0, 1fr))'):
            self.assertIn(rule, desktop)
        self.assertIn('repeat(2, minmax(0, 1fr))', narrow)
        self.assertIn('#app { grid-template-columns: 176px minmax(0, 1fr)', narrow)

    def test_wake_sync_lifecycle(self):
        app = (STATIC / 'app.js').read_text(encoding='utf-8')
        mounted, cleanup = app.split('mounted() {')[1].split('beforeUnmount() {')
        cleanup = cleanup.split('methods:')[0]
        for target, event in (('document', 'visibilitychange'), ('window', 'focus')):
            self.assertIn(f"{target}.addEventListener('{event}', this._onWake)", mounted)
            self.assertIn(f"{target}.removeEventListener('{event}', this._onWake)", cleanup)
        self.assertIn('this._syncTimer = setInterval(this._onWake, 60000)', mounted)
        self.assertIn('clearInterval(this._syncTimer)', cleanup)
        wake = mounted.split('this._onWake = () => {')[1].split('};')[0]
        for token in ("document.visibilityState === 'hidden'", '< 2000', 'this.nowTick = Date.now()', 'this.refresh()'):
            self.assertIn(token, wake)
        self.assertRegex(app, r'connect\(online\)[^}]*if \(online\)[^}]*this\.refresh\(\)')

    def test_system_settings(self):
        html, api, app = [(STATIC / name).read_text(encoding='utf-8') for name in ('index.html', 'api.js', 'app.js')]
        for source in (html, api, app):
            self.assertLessEqual(len(source.splitlines()), 400)
        for path in ('/api/device/config', '/api/updater/status', '/api/updater/check'):
            self.assertIn(path, api)
        for token in ('区服与设备', 'device.region', 'device.adb_address', 'device.mumu_manager_executable',
                      'device.instance_index', '版本更新', '检查更新'):
            self.assertIn(token, html)
        for token in ('TW', 'CN', 'JP', 'MaaApi.saveDevice', 'MaaApi.checkUpdate'):
            self.assertIn(token, app)

    def test_notify(self):
        api = (STATIC / 'api.js').read_text(encoding='utf-8')
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        for token in ("'/api/notify'", "'/api/notify/test'", 'fetchNotify', 'saveNotify', 'testNotify'):
            self.assertIn(token, api)
        for token in ('发送测试通知', '保存通知配置', 'webhook_url_masked', 'type="password"'):
            self.assertIn(token, html)

    def test_maintenance(self):
        api = (STATIC / 'api.js').read_text(encoding='utf-8')
        for token in ('/api/scheduler/maintenance/probe', "'maintenance'", "'maintenance_cleared'", 'probeMaintenance'):
            self.assertIn(token, api)
        app = (STATIC / 'app.js').read_text(encoding='utf-8')
        self.assertIn('MaaApi.probeMaintenance(true)', app)
        self.assertIn('已发起官服状态重探', app)
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        for token in ('官服维护等待中', 'maintenance_mode', 'maintenance_reason', 'maintenance_attempts',
                      'maintenance_backoff_s', 'maintenance_next_probe',
                      ':disabled="busy || occupied" @click="probeMaintenance">立即重探'):
            self.assertIn(token, html)

    def test_close_preferences(self):
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        for token in ('点击关闭时', 'value="exit" label="退出程序"', 'value="tray" label="最小化到托盘"',
                      'aria-label="退出前不再提示"', ':model-value="scheduler.close_action"',
                      ':model-value="!scheduler.confirm_on_exit"', 'schedule({close_action: $event})',
                      'schedule({confirm_on_exit: !$event})'):
            self.assertIn(token, html)

    def test_javascript_syntax(self):
        node = shutil.which('node')
        for name in ('api.js', 'ledger_fx.js', 'app.js'):
            with self.subTest(name=name):
                if node:
                    subprocess.run([node, '--check', str(STATIC / name)], check=True, timeout=10,
                                   encoding='utf-8', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                else:
                    text = (STATIC / name).read_text(encoding='utf-8')
                    self.assertIn('MaaLedgerFx' if name == 'ledger_fx.js' else 'MaaApi', text)
                    for left, right in ('()', '{}', '[]'):
                        self.assertEqual(text.count(left), text.count(right))
