from datetime import datetime
from typing import Any

from maaura.runtime.context import TaskContext
from maaura.tasks._base import (
    RecoveryMode,
    RiskLevel,
    ScheduleDecision,
    ScreenSpec,
    TaskCategory,
    TaskResult,
    TaskTier,
)
from maaura.tasks.home.runner import run_home
from maaura.tasks.home.screens import SCREENS


class HomePlugin:
    id = 'home'
    category = TaskCategory.BASE
    is_baseline = True
    label = '回到主页与通用自愈'
    help_text = '零消耗：清理常见关闭弹窗并回到主页面，同时刷新 TP/RP 估算账本'
    verified = True
    risk_level = RiskLevel.READ_ONLY
    tier = TaskTier.CORE_SAFE
    recovery_mode = RecoveryMode.SESSION_REENTER

    def default_settings(self) -> dict[str, Any]:
        return dict(enabled=False, max_steps=30, sync_resources=True, auto_launch=True,
                    auto_restart_on_stuck=True, auto_official_apk_update=False)

    def validate_settings(self, raw: dict[str, Any]) -> dict[str, Any]:
        defaults = self.default_settings()
        optional = {'auto_launch', 'auto_restart_on_stuck', 'auto_official_apk_update'}
        if not isinstance(raw, dict) or raw.keys() | optional != defaults.keys():
            raise ValueError(f'home={raw!r}，期望字段 {tuple(defaults)}')
        raw = defaults | raw
        for key in ('enabled', 'sync_resources', *optional):
            if type(raw[key]) is not bool:
                raise ValueError(f'{key}={raw[key]!r}，期望布尔值')
        steps = raw['max_steps']
        if type(steps) is not int or not 3 <= steps <= 60:
            raise ValueError(f'max_steps={steps!r}，期望 3~60 的整数')
        return raw

    def settings_schema(self) -> list[dict[str, Any]]:
        return [
            dict(key='enabled', label='启用自动执行', type='bool', help='实机验收后才可自动执行'),
            dict(key='max_steps', label='最大自愈步数', advanced=True, type='int', min=3, max=60, help='达到上限后停手留证'),
            dict(key='auto_launch', advanced=True, label='未启动时自动拉起游戏', type='bool', help='检测到停在模拟器桌面时拉起繁中服客户端'),
            dict(key='auto_restart_on_stuck', advanced=True, label='画面冻结时重启游戏', type='bool', help='每轮最多重启一次'),
            dict(key='auto_official_apk_update', label='自动更新官方 APK', type='bool',
                 help='默认关闭。强制更新时仅从已验证的官方直链下载并覆盖安装，每轮最多一次，失败停机通知'),
            dict(key='sync_resources', advanced=True, label='到主页后刷新 TP/RP', type='bool', help='只更新成功识别的资源'),
        ]

    def screens(self) -> tuple[ScreenSpec, ...]:
        return SCREENS

    def can_schedule(self, state: dict, settings: dict, now: datetime) -> ScheduleDecision:
        return ScheduleDecision(True) if settings['enabled'] else ScheduleDecision(False, '未启用')

    def run(self, ctx: TaskContext) -> TaskResult:
        return run_home(ctx)
