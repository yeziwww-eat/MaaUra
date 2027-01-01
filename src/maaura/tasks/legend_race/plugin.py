from maaura.tasks._base import (
    RecoveryMode,
    RiskLevel,
    ScheduleDecision,
    TaskCategory,
    TaskPlugin,
    TaskTier,
)
from maaura.tasks.legend_race.screens import SCREENS

CHARACTERS = ('勝利獎券', '重砲', '目白麥昆', '小栗帽', '東海帝皇', '美浦波旁')
MODES = {'first_new': '仅未首通 NEW', 'sequence': '顺序轮换', 'target_name': '指定角色'}


class LegendRacePlugin(TaskPlugin):
    category = TaskCategory.DAILY
    id = 'legend_race'
    label = '每日传奇竞赛'
    help_text = '仅使用免费每日传奇竞赛券，在当前可见列表中选择未首通、顺序轮换或指定角色'
    verified = True
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=False, mode='first_new', target_name='',
                    target_preset='', sequence_cursor=0, failed_skip='', retry_skipped_on_cycle=True)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if isinstance(raw, dict):
            optional = ('target_preset', 'sequence_cursor', 'failed_skip', 'retry_skipped_on_cycle')
            raw = {k: defaults[k] for k in optional} | raw
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'legend_race={raw!r}，期望字段 {tuple(defaults)}')
        for key, value in defaults.items():
            if type(raw[key]) is not type(value):
                raise ValueError(f'{key}={raw[key]!r}，期望 {type(value).__name__}')
        if raw['mode'] not in MODES:
            raise ValueError(f"mode={raw['mode']!r}，期望 {tuple(MODES)}")
        if raw['sequence_cursor'] < 0:
            raise ValueError(f"sequence_cursor={raw['sequence_cursor']!r}，期望非负整数")
        if raw['target_preset'] not in ('', *CHARACTERS):
            raise ValueError(f"target_preset={raw['target_preset']!r}，期望留空或 {CHARACTERS}")
        if raw['mode'] == 'target_name' and not (raw['target_preset'] or raw['target_name'].strip()):
            raise ValueError(f"target_name={raw['target_name']!r}，期望非空名称")
        return raw.copy()

    def settings_schema(self):
        return [dict(key='enabled', type='bool', label='启用', help=self.help_text),
                dict(key='dry_run', advanced=True, type='bool', label='演练', help='出赛确认前停手'),
                dict(key='mode', type='select', label='挑战模式', help='仅查找当前可见列表',
                     options=[dict(value=k, label=v) for k, v in MODES.items()]),
                dict(key='target_preset', type='select', label='指定角色', help='选择自定义时使用下方名称',
                     options=[dict(value='', label='自定义'), *[dict(value=n, label=n) for n in CHARACTERS]]),
                dict(key='target_name', type='str', label='自定义名称', help='须精确匹配'),
                dict(key='sequence_cursor', type='int', advanced=True, label='轮换游标', min=0,
                     help='下一场从第几项开始，0 表示第一项'),
                {'key': 'failed_skip', 'type': 'str', 'advanced': True, 'label': '败北自动跳过清单（清空即可立即重试）', 'help': '英文逗号分隔'},
                {'key': 'retry_skipped_on_cycle', 'type': 'bool', 'label': '轮换结束后重试', 'help': '清空跳过清单'}]

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and self.verified)

    def run(self, ctx):
        from maaura.tasks.legend_race.runner import run_legend_race
        return run_legend_race(ctx, plugin=self)
