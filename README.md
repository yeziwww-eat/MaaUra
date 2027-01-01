# MaaUra v2

基于 MaaFramework 的 Windows《赛马娘 Pretty Derby》模拟器自动化助手。桌面版使用 WebView2 展示本地 WebUI，支持托盘驻留、任务排期、资源账本、收益统计和事件通知。

培育采用数据驱动方式，覆盖全部 11+ 个剧本；`latest` 自动选择最新剧本。桌面版支持安全热更新检查。
在仓库根目录运行 [scripts/build_portable.ps1](scripts/build_portable.ps1) 可构建脱敏绿色便携包，自动排除 `.runtime/`、版权模板和模型。

**9/9 插件已实机验收**，主要环境为繁中服、720×1280 竖屏。区服配置支持 `tw`（默认）、`cn`、`jp`，不代表三服均已验收。详见[状态看板](docs/status.md)。

**M13 超级模块化**：插件只写业务流程。中央守卫同帧检查加载与资源风险；未知屏先按 LRU 顺序扫描两轮安全弹窗模板，命中前移，仍未命中才用 OCR 诊断。非消费导航可恢复失败按「每轮回主页重试最多 2 次 → 暂缓排后最多 2 轮 → 移出该任务」处理。消费确认不走模糊兜底。

用户配置 `.runtime/config/scheduler.json`、运行持久态 `.runtime/state/task_state.json` 和步骤追踪 `.runtime/logs/trace-*.log` 分开保存。排障时优先复位单个任务，不必清空配置。

**安全边界**：禁止消耗宝石、抽卡资源和彩虹结晶。遇到恢复道具弹窗停手，交用户决定。自动消耗 TP、RP、金币或免费票必须通过插件验收、显式启用和资源校验；读不到不放行。

## 首次使用

1. **准备环境**：Windows 64 位、Microsoft Edge WebView2 Runtime、支持 ADB 的模拟器。将便携包完整解压到当前用户可写目录，不要单独移动 `MaaUra.exe`。源码用户先按下节安装依赖。
2. **配置设备**：在项目或便携包根目录下创建 `.runtime/config/`。选择 [MuMu 示例](assets/examples/device.example.json) 或 [ADB 直连示例](assets/examples/device.direct_adb.example.json)，复制为 `.runtime/config/device.local.json`，填写本机 ADB 路径及管理器与实例号，或填写直连地址。
3. **核对识别资源**：准备匹配区服与版本的 `assets/templates/` 模板。源码仓库不含游戏模板和模型权重；繁中环境将 PP-OCRv5 中文模型 `det.onnx`、`rec.onnx` 放入 `assets/resource/model/ocr/`，与随仓 `keys.txt` 配套。
4. **启动与核验**：普通用户双击 `MaaUra.exe` 或使用下方源码命令。保持自动调度关闭，先单次运行回主页任务，核对目标实例和 TP/RP 读数，再按需启用已验收任务及调度。窗口关闭行为可在设置中选择，最小化到托盘不会停止调度。

## 源码启动与离线检查

在仓库根目录打开 PowerShell。实测使用 CPython 3.15（64 位）。已有依赖目录时跳过安装并替换 `PYTHONPATH` 中的依赖路径。

```powershell
python -m pip install --target py_libs -r requirements.txt
$env:PYTHONPATH = "$PWD\src;$PWD\py_libs"
$env:MAA_DEVICE_CONFIG = "$PWD\.runtime\config\device.local.json"

# 桌面环境自检与启动
python -m maaura.desktop --check
python -m maaura.desktop
```

无私有素材时按[贡献指南](CONTRIBUTING.md)运行 CI 离线集。全量发现测试另需本地模板与现场帧。常用排障命令（回放路径替换为自己的截图）：

```powershell
python -m maaura.cli.hygiene
python -m maaura.cli.check_assets
python -m maaura.cli.audit_templates
python -m maaura.cli.replay .runtime/tmp/frame.png --no-ocr
python -m maaura.cli.diagnostics export
```

## 文档导航

- [运行与排障](docs/runbook.md)：托盘权限、维护与强更、账本校准、任务复位。
- [架构与协议](docs/architecture.md)：插件接入、视觉漏斗、调度状态机。
- [游戏知识卡](docs/game-knowledge.md) · [工程约束](AGENTS.md) · [开发规范](docs/standards.md) · [路线图](docs/roadmap.md)

迁移前在 WebUI 导出调度偏好与任务配置，导入前先备份目标配置，详见[排障手册](docs/runbook.md)。本机配置、凭据、运行记录和故障截图保存在 `.runtime/`，不入仓。反馈问题前请脱敏。

## 许可

自研代码采用 [GPL-3.0](LICENSE)，依赖见[第三方说明](THIRD_PARTY.md)。游戏截图和模板素材版权归 Cygames 所有，不随代码入仓，亦不随 GPL-3.0 授权，仅限本地学习与识别用途。
