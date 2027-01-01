from maaura.tasks._base import (
    RecoveryMode,
    RiskLevel,
    ScheduleDecision,
    TaskCategory,
    TaskPlugin,
    TaskTier,
)
from maaura.tasks.daily_gifts.runner import run_daily_gifts
from maaura.tasks.daily_gifts.screens import MISSION_TABS, SCREENS


class DailyGiftsPlugin(TaskPlugin):
    category = TaskCategory.BASE
    id = 'daily_gifts'
    label = '领礼物与任务奖励'
    help_text = '零消耗：在主页面一键领取礼物箱与任务奖励'
    verified = True
    risk_level = RiskLevel.READ_ONLY
    tier = TaskTier.CORE_SAFE
    recovery_mode = RecoveryMode.SESSION_REENTER

    def default_settings(self):
        return dict(enabled=False, claim_gifts=True, claim_missions=True,
                    mission_tabs=list(MISSION_TABS), cooldown_hours=0)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() - defaults.keys():
            raise ValueError(f'settings={raw!r}，期望仅含 {list(defaults)} 的字典')
        for key in ('enabled', 'claim_gifts', 'claim_missions'):
            if key not in raw or type(raw[key]) is not bool:
                raise ValueError(f'{key}={raw.get(key)!r}，期望 bool')
        settings = defaults | raw
        hours, tabs = settings['cooldown_hours'], settings['mission_tabs']
        if type(hours) is not int or not 0 <= hours <= 24:
            raise ValueError(f'cooldown_hours={hours!r}，期望 0~24 整数')
        if (not isinstance(tabs, list) or not tabs or len(tabs) > len(MISSION_TABS)
                or any(not isinstance(t, str) or t not in MISSION_TABS for t in tabs)
                or len(set(tabs)) != len(tabs)):
            raise ValueError(f'mission_tabs={tabs!r}，期望 {list(MISSION_TABS)} 的非空无重复子集')
        return settings

    def settings_schema(self):
        return [dict(key=key, label=label, type='bool', help=help_text) for key, label, help_text in (
            ('enabled', '启用自动执行', '仅在实机验证后允许自动调度'),
            ('claim_gifts', '领取礼物箱', '领取礼物箱内可领取的奖励'),
            ('claim_missions', '领取任务奖励', '依次检查所选任务页签'))]

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        if not settings['enabled']:
            return ScheduleDecision(False, '未启用自动执行')
        if not (settings['claim_gifts'] or settings['claim_missions']):
            return ScheduleDecision(False, '未选择领取目标')
        return ScheduleDecision(True)

    def run(self, ctx):
        return run_daily_gifts(ctx)
