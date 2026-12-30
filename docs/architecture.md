# MaaUra v2 架构与运行协议

插件决定做什么，调度器决定何时能做，视觉与资源校验决定这一帧能否操作。实机验收范围以[状态看板](status.md)为准。

## 原生桌面壳与安全热更新

约 11 KB 的 `MaaUra.exe` 启动时不弹控制台黑框。桌面壳通过 WebView2 展示本地 WebUI，用 Win32 托盘管理窗口和退出，并用单实例互斥锁防止重复启动。

更新器先校验更新包的 SHA-256，再逐项检查解压目标，拦截路径穿越（Zip Slip）。写入范围受物理路径限制：更新包不能覆盖 `.runtime/`、本地模板或模型。替换文件中途失败时自动逆序回滚，备份位置见[排障手册](runbook.md)。

## 一次任务如何流转

```mermaid
flowchart TD
    UI[桌面 WebView2 / WebUI] -->|HTTP 命令| API[本地 Web 服务]
    API -->|状态快照 / SSE 事件| UI
    API -->|单次请求 / 调度开关| S[SchedulerRunner]
    R[插件注册表] -->|配置 schema| API
    R -->|TaskPlugin| S
    S -->|策略仲裁 / 串行执行 / 设备租约| P[插件 run]
    P -->|TaskResult| S
    P --> C[TaskContext]
    C --> V[Navigator / 常驻 Engine]
    V --> D[MaaFramework / ADB]
    C --> L[ResourceLedger]
    S --> H[排期状态 / 运行记录 / 统计 / 通知]
```

`GET /api/state` 读取现有状态，不连设备、不截图。手动任务和自动排期共用执行路径，进程内串行化防止并发操作，`DeviceLease` 防止跨进程争用设备。设备作业必须有界等待。

## 插件边界

每个玩法独占 `src/maaura/tasks/<id>/`，最多 8 个 Python 文件。实现 [TaskPlugin 协议](../src/maaura/tasks/_base.py)，在[注册表](../src/maaura/tasks/registry.py)接入。移除时撤销注册并移走对应目录。插件不得相互导入，调度器、运行时和 WebUI 不得按玩法名分支。

| 契约 | 职责 |
| --- | --- |
| `default_settings`、`validate_settings`、`settings_schema` | 提供安全默认值、校验输入、声明界面字段。消耗型任务默认关闭。 |
| `screens` | 用独立命名空间声明 `ScreenSpec`，公共红线与异常屏由共享视觉层维护。 |
| `can_schedule` | 根据阶段、额度和冷却返回 `ScheduleDecision`；拒绝时可给出 `retry_at`，不操作设备。 |
| `run(ctx)` | 通过上下文使用导航、识别和账本，返回 `TaskResult`，用 `payload` 交接阶段，用 `next_run` 交还等待时间。 |

自动执行要求总开关和任务开关开启、已验收、风险允许、未暂停且到期。`verified=False` 不进自动队列。只有用户明确授权的单次 WebUI 首验可放行未验收插件；真实消耗仍要求 `enabled=True`、`dry_run=False` 和资源校验。禁止类风险不可豁免。

## 视觉漏斗与点击约束

常驻引擎复用 Controller、Resource、Tasker 和模板缓存。同一张内存帧先排除红线，再清全局安全弹窗，再判断业务条件；消费确认必须同帧核验，普通导航走高韧性定时补点与自愈。

| 层级 | 使用条件 | 设计耗时 |
| --- | --- | --- |
| L0 | 平均色、亮暗态与帧差（区分可点/灰暗禁用、跳过灰卡、排除黑屏与过渡帧） | < 2 ms |
| L1 | **唯一认屏主力**：彩色模板双校（结构 `≥ 0.85` + RGB 平均色距离 + 偏移搜索），优先无字通用图标、带字按钮按 `templates/<region>/` 分服；先查红线与安全弹窗，再查预期后继屏 | 3–10 ms |
| L2 | 页面已确认，裁小块用 `only_rec=True` 读动态数字（三服通用）及极少数动态名；不用于固定页面/按钮识别 | 25–80 ms |
| L3 | 共享语义兜底模块（`vision/fallback.py`）：L1 模板连续未命中时安全消掉新弹窗或按非消费语义（`Or` 冗余）定位改版按钮以保证续跑，并存档待补模板；亦用于高危红线复核。正常路径 `full_ocr = 0` | 400–600 ms |

禁止消耗宝石、抽卡资源和彩虹结晶。识别花费动词与对象的组合，不能把「獲得 寶石×50」或底栏「轉蛋」当作消费确认。恢复道具弹窗立即停手交用户决定。危险带 `y=1090–1265` 必须同帧精确认屏才能点击。非消费导航环节统一走四层防线（彩色模板/多皮肤 `ui_loop` 定时补点 → 模板连续失效唤醒 `vision/fallback.py` 安全语义兜底续跑 → 温和回退/重启自救 → 错任务退避排后让位，连败 3 次仅单点移出活跃队列待更新），不因单帧抖动或未知活动弹窗拖垮全局挂机。

`CustomRecognition.analyze` 最外层必须 `except Exception: return None`，防止异常被当成命中；回调内禁用 `tasker.post_recognition`。动作后用 `tap_and_wait` 短轮询后继屏，不按步落盘 PNG。仅失败或超时转储最近帧。

## 调度状态机

每轮先检查全局维护与 05:00 定例重启，再选择到期任务。无任务可运行时按空闲策略保持主页或关闭游戏省电，并等待至最早唤醒时间。[排期策略](../src/maaura/scheduler/policy.py)区分单次任务结果与全局模式（已废除全局降级锁死，改为 ALAS 式单任务独立容错）：

| 结果 | 后续动作 |
| --- | --- |
| `success` / `skipped` | 清连续失败计数；按指定时间再排期，未指定则等下一游戏日。 |
| `waiting` | 保存阶段，等 `next_run` 到期再判断，不占着设备等待。 |
| `failed` | 指数退避，最长一小时。 |
| `recoverable` | 先回主页/重启清场；未达上限（单任务 3 次）时退避排到健康任务之后让位再重入；交易核验、不可重试或 3 次耗尽后移出活跃队列（标为待更新/已隔离）、写红字日志、存现场图并发通知，绝不连坐其他健康任务。 |
| `needs_review` | 独立移出活跃队列等待更新或核查，用户点「立即」或重开开关即自动清错重入队。 |
| `blocked_redline` | 命中红线立即停止调度器并醒目告警，等待人工核查。 |
| `maintenance` | 保留原任务状态，切换全局维护重探，不记为普通失败。 |
| `app_update_required` | 清维护模式并关闭调度，等待人工更新游戏客户端。 |

关键 JSON 通过 `write_json_atomic` 写入。账本按 `tp_at`、`rp_at` 独立推进完整恢复周期，未知值保持未知。SQLite 收益统计不替代当前余额，也不授权消费。
