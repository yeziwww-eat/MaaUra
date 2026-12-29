from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskCategory, TaskTier
from maaura.tasks.story.screens import SCREENS


class StoryPlugin:
    category = TaskCategory.IDLE
    id = 'story'
    label = '剧情阅读与领奖'
    help_text = '零消耗：自动阅读已解锁的免费主线/角色剧情并跳过领取首读宝石奖励，绝不付费解锁'
    verified = True
    tier = TaskTier.CORE_SAFE
    recovery_mode = RecoveryMode.SESSION_REENTER
    risk_level = RiskLevel.READ_ONLY

    def default_settings(self):
        return dict(enabled=False, dry_run=False, category='main', max_episodes=3, mute_voice=True)

    def settings_schema(self):
        return [dict(key='enabled', type='bool', label='启用'),
                dict(key='dry_run', advanced=True, type='bool', label='仅核验，不开播'),
                dict(key='category', type='select', label='剧情分类', options=[
                    dict(value='main', label='主线'), dict(value='character', label='角色'),
                    dict(value='all', label='全部（主线 → 角色）')]),
                dict(key='max_episodes', type='int', label='最多话数', min=1, max=10),
                dict(key='mute_voice', type='bool', label='无语音')]

    def validate_settings(self, raw):
        defaults = self.default_settings()
        if not isinstance(raw, dict) or raw.keys() != defaults.keys():
            raise ValueError(f'story={raw!r}，期望字段 {list(defaults)}')
        for key, default in defaults.items():
            if type(raw[key]) is not type(default):
                raise ValueError(f'{key}={raw[key]!r}，期望 {type(default).__name__}')
        if raw['category'] not in ('main', 'character', 'all'):
            raise ValueError(f"category={raw['category']!r}，期望 main、character 或 all")
        if not 1 <= raw['max_episodes'] <= 10:
            raise ValueError(f"max_episodes={raw['max_episodes']!r}，期望 1..10")
        return raw.copy()

    def screens(self):
        return SCREENS

    def can_schedule(self, state, settings, now):
        return ScheduleDecision(settings['enabled'] and self.verified)

    def run(self, ctx):
        from maaura.tasks.story.runner import run_story
        return run_story(ctx)
