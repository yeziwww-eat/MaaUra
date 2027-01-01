import logging
import re
import sqlite3
from inspect import signature
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime
from threading import Lock, Thread
from urllib.parse import parse_qsl
from maaura import __version__
from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.device_config import DeviceConfig, parse_device_config
from maaura.core.paths import device_config_path
from maaura.runtime import updater
from maaura.runtime.diag_bundle import build_diagnostics_zip
from maaura.core.clock import now_local
from maaura.core.device_lease import DeviceLeaseError, is_pid_alive, read_lease_info
from maaura.runtime import ResourceLedger, RunsStore, StatsStore, TaskContext
from maaura.scheduler.notify import NotificationDispatcher, NotifyConfigStore
from maaura.scheduler.policy import refusal
from maaura.scheduler.runner import SchedulerRunner
from maaura.scheduler.store import SchedulerStore
from maaura.tasks._base import RiskLevel, get_plugin_tier, get_recovery_mode
from maaura.webui.sse import EventHub
from maaura.webui.server import BinaryResponse


PREFERENCES = dict(notify_enabled=bool, poll_interval_s=int, idle_action=str,
                   daily_reset_restart=bool, close_action=str, confirm_on_exit=bool)


def plugin_category(plugin):
    category = getattr(plugin, 'category', None)
    if category is None:
        return 'base' if plugin.risk_level == RiskLevel.READ_ONLY else 'idle'
    return getattr(category, 'value', category)

class _Snapshot(SchedulerStore):
    # 读取备份或孤儿配置时，禁止 GET 触发自动修复。
    def save_config_only(self, config, *, keep_backup=True):
        pass

    save_state_only = save_config_only


class _WebStore(SchedulerStore):
    # 急停仍由调度器串行收尾；只限制请求线程的关闭写入，不拦截工作线程的取消结算。
    disabling = ContextVar('disabling', default=False)

    def save_state_only(self, config, *, keep_backup=True):
        if not self.disabling.get():
            super().save_state_only(config, keep_backup=keep_backup)


def check(body, **fields):
    for k, v in body.items():
        if k not in fields or type(v) is not fields[k]:
            raise ValueError(f'{k}={v!r} 应为 {fields[k].__name__}' if k in fields else f'未知字段 {k}')

def device_payload(raw, *, strict_exclusive: bool = True):
    if not isinstance(raw, dict):
        raise ValueError(f'device={raw!r} 应为对象')
    for key, value in raw.items():
        if key not in DeviceConfig.__dataclass_fields__:
            raise ValueError(f'未知字段 {key}')
        if isinstance(value, str) and '\0' in value:
            raise ValueError(f'{key}={value!r} 不允许空字符')
    if 'instance_index' in raw and type(raw['instance_index']) is not int:
        raise ValueError(f"instance_index={raw['instance_index']!r} 应为非负整数")
    if strict_exclusive and raw.get('adb_address') is not None and raw.get('mumu_manager_executable') is not None:
        raise ValueError('adb_address 与 mumu_manager_executable 互斥')
    cfg = parse_device_config(raw)
    return dict(schema_version=cfg.schema_version, region=cfg.region, adb_executable=str(cfg.adb_executable),
                adb_address=cfg.adb_address, instance_index=cfg.instance_index,
                mumu_manager_executable=str(cfg.mumu_manager_executable) if cfg.mumu_manager_executable else None)


