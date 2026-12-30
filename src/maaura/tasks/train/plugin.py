from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.train.scenarios import VALID_SCENARIO_IDS, scenario_options
from maaura.tasks.train.screens import SCREENS


OPENING = {
    'auto_policy': ('自主训练方针', {'keep': '保持当前', 'balance': '平衡', 'stamina': '持久力', 'sprint': '短距离'}),
    'inherit_mode': ('继承选择', {'keep': '保持当前', 'auto': '自动选择（不租借）',
                               'auto_with_rental': '自动选择（包含好友租借，会消耗金币）', 'clear': '重置'}),
    'support_deck': ('支援牌组', {0: '保持当前', **{n: f'牌组 {n}' for n in range(1, 11)}}),
    'schedule_mode': ('参赛行程表', {'auto_load': '自动载入', 'skip': '跳过载入',
                                  **{f'slot_{n}': f'我的赛程表 {n}' for n in range(1, 6)}}),
}


FILTERS = {
    'hall_filter_surface': ('場地資質', ('草地', '沙地')),
    'hall_filter_distance': ('距離資質', ('短距離', '一哩', '中距離', '長距離')),
    'hall_filter_style': ('腳質資質', ('領頭', '前列', '居中', '後追')),
    'hall_filter_basic_factors': ('基礎能力因子', ('速度', '持久力', '力量', '意志力', '智力')),
    'hall_filter_favorite': ('我的最愛', ('未設定',)),
    'hall_filter_memo': ('備忘錄', ('設定中', '未設定')),
}
STARS = ('不限制★', '★★以上', '★★★')


class TrainPlugin:
    id, label = 'train', '育成（开局与结算）'
    help_text = '支持全部 11 个固定剧本，latest 自动选择最新剧本（含后续新增）。演练模式拦截扣 TP，含结算、买技能与 340 上限防护。'
    category = TaskCategory.IDLE
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER
    verified = True
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=False, daily_limit=3, scenario='island_11', tp_cost=15,
                    inherit_mode='keep', support_deck=0, schedule_mode='auto_load', auto_policy='keep',
                    buy_skills=True, hall_limit_policy='stop', confirm_grace_s=25, hall_retire_count=1,
                    hall_filter_star=STARS[0], hall_filter_expected_count=0, **{k: [] for k in FILTERS})

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() - defaults.keys():
            raise ValueError(f'train={raw!r} 应为仅含 {tuple(defaults)} 字段的字典')
        data = defaults | raw
        for k, v in data.items():
            if type(v) is not type(defaults[k]):
                raise ValueError(f'{k}={v!r} 应为 {type(defaults[k]).__name__}')
        for k, valid, expected in [('daily_limit', 1 <= data['daily_limit'] <= 20, '1..20'),
                                   ('scenario', data['scenario'] in VALID_SCENARIO_IDS, sorted(VALID_SCENARIO_IDS)),
                                   ('tp_cost', data['tp_cost'] in (15, 30), '15 或 30'),
                                   ('confirm_grace_s', 1 <= data['confirm_grace_s'] <= 120, '1..120'),
                                   ('hall_retire_count', 1 <= data['hall_retire_count'] <= 20, '1..20'),
                                   ('hall_filter_expected_count', 0 <= data['hall_filter_expected_count'] <= 340, '0..340'),
                                   ('hall_filter_star', data['hall_filter_star'] in STARS, STARS),
                                   ('hall_limit_policy', data['hall_limit_policy'] in ('stop', 'skip', 'auto', 'filter'),
                                    'stop / skip / auto / filter')]:
            if not valid:
                raise ValueError(f'{k}={data[k]!r} 应为 {expected}')
        for key, (_, choices) in OPENING.items():
            if data[key] not in choices:
                raise ValueError(f'{key}={data[key]!r} 应为 {tuple(choices)}')
        for key, (_, options) in FILTERS.items():
            values = data[key]
            if any(type(v) is not str or v not in options for v in values) or len(values) != len(set(values)):
                raise ValueError(f'{key}={values!r} 应为 {options} 的无重复列表')
        if data['hall_limit_policy'] == 'filter' and not any(data[k] for k in FILTERS):
            raise ValueError('筛选退役至少需勾选 1 项筛选条件')
        return data

    def settings_schema(self):
        return [
            dict(key='enabled', label='启用育成', type='bool'),
            dict(key='dry_run', advanced=True, label='仅演练，不消耗 TP', type='bool'),
            dict(key='daily_limit', label='每日执行上限', type='int', min=1, max=20),
            dict(key='scenario', label='育成剧本', type='select', options=scenario_options(),
                 help='选择固定剧本，或自动选择最后一页的最新剧本'),
            *(dict(key=k, label=label, type='select', options=[dict(value=v, label=t) for v, t in choices.items()])
              for k, (label, choices) in OPENING.items()),
            dict(key='tp_cost', label='单次 TP 消耗', type='select', options=[
                dict(label='15 TP（半体活动）', value=15), dict(label='30 TP（常规）', value=30)],
                help='必须与最后确认页实扣 TP 一致，否则拒点'),
            dict(key='buy_skills', label='结算时购买技能', type='bool'),
            dict(key='hall_limit_policy', label='殿堂已满时', type='select', options=[
                dict(label='停手待人工处理', value='stop'), dict(label='跳过本次育成', value='skip'),
                dict(label='自动退役非编组最低分（不排除收藏）', value='auto'),
                dict(label='筛选退役·保护种马', value='filter')]),
            *(dict(key=k, label=label, type='multi_select', visible_when={'hall_limit_policy': ['filter']},
                   options=[dict(label=v, value=v) for v in options]) for k, (label, options) in FILTERS.items()),
            dict(key='hall_filter_star', label='基礎能力因子星級', type='select', visible_nonempty='hall_filter_basic_factors',
                 options=[dict(label=v, value=v) for v in STARS], visible_when={'hall_limit_policy': ['filter']}),
            dict(key='hall_retire_count', label='单次最多退役数量', type='int', min=1, max=20,
                 visible_when={'hall_limit_policy': ['auto', 'filter']}),
            dict(key='hall_filter_expected_count', label='预期筛选命中数（0不限）', type='int', min=0, max=340,
                 visible_when={'hall_limit_policy': ['filter']}),
            dict(key='confirm_grace_s', advanced=True, label='确认后等待时间（秒）', type='int', min=5, max=120),
        ]

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and state['daily_runs'] < settings['daily_limit'],
                                '检查启用状态及每日额度')

    def run(self, ctx):
        from maaura.tasks.train.runner import run_train
        return run_train(ctx)
