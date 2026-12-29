from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskPlugin, TaskTier
from maaura.tasks.legend_race.screens import SCREENS


class LegendRacePlugin(TaskPlugin):
    category = TaskCategory.DAILY
    id = 'legend_race'
    label = '每日传奇竞赛'
    help_text = '仅使用免费每日传奇竞赛券，支持优先首个或按名称定向挑战'
    verified = False
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=True, mode='first_new', target_name='',
                    failed_skip='', retry_skipped_on_cycle=True)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if isinstance(raw, dict):
            raw = {k: defaults[k] for k in ('failed_skip', 'retry_skipped_on_cycle')} | raw
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'legend_race={raw!r}，期望字段 {tuple(defaults)}')
        for key, value in defaults.items():
            if type(raw[key]) is not type(value):
                raise ValueError(f'{key}={raw[key]!r}，期望 {type(value).__name__}')
        if raw['mode'] not in ('first_new', 'target_name'):
            raise ValueError(f"mode={raw['mode']!r}，期望 first_new 或 target_name")
        if raw['mode'] == 'target_name' and not raw['target_name'].strip():
            raise ValueError(f"target_name={raw['target_name']!r}，期望非空名称")
        return raw.copy()

    def settings_schema(self):
        return [dict(key='enabled', type='bool', label='启用', help=self.help_text),
                dict(key='dry_run', advanced=True, type='bool', label='演练', help='出赛确认前停手'),
                dict(key='mode', type='select', label='挑战模式', help='仅查找当前可见列表', options=[
                    dict(value='first_new', label='优先未首通'), dict(value='target_name', label='指定名称')]),
                dict(key='target_name', type='str', label='目标名称', help='指定名称时须精确匹配'),
                {'key': 'failed_skip', 'type': 'str', 'advanced': True, 'label': '败北自动跳过清单（清空即可立即重试）', 'help': '英文逗号分隔'},
                {'key': 'retry_skipped_on_cycle', 'type': 'bool', 'label': '轮换结束后重试', 'help': '清空跳过清单'}]

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and self.verified)

    def run(self, ctx):
        from maaura.tasks.legend_race.runner import run_legend_race
        return run_legend_race(ctx, plugin=self)
