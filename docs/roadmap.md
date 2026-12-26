# MaaUra 长期开发路线图（Roadmap）

> 本文件记录经确认的中长期演进蓝图；当前逐项实时进度以 [status.md](status.md) 为唯一真相源。

---

## M6：高可用自愈大回退 + WebUI 全面重构（核心基建升级）

### M6-1：ALAS 级确定性大回退、状态接管续跑与优雅降级
核心原则：《赛马娘》会话型玩法的资源扣除与开局在服务端是**原子绑定**的（扣费即已开局/參賽，不会因重入再扣第二遍）。挂机容错不应“遇错即停”，而应做到**崩了能回确定性基线并无缝接管到底**，同时严守红线与防死循环底线。

1. **任务分层（`TaskTier`）**：
   - `CORE_SAFE`（基础安全基线：`home`、`daily_gifts`、`story`）：零消耗、幂等；进入降级模式后仍照常探测运行。
   - `STANDARD`（常规玩法：`train`、`arena`、`daily_race`、`legend_race`、`monthly_shop`、`nationwide_tour`）：全局熔断时自动暂停。
2. **四态分级**：
   - `SUCCESS / WAITING / SKIPPED`：正常推进，清零该任务失败计数。
   - `RECOVERABLE`：超时、加载卡死、闪退、ADB 断连、画面迷路等可恢复失败 → 不直接抛错，自动触发确定性大回退后重入原任务（**单任务上限 3 次**）。
   - `NEEDS_REVIEW`：单任务 3 次大回退均失败，或**即时交易型任务（仅 `monthly_shop`）**点下兑换后崩溃且重入无法通过剩余次数/余额核实结果 → 仅冻结该单任务等人工，不拖垮其他任务。
   - `BLOCKED_REDLINE`：命中宝石/转蛋/恢复道具红线 → **零重试立即停手**。
3. **确定性大回退序列（Deterministic Hard Recovery）**：
   - `stop_app → 等待 2s → start_app → 等待确定性锚点（common.home 双锚 + L2 重读真实 TP/RP 覆盖校准账本）`。
   - 开屏若遇「中斷的培育/競賽」续接框，保留或交由目标插件接管，**严禁点「刪除資料 / 放棄 / 取消」**。
4. **插件重入接管契约（状态幂等）**：
   - `train`：重入见 `自主訓練中` / `TRAIN_PANEL`（`rem > 0`）直接判开局完成并转 `WAITING` 排结算；`rem == 0` 直接结算。
   - 赛事与巡演（`arena / daily_race / legend_race / nationwide_tour`）：重入优先识别中斷續接 / 參賽中 / 結算頁 / 已運行槽位，接手跑完再排下轮。
   - `monthly_shop`：唯一即时交易型任务，点击兑换后异常重入须先比对剩余兑换次数/余额，已减则算完成，核不清则 `NEEDS_REVIEW`。
5. **防降级死循环（持久化全局熔断器）**：
   - `scheduler.json` 持久化 `recovery_timestamps` 与 `degraded` 标志；滑动 **30 分钟窗口内全局大回退达到 3 次** → 自动进入降级模式（暂停全部 `STANDARD`，仅保留 `CORE_SAFE` 低频探测，回主页且账本正常后自动解除）。

### M6-2：WebUI 现代化重构（离线 Vue 3 + Element Plus）
- **后端补齐通用能力**（零玩法硬编码，保持 `/api/state` 绝对只读零截屏）：
  - `POST /api/tasks/<id>/reset`（解除暂停/清失败计数）
  - `POST /api/scheduler/cancel`（安全中止当前运行任务）
  - `POST /api/scheduler/degraded/clear`（手动解除降级模式）
  - `POST /api/ledger/calibrate`（手动校准 TP/RP）
  - SSE `/api/events` 推送结构化实时日志流（时间、级别、`task_id`、正文）
