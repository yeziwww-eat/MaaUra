# AGENTS.md — MaaUra v2 工程宪法（开局必读）

> 适用对象：**Gemini 4 Neon（指挥 / 架构 / 审阅）** 与 **GPT-6.3 Astra（执行 / 编码 / 实机）**。
> 生效优先级：**§1 安全红线 > 本文件 > `docs/standards.md` > 单次派单 > 历史旧库**。
> 完整细则见 `docs/standards.md`；已实测游戏坐标/ROI/踩坑见 `docs/game-knowledge.md`；当前唯一进度见 `docs/status.md`。

## 1. 安全红线（零妥协，高于效率与一切功能目标）

1. **宝石与抽卡资源绝对禁止消耗**（含免费/有偿宝石、转蛋、彩虹结晶消耗）。每帧识别必须优先过红线屏检查；区分「花费动词 + 寶石」与结算奖励「獲得 寶石×50」。
2. **恢复道具（TP/RP 药水等）必须先问用户**，识别到恢复弹窗立即停手（`TaskStatus.BLOCKED_REDLINE`），严禁自动点击确认。
3. **TP / RP / 金币 / 免费每日票**在自动调度中仅允许在对应插件 `verified=True`、配置显式启用且通过同帧/账本校验后使用；为完成 §1.6 的首次实机验收，仅允许在用户明确授权的单次手动 WebUI 触发（`allow_unverified=True` 且 `enabled=True, dry_run=False`）下放行消费校验（自动调度 `tick_once` 永不放行 `verified=False`）；读不到资源一律 fail-closed，严禁按“满资源”放行。
4. **MaaFW 自定义识别回调（`CustomRecognition.analyze`）必须 fail-closed**：最外层 `except Exception: return None`（MaaFW 会把抛异常当“识别命中”）。回调内严禁调 `tasker.post_recognition`。
5. **严禁盲点危险带**：`y ∈ [1090, 1265]` 是「取消 / 確認 / 培育結束 / 底栏轉蛋」高危区，未断言当前精确页面绝不点击。
6. **严禁擅自开启 `verified=True`**：只有通过 WebUI 实机端到端验收并由 Neon 核实日志后，才可标为已验证。
7. **安全与韧性严格分层（ALAS + MAA + MaaEnd 四层防线）**：**仅在消费/不可逆确认节点**（宝石/抽卡/恢复药红线、扣 TP/RP/票确认、商店扣款、殿堂转籍 OK、删除/放弃存档）实施严格 Fail-Closed；**其余 95% 的纯导航、翻页、跳过、领奖与加载环节**必须走四层防线（① 彩色模板快通道与多皮肤模板 → ② 节点级 `Or` 冗余与共享语义兜底模块 `vision/fallback.py` 自动消掉新弹窗或定位改版换皮按钮续跑 → ③ 任务内温和回退与重启重入 → ④ 错任务退避排后让位，连败 3 次仅单点移出活跃队列待更新，绝不拖垮其他健康任务）。

## 2. 架构与速度铁律（高可维护 + 极速执行）

### 2.0 超级模块化与反过度防御宪法（永久适用，后续所有功能开发强制遵守）
- **任务只写纯净正常主流程（直白 `if-else`，拒绝防御性膨胀）**：每个玩法插件（`src/maaura/tasks/<id>/`）只管自己清晰、直白的正常业务流转。**严禁在任务业务代码中掺入过度防御代码**：禁止私写 Loading 死等循环、禁止私写泛化的重试/回主页胶水、禁止私造小词黑名单/草木皆兵的资源检查、禁止把每个偶发活动弹窗硬塞进单任务内部逻辑。
- **横切能力 100% 归中央独立模块按需接管**：
  1. **Loading 守卫与精准资源守卫**（`vision/guards.py`）：由底层同帧同步统一执行；只拦截精准消费/抽卡/恢复确认，不靠孤立小词草木皆兵（不在任务模板里的未知界面天然交由诊断模块处理）。
  2. **未知屏三阶段诊断模块**（`vision/diagnose.py` + `vision/fallback.py`）：正常流程不扫偶发弹窗库；遇未知屏才进诊断——先按 **Move-to-Front LRU 动态提权顺序**扫 2 轮限时/偶发安全弹窗模板库，仍未中才唤醒温柔全屏 OCR 语义兜底（5 重铁证放行安全活动/报酬单钮并存样，绝不触碰消费确认）。
  3. **中央调度阶梯模块**（`scheduler/actions.py` + `scheduler/runner.py`）：所有排障、回主页、立即重试、暂缓排后、移出队列、暂停均作为独立调度小模块按清晰阶梯（`排障/回主页重试×2 → 暂缓队列×2 → 移出队列`）统一编排。
  4. **三文件物理分离**：用户静态配置（`.runtime/config/scheduler.json`）、动态运行持久态（`.runtime/state/task_state.json`，含日/周/月自动清零计数）、开发者步骤追踪日志（`.runtime/logs/trace-*.log`）彻底分离，磁盘原子写为唯一真相源，WebUI 改配置必须写盘后回读同步。

