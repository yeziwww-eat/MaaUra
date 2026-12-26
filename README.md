# MaaUra v2

基于 **MaaFramework** 驱动的《赛马娘 Pretty Derby（繁中服）》Windows 模拟器自动化助手（洁净重构版），以 **资产绝对安全、高可维护可插拔、模板优先高速执行** 为核心设计目标。

## 核心设计原则

1. **安全红线不可妥协**：宝石/抽卡绝对禁止；恢复道具必须先问用户；TP/RP/金币在明确授权与校验下按规则消耗；识别异常一律 fail-closed。
2. **高度可维护（TaskPlugin 垂直切片）**：每个玩法独立位于 `src/maaura/tasks/<id>/`（≤ 8 个文件），通过 `src/maaura/tasks/registry.py` 单点注册，零横向导入；增、改、删玩法无需改动调度器、运行态或前端核心代码。
3. **模板优先极速执行**：常驻进程内 `Engine` + 内存帧复用 + L0 颜色/帧差 → L1 局部 ROI 模板（3~10 ms，主力）→ L2 小 ROI OCR（按需读数）→ L3 全屏 OCR（仅作异常兜底），配合事件驱动短轮询替代固定 `sleep`。
4. **洁净工作区**：所有本机配置、状态库、日志、截图、锁和临时产物严格收敛在 `.runtime/`（全目录 `.gitignore`）。

## 环境与本地检查

- **系统与运行时**：Windows + CPython 3.15（64 位）+ MuMu 模拟器（720×1280 竖屏）
- **依赖目录**：可直接复用 `F:\工作区2\py_libs` 或在本目录执行 `python -m pip install --target py_libs -r requirements.txt`
- **本机设备配置**：复制 `assets/examples/device.example.json` 到 `.runtime/config/device.local.json` 并填入本机路径（不入仓）
- **OCR 模型**：将 PP-OCRv5 中文模型 `det.onnx` / `rec.onnx` 放到 `assets/resource/model/ocr/`（不入仓；同目录 `keys.txt` 已随仓提供）

```powershell
# 设置包与依赖路径
$env:PYTHONPATH = "$PWD\src;F:\工作区2\py_libs"
$env:MAA_DEVICE_CONFIG = "$PWD\.runtime\config\device.local.json"

# L1 静态与工作区卫生门禁
python -m maaura.cli.hygiene

# L2 单元测试（离线，不连模拟器）
python -m unittest discover -s tests -t . -v
```

## 文档导航

- 工程宪法（AI 开局必读）：[AGENTS.md](AGENTS.md)
- 完整代码 / 工作区 / 维护规范：[docs/standards.md](docs/standards.md)
- 游戏领域知识卡（ROI / 红线 / 避坑）：[docs/game-knowledge.md](docs/game-knowledge.md)
- 当前重构进度看板：[docs/status.md](docs/status.md)
- 长期开发路线图（M6–M10）：[docs/roadmap.md](docs/roadmap.md)
- 双模型协作提示词：[docs/prompts/gemini-4-neon.md](docs/prompts/gemini-4-neon.md) · [docs/prompts/gpt-6.3-astra.md](docs/prompts/gpt-6.3-astra.md)

## 许可说明

- 自研代码采用 [GPL-3.0](LICENSE) 开源许可；第三方依赖说明见 [THIRD_PARTY.md](THIRD_PARTY.md)。
- 游戏截图与模板素材版权归 **Cygames** 所有，不随代码入仓，亦不随 GPL-3.0 授权，仅限本地学习与识别用途。
