# 贡献 MaaUra v2

先读 [工程约束](AGENTS.md)。PR 请说明复现步骤、修改边界、风险及验证结果。不要提交配置、日志、账号画面或通知凭据。

## 安全与稳态

- 零宝石、零抽卡、零彩虹结晶消耗。奖励不是消费；底栏常驻的「轉蛋」不是确认弹窗。恢复药必须停手询问用户，返回 `BLOCKED_REDLINE`。未在同帧精确认屏，禁止点击 `y ∈ [1090, 1265]`。
- 消费与不可逆动作必须严格校验，资源未知不放行。未经实机闭环验收不得启用 `verified`。识别回调异常返回 `None`，不在回调中递归发起识别。
- 非消费导航遵循四层防线：彩色多皮肤模板与定时补点 → 共享联合分类兜底 → 温和回退与重启重入 → 错任务退避排后，连败 3 次只隔离该任务。未知页面不盲点，消费确认禁止语义兜底。

## 插件和素材

在 `src/maaura/tasks/<id>/` 实现 `TaskPlugin` 并注册，每个插件最多 8 个 Python 文件，零横向导入。调度、运行时和 WebUI 不写玩法特例。

固定页面用结构相似度与 RGB 色距双校；仅在确认页面后用小 ROI OCR 读动态值。共享兜底经 `Navigator` 调用。L1 卫生门禁的 OCR 棘轮只降不涨，不放宽预算换取通过。

新模板优先裁共享图标，带字按区服分目录。PR 只提交锚点、ROI、来源说明与无版权合成测试数据；版权 PNG、原帧和 ONNX 不入仓，不用 `git add -f`。

## PR 验证

按 [README](README.md) 安装依赖，准备 Node 20，在仓库根目录执行：

```powershell
$env:PYTHONPATH = "$PWD\src;$PWD\py_libs"
python -m maaura.cli.hygiene
node --check src/maaura/webui/static/api.js
node --check src/maaura/webui/static/app.js
$ci = Get-Content -Raw -Encoding UTF8 .github/workflows/ci.yml | ConvertFrom-Json
foreach ($step in $ci.jobs.gates.steps) {
    if ($step.run -like 'python -m unittest *') {
        $targets = $step.run.Split(' ')[3..($step.run.Split(' ').Length - 1)]
        python -m unittest @targets
        if ($LASTEXITCODE) { throw $step.run }
    }
}
```

[CI 清单](.github/workflows/ci.yml) 使用 YAML 的 JSON 子集。两平台跑静态检查和清单测试；Windows 另跑含桌面、浏览器、调度和年度模拟的离线集。新增无素材测试请同步清单。需要现场截图或私有模板的用例留在本地：补齐素材后另跑 `python -m unittest discover -s tests -t . -v`，如实报告缺失与跳过，禁止修改断言绕过失败。
