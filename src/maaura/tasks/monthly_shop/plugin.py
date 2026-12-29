from maaura.core.clock import game_month_key, next_game_month_reset
from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.monthly_shop.screens import SHOPS, SPECS


class MonthlyShopPlugin:
    category = TaskCategory.MONTHLY
    id, label = 'monthly_shop', '月度商店'
    help_text = '按月度周期仅使用好友Pt/四叶草/蹄铁等免费代用币兑换白名单转蛋券，绝不花宝石'
    verified = True
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.TRANSACTION_VERIFY
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=False, shop='friend_pt', whitelist='培育賽馬娘轉蛋券,支援卡片轉蛋券')

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'settings={raw!r}，期望字段 {list(defaults)}')
        for k, v in defaults.items():
            if type(raw[k]) is not type(v):
                raise ValueError(f'{k}={raw[k]!r}，期望 {type(v).__name__}')
        if raw['shop'] not in SHOPS:
            raise ValueError(f"shop={raw['shop']!r}，期望 {list(SHOPS)}")
        return raw.copy()

    def settings_schema(self):
        options = [dict(value=k, label=v[0]) for k,v in SHOPS.items()]
        return [dict(key='enabled', type='bool', label='启用'), dict(key='dry_run', advanced=True, type='bool', label='仅预览'),
                dict(key='shop', type='select', label='商店', options=options),
                dict(key='whitelist', type='str', label='商品白名单（逗号分隔）')]

    def screens(self):
        return tuple(SPECS.values())

    def can_schedule(self, state, settings, now):
        if not settings['enabled'] or not settings['whitelist'].strip(' ,，'):
            return ScheduleDecision(False, '未启用或白名单为空', next_game_month_reset(now))
        if 'payload' in state and state['payload'].get('cleared') == [game_month_key(now), settings['shop'], settings['whitelist']]:
            return ScheduleDecision(False, '本月已兑清', next_game_month_reset(now))
        return ScheduleDecision(True)

    def run(self, ctx):
        from maaura.tasks.monthly_shop.runner import run_monthly_shop
        return run_monthly_shop(ctx)