- **前端三区桌面控制台**（拆分 `static/{index.html, style.css, api.js, app.js}`）：
  - 左侧固定导航：总览 / 任务编排 / 实时日志 / 执行记录 / 系统设置 + 顶栏状态与浅/深色切换；
  - 总览页：调度总开关、运行态 + 紧急停止钮、TP/RP 进度条 + 一键校准弹窗、降级告警横幅、NextRun 队列；
  - 任务编排页：按基线/玩法分组的紧凑清单（行内开关即时保存、状态徽章、下次运行、手动运行、异常复位），**点击「配置」弹出右侧 `el-drawer` 抽屉**编辑参数并支持「保存并运行」，告别全表单平铺；
  - 实时日志与历史页：SSE 彩色日志流（过滤 + 滚底）与 `[perf]` 徽章展示（高亮 `full_ocr > 0`）。

---

## M7：繁中服 9 插件全员 `verified=True` 与 5 环挂机收口

- 完成全部 9 个既有插件的无介入端到端实机验收（`verified=True`）及连续 5 环无人值守挂机验收（月度商店为 1 次实机 + 模拟跨月）；
- 将本地外层目录统一规范为 `F:\MaaUra`，整理 GitHub 公开仓库、许可证声明与友好项目互链（如 [ZhHWei0/MaaUma](https://github.com/ZhHWei0/MaaUma)）。

---

## M8：11+ 全剧本数据驱动 + 高价值新插件扩展

1. **全剧本与未来新剧本适配（`tasks/train/` 数据驱动）**：
   - 将剧本配置外置为纯数据表（`scenarios`）：支持「固定剧本 ID（以副标题/首行介绍词为准，避开艺术字与 `11/11` 页码漂移）」+「`latest` 永远选最新剧本（自动识别 `total/total`，出第 12/13 剧本零代码适配）」+ 最短路径翻页；
   - 默认 `preserve_in_game` 沿用游戏内记忆的自主训练方针与我的赛程表；
   - 结算流程做成状态表循环：死守「买技能 → 进化勾选 → 因子禁点再次獲得」三道站，其余展示页安全翻页，自动兼容新剧本新增的专属评分/结算页；
   - 时长与 TP 消耗全程实读（兼容 15/30 TP 及各剧本不同耗时）。
2. **新增独立可插拔玩法**（每项严格独立目录 ≤ 8 文件、零横向耦合；参考社区 MIT 流程思路并规范致谢，图片素材一律自采）：
   - 社团签到（领取上次捐赠奖励 + 发起跑鞋/优胜锦旗请求）；
   - 限时特卖自动购买（白名单 + 价格核验 + 禁宝石）；
   - 活动轮盘德比；
   - 殿堂赛马娘 340 上限筛选转籍策略。

---

## M9：三端多服扩展位（台服 TW / 国服 CN / 日服 JP）

- 抽离极薄 `core/region.py`（`RegionProfile`）：统一收口 `package_name`（`com.komoe.umamusumeofficial` / `com.bilibili.umamusu` / `jp.co.cygames.umamusume`）、游戏日 05:00 时区（UTC+8 / UTC+9）、OCR 模型目录、词表字典（`locales/<tw|cn|jp>.json`）与分层模板目录（`templates/shared/` 纯图形图标 + `templates/<region>/` 带字按钮覆写）；
- 现有与新增纯图形图标模板（购物车、手提箱、三横线菜单、绿色 `+`、返回箭头）裁图时尽量**不含文字**，实现三端 100% 复用、零复制业务代码。

---

## M10：便携打包分发与安全热更新

- 提供免配 Python 环境的 Windows 便携整合包与轻量一键启动器；
- 在 WebUI 增加 `updater` 模块：查询 GitHub Release 版本号 → 校验 SHA-256 下载更新包 → **仅覆盖代码与规则资产，绝对不触碰 `.runtime/` 下的用户配置、账本与 SQLite**。
