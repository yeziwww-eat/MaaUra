from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.daily_race.screens import SCREENS


DIFFICULTIES = ('extreme', 'very_hard', 'hard', 'normal')


def downgrade_difficulty(current: str) -> str | None:
    index = DIFFICULTIES.index(current) + 1
    return DIFFICULTIES[index] if index < len(DIFFICULTIES) else None


class DailyRacePlugin:
    id = 'daily_race'
    label = '每日竞赛'
    help_text = '仅使用免费每日竞赛券（自动批量挑战，绝不花宝石买票，遇到限时特卖自动取消）'
    verified = True
    category = TaskCategory.DAILY
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER
    risk_level = RiskLevel.FREE_ENERGY

    def default_settings(self):
        return dict(enabled=False, dry_run=False, event='moon', difficulty='extreme')

    def settings_schema(self):
        return [dict(key='enabled', label='启用', type='bool'),
                dict(key='dry_run', advanced=True, label='仅核验免费票', type='bool'),
                dict(key='event', label='赛事', type='select', options=[
                    dict(value='moon', label='月光'), dict(value='jupiter', label='木星')]),
                dict(key='difficulty', label='难度', type='select', options=[
                    dict(value=d, label=d.replace('_', ' ').upper()) for d in DIFFICULTIES])]

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'daily_race={raw!r}，期望字段 {tuple(defaults)}')
        for field in self.settings_schema():
            key = field['key']
            choices = (True, False) if field['type'] == 'bool' else tuple(o['value'] for o in field['options'])
            if type(raw[key]) is not type(defaults[key]) or raw[key] not in choices:
                raise ValueError(f'{key}={raw[key]!r}，期望 {choices}')
        return raw.copy()

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'], '' if settings['enabled'] else '每日竞赛未启用')

    def run(self, ctx):
        from maaura.tasks.daily_race.runner import run_daily_race
        return run_daily_race(ctx)
