from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.arena import screens as s

LIMITS = {'target_count': ('目标场次', 1, 5), 'reserve_rp': ('保留 RP', 0, 4),
          'opponent_slot': ('对手行号', 1, 3)}


class ArenaPlugin:
    id, label = 'arena', '队伍竞技场'
    help_text = '每场消耗 1 RP，不使用道具；演练在参赛前停手。'
    verified = True
    risk_level = RiskLevel.FREE_ENERGY
    category = TaskCategory.IDLE
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER

    def default_settings(self):
        return dict(enabled=False, dry_run=False, mode='count', target_count=1, reserve_rp=0, opponent_slot=3)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'arena={raw!r}，期望字段 {tuple(defaults)}')
        for key in ('enabled', 'dry_run'):
            if type(raw[key]) is not bool:
                raise ValueError(f'{key}={raw[key]!r}，期望布尔值')
        if raw['mode'] not in ('count', 'drain'):
            raise ValueError(f"mode={raw['mode']!r}，期望 count 或 drain")
        for key, (_, lo, hi) in LIMITS.items():
            if type(raw[key]) is not int or not lo <= raw[key] <= hi:
                raise ValueError(f'{key}={raw[key]!r}，期望整数 {lo}..{hi}')
        return raw.copy()

    def settings_schema(self):
        return [dict(key='enabled', label='启用', type='bool'),
                dict(key='dry_run', advanced=True, label='零消耗演练', type='bool'),
                dict(key='mode', label='模式', type='select', options=[
                    dict(value='count', label='指定场次'), dict(value='drain', label='打至保留值')]),
                *(dict(key=k, label=label, type='int', min=lo, max=hi) for k, (label, lo, hi) in LIMITS.items())]

    def screens(self):
        return tuple(screen for screen in s.ROUTE if screen != s.COMMON_HOME)

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'])

    def run(self, ctx):
        from maaura.tasks.arena.runner import run_arena
        return run_arena(ctx)
