# MaaUra v2 工程总规范（代码规范 · 工作区规范 · 维护规范）

> 版本：v2.0（面向 **Gemini 4 Neon 指挥 GPT-6.3 Astra** 长期演进）
> 核心目标：**资产绝对安全 · 无人值守高韧性运行 · 彩色模板优先去 OCR · 三服易扩展 · 零垃圾工作区**

---

## 一、工作区规范（Workspace Standard）

### 1.1 目录拓扑与职责边界

```text
F:\MaaUma-v2\
├── AGENTS.md                   # 精简工程宪法（≤ 180 行，AI 开局必读）
├── README.md                   # 安装、启动、红线与架构概览
├── pyproject.toml              # 唯一包定义、pytest/ruff 配置
├── requirements.txt            # 实测依赖版本清单
├── .gitignore / .gitattributes # 严格隔离运行态、二进制素材与换行符
├── scripts/                    # 面向用户的薄启动/停止脚本（.bat / .vbs）
├── assets/
│   ├── examples/               # 脱敏配置模板（device.example.json 等，高危项默认关闭）
│   ├── agent/                  # MaaFW Agent 回调进程（如使用 pipeline 自定义节点）
│   ├── resource/
│   │   ├── pipeline/           # 极薄短链 pipeline JSON（禁止 .bak 和死探针）
│   │   ├── image/              # 本地裁图（.gitignore，不入仓）
│   │   └── model/ocr/          # PP-OCRv5 模型（.onnx 不入仓，仅入仓 keys.txt）
│   └── templates/              # 按功能命名空间分目录的 L1 模板（.png 不入仓，仅入仓说明/清单）
│       ├── common/             # 全局红线屏、弹窗、主页、加载中
│       └── <task_id>/          # 随插件同生共死，删插件连目录一并删
├── src/maaura/                 # 唯一 Python 业务包
│   ├── core/                   # paths, device_config, device, device_lease, atomic_io, text_norm, clock
│   ├── vision/                 # engine, matcher, ocr, redline, navigator, frame_buffer
│   ├── runtime/                # bounded, ledger, power, recovery, context, runs_store
│   ├── scheduler/              # models, store, policy, runner, notify（严禁硬编码玩法名）
│   ├── webui/                  # server, routes, sse, launcher, static/（唯一前端 + vendor）
│   ├── tasks/
│   │   ├── _base.py            # TaskPlugin / TaskContext / TaskResult / ScreenSpec 唯一契约
│   │   ├── registry.py         # 唯一插件注册表
│   │   └── <task_id>/          # 每个业务域 3~6 文件（硬上限 8 文件），零横向依赖
│   └── cli/                    # hygiene, capture, check_pipeline, ocr_dump, run
├── tests/
│   ├── unit/                   # 纯逻辑单测（红线、调度、账本、匹配算法、归一化）
│   ├── contract/               # 公开接口、原子写、排他锁、插件可删性契约测试
│   └── fixtures/               # 脱敏小样本 JSON/小块裁图（禁止整帧/个人数据）
├── docs/
│   ├── standards.md            # 本规范（常青）
│   ├── game-knowledge.md       # 实测游戏坐标、ROI、红线词表与踩坑记录（常青）
│   ├── status.md               # 唯一进度真相表（≤ 200 行，覆写式更新，禁日记追加）
│   ├── architecture.md         # 系统架构图与关键设计取舍（不写脆弱行号）
│   ├── runbook.md              # 排障与恢复手册
│   ├── prompts/                # Neon 与 Astra 专用提示词
│   └── archive/                # 历史归档（日常 AI 禁止读取）
└── .runtime/                   # 【全目录 .gitignore】唯一运行态落脚点
    ├── config/                 # device.local.json, scheduler.json, scheduler.json.bak
    ├── state/                  # SQLite、resource_ledger.json、runs.json
    ├── logs/                   # webui.log、resources.jsonl、trace/*.jsonl
    ├── locks/                  # device-owner.lock、webui.pid
    ├── shots/                  # 采集样本与网格辅助图
    └── tmp/                    # 失败环形帧转储、临时脚本、浏览器 profile（随时可清空）
```

### 1.2 工作区六条铁律

