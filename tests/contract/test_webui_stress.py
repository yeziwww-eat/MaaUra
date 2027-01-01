import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from maaura.core.atomic_io import read_json_with_backup
from maaura.core.paths import stats_db_path
from maaura.webui.routes import WebApi
from maaura.webui.server import WebUIServer


class WebStress(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start(self, **kwargs):
        self.api = WebApi(runtime_root=self.root, **kwargs)
        self.server = WebUIServer(self.api, port=0).start()
        self.addCleanup(self.stop)

    def stop(self):
        if self.server.thread.is_alive():
            self.server.stop()

    def request(self, path='/api/state', body=None, status=200, retries=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.server.url + path, data, {'Content-Type': 'application/json'})
        try:
            response = self.http.open(req, timeout=4)
        except urllib.error.HTTPError as exc:
            # Windows 读句柄与替换冲突另有确定性回归测试；只对该特征重试，保留失败计数。
            if retries is not None and exc.code == 403 and os.name == 'nt':
                with exc:
                    error = json.load(exc)['error']
                self.assertRegex(error, r'\[(WinError 5|Errno 13)\]')
                self.assertIn('scheduler.json', error)
                retries.append(path)
                self.assertLess(len(retries), 30, error)
                return self.request(path, body, status, retries)
            response = exc
        with response:
            result = json.load(response)
            self.assertEqual(response.code, status, (path, result))
            return result

    @unittest.skipUnless(os.name == 'nt', 'Windows 文件共享语义')
    def test_save_during_windows_read(self):
        self.start()
        cfg = self.api.store.load()
        self.api.store.save(cfg)
        path = '/api/tasks/train/settings'
        updated = dict(cfg.tasks['train'], daily_limit=7)
        before = self.api.store.path.read_bytes()
        # 普通读句柄在整个请求期间拒绝删除共享，不能原地改写或谎报保存成功。
        with self.api.store.path.open('rb') as reader:
            reader.read(1)
            self.assertIn('error', self.request(path, updated, 503))
            self.assertEqual(self.api.store.path.read_bytes(), before)
        self.request(path, updated)
        self.assertEqual(self.api.store.load().tasks['train']['daily_limit'], 7)

    def test_concurrent_settings(self):
        self.start()
        cfg = self.api.store.load()
        self.api.store.save(cfg)
        original = cfg.tasks['train']
        path = '/api/tasks/train/settings'
        updated = dict(original, daily_limit=7)
        self.request(path, dict(updated, expected_settings=original))
        gate = threading.Barrier(16, timeout=4)
        retries = []

        def worker(i):
            gate.wait(timeout=4)
            for j in range(14):
                state = self.request(retries=retries)
                train = next(p for p in state['plugins'] if p['id'] == 'train')
                self.assertIn(train['settings']['daily_limit'], (7, 8))
                if i < 4 and j % 2 == 0:
                    self.request(path, dict(updated, daily_limit=7 + i % 2), retries=retries)
                elif 4 <= i < 8 and j % 2 == 0:
                    conflict = self.request(path, dict(original, expected_settings=original), 409)
                    self.assertIn('配置', conflict['error'])
                disk, used_backup = read_json_with_backup(self.api.store.path)
                self.assertFalse(used_backup)
                self.assertIn(disk['tasks']['train']['daily_limit'], (7, 8))

        with ThreadPoolExecutor(16) as pool:
            list(pool.map(worker, range(16)))
        self.assertEqual(retries, [])
        print(f'HTTP workers=16 state=224 JSON=224 writes=28 stale409=28 500=0 '
              f'retry403={len(retries)} GET403={retries.count("/api/state")}', flush=True)

    def test_stop_generation(self):
        started = []

        def refuse_device(key, settings, state):
            started.append(key)
            raise AssertionError('旧请求进入执行上下文')

        self.start(context_factory=refuse_device)
        cfg = self.api.store.load()
        cfg.enabled = True
        self.api.store.save(cfg)
        runner = self.api.runner
        epoch = runner.stop_generation
        with ThreadPoolExecutor(12) as pool:
            # 在结算边界排队，保证所有 202 都属于急停之前的代次。
            with self.api.serialized():
                before = set(threading.enumerate())
                runs = [pool.submit(self.request, '/api/tasks/train/run', {'async': True}, 202)
                        for _ in range(8)]
                for f in runs:
                    self.assertEqual(f.result(timeout=4)['task_id'], 'train')
                queued = [t for t in set(threading.enumerate()) - before if t.daemon and 'execute' in t.name]
                saves = [pool.submit(self.request, '/api/scheduler', dict(poll_interval_s=17)) for _ in range(6)]
                stop = pool.submit(self.request, '/api/scheduler', dict(enabled=False))
                deadline = time.monotonic() + 1.5
                while runner.stop_generation == epoch and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertGreater(runner.stop_generation, epoch)
            stop.result(timeout=4)
            for f in saves:
                f.result(timeout=4)
        for t in queued:
            t.join(timeout=.5)
            self.assertFalse(t.is_alive())
        self.request('/api/scheduler', dict(poll_interval_s=19))
        state = self.request()
        self.assertEqual((started, state['recent_runs']), ([], []))
        scheduler = state['scheduler']
        self.assertFalse(scheduler['enabled'] or scheduler['running'] or scheduler['stopping'])
        self.assertEqual(scheduler['poll_interval_s'], 19)
        print('stop: async202=8 started=0 saves=7 running=false', flush=True)

    def test_sse_shutdown(self):
        before = set(threading.enumerate())
        self.start()
        gate = threading.Barrier(10, action=lambda: self.api.hub.publish('probe', {'n': 1}), timeout=4)

        def client(_):
            for _ in range(3):
                with self.http.open(self.server.url + '/api/events', timeout=4) as stream:
                    self.assertEqual(stream.readline(), b'event: snapshot\n')
                    self.assertIn('scheduler', json.loads(stream.readline()[6:]))
                    self.assertEqual(stream.readline(), b'\n')
                    gate.wait(timeout=4)
                    self.assertEqual(stream.readline(), b'event: probe\n')
                    self.assertEqual(json.loads(stream.readline()[6:]), {'n': 1})

        with ThreadPoolExecutor(10) as pool:
            list(pool.map(client, range(10)))
        threads = set(threading.enumerate()) - before
        start = time.monotonic()
        self.server.stop()
        elapsed = time.monotonic() - start
        for thread in threads:
            thread.join(timeout=max(0, start + 1.5 - time.monotonic()))
        self.assertFalse([t for t in threads if t.is_alive()])
        self.assertLess(elapsed, 1.5)
        print(f'SSE 10x3 stop={elapsed*1000:.1f}ms leaked=0', flush=True)

    def test_corrupt_stats(self):
        db = stats_db_path(self.root)
        db.parent.mkdir(parents=True)
        bad = b'invalid sqlite header' * 100
        db.write_bytes(bad)
        self.start()
        self.assertIn('scheduler', self.request())
        self.assertIn('error', self.request('/api/ledger/stats', status=503))
        self.stop()
        self.assertEqual(db.read_bytes(), bad)

    def test_alerts(self):
        self.start()
        a, b = [self.api.runner.push_alert('train', 'warning', text) for text in ('first', 'second')]
        self.assertEqual(self.request()['scheduler']['alerts'], [a, b])
        self.request('/api/alerts/dismiss', dict(alert_id=a['id']))
        self.assertEqual(self.request()['scheduler']['alerts'], [b])
        self.assertEqual(self.api.store.load().alerts, [b])

    def test_browser(self):
        browser = find_browser()
        if not browser:
            self.skipTest('未安装 Chrome/Edge')
        node = shutil.which('node')
        if not node:
            self.skipTest('未安装 Node.js，无法驱动 CDP 管道')
        self.start()
        for width, height in [(1320, 840), (1440, 900)]:
            for theme in ('light', 'dark'):
                with self.subTest(width=width, theme=theme), tempfile.TemporaryDirectory() as profile:
                    alert = self.api.runner.push_alert('train', 'warning', 'stress-alert')
                    try:
                        result = subprocess.run([node, '-', browser, profile, self.server.url, str(width),
                                                 str(height), theme], input=CDP, capture_output=True,
                                                encoding='utf-8', timeout=25,
                                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.request()['scheduler']['alerts'], [])
                        print(Path(browser).name, result.stdout.strip(), flush=True)
                    finally:
                        self.api.runner.dismiss_alert(alert['id'])


def find_browser():
    for name in ('chrome', 'msedge', 'google-chrome', 'chromium'):
        if path := shutil.which(name):
            return path
    for env in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        if base := os.environ.get(env):
            for rel in ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'):
                if (Path(base) / rel).is_file():
                    return str(Path(base) / rel)


# 使用匿名管道而非调试端口；每组独立进程和配置，避免缓存及主题串扰。
CDP = r'''
const [exe,profile,url,w,h,theme] = process.argv.slice(2);
const browser = require('node:child_process').spawn(exe, ['--headless=new','--remote-debugging-pipe',
  '--no-first-run','--no-default-browser-check','--disable-background-networking','--no-proxy-server',
  '--user-data-dir='+profile,'about:blank'], {windowsHide:true,stdio:['ignore','ignore','ignore','pipe','pipe']});
let seq=0, buffer='', sessionId, dismissed=false;
const pending=new Map(), errors=[];
function call(method,params={}) {
  return new Promise((resolve,reject)=>{
    const id=++seq;
    pending.set(id,{resolve,reject});
    browser.stdio[3].write(JSON.stringify({id,method,params,sessionId})+'\0');
  });
}
browser.stdio[4].setEncoding('utf8').on('data',chunk=>{
  const parts=(buffer+chunk).split('\0'); buffer=parts.pop();
  for(const part of parts){
    const {id,result,error,method,params:p}=JSON.parse(part);
    if(id){const job=pending.get(id); pending.delete(id); error?job.reject(error):job.resolve(result);}
    if(method==='Runtime.exceptionThrown' || (method==='Runtime.consoleAPICalled' && p.type==='error') ||
       (method==='Log.entryAdded' && p.entry.level==='error')) errors.push(p);
    if(method==='Network.responseReceived' && p.response.url===url+'/api/alerts/dismiss' && p.response.status===200)
      dismissed=true;
  }
});
async function inspectPage(theme,w,h){
  const q=s=>document.querySelector(s), all=s=>Array.from(document.querySelectorAll(s));
  const frame=()=>new Promise(resolve=>requestAnimationFrame(resolve));
  async function until(fn,label){
    const end=performance.now()+6000;
    while(!fn()){if(performance.now()>end)throw Error(label); await frame();}
  }
  const widths=[];
  async function check(selector){
    await until(()=>q(selector)?.offsetWidth,selector); await frame();
    const root=document.documentElement;
    widths.push(root.scrollWidth);
    if(root.dataset.theme!==theme || innerWidth!==w || innerHeight!==h || root.scrollWidth>innerWidth)
      throw Error(selector+' '+[root.dataset.theme,innerWidth,innerHeight,root.scrollWidth]);
  }
  await until(()=>q('.notice')?.innerText.includes('stress-alert'),'alert');
  if(theme==='dark')q('[title="切换到深色"]').click();
  await check('.notice'); q('.notice button').click(); await until(()=>!q('.notice'),'dismiss');
  const nav=i=>all('.nav-btn')[i].click();
  nav(1); await check('.book-grid'); nav(2); await check('.task-grid');
  all('.task-row').find(row=>row.innerText.includes('育成')).querySelector('button.ghost').click();
  await check('.el-drawer .el-select');
  const filters=()=>q('.el-drawer .check-grid')?.offsetWidth;
  if(filters())throw Error('filter initially visible');
  const policy=all('.el-drawer .el-form-item').find(x=>x.innerText.includes('殿堂已满时'));
  policy.querySelector('.el-select__wrapper').click();
  const option=()=>all('.el-select-dropdown__item').find(x=>x.textContent.includes('筛选退役'));
  await until(()=>option()?.offsetWidth,'filter option'); option().click();
  await check('.el-drawer .check-grid'); q('.el-drawer__close-btn').click();
  await until(()=>!q('.el-drawer')?.offsetWidth,'drawer close');
  nav(3); await check('.inline-filters'); nav(4); await check('.appearance');
  return widths;
}
async function run(){
  const {targetId}=await call('Target.createTarget',{url:'about:blank'});
  ({sessionId}=await call('Target.attachToTarget',{targetId,flatten:true}));
  for(const domain of ['Page','Runtime','Log','Network'])await call(domain+'.enable');
  await call('Emulation.setDeviceMetricsOverride',{width:+w,height:+h,deviceScaleFactor:1,mobile:false});
  await call('Page.navigate',{url});
  while((await call('Runtime.evaluate',{expression:'location.origin'})).result.value!==url)
    await new Promise(r=>setTimeout(r,10));
  const out=await call('Runtime.evaluate',{expression:`(${inspectPage})('${theme}',${w},${h})`,
    awaitPromise:true,returnByValue:true});
  if(out.exceptionDetails || errors.length || !dismissed)throw Error(JSON.stringify({out,errors,dismissed}));
  console.log(`${w}x${h} ${theme} errors=0 dismiss=200 widths=${out.result.value}`);
}
const timer=setTimeout(()=>{browser.kill();process.exitCode=1;console.error('CDP timeout')},20000);
browser.on('exit',()=>{clearTimeout(timer); if(!dismissed)process.exitCode=1;});
run().catch(err=>{console.error(err);process.exitCode=1}).finally(()=>{sessionId=undefined;call('Browser.close')});
'''
