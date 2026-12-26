# MaaUma v2 进度真相表（唯一状态看板）

> **更新铁律**：本文件保持 **≤ 200 行**。每完成一个里程碑或功能验收，**直接覆写对应行**，严禁向末尾追加历史流水账（历史记录由 Git log 保管）。
> **两级验收口径**：
> - `已实机` = 从 WebUI 发起调用 → 无人干预跑完全程 → 自动进入等待态 + `[perf]` 指标达标。
> - `挂机完成` = 满足 `已实机` 且「等待 → 触发 → 完成 → 等待」整环自动连续成功 ≥ 5 次（月级任务为 1 次实机 + 模拟跨月）。

## 一、内核底座里程碑（M1–M4）

| ID | 模块 | 目标行数 | 状态 | 验收判据 | 当前阻塞点 |
|---|---|---|---|---|---|
| **M0** | 洁净骨架 + 宪法 + L1 门禁 | ~300 | ✅ 已完成 | `hygiene.py` & 基础单测全绿，Git 洁净基线 | 无 |
| **M1** | `core/` 底座（paths/device/lease/atomic_io/text_norm/clock） | ~663 | ✅ 已完成 | 设备连接+`RawWithGzip`+有界等待+排他锁+原子写单测全绿（L1=0，34/34） | 无 |
| **M2** | `vision/` 高速引擎（常驻 Engine + L0/L1/L2/L3 + 内存帧缓冲 + 四道闸） | ~500 | ⬜ 未开始 | 实机冒烟：1 秒内 L1 认屏 + L2 读 TP/RP + `full_ocr=0` | 待 Neon 派单 |
| **M3** | `runtime/` + `scheduler/`（插件宿主 + NextRun + 双锚点账本 + 电源/通知） | ~550 | ⬜ 未开始 | 零业务名硬编码、额度/跨日/断连/账本 L2 单测全绿 | 依赖 M1, M2 |
| **M4** | `webui/`（极薄后端 + SSE + 拆分单一离线前端） | ~450 | ⬜ 未开始 | 页面可启动、`/api/state` 零截屏、按 schema 渲染配置 | 依赖 M3 |

## 二、可插拔业务功能进度（M5 起逐个迁活）

| 顺序 | Plugin ID | 名称 | 状态 | `verified` | 最近实机 | `[perf]` 实测（目标） | 当前阻塞点 |
|---|---|---|---|---|---|---|---|
| 1 | `home` | 回到主页与通用自愈 | ⬜ 未开始 | `false` | — | 目标 ≤ 12s / `full_ocr=0` | 依赖 M4 |
| 2 | `daily_gifts` | 领礼物与任务奖励（+ 删插演练） | ⬜ 未开始 | `false` | — | 目标 ≤ 15s / `full_ocr=0` | 依赖 `home` |
| 3 | `train` | URA 育成（开局 + 结算 + 340 上限） | ⬜ 未开始 | `false` | — | 目标 ≤ 35s / `full_ocr≤1` | 依赖 `daily_gifts` |
| 4 | `arena` | 队伍竞技场（count / drain） | ⬜ 未开始 | `false` | — | 目标 ≤ 20s / `full_ocr≤1` | 依赖 `train` |
| 5 | `daily_race` | 每日竞赛 | ⬜ 未开始 | `false` | — | 目标 ≤ 20s / `full_ocr≤1` | 依赖 `arena` |
| 6 | `legend_race` | 每日传奇竞赛 | ⬜ 未开始 | `false` | — | 目标 ≤ 25s / `full_ocr≤1` | 依赖 `daily_race` |
| 7 | `monthly_shop` | 月度商店 | ⬜ 未开始 | `false` | — | 目标 ≤ 30s / `full_ocr≤1` | 依赖 `legend_race` |
| 8 | `nationwide_tour` | 全国巡演 | ⬜ 未开始 | `false` | — | 目标 ≤ 30s / `full_ocr≤1` | 依赖 `monthly_shop` |
| 9 | `story` | 剧情 | ⬜ 未开始 | `false` | — | 目标 ≤ 25s / `full_ocr≤1` | 依赖 `nationwide_tour` |