1. **垂直切片 + 零横向耦合**：
   - 每个玩法独立放在 `src/maaura/tasks/<id>/`（硬上限 **8 个 `.py` 文件**），在 `src/maaura/tasks/registry.py` 注册 1 行即可启用/删除。
   - **严禁** `tasks/<A>` 导入 `tasks/<B>`；**严禁** `scheduler/`、`runtime/`、`webui/` 硬编码具体玩法名或导入具体插件。
2. **ALAS 式彩色模板优先 + 彻底去 OCR 认屏（面向三服稳定运行）**：
   - **L0 极速特征（< 2 ms）**：平均色/亮暗态采样（区分亮绿可点 vs 灰暗禁用）、帧差、黑屏检测。
   - **L1 彩色/图形模板匹配（3~10 ms，唯一认屏主力）**：
     - 认页面、认按钮、认弹窗**一律优先使用模板匹配**（支持 **`match_template_color`**：结构相似度 `≥ 0.85` + RGB 平均色距离校验 + 允许小幅位置偏移，兼顾不漏点与防误点）；
     - **多服友好裁图铁律**：优先切**纯图形/图标**（放入 `templates/shared/` 或 `templates/common/`，国/台/日服 100% 复用）；必须切带字按钮/标题时，按区服落入 `templates/<region>/`（如 `tw` / `cn` / `jp`），**严禁在业务逻辑里写死大量繁/简体精确字符串比对**（避免繁简混匹、漏字抽风与日服扩展噩梦）。
   - **L2 局部小 ROI OCR（25~80 ms，仅用于读动态数值与极少数动态名）**：仅在 L1 确认页面后，对内存帧裁小块调 `only_rec=True` 读 **数字**（TP/RP、金币、宝石、票数、评分、技能 Pt、倒计时、页码——全球三服通用）及极少数动态角色名；**禁止用 OCR 精确匹配固定标题/按钮文案来驱动主流程**。
   - **L3 共享语义兜底模块（`vision/fallback.py`，抗游戏改版与未知弹窗）**：仅在 L1 彩色模板连续未命中时自动唤醒——先过红线/危险词硬检，再通过 OCR + 按钮色块安全消掉从未见过的新活动弹窗，或按非消费目标语义（`Or` 冗余）定位改版换皮按钮以保证续跑，同时落盘样本提醒后续补模板；**严禁对消费确认节点启用模糊兜底**；正常主循环目标仍为 `full_ocr = 0`。
3. **四层高韧性循环、错任务排后与单点隔离**：
   - **统一 `ui_loop` 韧性导航**：截内存帧 → 优先过红线闸门 → 扫全局安全弹窗模板 → 扫预期彩色模板（支持多皮肤列表）→ 定时补点防吞点（`interval=2~3s`）→ 模板连续未命中自动转入 `vision/fallback.py` 安全语义兜底续跑；
   - **错任务排后与单点移出待更新**：若单次仍失败，先回主页清场，**将出错任务退避排到健康任务之后让位**（单任务最多重启重入 3 次）；连续 3 次均失败仅将**该坏任务移出活跃队列（标为待更新/已隔离 + 存图告警）**，确保其余健康任务在无人监管下持续稳定运行。
   - 常驻进程内 `Engine` 复用 `Controller / Resource / Tasker` 与模板缓存（禁止按任务冷启子进程与 `ocr_server`）。
   - 截图全程走内存 `np.ndarray`（一帧多用，仅失败/超时把环形缓冲最近 5~8 帧落盘留证，禁止正常流程每步写读 PNG）。
   - 用事件驱动 `tap_and_wait(...)` / `ui_loop(...)` 替代固定 `time.sleep(>=1.0)`。
   - 每次实机运行必须输出 `[perf] task=... total=... caps=... tpl_hits=... roi_ocr=... full_ocr=...`。

