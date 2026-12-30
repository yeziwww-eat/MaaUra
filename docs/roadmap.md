# MaaUra 开发路线图（Roadmap）

> 仅保留**当前待办里程碑**；已完成项以 [status.md](status.md) 为准，工程规范以 [AGENTS.md](../AGENTS.md) 为准。

---

## M12-1：四层稳态底座升级（当前优先）

- **目标**：建立「彩色/多皮肤模板 + 多点找色 → 温和回退 → OCR+模板联合未知界面分类兜底 → 错任务排后让位与单点移出队列」四层底座，实现故障导向安全、长期稳定与弱依赖更新时效。
- **边界**：
  - 仅修改 `tasks/_base.py`、`vision/matcher.py`、`vision/navigator.py`、`scheduler/{models,policy,runner}.py` 及新建 `vision/fallback.py`；
  - 严禁触碰消费确认与红线闸门逻辑；兜底模块严禁点击任何消费/不可逆确认项；
  - 保持所有现有插件与单测向后兼容，核心层严禁硬编码具体玩法名。
- **验收标准**：
  1. `ScreenAnchor` 支持 `alternates`（多皮肤）、`color_tolerance`（结构+RGB 平均色双校）、`offset`（区域微移）；`matcher.py` 提供 `match_template_color` 与 `match_color_points`；
  2. `vision/fallback.py` 将未知界面分类为 `REDLINE_SPEND / SERVICE_NOTICE / LOADING_OR_TRANSITION / SAFE_POPUP / RESKINNED_TARGET / UNKNOWN_UNSAFE`；命中红线/消费危险词或无法确认安全时零点击；命中安全清障或非消费换皮时存图至 `.runtime/tmp/fallback_hits/` 并续跑；
  3. `vision/navigator.py` 提供 `ui_loop`：红线优先 → 安全弹窗 → 彩色/找色模板 → 定时补点 → 温和回退 → 多次撞未知调 `fallback` 分类决策 → 持续无进展返回可恢复超时；
  4. `scheduler` 对单任务第 1–2 次可恢复失败先回主页清场并退避排到健康任务之后让位；累计连续失败满 3 次仅将该任务移出活跃队列（标为待更新/已隔离 + 存图 + 日志 + 通知），不影响其余健康任务；
  5. `python -m maaura.cli.hygiene` 0 violations，新增与全量 `unittest` 全绿。

---

## M12-2：全插件去 OCR 稳态化改造

- **目标**：按优先级将存量插件的非消费导航与认屏迁移至 M12-1 彩色模板 + `ui_loop` + `fallback` 底座，OCR 仅保留读取动态数字与极少数动态名称。
- **边界**：
  - 分批推进：第一批 `nationwide_tour`、`train`；第二批 `legend_race`、`story`、`arena`、`daily_race`、`monthly_shop`、`home`；
  - 无字图形模板归入 `assets/templates/shared/` 或 `common/`，带字模板归入 `assets/templates/<region>/`；
  - 消费确认节点（TP/RP/票/金币扣款、转籍 OK）继续严守 Fail-Closed，不得接入模糊兜底；
  - 单插件目录保持 ≤ 8 个 `.py` 文件、零跨插件导入。
- **验收标准**：
  1. 改造插件主循环移除固定标题/按钮的 OCR 精确字符串比对，非消费环节不再因单帧抖动直接 `NEEDS_REVIEW`；
  2. 每个改造插件通过离线单测与 WebUI 实机无介入闭环，正常流程 `full_ocr = 0`；
  3. `hygiene` 0 violations，全量 `unittest` 全绿。

---

## M11-3：高频日常新插件扩展（稳态化之后）

- **目标**：按独立 `TaskPlugin` 依次新增高频日常玩法：**社团签到**（领捐赠 + 跑鞋/锦旗请求）、**领取奖励内嵌活动轮盘德比**（独立开关）、**限时特卖白名单金币购买**。
- **边界**：
  - 每个新玩法独占 `src/maaura/tasks/<id>/`（≤ 8 文件），零修改 `scheduler/`、`runtime/`、`webui/` 核心层；
  - 限时特卖严禁消耗宝石、严禁未白名单购买；新插件默认 `verified=False, enabled=False`；
  - 所有新玩法直接按 M12 彩色模板 + `ui_loop` + `fallback` 规范实现。
- **验收标准**：
  1. 每个插件完成独立增删契约测试（注册 1 行启用、删 1 行 + 删目录全绿）；
  2. 每个插件经 WebUI 实机无介入闭环与资产对账后才可置 `verified=True`；
  3. `hygiene` 0 violations，全量 `unittest` 全绿。