1. **零根目录与源码树污染**：禁止在根目录和 `src/` 下生成任何 `_tmp*`、`_out*`、`_check*`、`_sub*`、`*.bak`、`*.err`、`*.png`、`*.log`、`_cdp_*.mjs`。临时产出全部写入 `.runtime/tmp/<task>/`，任务完成即清理。
2. **浏览器 Profile 隔离**：Chrome/Edge `--user-data-dir` 一律落在 `%LOCALAPPDATA%\MaaUra\browser-profile` 或 `.runtime/tmp/browser-profile`，绝不进源码与截图目录。
3. **代码与运行态彻底解耦**：所有可写路径统一通过 `maaura.core.paths` 解析，并支持环境变量 `MAAURA_RUNTIME_DIR` 覆写，使测试完全隔离在临时目录。生产代码严禁出现 `_research/`、`_debug/`、`_shots/` 字符串。
4. **绝不追踪本机配置与版权大文件**：`device.local.json`、`scheduler.json`、`*.sqlite3`、`*.onnx`、游戏模板 `*.png` 全部由 `.gitignore` 拦在仓外。
5. **严禁影子副本**：禁止保留 `foo.bak`、`_head_*.py`、`*.mutbak.py`、双套前端 HTML（如旧版 `index.html` 与 `skeleton.html` 共存）。历史由 Git 保管。
6. **严禁本机路径/端口/凭据硬编码**：源码和文档模板严禁出现盘符绝对路径、用户名、硬编码端口 `127.0.0.1:16416`、Webhook/SMTP 密码。

---

## 二、代码规范（Coding Standard）

### 2.1 安全红线与四道闸（最高优先级）

| 保护对象 | 策略 | 工程实现要求 |
|---|---|---|
| **宝石 / 抽卡 / 彩虹结晶消耗** | ❌ 绝对禁止 | L1 红线模板（`common.gacha` 等）排在每帧候选首位；遇到未知消耗/确认弹窗先过 `redline.gem_screen()` 与 `spend_guard()`，区分「花费动词 + 寶石」与「獲得 寶石×50」奖励页。 |
| **TP / RP 恢复道具** | ❓ 先问用户 | L1 命中 `common.refill_panel` / `common.refill_confirm` 或文案命中 `ASK_WORDS` 立即停手返回 `TaskStatus.BLOCKED_REDLINE`。 |
| **TP / RP / 金币 / 免费每日票** | ✅ 规则内允许 | 插件必须 `verified=True` 且用户已启用；消耗前同帧确认，账本无法读出时 fail-closed 延迟重试，禁止按满体力放行。 |
| **MaaFW 自定义识别回调** | 🔒 Fail-Closed | `CustomRecognition.analyze` 必须捕获所有异常并 `return None`；禁止在回调里调 `context.tasker.post_recognition`。 |
| **危险按钮带** | ⚠️ 严禁盲点 | `y ∈ [1090, 1265]` 为「取消 / 確認 / 培育結束 / 底栏轉蛋」高危带，未经同帧页面断言禁止点击。 |

### 2.2 高可维护性与可插拔任务规范（面向长期增 / 改 / 删）

1. **强制垂直切片（TaskPlugin 契约）**：
   - 所有业务功能必须实现 `src/maaura/tasks/_base.py` 中的 `TaskPlugin` 协议。
   - 宿主层（`scheduler/`、`runtime/`、`webui/`）**禁止出现任何具体玩法名称的条件分支**（如 `if task_id == "train"`）。特殊两阶段或等待型流程统一通过 `TaskResult(status=TaskStatus.WAITING, next_run=..., payload=...)` 表达。
   - **反过度防御铁律（任务纯净化原则）**：任务代码只写直白清晰的正常主流程（就像简单易懂的 `if-else`）以及本玩法明确的消费确认核验；**严禁在任务插件中掺入防御性代码膨胀**——禁止手写私有 Loading 死等循环、禁止私写重复的重试/回主页逻辑、禁止私造小词黑名单草木皆兵（不在任务模板内的界面天然由中央未知屏诊断模块处理）、禁止在每个任务里散落硬编码限时活动弹窗补丁。所有 Loading 等待、精准资源守卫、LRU 限时弹窗诊断、全屏 OCR 温柔兜底、回主页与阶梯重试/暂缓/移出均由中央模块按需接管。
   - **配置 / 运行持久态 / 追踪日志三分离**：静态用户配置（`.runtime/config/scheduler.json`）、动态运行持久态（`.runtime/state/task_state.json`，支持日/周/月自动清零计数）与步骤追踪日志（`.runtime/logs/trace-*.log`）保持物理分离；WebUI 遵循“磁盘唯一真相源 + 写后回读同步”，避免配置漂移与导出污染。
