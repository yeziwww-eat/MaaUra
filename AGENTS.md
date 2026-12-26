# AGENTS.md — MaaUma v2 工程宪法（开局必读）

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

## 2. 架构与速度铁律（高可维护 + 极速执行）

1. **垂直切片 + 零横向耦合**：
   - 每个玩法独立放在 `src/maauma/tasks/<id>/`（硬上限 **8 个 `.py` 文件**），在 `src/maauma/tasks/registry.py` 注册 1 行即可启用/删除。
   - **严禁** `tasks/<A>` 导入 `tasks/<B>`；**严禁** `scheduler/`、`runtime/`、`webui/` 硬编码具体玩法名或导入具体插件。
2. **四级视觉漏斗（少用 OCR、全屏 OCR 仅作兜底）**：
   - **L0 极速特征**（< 2 ms）：像素/颜色采样、帧差、黑屏检测。
   - **L1 局部 ROI 模板匹配**（3~10 ms，**绝对主力**）：用内存帧只扫「全局红线屏 + 当前预期 2~5 个后继屏」，命中即短路。
   - **L2 局部小 ROI OCR**（25~80 ms，**按需读数**）：L1 认出页面后，对内存帧裁小块调 `only_rec=True` 读 TP/RP/票数/名称/价格。
   - **L3 全屏 OCR**（400~600 ms，**严格受限兜底**）：仅用于 L1 连续未命中（≥ 1.5s）恢复迷路/未知弹窗，或高危异常弹窗二次复核。**主循环严禁默认每步全屏 OCR**，正常任务目标 `full_ocr = 0`。
3. **砍掉隐形时间黑洞**：
   - 常驻进程内 `Engine` 复用 `Controller / Resource / Tasker` 与模板缓存（禁止按任务冷启子进程与 `ocr_server`）。
   - 截图全程走内存 `np.ndarray`（一帧多用，仅失败/超时把环形缓冲最近 5~8 帧落盘留证，禁止正常流程每步写读 PNG）。
   - 用事件驱动 `tap_and_wait(...)` 替代固定 `time.sleep(>=1.0)`。
   - 每次实机运行必须输出 `[perf] task=... total=... caps=... tpl_hits=... roi_ocr=... full_ocr=...`。

## 3. 代码与工作区硬标准

- **包导入唯一**：全仓统一 `from maauma.xxx import ...`，严禁 `sys.path.insert/append` 或双轨 `try/except ImportError`。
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
# 统一运行环境（复用本机 py_libs 依赖，不污染全局 Python）
$env:PYTHONPATH = "$PWD\src;F:\工作区2\py_libs"
$env:MAA_DEVICE_CONFIG = "$PWD\.runtime\config\device.local.json"

# L1 静态与工作区卫生门禁（每次提交前必跑，必须 exit 0）
python -m maauma.cli.hygiene

# L2 单元测试（离线不连模拟器）
python -m unittest discover -s tests -t . -v
```
