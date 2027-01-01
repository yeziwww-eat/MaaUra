from dataclasses import asdict
from datetime import date

from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.clock import format_iso, parse_iso
from maaura.core.paths import scheduler_config_path, task_state_path
from maaura.scheduler.models import SchedulerConfig, TaskRuntimeState
from maaura.scheduler.policy import MAINTENANCE_INITIAL_BACKOFF_S, MAINTENANCE_MAX_BACKOFF_S
from maaura.tasks._base import TaskStatus
from maaura.tasks.registry import list_plugins

_CONFIG_DATES = ('wake_at', 'maintenance_next_probe', 'maintenance_since')
_STATE = {*_CONFIG_DATES, 'maintenance_mode', 'maintenance_reason', 'maintenance_attempts',
          'maintenance_backoff_s', 'last_daily_restart_day', 'alerts', 'task_states'}
_STATIC = {'enabled', 'poll_interval_s', 'notify_enabled', 'idle_action', 'close_action',
           'confirm_on_exit', 'daily_reset_restart', 'tasks', '_orphaned', 'schema_version'}


def _read(path, allowed):
    try:
        raw, backup = read_json_with_backup(path)
    except FileNotFoundError:
        return None, False
    if not isinstance(raw, dict):
        raise ValueError(f'{path.name}={raw!r} 应为对象')
    for legacy in ('degraded', 'degraded_reason', 'recovery_timestamps'):
        raw.pop(legacy, None)
    if extra := raw.keys() - allowed:
        raise ValueError(f'{path.name} 不支持字段 {extra}')
    version = raw.get('schema_version', 1)
    if type(version) is not int or version != 1:
        raise ValueError(f'{path.name}.schema_version={version!r} 应为整数1')
    return raw, backup


def _validate_counts(key, state):
    for name in ('daily_runs', 'weekly_runs', 'monthly_runs', 'consecutive_failures'):
        count = getattr(state, name)
        if type(count) is not int or count < 0:
            raise ValueError(f'{key}.{name}={count!r} 应为非负整数')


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
        self.state_path = task_state_path(runtime_root)

    def load_config_only(self) -> dict:
        raw, _ = _read(self.path, _STATIC | _STATE)
        return {k: v for k, v in (raw or {}).items() if k in _STATIC}

    def load(self) -> SchedulerConfig:
        config, backup = _read(self.path, _STATIC | _STATE)
        raw = config or {}
        runtime, state_backup = _read(self.state_path, _STATE | {'schema_version'})
        legacy = {k: raw.pop(k) for k in raw.keys() & _STATE}
        if legacy and runtime is not None:
            # 旧备份中的运行态不能覆盖更新的独立状态，但仍须拒绝非法配置。
            _validate_config(SchedulerConfig(**_dates(legacy, parse_iso, *_CONFIG_DATES)))
        raw.update(legacy if runtime is None else runtime)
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
            data = cfg.task_states.get(key, {})
            if not isinstance(data, dict):
                raise ValueError(f'task_states.{key}={data!r} 应为对象')
            _dates(data, parse_iso, 'next_run', 'last_run')
            if data.get('last_status') is not None:
                data['last_status'] = TaskStatus(data['last_status'])
            state = TaskRuntimeState(**data)
            _validate_counts(key, state)
            cfg.task_states[key] = state
        # 拆迁先落运行态，避免中断时旧文件已被剥离而新文件尚未写入。
        if state_backup or (legacy and runtime is None):
            self.save_state_only(cfg, keep_backup=not state_backup)
        if unknown or backup or legacy:
            self.save_config_only(cfg, keep_backup=not backup)
        if unknown and runtime is not None and not state_backup:
            self.save_state_only(cfg)
        return cfg

    def save(self, config: SchedulerConfig, *, keep_backup=True):
        self.save_state_only(config, keep_backup=keep_backup)
        self.save_config_only(config, keep_backup=keep_backup)

    def save_config_only(self, config: SchedulerConfig, *, keep_backup=True):
        _validate_config(config)
        raw = {k: getattr(config, k) for k in sorted(_STATIC) if k != '_orphaned'}
        raw['_orphaned'] = config.orphaned
        write_json_atomic(self.path, raw, keep_backup=keep_backup)

    def save_state_only(self, config: SchedulerConfig, *, keep_backup=True):
        _validate_config(config)
        raw = {k: getattr(config, k) for k in sorted(_STATE | {'schema_version'})}
        _dates(raw, format_iso, *_CONFIG_DATES)
        raw['task_states'] = {}
        for key, state in config.task_states.items():
            _validate_counts(key, state)
            raw['task_states'][key] = _dates(asdict(state), format_iso, 'next_run', 'last_run')
        write_json_atomic(self.state_path, raw, keep_backup=keep_backup)
