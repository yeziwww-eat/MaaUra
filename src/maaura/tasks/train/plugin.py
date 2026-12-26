from maaura.tasks._base import RiskLevel, ScheduleDecision
from maaura.tasks.train.screens import SCREENS


class TrainPlugin:
    id, label = 'train', '育成（开局与结算）'
    help_text = '支持第 11 剧本无人岛与第 1 剧本 URA，默认演练拦截扣 TP，含结算、买技能与 340 上限防护。'
    verified = False
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=True, daily_limit=3, scenario='island_11', tp_cost=15,
                    buy_skills=True, hall_limit_policy='stop', confirm_grace_s=25)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() - defaults.keys():
            raise ValueError(f'train={raw!r} 应为仅含 {tuple(defaults)} 字段的字典')
        data = defaults | raw
        for k, v in data.items():
            if type(v) is not type(defaults[k]):
                raise ValueError(f'{k}={v!r} 应为 {type(defaults[k]).__name__}')
        for k, valid, expected in [('daily_limit', 1 <= data['daily_limit'] <= 20, '1..20'),
                                   ('scenario', data['scenario'] in ('island_11', 'ura_1'), 'island_11 或 ura_1'),
                                   ('tp_cost', data['tp_cost'] in (15, 30), '15 或 30'),
                                   ('confirm_grace_s', 1 <= data['confirm_grace_s'] <= 120, '1..120'),
                                   ('hall_limit_policy', data['hall_limit_policy'] in ('stop', 'skip'), 'stop 或 skip')]:
            if not valid:
                raise ValueError(f'{k}={data[k]!r} 应为 {expected}')
        return data

    def settings_schema(self):
        return [
            dict(key='enabled', label='启用育成', type='bool'),
            dict(key='dry_run', label='仅演练，不消耗 TP', type='bool'),
            dict(key='daily_limit', label='每日执行上限', type='int', min=1, max=20),
            dict(key='scenario', label='育成剧本', type='select', options=[
                dict(label='第 11 剧本 · 歡迎來到無人島', value='island_11'),
                dict(label='第 1 剧本 · 新設立！URA 決勝系列賽', value='ura_1')], help='选择开局目标剧本'),
            dict(key='tp_cost', label='单次 TP 消耗', type='select', options=[
                dict(label='15 TP（半体活动）', value=15), dict(label='30 TP（常规）', value=30)],
                help='必须与最后确认页实扣 TP 一致，否则拒点'),
            dict(key='buy_skills', label='结算时购买技能', type='bool'),
            dict(key='hall_limit_policy', label='殿堂已满时', type='select', options=[
                dict(label='停手待人工处理', value='stop'), dict(label='跳过本次育成', value='skip')]),
            dict(key='confirm_grace_s', label='确认后等待时间（秒）', type='int', min=5, max=120),
        ]

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and state['daily_runs'] < settings['daily_limit'],
                                '检查启用状态及每日额度')

    def run(self, ctx):
        from maaura.tasks.train.runner import run_train
        return run_train(ctx)