2. **零横向耦合（L1 自动封杀）**：
   - `maaura.tasks.<A>` 严禁导入 `maaura.tasks.<B>`。
   - 跨功能复用的能力（如游戏日计算、选人筛选、通用弹窗关闭、加载检测、排他锁）必须抽到 `core/`、`vision/` 或 `runtime/`。
3. **文件与函数规模硬上限**：
   - 单 `.py` 文件建议 **150~500 行**，硬上限 **800 行**（由 `hygiene.py` 强制拦截）。
   - 单函数建议 **≤ 60 行**，嵌套 **≤ 4 层**，优先使用早返回。
   - 单任务插件目录建议 **3~6 个 `.py` 文件**（如 `plugin.py`、`screens.py`、`runner.py`、`store.py`），硬上限 **8 个文件**；禁止 15 行微文件爆炸。
4. **增 / 改 / 删验收金标准**：
   - **新增功能**：建 `tasks/<id>/` + `assets/templates/<id>/` + `tests/unit/test_<id>.py` → `registry.py` 加 1 行 → `docs/status.md` 加 1 行。**核心层（`scheduler/runtime/webui`）改动行数 = 0**。
   - **修改功能**：改动严格收敛在 `tasks/<id>/` 内部，不波及其他玩法。
   - **删除功能**：`registry.py` 删 1 行 + 删 `tasks/<id>/`、对应模板与测试 + 删 `docs/status.md` 行 → L1/L2 全绿；用户旧 `scheduler.json` 中残留的该任务字段被静默归档到 `_orphaned`，不报错不丢其他配置。

### 2.3 ALAS 式彩色模板优先、高韧性循环与高速执行规范（去 OCR 认屏、多服友好）

> 实测依据：ROI 模板匹配 **~6.5 ms/次**，全屏 OCR **~568 ms/次**（慢近 90 倍）；磁盘 PNG 往返和每次任务冷启动 `ocr_server` 又额外浪费 3~6 秒。
> 稳定性教训：OCR 本质是概率推理（易繁简混匹、漏字、抗锯齿置信度抖动，且扩日服成本极高）；把 20 步流程挂在精确文字比对上且每步一抖就 `NEEDS_REVIEW` 会导致挂机频繁中断。成熟脚本（如 ALAS）的核心秘诀是：**彩色模板为主 + OCR 仅读数 + 定时补点 + 全局安全弹窗清理 + 消费与导航严格分层**。

