import re
from threading import Lock, Thread
from urllib.parse import parse_qsl
from maaura.core.device_lease import DeviceLeaseError, is_pid_alive, read_lease_info
from maaura.runtime import ResourceLedger, RunsStore, TaskContext
from maaura.scheduler.policy import refusal
from maaura.scheduler.runner import SchedulerRunner
from maaura.scheduler.store import SchedulerStore
from maaura.webui.sse import EventHub

class _Snapshot(SchedulerStore):
    # 读取备份或孤儿配置时，禁止 GET 触发自动修复。
    def save(self, config, *, keep_backup=True):
        pass

def check(body, **fields):
    for k, v in body.items():
        if k not in fields or type(v) is not fields[k]:
            raise ValueError(f'{k}={v!r} 应为 {fields[k].__name__}' if k in fields else f'未知字段 {k}')

class WebApi:
    def __init__(self, *, runtime_root=None, plugins=None, engine=None, navigator=None, context_factory=None):
        self.store = SchedulerStore(plugins, runtime_root=runtime_root)
        self.view = _Snapshot(self.store.plugins.values(), runtime_root=runtime_root)
        self.hub, self.control = EventHub(), Lock()
        self.ledger, self.runs = ResourceLedger(runtime_root=runtime_root), RunsStore(runtime_root=runtime_root)
        def context(key, settings, state):
            return TaskContext(key, settings, engine, navigator, self.ledger, runtime_root)
        self.runner = SchedulerRunner(self.store, context_factory or context, self.ledger, self.runs,
                                      on_event=self.hub.publish)

    def state(self):
        cfg = self.view.load()
        thread = self.runner._thread
        scheduler = dict(enabled=cfg.enabled, poll_interval_s=cfg.poll_interval_s, wake_at=cfg.wake_at,
                         notify_enabled=cfg.notify_enabled, running=bool(thread and thread.is_alive()))
        plugins = [dict(id=k, label=p.label, help_text=p.help_text, verified=p.verified, risk_level=p.risk_level,
                        settings_schema=p.settings_schema(), settings=cfg.tasks[k], state=cfg.task_states[k])
                   for k, p in self.store.plugins.items()]
        try:
            lease = read_lease_info(runtime_root=self.store.runtime_root)
        except ValueError:
            # 锁可能尚未写完；只读快照不回收，执行仍须重新取得独占锁。
            lease = None
        return dict(scheduler=scheduler, plugins=plugins, ledger=self.ledger.load(),
                    recent_runs=self.runs.list_recent(), lease=lease)

    def dispatch(self, method, path, query, body):
        if method == 'GET' and path == '/api/runs':
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
            params = dict(pairs)
            check(params, task_id=str, limit=str)
            limit = params.get('limit', '50')
            if len(params) != len(pairs) or not re.fullmatch('[0-9]+', limit):
                raise ValueError(f'{query}: 参数不得重复，limit 应为非负整数')
            if 'task_id' in params and params['task_id'] not in self.store.plugins:
                return 404, dict(error=f"未知 task_id={params['task_id']}")
            return 200, self.runs.list_recent(int(limit), task_id=params.get('task_id'))
        if query:
            raise ValueError(f'不支持查询参数 {query}')
        if method == 'GET' and path == '/api/state':
            return 200, self.state()
        if method == 'POST':
            if path == '/api/scheduler':
                check(body, enabled=bool, notify_enabled=bool, poll_interval_s=int)
                if 'poll_interval_s' in body and not 1 <= body['poll_interval_s'] <= 86400:
                    raise ValueError(f"poll_interval_s={body['poll_interval_s']} 应在 1..86400")
                return self.update(None, body)
            if match := re.fullmatch('/api/tasks/([^/]+)/(run|settings)', path):
                key, action = match.groups()
                if key not in self.store.plugins:
                    return 404, dict(error=f'未知 task_id={key}')
                if action == 'settings':
                    return self.update(key, self.store.plugins[key].validate_settings(body))
                return self.run(key, body)
        return 404, dict(error=f'未知路径 {path}')

    def update(self, key, values):
        with self.control:
            # 与 tick 和手动任务共用读改写边界，避免完成任务时覆盖新配置。
            if not self.runner._serial.acquire(timeout=2):
                raise DeviceLeaseError('调度器忙，请稍后重试')
            try:
                cfg = self.store.load()
                if key:
                    cfg.tasks[key] = values
                else:
                    for field, value in values.items(): setattr(cfg, field, value)
                self.store.save(cfg)
            finally:
                self.runner._serial.release()
            if not key:
                self.runner.start() if cfg.enabled else self.runner.stop()
            self.hub.publish('state_changed', dict(task_id=key))
            return 200, values

    def run(self, key, body):
        check(body, allow_unverified=bool, **{'async': bool})
        allow = body.get('allow_unverified', False)
        if reason := refusal(self.store.plugins[key], allow):
            raise PermissionError(reason)
        lease = read_lease_info(runtime_root=self.store.runtime_root)
        if lease and is_pid_alive(lease.pid):
            raise DeviceLeaseError(f'设备占用：{lease}')
        if not body.get('async', True):
            return 200, self.runner.run_task_now(key, allow_unverified=allow)
        def execute():
            try:
                self.runner.run_task_now(key, allow_unverified=allow)
            except (PermissionError, DeviceLeaseError) as exc:
                self.hub.publish('error', dict(task_id=key, error=str(exc)))
        Thread(target=execute, daemon=True).start()
        return 202, dict(task_id=key)