class WebApi:
    def __init__(self, *, runtime_root=None, plugins=None, engine=None, navigator=None, context_factory=None,
                 notifier=None):
        self.device_path = device_config_path(runtime_root)
        self.update_lock = Lock()
        self.update_status = dict(current_version=__version__, checked=False)
        self.notify_store = NotifyConfigStore(runtime_root=runtime_root)
        self.notifier = NotificationDispatcher(self.notify_store) if notifier is None else notifier
        self.store = _WebStore(plugins, runtime_root=runtime_root)
        self.view = _Snapshot(self.store.plugins.values(), runtime_root=runtime_root)
        self.hub, self.control = EventHub(), Lock()
        self._pending_disable = False
        self._stop_gen = 0
        try:
            self.stats = StatsStore(runtime_root=runtime_root)
        except sqlite3.DatabaseError as exc:
            logging.getLogger(__name__).warning('统计库暂不可用，保留原库：%s', exc)
            self.stats = None
        self.ledger, self.runs = ResourceLedger(runtime_root=runtime_root), RunsStore(runtime_root=runtime_root)
        def context(key, settings, state):
            ctx = (context_factory(key, settings, state) if context_factory else
                   TaskContext(key, settings, engine, navigator, self.ledger, runtime_root))
            if not isinstance(ctx, TaskContext):
                return ctx
            def log(message):
                dev = message.startswith('[perf]')
                self.hub.publish('log', dict(ts=now_local().isoformat(), level='DEBUG' if dev else 'INFO',
                                             kind='dev' if dev else 'user', task_id=key, message=message))
                ctx.log(message)
            # 调度器在绑定上下文时已把 event_sink 接入下方 on_event；重复绑定会发两次。
            if 'event_sink' in ctx.__dataclass_fields__:
                return ctx
            return replace(ctx, log_sink=log)
        self.runner = SchedulerRunner(self.store, context, self.ledger, self.runs,
                                      on_event=self.hub.publish, stats_store=self.stats, notifier=self.notifier.notify)

    def state(self):
        cfg = self.view.load()
        scheduler = dict(enabled=cfg.enabled, poll_interval_s=cfg.poll_interval_s, wake_at=cfg.wake_at,
                         stopping=self._pending_disable or getattr(self.runner, 'pending_disable', False),
                         daily_reset_restart=cfg.daily_reset_restart, last_daily_restart_day=cfg.last_daily_restart_day,
                         notify_enabled=cfg.notify_enabled, running=self.runner.is_running,
                         close_action=cfg.close_action, confirm_on_exit=cfg.confirm_on_exit,
                         maintenance_mode=cfg.maintenance_mode, maintenance_reason=cfg.maintenance_reason,
                         maintenance_attempts=cfg.maintenance_attempts, maintenance_backoff_s=cfg.maintenance_backoff_s,
                         maintenance_next_probe=cfg.maintenance_next_probe, maintenance_since=cfg.maintenance_since,
                         idle_action=getattr(cfg, 'idle_action', 'stay_home'), alerts=cfg.alerts,
                         current_task_id=self.runner.current_task_id)
        plugins = [dict(id=k, label=p.label, help_text=p.help_text, verified=p.verified, risk_level=p.risk_level,
                        category=plugin_category(p),
                        tier=get_plugin_tier(p).value, recovery_mode=get_recovery_mode(p).value,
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
        if self.stats is None and (method, path) in (('GET', '/api/ledger/stats'), ('POST', '/api/ledger/reveal')):
            return 503, dict(error='统计库暂不可用')
        if method == 'GET' and path == '/api/ledger/stats':
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
            if len(pairs) > 1:
                raise ValueError(f'{query}: 仅允许一个 period 参数')
            params = dict(pairs)
            check(params, period=str)
            return 200, self.stats.query_stats(params.get('period', 'day'))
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
        if method == 'GET' and path == '/api/diagnostics/bundle':
            data, filename = build_diagnostics_zip(runtime_root=self.store.runtime_root)
            return 200, BinaryResponse(data, 'application/zip', filename)
        if method == 'GET' and path == '/api/config/export':
            cfg = self.view.load()
            return 200, dict(schema_version=1, exported_at=now_local().isoformat(),
                             scheduler={k: getattr(cfg, k) for k in PREFERENCES},
                             tasks={k: cfg.tasks[k] for k, plugin in self.store.plugins.items()
                                    if plugin.risk_level != RiskLevel.FORBIDDEN})
        if method == 'POST' and path == '/api/config/import':
            return self.import_config(body)
        if path == '/api/device/config' and method in ('GET', 'POST'):
            return self.device_config(method, body)
        if method == 'GET' and path == '/api/updater/status':
            return 200, self.update_status
        if method == 'POST' and path == '/api/updater/check':
            check(body)
            return self.check_update()
        if path == '/api/notify':
            if method == 'GET':
                return 200, self.notify_store.load().to_redacted_dict()
            if method == 'POST':
                return self.changed(self.notify_store.update(body).to_redacted_dict())
        if method == 'POST' and path == '/api/notify/test':
            check(body)
            return 200, self.notifier.send_test()
        if method == 'GET' and path == '/api/state':
            return 200, self.state()
        if method == 'GET' and path == '/api/logs':
            return 200, self.hub.logs()
        if method == 'POST':
            if path == '/api/ledger/reveal':
                check(body)
                with self.serialized():
                    result = self.stats.reveal(fallback_ledger=self.ledger.load())
                return self.changed(result)
            if path == '/api/scheduler':
                return self.update_scheduler(body)
            if path == '/api/scheduler/cancel':
                check(body)
                return self.changed(dict(cancelled=self.runner.cancel_current()))
            if path == '/api/scheduler/maintenance/probe':
                return self.probe_maintenance(body)
            if path == '/api/ledger/calibrate':
                return self.calibrate(body)
            if path == '/api/alerts/dismiss':
                check(body, alert_id=str)
                if not body or not body['alert_id'].strip():
                    raise ValueError(f"alert_id={body.get('alert_id')!r} 应为非空字符串")
                self.runner.dismiss_alert(body['alert_id'])
                return self.changed(dict(dismissed=body['alert_id']))
            if match := re.fullmatch('/api/tasks/([^/]+)/(run|settings|reset)', path):
                key, action = match.groups()
                if key not in self.store.plugins:
                    return 404, dict(error=f'未知 task_id={key}')
                if action == 'settings':
                    settings = body.copy()
                    expected = settings.pop('expected_settings', None)
                    if 'expected_settings' in body and not isinstance(expected, dict):
                        raise ValueError(f'expected_settings={expected!r} 应为对象')
                    return self.update(key, self.store.plugins[key].validate_settings(settings), expected)
                if action == 'reset':
                    check(body)
                    self.runner.reset_task(key)
                    return self.changed(dict(task_id=key, reset=True), key)
                return self.run(key, body)
        return 404, dict(error=f'未知路径 {path}')

    def device_config(self, method, body):
        try:
            if method == 'GET':
                try:
                    raw, _ = read_json_with_backup(self.device_path, fallback_to_backup=False)
                except FileNotFoundError:
                    return 200, None
                return 200, device_payload(raw, strict_exclusive=False)
            payload = device_payload(body)
            with self.serialized():
                write_json_atomic(self.device_path, payload)
            return 200, payload
        except OSError as exc:
            return 500, dict(error=f'设备配置读写失败：{exc}')

    def check_update(self):
        if not self.update_lock.acquire(blocking=False):
            return 409, dict(error='版本检查正在进行')
        timeout = updater.DEFAULT_UPDATE_TIMEOUT_S
        failed = dict(current_version=__version__, checked=True, ok=False, has_update=False, latest_version='')
        results = []

        def fetch():
            try:
                results.append(updater.check_for_update(__version__, timeout_s=timeout))
            except (OSError, updater.UpdateError, ValueError) as exc:
                results.append(updater.UpdateCheckResult(False, __version__, error=str(exc)))
            finally:
                self.update_lock.release()

        # 发布信息和摘要可能分别发起请求，HTTP 层还需限制总等待时间。
        worker = Thread(target=fetch, daemon=True)
        worker.start()
        worker.join(timeout=timeout)
        if not results:
            status = dict(failed, error='版本检查超时或中断')
        elif not results[0].ok:
            status = dict(failed, error=results[0].error or '版本检查失败')
        else:
            result = results[0]
            status = dict(failed, ok=True, has_update=result.has_update, latest_version=result.latest_version, error='')
        self.update_status = status
        return 200, status

    def probe_maintenance(self, body):
        check(body, **{'async': bool})
        if self.runner.current_task_id is not None:
            return 409, dict(error='当前有任务运行中，暂不可立即重探')
        if not body.get('async', False):
            return self.changed(self.runner.probe_maintenance_now())

        def execute():
            try:
                self.changed(self.runner.probe_maintenance_now())
            except DeviceLeaseError as exc:
                self.hub.publish('error', dict(task_id=None, error=str(exc)))
        Thread(target=execute, daemon=True).start()
        return 202, dict(probing=True)

    def changed(self, result, key=None):
        self.hub.publish('state_changed', dict(task_id=key))
        return 200, result

    @contextmanager
    def serialized(self):
        # 与任务结算共用读改写边界，避免覆盖新配置或扣款。
        if not self.runner._serial.acquire(timeout=2):
            raise DeviceLeaseError('调度器忙，请稍后重试')
        try:
            yield
        finally:
            self.runner._serial.release()

    def calibrate(self, body):
        check(body, tp=int, rp=int)
        if not body:
            raise ValueError('至少提供 tp 或 rp')
        for key, limit in (('tp', 200), ('rp', 20)):
            if key in body and not 0 <= body[key] <= limit:
                raise ValueError(f'{key}={body[key]} 应在 0..{limit}')
        with self.serialized():
            now = now_local()
            if 'tp' in body:
                snapshot = self.ledger.observe_tp(body['tp'], now=now)
            if 'rp' in body:
                snapshot = self.ledger.observe_rp(body['rp'], now=now)
        return self.changed(snapshot)

    def import_config(self, body):
        with self.control:
            if not isinstance(body, dict):
                raise ValueError('配置应为对象')
            check(body, schema_version=int, exported_at=str, scheduler=dict, tasks=dict)
            if body.get('schema_version') != 1 or not {'scheduler', 'tasks'} <= body.keys():
                raise ValueError('配置必须包含 schema_version=1、scheduler 和 tasks')
            if 'exported_at' in body:
                try:
                    datetime.fromisoformat(body['exported_at'])
                except ValueError as exc:
                    raise ValueError('exported_at 应为 ISO 日期时间') from exc
            prefs = body['scheduler']
            self.validate_scheduler(prefs)
            tasks = {}
            for key, raw in body['tasks'].items():
                plugin = self.store.plugins.get(key)
                if plugin is None or plugin.risk_level == RiskLevel.FORBIDDEN:
                    raise ValueError(f'tasks.{key} 未知或禁止导入')
                if not isinstance(raw, dict):
                    raise ValueError(f'tasks.{key} 应为对象')
                try:
                    tasks[key] = plugin.validate_settings(raw)
                except (TypeError, KeyError, ValueError) as exc:
                    raise ValueError(f'tasks.{key} 配置非法：{exc}') from exc
            with self.serialized():
                cfg = replace(self.view.load(), **prefs)
                cfg.tasks.update(tasks)
                saved = self.save_preferences(cfg)
                if any(getattr(saved, k) != prefs[k] for k in prefs) or any(saved.tasks[k] != tasks[k] for k in tasks):
                    return 409, dict(error='配置已被后台更新，请刷新后重试')
            return self.changed(dict(imported=True))

    def save_preferences(self, cfg, *, calibrate_day=False):
        self.store.save_config_only(cfg, keep_backup=True)
        # 旧接口允许显式校准跨日标记；它不是可导入的用户偏好。
        if calibrate_day:
            self.store.save_state_only(cfg)
        return self.view.load()

    @staticmethod
    def validate_scheduler(body, **extra):
        check(body, **PREFERENCES, **extra)
        if 'idle_action' in body and body['idle_action'] not in ('stay_home', 'close_game'):
            raise ValueError(f"idle_action={body['idle_action']!r} 应为 stay_home 或 close_game")
        if 'close_action' in body and body['close_action'] not in ('exit', 'tray'):
            raise ValueError(f"close_action={body['close_action']!r} 应为 exit 或 tray")
        if 'poll_interval_s' in body and not 1 <= body['poll_interval_s'] <= 86400:
            raise ValueError(f"poll_interval_s={body['poll_interval_s']} 应在 1..86400")
        if day := body.get('last_daily_restart_day'):
            try:
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError(day)
            except ValueError as exc:
                raise ValueError(f'last_daily_restart_day={day!r} 应为空串或合法 YYYY-MM-DD') from exc
    def update_scheduler(self, body):
        self.validate_scheduler(body, enabled=bool, last_daily_restart_day=str)
        if body.get('enabled') is not False:
            return self.update(None, body)
        # 普通更新可能持有 control 等待任务结算，不能让它挡住急停。
        self._stop_gen += 1
        self._pending_disable = True
        self.runner.request_stop()
        if not self.control.acquire(timeout=2):
            return 202, dict(stopping=True)
        try:
            scope = self.store.disabling.set('last_daily_restart_day' not in body)
            try:
                if not self.runner.stop_and_disable(**body):
                    return 202, dict(stopping=True)
            finally:
                self.store.disabling.reset(scope)
            self._pending_disable = False
            saved = self.view.load()
            return self.changed({k: getattr(saved, k) for k in body})
        finally:
            self.control.release()

    def update(self, key, values, expected=None):
        if not key and values.get('enabled') is False:
            return self.update_scheduler(values)
        with self.control:
            with self.serialized():
                cfg = self.view.load()
                if key:
                    if expected is not None and cfg.tasks[key] != expected:
                        return 409, dict(error='配置已被后台更新，请刷新后重试')
                    cfg.tasks[key] = values
                else:
                    for field, value in values.items(): setattr(cfg, field, value)
                saved = self.save_preferences(cfg, calibrate_day=not key and 'last_daily_restart_day' in values)
                values = saved.tasks[key] if key else {k: getattr(saved, k) for k in values}
            # 关闭超时时磁盘仍可能是启用态，普通保存绝不能据此重启。
            if not key and values.get('enabled') is True:
                self.runner.start()
                self._pending_disable = False
            return self.changed(values, key)

    def run(self, key, body):
        check(body, allow_unverified=bool, **{'async': bool})
        allow = body.get('allow_unverified', False)
        if reason := refusal(self.store.plugins[key], allow):
            raise PermissionError(reason)
        lease = read_lease_info(runtime_root=self.store.runtime_root)
        # 携带 acquired_at 才能识别 PID 复用：重启后陈旧租约的 PID 可能属于任意活进程，
        # 否则手动运行会被"设备占用"永久拒绝，直到调度器下一次抢锁回收。
        if lease and is_pid_alive(lease.pid, acquired_at=lease.acquired_at):
            raise DeviceLeaseError(f'设备占用：{lease}')
        if not body.get('async', True):
            return 200, self.runner.run_task_now(key, allow_unverified=allow)
        epoch = self._stop_gen
        generation = getattr(self.runner, 'stop_generation', 0)
        options = dict(allow_unverified=allow)
        if 'generation' in signature(self.runner.run_task_now).parameters:
            options['generation'] = generation

        def execute():
            try:
                if epoch != self._stop_gen or generation != getattr(self.runner, 'stop_generation', 0):
                    return
                self.runner.run_task_now(key, **options)
            except (PermissionError, DeviceLeaseError) as exc:
                self.hub.publish('error', dict(task_id=key, error=str(exc)))
        Thread(target=execute, daemon=True).start()
        return 202, dict(task_id=key)