1. **四级视觉漏斗（彻底去 OCR 认屏，模板与颜色双校为主力）**：
   - **L0 极速特征（< 2 ms）**：颜色/平均色采样（如技能页绿色 `+`、按钮亮绿可点 vs 灰暗禁用、灰卡跳过）、帧差（判断动画是否停稳/是否黑屏）。
   - **L1 彩色/图形模板匹配（3~10 ms，唯一认屏主力）**：
     - 永远限定紧凑 ROI + **允许适度位置偏移**（如 `offset=(15, 15)` 防改版微移）；
     - **推广 `match_template_color`（结构相似度 `≥ 0.85` + RGB 平均色距离校验）**：既容忍轻动画/抗锯齿/飘云不漏点，又能用颜色直接否决灰暗禁用态或异色误撞（消费确认节点仍可保持高阈值 + 多锚复核）；
     - **Scoped Matching（候选集收窄）**：每步只匹配 `common 全局红线/安全弹窗` + `当前状态预期的 2~5 个后继屏`，命中即短路返回；
     - **三服友好裁图铁律**：优先切**不含文字的纯图形/图标**放 `templates/shared/` 或 `templates/common/`（国/台/日服 100% 复用）；必须识别带字按钮或标题时，按区服切小图放 `templates/<region>/`（`tw`/`cn`/`jp`），严禁在主流程大量硬编码繁/简体精确字符串比对。
   - **L2 局部小 ROI OCR（25~80 ms，收敛为“读动态数值为主”）**：
     - 仅在 L1 确认页面后，对内存帧裁剪小块调用 `only_rec=True` 读取**动态数字**（TP/RP、票数、金币、宝石、评分、技能 Pt、倒计时、页码——全球三服通用）及极少数动态角色名/赛事属性；
     - **严禁再用 OCR 精确比对固定标题、固定按钮文案来驱动主导航状态机**；绝不把倒计时框进资源数字 ROI。
   - **L3 共享语义兜底模块（`vision/fallback.py`，400~600 ms，抗改版与未知弹窗续跑）**：
     - **仅允许 3 种触发条件**：① L1 彩色模板连续未命中（如游戏版本更新换了按钮图，或突然弹出从未见过的新活动/公告弹窗）时，通过 OCR + 按钮色块安全识别非消费关闭/推进按钮保证续跑，并自动保存现场图供后续补模板；② 高危异常弹窗二次红线安全复核；③ 长时间未知画面的诊断留证。
     - **安全边界**：兜底模块必须先过全量红线与危险词黑名单（宝石/抽卡/恢复药/購買/刪除/放棄/重置/消費），**严禁对消费确认或不可逆操作启用兜底点击**；主循环正常路径严禁每步全屏 OCR，目标仍为 **`full_ocr = 0`**。
2. **安全与韧性严格分层（融合 ALAS / MAA / MaaEnd 四层防线）**：
   - **消费/不可逆节点 = 严格 Fail-Closed**：宝石/抽卡/恢复药红线、扣 TP/RP/票最终确认、商店扣款、殿堂转籍 OK、删除/放弃存档，必须同帧完整核验，缺一即停；
   - **非消费导航/翻页/领奖/动画/跳过 = 高韧性四层自动容错**：
     - **第一层（彩色模板快通道）**：`ui_loop` 每帧先查红线 → 扫已知安全弹窗模板 → 扫预期彩色模板（支持多版本皮肤列表）→ 按钮按 `interval=2~3s` 定时补点防吞点；
     - **第二层（`Or` 冗余与共享语义兜底）**：模板连续未命中时唤醒 `vision/fallback.py`，在不触碰红线/危险词的前提下安全消掉新弹窗或按安全语义定位改版按钮续跑，并落盘样本待补模板；
     - **第三层（温和回退与重启自救）**：兜底仍未推进时先尝试温和返回主页，必要时触发重启游戏重入（单任务最多 3 次）；
     - **第四层（错任务排后让位与单点移出待更新）**：单次失败先回主页清场并**将出错任务退避排到其他健康任务之后**；满 3 次仍失败仅把**该坏任务移出活跃队列等待更新**（红字日志 + 存现场图 + 推通知），绝不拖垮整套无人值守挂机。
3. **四大提速工程纪律**：
   - **常驻引擎进程内复用**：由单一常驻 `Engine` 持有 `Controller / Resource / Tasker` 与模板内存缓存，任务作为插件在进程内直接跑，任务冷启动耗时压到 **< 50 ms**。
   - **全程内存帧，零正常路径磁盘 PNG 往返**：截帧直接保留内存 `np.ndarray` 供 L0/L1/L2 复用；启用内存环形缓冲（最近 5~8 帧），**仅失败/超时/红线拦截时才落盘留证**。
   - **事件驱动短轮询取代固定 `sleep`**：点击后统一用 `tap_and_wait(pos, expect=..., min_delay_ms=150, poll_ms=150, timeout_s=8.0)`，下一屏一到位立刻推进；遇到 `loading` 自动降频轮询；严禁堆砌 `time.sleep(1.6)`。
   - **性能 SLA 与强制遥测**：每次任务结束自动输出 `[perf] task=... total=... steps=... caps=... tpl_hits=... roi_ocr=... full_ocr=...`。
     - 回主页 / 领礼物 / 领任务：**≤ 15~20s，`full_ocr = 0`**
     - 竞技场 / 每日竞赛 / 传奇（操作段）：**≤ 15~25s，`full_ocr ≤ 1`**
     - 育成开局 / 育成结算：**≤ 25~45s，`full_ocr ≤ 1`**
     - 商店 / 巡演 / 剧情（单次/单话）：**≤ 20~35s，`full_ocr ≤ 1`**

