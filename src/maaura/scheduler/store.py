from datetime import date
from dataclasses import asdict
from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.clock import format_iso, parse_iso
from maaura.core.paths import scheduler_config_path
from maaura.scheduler.models import SchedulerConfig, TaskRuntimeState
from maaura.tasks._base import TaskStatus
from maaura.scheduler.policy import MAINTENANCE_INITIAL_BACKOFF_S, MAINTENANCE_MAX_BACKOFF_S
from maaura.tasks.registry import list_plugins

_CONFIG_DATES = ('wake_at', 'maintenance_next_probe', 'maintenance_since')


def _validate_config(cfg):
    if cfg.idle_action not in ('stay_home', 'close_game'):
        raise ValueError(f'idle_action={cfg.idle_action!r} 应为 stay_home 或 close_game')
    for name, default in asdict(SchedulerConfig()).items():
        value = getattr(cfg, name)
        if default is not None and type(value) is not type(default):
            raise ValueError(f'{name}={value!r} 应为 {type(default).__name__}')
    day = cfg.last_daily_restart_day
    if day:
        try:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError(day)
        except ValueError as exc:
            raise ValueError(f'last_daily_restart_day={day!r} 应为空串或合法 YYYY-MM-DD') from exc
    if type(cfg.maintenance_attempts) is not int or cfg.maintenance_attempts < 0:
        raise ValueError(f'{cfg.maintenance_attempts=} 应为非负整数')
    delay = cfg.maintenance_backoff_s
    if type(delay) is not int or not MAINTENANCE_INITIAL_BACKOFF_S <= delay <= MAINTENANCE_MAX_BACKOFF_S:
        raise ValueError(f'maintenance_backoff_s={delay!r} 应为 300..1800 的整数')


def _dates(data, convert, *keys):
    for key in keys:
        if key in data and data[key] is not None:
            data[key] = convert(data[key])
    return data

class SchedulerStore:
    def __init__(self, plugins=None, *, runtime_root=None):
        self.plugins = {p.id: p for p in (list_plugins() if plugins is None else plugins)}
        self.runtime_root = runtime_root
        self.path = scheduler_config_path(runtime_root)

    def load(self) -> SchedulerConfig:
        try:
            raw, backup = read_json_with_backup(self.path)
        except FileNotFoundError:
            raw, backup = {}, False
        if not isinstance(raw, dict):
            raise ValueError(f'scheduler={raw!r} 应为对象')
        for legacy in ('degraded', 'degraded_reason', 'recovery_timestamps'):
            raw.pop(legacy, None)
        archive = raw.pop('_orphaned', {})
        cfg = SchedulerConfig(**_dates(raw, parse_iso, *_CONFIG_DATES), orphaned=archive)
        _validate_config(cfg)
        if cfg.close_action not in ('exit', 'tray'):
            raise ValueError(f'close_action={cfg.close_action!r} 应为 exit 或 tray')
        if cfg.schema_version != 1 or not 1 <= cfg.poll_interval_s <= 86400:
            raise ValueError(f'{cfg.schema_version=} 应为1，{cfg.poll_interval_s=} 应在1..86400')
        for alert in cfg.alerts:
            fields = ('id', 'task_id', 'level', 'message', 'created_at')
            if not isinstance(alert, dict) or not all(isinstance(alert.get(k), str) for k in fields):
                raise ValueError(f'alerts={alert!r} 期望字符串字段 {fields}')
            parse_iso(alert['created_at'])
        unknown = (cfg.tasks.keys() | cfg.task_states.keys()) - self.plugins.keys()
        for key in unknown:
            archive[key] = {k: raw[k].pop(key) for k in ('tasks', 'task_states') if k in raw and key in raw[k]}
        for key, plugin in self.plugins.items():
            settings = cfg.tasks[key] if key in cfg.tasks else plugin.default_settings()
            cfg.tasks[key] = plugin.validate_settings(settings)
            data = _dates(cfg.task_states.get(key, {}), parse_iso, 'next_run', 'last_run')
            if data.get('last_status') is not None:
                data['last_status'] = TaskStatus(data['last_status'])
            state = TaskRuntimeState(**data)
            for name in ('daily_runs', 'consecutive_failures'):
                count = getattr(state, name)
                if type(count) is not int or count < 0:
                    raise ValueError(f'{key}.{name}={count!r} 应为非负整数')
            cfg.task_states[key] = state
        if unknown or backup:
            self.save(cfg, keep_backup=not backup)
        return cfg

    def save(self, config: SchedulerConfig, *, keep_backup=True):
        _validate_config(config)
        raw = _dates(asdict(config), format_iso, *_CONFIG_DATES)
        raw['_orphaned'] = raw.pop('orphaned')
        for state in raw['task_states'].values():
            _dates(state, format_iso, 'next_run', 'last_run')
        write_json_atomic(self.path, raw, keep_backup=keep_backup)
