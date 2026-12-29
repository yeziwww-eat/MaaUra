import re

from maaura.core.clock import game_month_key, next_game_month_reset
from maaura.core.text_norm import normalize_for_match as norm
from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.monthly_shop.screens import SHOPS, SPECS


ITEMS = ('培育賽馬娘轉蛋券', '支援卡片轉蛋券', '彩虹結晶片', '金結晶片', '女神像')
ITEM_ALIASES = {norm('彩虹結晶碎片'): '彩虹結晶片', norm('黃金結晶碎片'): '金結晶片'}


class MonthlyShopPlugin:
    category = TaskCategory.MONTHLY
    id, label = 'monthly_shop', '月度商店'
    help_text = '按勾选顺序每店最多兑换一笔白名单商品，仅使用好友Pt/四叶草/蹄铁等免费代用币，绝不花宝石'
    verified = True
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.TRANSACTION_VERIFY
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=False, shops=['friend_pt'], whitelist_items=list(ITEMS[:2]))

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict):
            raise ValueError(f'settings={raw!r}，期望字典')
        raw = raw.copy()
        for old, key in [('shop', 'shops'), ('whitelist', 'whitelist_items')]:
            if old not in raw:
                continue
            value = raw.pop(old)
            if not isinstance(value, str) or key in raw and raw[key] != defaults[key]:
                raise ValueError(f'{old}={value!r}，期望旧版字符串且不与 {key} 冲突')
            raw[key] = [value] if old == 'shop' else [v.strip() for v in re.split('[,，]', value) if v.strip()]
        if raw.keys() != defaults.keys():
            raise ValueError(f'settings={raw!r}，期望字段 {list(defaults)}')
        for k, v in defaults.items():
            if type(raw[k]) is not type(v):
                raise ValueError(f'{k}={raw[k]!r}，期望 {type(v).__name__}')
        for key, options in [('shops', SHOPS), ('whitelist_items', ITEMS)]:
            values = raw[key]
            choices = {norm(v): v for v in options}
            if key == 'whitelist_items':
                choices.update(ITEM_ALIASES)
            if any(not isinstance(v, str) or norm(v) not in choices for v in values):
                raise ValueError(f'{key}={values!r}，期望 {list(options)} 中的选项')
            raw[key] = [choices[norm(v)] for v in values]
            if len(set(raw[key])) != len(values):
                raise ValueError(f'{key}={values!r}，期望不重复选项')
        return raw

    def settings_schema(self):
        options = [dict(value=k, label=v[0]) for k,v in SHOPS.items()]
        return [dict(key='enabled', type='bool', label='启用'), dict(key='dry_run', advanced=True, type='bool', label='仅预览'),
                dict(key='shops', type='multi_select', label='商店', options=options),
                {'key': 'whitelist_items', 'type': 'multi_select', 'label': '商品白名单',
                 'options': [dict(value=v, label=v) for v in ITEMS]}]

    def screens(self):
        return tuple(SPECS.values())

    def can_schedule(self, state, settings, now):
        settings = self.validate_settings(settings)
        if not settings['enabled'] or not settings['shops'] or not settings['whitelist_items']:
            return ScheduleDecision(False, '未启用或白名单为空', next_game_month_reset(now))
        key = [game_month_key(now), settings['shops'], settings['whitelist_items']]
        if 'payload' in state and state['payload'].get('cleared') == key:
            return ScheduleDecision(False, '本月已兑清', next_game_month_reset(now))
        return ScheduleDecision(True)

    def run(self, ctx):
        from maaura.tasks.monthly_shop.runner import run_monthly_shop
        return run_monthly_shop(ctx)