### 2.4 编码风格、边界校验与稳定性约束

1. **唯一导入路径**：全仓统一 `from maaura.xxx import yyy`，严禁 `sys.path` 注入与双轨导入。
2. **边界严防、内部 Fail-Fast**：
   - **边界必须严检**：HTTP 请求、CLI 参数、配置文件、ADB/OCR/网络 IO、安全红线。非法输入立即抛明确异常或返回 4xx（含字段名、实际值、期望值），绝不静默修补默认值。
   - **内部直奔主题**：内部契约必有键直接 `d["k"]` / `obj.attr`；禁止无依据 `d.get("k", "")`、`if x is None: return ...` 假降级；禁止宽泛 `except Exception` 吞错（仅 `CustomRecognition.analyze` 与显式标注的非关键日志/留档旁路允许，且旁路必须打 `warning`）。
   - **禁止提前抽象**：无第二个真实实现前不造基类、工厂或套娃 Adapter；禁止 `TODO` / `NotImplementedError` 占位。
3. **防死锁与原子持久化**：
   - 严禁调用无超时的 `job.wait()`（MaaFW 在 ADB 断连时会永久卡死），统一走 `wait_job_bounded(job, timeout_s=15.0)`。
   - 所有子进程调用必须带 `timeout`、`encoding="utf-8"`、`CREATE_NO_WINDOW` 及退出回收。
   - 所有关键 JSON 状态统一走 `core.atomic_io.write_json_atomic()`（`tmp → fsync → .bak → os.replace`）；资源账本必须分记 `tp_at` / `rp_at`，只推进整周期保留零头。
4. **注释只写“为什么”**：禁止复述代码的废话注释；凡红线、状态机排位、特殊坐标/ROI、历史踩坑规避项，**必须用中文写明真实事故原因**，避免后续重构误删护栏。
5. **单一轻量前端**：只保留一套离线前端（`webui/static/{index.html, app.js, api.js, style.css}` + `vendor/`），`/api/state` 绝对只读、绝不触发截图或重连。

---

## 三、维护规范与双模型协作协议（Gemini 4 Neon 指挥 GPT-6.3 Astra）

### 3.1 角色分工

- **Gemini 4 Neon（架构师 + 指挥官 + 审阅官）**：
  - 把控整体架构、维护唯一真相源 `docs/status.md` 与 `AGENTS.md`；
  - 拆分小粒度、边界清晰的 Task Packet（每单预期 **≤ 300 行 / ≤ 5 文件**）；
  - 统一管理全局唯一的【**实机独占锁**】（同一时刻最多 1 个 Astra 持锁操作模拟器）；
  - 收到交付后**亲自核查真实 `git diff` 与测试/实机输出**，对照 §3.4 十条否决清单把关，合格后立即推动原子提交。
- **GPT-6.3 Astra（编码 + 重构 + 实机执行官）**：
  - 严格在 Neon 授予的**文件白名单**内编码，未经明确批准禁止新建文件、禁止修改白名单外文件；
  - 仅在获授【实机独占锁】时访问模拟器、ADB 或 WebUI；
  - 交付前必须亲自跑通 L1 门禁、相关 L2 单测（及持锁时的 L3 实机闭环），如实提交原始输出与 `[perf]` 遥测，禁止“目测没问题”。

### 3.2 派单模板（Neon → Astra，六要素缺一不可）

```markdown
### [Task ID] 一句话目标
1. **目标与验收标准（DoD）**：可客观核验的完成判据。
2. **写作用域白名单**：
   - 允许修改：[...]
   - 允许新增：无（或精确路径列表）
   - 禁止触碰：红线闸门、registry 之外的无关插件、并发任务文件
3. **实机独占锁**：`授予` / `未授予（禁止碰 ADB、模拟器与 8765 端口）`
4. **最小必要上下文**：相关接口/函数名、对应 `docs/game-knowledge.md` 章节（禁止盲扫全仓或复制旧库代码）。
5. **关键设计约束**：必须复用的底座模块、L1 模板优先策略、边界校验点与禁止事项。
6. **交付必跑命令**：`python -m maaura.cli.hygiene` + 指定 `unittest` +（如持锁）实机命令。
```

