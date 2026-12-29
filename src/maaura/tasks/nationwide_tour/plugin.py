from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.nationwide_tour import screens as s

MODES = {'venue_mode': {'auto': '自动（默认前三）', 'sequence': '顺序轮换', 'specific': '指定场地（多选）'},
         'member_mode': {'random': '随机', 'lowest_bond': '亲密度最低 5 名'}}


class NationwideTourPlugin:
    category = TaskCategory.IDLE
    id, label = 'nationwide_tour', '全国巡演'
    help_text = '零消耗自动领取到期巡演并派发新巡演，按实际结束时刻精准等待；绝不使用 TP 缩短时间'
    verified, risk_level = True, RiskLevel.READ_ONLY
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER

    def default_settings(self):
        return dict(enabled=False, dry_run=False, auto_claim=True, auto_start=True,
                    venue_mode='auto', venues=[], member_mode='random', venue_seq_index=0)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        required = {'enabled', 'dry_run', 'auto_claim', 'auto_start'}
        if not isinstance(raw, dict) or not required <= raw.keys() <= defaults.keys() | {'venue'}:
            raise ValueError(f'settings={raw!r}，必需 {required}，仅允许 {tuple(defaults)} 或旧版 venue')
        raw = raw.copy()
        if 'venue' in raw:
            venue = raw.pop('venue')
            if type(venue) is not str or venue not in ('auto', *s.VENUES):
                raise ValueError(f'venue={venue!r}，应为 auto 或 {s.VENUES}')
            if 'venue_mode' not in raw and venue != 'auto':
                raw.update(venue_mode='specific', venues=[venue])
        elif 'venue_mode' not in raw:
            raise ValueError('缺少 venue_mode 或旧版 venue')
        for key, value in raw.items():
            if key == 'venues':
                if not isinstance(value, list) or any(v not in s.VENUES for v in value) or len(set(value)) != len(value):
                    raise ValueError(f'venues={value!r}，应为 {s.VENUES} 中不重复的场地列表')
            elif key in MODES:
                if type(value) is not str or value not in MODES[key]:
                    raise ValueError(f'{key}={value!r}，应为 {tuple(MODES[key])}')
            elif key == 'venue_seq_index':
                if type(value) is not int or not 0 <= value < len(s.VENUES):
                    raise ValueError(f'{key}={value!r}，应为 0 至 {len(s.VENUES)-1} 的整数')
            elif type(value) is not bool:
                raise ValueError(f'{key}={value!r}，应为 bool')
        cfg = defaults | raw
        if cfg['venue_mode'] == 'specific' and not cfg['venues']:
            raise ValueError('venue_mode=specific，venues=[]，应至少选择一个场地')
        return cfg

    def settings_schema(self):
        flags = dict(enabled='启用', dry_run='开始或领取前停手', auto_claim='领取奖励', auto_start='派发巡演')
        fields = [dict(key=k, type='bool', label=v, advanced=k == 'dry_run') for k, v in flags.items()]
        for key, label in (('venue_mode', '场地模式'), ('member_mode', '选人策略')):
            fields.append(dict(key=key, type='select', label=label, options=[
                dict(value=v, label=text) for v, text in MODES[key].items()]))
        fields.insert(-1, dict(key='venues', type='multi_select', label='指定场地', options=[
            dict(value=v, label=v) for v in s.VENUES]))
        fields.append(dict(key='venue_seq_index', type='int', label='轮换游标', min=0,
                           max=len(s.VENUES)-1, advanced=True))
        return fields

    def screens(self):
        return s.TEMPLATES

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and self.verified)

    def run(self, ctx):
        from maaura.tasks.nationwide_tour.runner import run_nationwide_tour
        return run_nationwide_tour(ctx)