### 共享兜底五禁

- `tasks/*` 只经 `Navigator.ui_loop` / `Navigator.probe_unknown` 兜底，禁止直接导入 `classify_unknown_screen` 或私写 `fallback_dismiss`。
- `tasks/*` 禁止私自导入/绕过中央 `vision/diagnose.py` 与 `vision/guards.py`，禁止在任务内手写重复的 Loading 死等循环、私造小词防御或通用活动弹窗兜底。
- L1 静态门禁以 `NO_DIRECT_DIAGNOSE_IN_PLUGIN` 与 `NO_DIRECT_GUARDS_IN_PLUGIN` 分别封死插件直接导入/调用诊断器及中央守卫。
- 插件禁止手拼 `RedlineViolationError(RedlineVerdict(...))`；普通业务词不得升级为 `BLOCKED_REDLINE`。
- `unknown_stop` 不点击、不立即抛错，由外层等待预算收敛。
- `vision/engine.py` 禁止业务弹窗 OCR 特例；误撞应修模板锚点。
- 禁止新增固定页面或按钮 OCR 认屏；`cli/hygiene.py` OCR 棘轮只降不涨。

## 3. 代码与工作区硬标准

- **包导入唯一**：全仓统一 `from maaura.xxx import ...`，严禁 `sys.path.insert/append` 或双轨 `try/except ImportError`。
- **规模约束**：单 `.py` 文件硬上限 **800 行**（建议 150~500 行）；禁止为 10~40 行零碎函数单独建文件。
- **边界严防、内部 Fail-Fast**：只在外部输入（HTTP/CLI/配置文件）、外部 IO（ADB/OCR/网络）和安全闸门处校验并明确报错；内部契约直取 `d["k"]`，禁止 `.get()` 掩盖必选键、禁止宽泛 `except Exception` 吞错、禁止编造 OCR 缺省值。
- **防死锁与原子写**：禁止无超时 `.wait()`（必须走统一有界等待）；核心 JSON 状态一律 `tmp + fsync + .bak + os.replace`。
- **零根目录污染**：所有运行态、配置、日志、截图、锁、临时脚本与浏览器 Profile 只能放 `.runtime/`（全目录 `.gitignore`）。
- **测试边界**：黑盒测公开接口，**严禁** `ast.parse + exec()` 抠私有方法，**严禁**写死本机路径或碰真实配置。
- **旧库只读参考**：`F:\工作区2` 仅作只读历史参考（查坐标/坑点），**严禁把旧库的耦合代码直接复制进本仓**。

## 4. Neon ↔ Astra 双模型协作纪律

- **Neon（架构师 / 指挥 / 审阅）**：负责查 `docs/status.md`、拆分原子 Task Packet（≤ 300 行 / ≤ 5 文件）、授予/回收唯一的【实机独占锁】、逐行审核真实 `git diff` 与命令输出、维护 `docs/status.md` 与 Git 提交。原则上不直接写业务代码。
- **Astra（编码 / 重构 / 实机执行）**：严格在派单白名单内编码，未经批准禁止新建文件、禁止跨任务改写；仅在获授【实机独占锁】时碰模拟器/ADB/WebUI；交付前必跑 L1 门禁与相关 L2 单测，如实回传命令原始输出与 `[perf]` 指标。

## 5. 常用验证命令（PowerShell）

```powershell
# 统一运行环境（使用本仓独立 py_libs，不依赖旧工作区）
$env:PYTHONPATH = "$PWD\src;$PWD\py_libs"
$env:MAA_DEVICE_CONFIG = "$PWD\.runtime\config\device.local.json"

# L1 静态与工作区卫生门禁（每次提交前必跑，必须 exit 0）
python -m maaura.cli.hygiene

# L2 单元测试（离线不连模拟器）
python -m unittest discover -s tests -t . -v
```
