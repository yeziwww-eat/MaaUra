# MaaUra 开发路线图（Roadmap）

> 仅保留**当前待办里程碑**；已完成项以 [status.md](status.md) 为准，工程规范以 [AGENTS.md](../AGENTS.md) 为准。

---

## M13：超级模块化架构收编（当前优先）

- **目标**：将整套系统收口为「纯净任务主流程（直白 `if-else`，严禁过度防御）+ 中央横切守卫与诊断模块 + 中央阶梯调度小模块 + 配置/运行持久态/追踪日志三分离」的高可维护架构。
- **边界**：
  - 静态用户配置保留 `.runtime/config/scheduler.json`（100% 兼容旧路径），动态运行持久态拆至 `.runtime/state/task_state.json`（原生支持日/周/月自动清零），旧单文件自动无损迁移；
  - 新增独立中央模块：`vision/guards.py`（同帧同步 Loading 守卫 + 精准资源守卫）、`vision/diagnose.py`（Move-to-Front LRU 限时弹窗库 2 轮 → 5 重铁证温柔全屏 OCR 兜底）、`scheduler/actions.py`（`重试×2 → 暂缓×2 → 移出队列`）、`runtime/trace_log.py`（开发者步骤追踪日志）；
  - 全部 9 个业务插件只做减法瘦身（剥离重复 Loading/弹窗/重试防御胶水），严禁破坏消费红线、180 张真机模板与既有契约；`cli/hygiene.py` 同步封堵插件私调 `diagnose/guards`。
- **验收标准**：
  1. 旧 `scheduler.json` 自动无损迁移至双文件，跨日/周一 05:00 跨周/1 日 05:00 跨月计数自动清零，WebUI 改配置严格写盘回读同步且导出/导入纯净无运行态污染；
  2. `PopupDiagnoser` LRU 动态提权、2 轮模板后转 5 重铁证温柔全屏 OCR 活动/报酬兜底与 `ui_loop` 推进续期全绿；`LoadingGuard` 与 `ResourceGuard` 零破坏既有假帧单测；
  3. 调度器阶梯动作、`trace-*.log` 模块调用轨迹与 9 插件减负瘦身全通；
  4. `hygiene` 0 violations（OCR 棘轮 ≤ 56）、无私有 PNG 洁净 CI 100% 真绿、全量 `unittest`（含 Fuzz 与变异装甲）100% 纯绿。

---

## M11-3：高频日常新插件扩展（稳态化之后）

- **目标**：按独立 `TaskPlugin` 依次新增高频日常玩法：**社团签到**（领捐赠 + 跑鞋/锦旗请求）、**领取奖励内嵌活动轮盘德比**（独立开关）、**限时特卖白名单金币购买**。
- **边界**：
  - 每个新玩法独占 `src/maaura/tasks/<id>/`（≤ 8 文件），零修改 `scheduler/`、`runtime/`、`webui/` 核心层；
  - 限时特卖严禁消耗宝石、严禁未白名单购买；新插件默认 `verified=False, enabled=False`；
  - 所有新玩法直接按 M13 超级模块化与反过度防御规范实现（任务内只写直白正常 `if-else` 主流程，严禁掺入私有 Loading/通用弹窗/小词防御胶水）。
- **验收标准**：
  1. 每个插件完成独立增删契约测试（注册 1 行启用、删 1 行 + 删目录全绿）；
  2. 每个插件经 WebUI 实机无介入闭环与资产对账后才可置 `verified=True`；
  3. `hygiene` 0 violations，全量 `unittest` 全绿。
