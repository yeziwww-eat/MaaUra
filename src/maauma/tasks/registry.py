"""唯一业务任务注册表（Single Source of Truth）。

增/删一个功能的硬标准：
- 新增：建 src/maauma/tasks/<id>/ → 在此注册 1 行 → 更新 docs/status.md 1 行。
- 删除：在此删 1 行 → 删目录与对应模板/测试 → 跑 `python -m maauma.cli.hygiene` 全绿。
"""

from __future__ import annotations

from maauma.tasks._base import TaskPlugin
from maauma.tasks.arena import ArenaPlugin
from maauma.tasks.daily_gifts import DailyGiftsPlugin
from maauma.tasks.daily_race import DailyRacePlugin
from maauma.tasks.home import HomePlugin
from maauma.tasks.legend_race import LegendRacePlugin
from maauma.tasks.monthly_shop import MonthlyShopPlugin
from maauma.tasks.nationwide_tour import NationwideTourPlugin
from maauma.tasks.story import StoryPlugin
from maauma.tasks.train import TrainPlugin

_PLUGINS: tuple[TaskPlugin, ...] = (
    HomePlugin(),
    DailyGiftsPlugin(),
    TrainPlugin(),
    ArenaPlugin(),
    DailyRacePlugin(),
    LegendRacePlugin(),
    MonthlyShopPlugin(),
    NationwideTourPlugin(),
    StoryPlugin(),
)


def list_plugins() -> tuple[TaskPlugin, ...]:
    """按注册顺序返回全部已启用的插件定义。"""
    return _PLUGINS


def get_plugin(task_id: str) -> TaskPlugin:
    """按稳定 id 查找插件；不存在直接抛 KeyError（内部 Fail-Fast）。"""
    for plugin in _PLUGINS:
        if plugin.id == task_id:
            return plugin
    raise KeyError(f"未注册的任务插件: {task_id!r}")


def plugin_ids() -> tuple[str, ...]:
    return tuple(plugin.id for plugin in _PLUGINS)
