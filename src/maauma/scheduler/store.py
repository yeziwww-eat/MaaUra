from dataclasses import asdict
from maauma.core.atomic_io import read_json_with_backup, write_json_atomic
from maauma.core.clock import format_iso, parse_iso
from maauma.core.paths import scheduler_config_path
from maauma.scheduler.models import SchedulerConfig, TaskRuntimeState
from maauma.tasks._base import TaskStatus
from maauma.tasks.registry import list_plugins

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
        archive = raw.pop('_orphaned', {})
        cfg = SchedulerConfig(**_dates(raw, parse_iso, 'wake_at'), orphaned=archive)
        for name, default in asdict(SchedulerConfig()).items():
            value = getattr(cfg, name)
            if default is not None and type(value) is not type(default):
                raise ValueError(f'{name}={value!r} 应为 {type(default).__name__}')
        if cfg.schema_version != 1 or not 1 <= cfg.poll_interval_s <= 86400:
            raise ValueError(f'{cfg.schema_version=} 应为1，{cfg.poll_interval_s=} 应在1..86400')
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
        raw = _dates(asdict(config), format_iso, 'wake_at')
        raw['_orphaned'] = raw.pop('orphaned')
        for state in raw['task_states'].values():
            _dates(state, format_iso, 'next_run', 'last_run')
        write_json_atomic(self.path, raw, keep_backup=keep_backup)
