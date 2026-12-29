from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.nationwide_tour import screens as s


class NationwideTourPlugin:
    category = TaskCategory.IDLE
    id, label = 'nationwide_tour', '全国巡演'
    help_text = '零消耗自动领取到期巡演并派发新巡演，按实际结束时刻精准等待；绝不使用 TP 缩短时间'
    verified, risk_level = True, RiskLevel.READ_ONLY
    tier = TaskTier.STANDARD
    recovery_mode = RecoveryMode.SESSION_REENTER

    def default_settings(self):
        return dict(enabled=False, dry_run=False, venue='auto', auto_claim=True, auto_start=True)

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'settings={raw!r}，应包含且仅包含 {tuple(defaults)}')
        for key, value in raw.items():
            if key == 'venue':
                if type(value) is not str or value not in ('auto', *s.VENUES):
                    raise ValueError(f'venue={value!r}，应为 auto 或 {s.VENUES}')
            elif type(value) is not bool:
                raise ValueError(f'{key}={value!r}，应为 bool')
        return raw.copy()

    def settings_schema(self):
        flags = dict(enabled='启用', dry_run='开始或领取前停手', auto_claim='领取奖励', auto_start='派发巡演')
        return [dict(key=k, type='bool', label=v, advanced=k == 'dry_run') for k, v in flags.items()] + [
            dict(key='venue', type='select', label='场地', options=[
                dict(value=v, label='自动' if v == 'auto' else v) for v in ('auto', *s.VENUES)])]

    def screens(self):
        return s.TEMPLATES

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and self.verified)

    def run(self, ctx):
        from maaura.tasks.nationwide_tour.runner import run_nationwide_tour
        self.validate_settings(ctx.settings)
        return run_nationwide_tour(ctx)