### 3.3 交付回执模板（Astra → Neon）

```markdown
### [Task ID] 交付回执
- **结论**：完成 / 部分完成 / 阻塞（唯一根因）
- **改动清单**：`git diff --stat` 真实输出
- **改动摘要**：按文件 1~2 句说明关键逻辑、边界校验与红线保持情况
- **验证证据**：
  - L1 门禁：`python -m maaura.cli.hygiene` 退出码与输出
  - L2 测试：命令、用例数与结果
  - L3 实机（若持锁）：触发方式、关键日志、`[perf]` 行、终态与下轮排期
- **工作区清洁度**：`git status -s` 确认无临时垃圾
- **待 Neon 决策项**：无则写「无」
```

### 3.4 Neon 十条一票否决清单（命中任一条直接打回）

1. **红线受损**：弱化四道闸、误增宝石/道具点击路径、未 fail-closed、未经实机验收私自改 `verified=True`。
2. **越界与垃圾**：修改白名单外文件、未批新建碎片文件、仓库内遗留 `_tmp*`/`*.bak`/临时截图。
3. **破坏可插拔性**：出现 `tasks/<A> -> tasks/<B>` 横向导入、在核心层硬编码具体玩法名、单插件超 8 文件。
4. **滥用 OCR 或过度脆停**：新增玩法仍用 OCR 精确文案比对代替图形模板认屏（尤其固定标题/按钮）、主循环默认全屏 OCR、非消费导航动辄直接 `NEEDS_REVIEW` 不走定时补点与自愈、正常流程写读磁盘 PNG、堆砌固定死等 `sleep(>=1.0)`。
4.5 **在任务插件里掺入防御性代码膨胀（反过度防御一票否决）**：在 `tasks/<id>/` 中私写 Loading 等待循环、私写通用弹窗/限时活动补丁、私写调度级重试/回主页胶水、用孤立小词做草木皆兵的资源检查、或用 `.get()` / 宽泛 `except` 兜底掩盖内部契约缺陷。
5. **反模式回潮**：`sys.path` hack、双轨导入、内部滥用 `.get()` 掩盖必选键、宽泛 `except Exception` 吞错、复制已有底座函数。
6. **路径/环境硬编码**：盘符绝对路径、硬编码端口 `16416`、生产代码引用 `_research/_debug/_shots`。
7. **死锁与持久化隐患**：无超时 `.wait()`、无超时子进程、非原子 `write_text` 写核心状态 JSON。
8. **文件超限**：单业务文件超过 800 行未拆分。
9. **脆弱或作弊测试**：`ast.parse + exec()` 抠私有方法测试、放宽断言/删失败用例、碰真实配置文件。
10. **无真实证据交差**：缺 L1/L2 命令真实输出，或实机任务缺 `[perf]` 指标行与终态日志。

### 3.5 三层门禁与 Git 提交纪律

- **L1 静态与卫生门禁（< 2 秒，每次提交必过）**：`python -m maaura.cli.hygiene`（+ 修改 pipeline 时的 `check_pipeline`）。
- **L2 核心契约单测（< 15 秒，全仓收敛至 ≤ 30 个高质量测试文件）**：覆盖红线正反例、调度与账本、原子写、排他锁、模板匹配算法、插件可删性。
- **L3 实机端到端验收**：从 WebUI 发起 → 无人干预跑通 → 自动进入等待态并产出达标 `[perf]` 行；挂机稳定性沿用连续 5 环标准（月级任务为 1 次实机 + 模拟跨月）。
- **原子提交纪律**：每个通过审阅的 Task Packet 立即独立 commit，严禁攒几十个脏文件；格式 `<type>(<scope>): <中文简述>`；结构搬迁与行为改动分开提交。
- **文档不膨胀纪律**：`docs/status.md` 永远原地更新状态行，严禁往末尾无限追加流水账。
