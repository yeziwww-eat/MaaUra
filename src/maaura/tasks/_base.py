"""可插拔业务任务协议（TaskPlugin）——所有具体玩法与宿主之间的唯一契约。

设计铁律：
1. scheduler / runtime / webui 只依赖本文件定义的协议，严禁硬编码任何具体任务 id。
2. 任务返回强类型 TaskResult，彻底废除靠子进程魔法退出码（76/77/78/79/81 等）传参。
3. 每个插件声明自身专属模板（screens）与配置 schema，删除插件只需移出 registry 并删目录。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class RiskLevel(StrEnum):
    """资源消耗风险等级，供调度器与安全门禁统一仲裁。"""

    READ_ONLY = "read_only"  # 零消耗（回主页、领礼物、领任务）
    FREE_ENERGY = "free_energy"  # 允许自动消耗 TP / RP / 金币 / 免费每日票
    ASK_BEFORE_SPEND = "ask_before_spend"  # 涉及恢复道具等须人工确认的操作
    FORBIDDEN = "forbidden"  # 宝石 / 抽卡等绝对禁止自动执行


class TaskCategory(StrEnum):
    BASE = 'base'
    IDLE = 'idle'
    DAILY = 'daily'
    MONTHLY = 'monthly'


class TaskTier(StrEnum):
    CORE_SAFE = 'core_safe'
    STANDARD = 'standard'


class RecoveryMode(StrEnum):
    SESSION_REENTER = 'session_reenter'
    TRANSACTION_VERIFY = 'transaction_verify'
    NO_RETRY = 'no_retry'


class TaskStatus(StrEnum):
    """任务单次执行的标准终态。"""

    SUCCESS = "success"
    WAITING = "waiting"  # 例如育成等待 50 分钟结算、巡演等待实际结束时刻
    SKIPPED = "skipped"  # 条件不满足（无目标/额度已满/无免费票）
    NEEDS_REVIEW = "needs_review"  # 未决异常/疑似消费未核实，交人工核对
    BLOCKED_REDLINE = "blocked_redline"  # 命中宝石/恢复道具等安全红线停手
    FAILED = "failed"
    RECOVERABLE = 'recoverable'
    MAINTENANCE = "maintenance"
    APP_UPDATE_REQUIRED = "app_update_required"


@dataclass(frozen=True, slots=True)
class ColorPoint:
    x: int
    y: int
    rgb: tuple[int, int, int]
    tolerance: int = 20


@dataclass(frozen=True, slots=True)
class ScreenAnchor:
    """单个局部 ROI 模板锚点（L1 识别主力）。"""

    template: str  # 相对于 assets/templates/ 的路径，例如 "common/gacha_banner.png"
    roi: tuple[int, int, int, int]  # (x, y, w, h) 基于 720x1280 竖屏坐标
    threshold: float = 0.90
    alternates: tuple[str, ...] = ()
    color_tolerance: float | None = None
    offset: tuple[int, int] = (0, 0)


@dataclass(frozen=True, slots=True)
class ScreenSpec:
    """屏身份定义：支持单锚点或多锚点同时命中（all 取最小分）。"""

    screen_id: str  # 命名空间格式：<plugin_id>.<name> 或 common.<name>
    anchors: tuple[ScreenAnchor, ...]
    alternatives: tuple[ScreenAnchor, ...] = ()
    is_redline: bool = False
    note: str = ""
    color_points: tuple[ColorPoint, ...] = ()


@dataclass(frozen=True, slots=True)
class ScheduleDecision:
    """插件对「当前时刻是否可执行」的声明；最终放行仍由调度器与红线门禁仲裁。"""

    allow: bool
    reason: str = ""
    retry_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PerfMetrics:
    """每次任务必须汇报的性能遥测，用于监控去 OCR 与提速目标。"""

    total_seconds: float
    steps: int
    captures: int
    template_hits: int
    roi_ocr_calls: int
    fullscreen_ocr_calls: int

    def format_line(self, task_id: str) -> str:
        avg = self.total_seconds / self.steps if self.steps > 0 else 0.0
        return (
            f"[perf] task={task_id} total={self.total_seconds:.2f}s steps={self.steps} "
            f"caps={self.captures} tpl_hits={self.template_hits} "
            f"roi_ocr={self.roi_ocr_calls} full_ocr={self.fullscreen_ocr_calls} "
            f"avg_step={avg:.2f}s"
        )


@dataclass(frozen=True, slots=True)
class TaskResult:
    """任务单次运行的强类型结果，替代旧版魔法退出码与零散文本解析。"""

    status: TaskStatus
    reason: str = ""
    next_run: datetime | None = None
    spent_tp: int = 0
    spent_rp: int = 0
    perf: PerfMetrics | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class TaskPlugin(Protocol):
    """可选声明 tier、recovery_mode；旧插件按风险分层，默认允许会话重入。"""

    id: str  # 稳定唯一标识（小写下划线）
    label: str  # 界面展示名称
    help_text: str  # 简短说明（含消耗口径）
    verified: bool  # 唯一实机验收真相源：未验证前调度器拒绝自动执行
    risk_level: RiskLevel

    def default_settings(self) -> dict[str, Any]:
        """返回本插件默认配置（消耗型任务默认 enabled=False）。"""
        ...

    def validate_settings(self, raw: dict[str, Any]) -> dict[str, Any]:
        """严格校验外部配置；字段非法必须抛 ValueError 并写清字段名、实际值、期望值。"""
        ...

    def settings_schema(self) -> list[dict[str, Any]]:
        """声明式前端设置字段描述，新增/删除插件无需修改前端结构。"""
        ...

    def screens(self) -> tuple[ScreenSpec, ...]:
        """返回本插件专属的 L1 模板锚点清单。"""
        ...

    def can_schedule(self, state: dict[str, Any], settings: dict[str, Any], now: datetime) -> ScheduleDecision:
        """判断业务前置条件（如每日额度、阶段状态、冷却）。"""
        ...

    def run(self, ctx: Any) -> TaskResult:
        """执行核心业务链。ctx 为 runtime 提供的 TaskContext。"""
        ...


def is_home_baseline(plugin: Any) -> bool:
    return bool(getattr(plugin, 'is_baseline', False) is True)


def get_plugin_category(plugin: Any) -> TaskCategory:
    category = getattr(plugin, 'category', None)
    if category is not None:
        return TaskCategory(category)
    return TaskCategory.BASE if plugin.risk_level == RiskLevel.READ_ONLY else TaskCategory.IDLE


def get_plugin_tier(plugin: TaskPlugin) -> TaskTier:
    default = TaskTier.CORE_SAFE if plugin.risk_level == RiskLevel.READ_ONLY else TaskTier.STANDARD
    return TaskTier(getattr(plugin, 'tier', default))


def get_recovery_mode(plugin: TaskPlugin) -> RecoveryMode:
    return RecoveryMode(getattr(plugin, 'recovery_mode', RecoveryMode.SESSION_REENTER))
