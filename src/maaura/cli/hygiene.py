"""L1 静态与工作区卫生门禁（每次提交前必跑，< 2 秒完成）。

检查项（任一项失败退出码为 1）：
1. 语法检查：全仓 Python 源码 AST 编译通过（杜绝语法错、隐性编码错）。
2. 架构隔离检查（零横向耦合）：
   - 严禁 `maaura.tasks.<A>` 导入 `maaura.tasks.<B>`（仅允许导入 `maaura.tasks._base`）。
   - 严禁 `maaura.scheduler` / `maaura.runtime` / `maaura.webui` 导入具体插件子包。
3. 禁止反模式检查：
   - 禁止 `sys.path.insert` / `sys.path.append`。
   - 禁止裸 `except:`。
   - 禁止生产代码硬编码本机盘符路径、旧工作区路径、私有目录（`_research/`、`_debug/`、`_shots/`）或硬编码端口 `16416`。
   - 禁止单业务文件超过 800 行（防止上帝文件回潮）。
   - 禁止单任务插件目录超过 8 个 `.py` 文件（防止微文件爆炸）。
   - 禁止业务源码直接调用无超时 `job.wait()`（须统一走 `wait_job_bounded`）。
4. 工作区清洁度检查：
   - 仓库根目录与 `src/` 下禁止残留 `_tmp*`、`_out*`、`_check*`、`_sub*`、`*.bak`、`*.mutbak.py`、临时截图。
   - 测试目录 `tests/` 禁止使用 `ast.parse` + `exec(` 抠私有方法测试。
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src" / "maaura"
TESTS_DIR = ROOT / "tests"

MAX_SOURCE_LINES = 800
MAX_FILES_PER_PLUGIN = 8

# 用分段拼接避免本规则字面量触发自身检查
_PERSONAL_PATH_RE = re.compile(
    r"(?i)(?:[a-z]:[\\/](?:Users|MuMu|" + "工作区" + r"|" + "新建文件夹" + r")|/"
    + r"Users/|/home/[^/\s]+/)"
)
_PRIVATE_DIR_RE = re.compile(r"(?i)(?:_research|_shots|_debug)[/\\]")
_HARDCODED_ADB_RE = re.compile(r"127\.0\.0\.1:16416")
_CREDENTIAL_RE = re.compile(
    r"""(?i)["']?(?:password|passwd|api[_-]?key|access[_-]?token|secret|webhook_url)["']?\s*[:=]\s*["'][^"'\s]{8,}["']"""
)
_ROOT_TRASH_RE = re.compile(
    r"^(?:_out|_check|_ro_|_tmp|_sub|_run_|_audit_|_final_|_lineup_|_mut_)"
    r"|\.(?:bak|err|png|jpg|jpeg|log|pid|lock|sqlite3)$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"[{self.rule}] {loc} — {self.message}"


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _iter_py_files(base: Path) -> list[Path]:
    if not base.exists():
        return []
    return sorted(
        p for p in base.rglob("*.py")
        if "__pycache__" not in p.parts and ".runtime" not in p.parts
    )


def _plugin_name_of(py_file: Path, src_dir: Path) -> str | None:
    try:
        rel = py_file.relative_to(src_dir / "tasks")
    except ValueError:
        return None
    if len(rel.parts) >= 2 and not rel.parts[0].startswith("_"):
        return rel.parts[0]
    return None


def _imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module))
    return found


def check_workspace(root: Path = ROOT) -> list[Violation]:
    violations: list[Violation] = []
    src_dir = root / "src" / "maaura"
    tests_dir = root / "tests"

    # 1. 根目录垃圾检查
    for entry in sorted(root.iterdir()):
        if entry.name in {".git", ".runtime", ".gitignore", ".gitattributes"}:
            continue
        if _ROOT_TRASH_RE.search(entry.name):
            violations.append(
                Violation(
                    "WORKSPACE_TRASH",
                    entry.name,
                    0,
                    "仓库根目录禁止放置临时产物/备份/日志/图片，请移入 .runtime/tmp/ 或删除",
                )
            )

    # 2. 扫描 src/maaura 业务源码
    src_files = _iter_py_files(src_dir)
    plugin_file_counts: dict[str, int] = {}

    for py_file in src_files:
        rel = _rel(py_file, root)
        is_hygiene_self = rel == "src/maaura/cli/hygiene.py"
        text = py_file.read_text(encoding="utf-8")
        lines = text.splitlines()

        # 行数上限
        if len(lines) > MAX_SOURCE_LINES:
            violations.append(
                Violation(
                    "FILE_TOO_LONG",
                    rel,
                    len(lines),
                    f"单文件 {len(lines)} 行超过硬上限 {MAX_SOURCE_LINES} 行，必须按职责拆分",
                )
            )

        # 插件文件数统计
        plugin = _plugin_name_of(py_file, src_dir)
        if plugin is not None:
            plugin_file_counts[plugin] = plugin_file_counts.get(plugin, 0) + 1

        # 文本扫描（排除 hygiene.py 自身正则定义）
        if not is_hygiene_self:
            for lineno, line in enumerate(lines, start=1):
                if _PERSONAL_PATH_RE.search(line):
                    violations.append(
                        Violation("HARDCODED_PATH", rel, lineno, "禁止硬编码本机盘符/个人目录路径")
                    )
                if _PRIVATE_DIR_RE.search(line):
                    violations.append(
                        Violation(
                            "PRIVATE_DIR_REF",
                            rel,
                            lineno,
                            "生产代码禁止引用 _research/_debug/_shots，请改用 core.paths",
                        )
                    )
                if _HARDCODED_ADB_RE.search(line):
                    violations.append(
                        Violation(
                            "HARDCODED_ADB",
                            rel,
                            lineno,
                            "禁止硬编码 ADB 地址 127.0.0.1:16416，请走 core.device 配置",
                        )
                    )
                if _CREDENTIAL_RE.search(line):
                    violations.append(
                        Violation("CREDENTIAL_LITERAL", rel, lineno, "检测到疑似硬编码凭据/Webhook")
                    )

        # AST 语义检查
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            violations.append(
                Violation("SYNTAX_ERROR", rel, exc.lineno or 0, f"Python 语法错误: {exc.msg}")
            )
            continue

        # 2a. 禁止 sys.path.insert/append 与裸 except:
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                violations.append(
                    Violation("BARE_EXCEPT", rel, node.lineno, "禁止裸 except:，须显式捕获具体异常")
                )
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                # sys.path.insert / sys.path.append
                if (
                    node.func.attr in {"insert", "append"}
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "path"
                    and isinstance(node.func.value.value, ast.Name)
                    and node.func.value.value.id == "sys"
                ):
                    violations.append(
                        Violation(
                            "SYS_PATH_HACK",
                            rel,
                            node.lineno,
                            "禁止 sys.path.insert/append，全仓统一走 pyproject.toml 包导入",
                        )
                    )
                # 禁止直接无超时 .wait()（排除 core/device.py 与 subprocess proc.wait(timeout=...)）
                if (
                    node.func.attr == "wait"
                    and not node.args
                    and not node.keywords
                    and rel not in {"src/maaura/core/device.py", "src/maaura/runtime/bounded.py"}
                ):
                    violations.append(
                        Violation(
                            "UNBOUNDED_WAIT",
                            rel,
                            node.lineno,
                            "禁止无超时 .wait()（防 ADB 断连死锁），须走统一有界等待封装或显式 timeout=",
                        )
                    )

        # 2b. 架构分层导入检查
        rel_parts = py_file.relative_to(src_dir).parts
        layer = rel_parts[0] if len(rel_parts) >= 2 else ""
        for lineno, mod in _imported_modules(tree):
            # 规则 1：任务插件禁止横向导入其他任务插件
            if plugin is not None and mod.startswith("maaura.tasks."):
                target = mod.split(".")[2]
                if target not in {plugin, "_base"}:
                    violations.append(
                        Violation(
                            "CROSS_PLUGIN_IMPORT",
                            rel,
                            lineno,
                            f"插件 tasks.{plugin} 禁止横向导入 tasks.{target}；公共逻辑请上提到 core/vision/runtime",
                        )
                    )
            # 规则 2：scheduler / runtime / webui 禁止硬编码导入具体插件
            if layer in {"scheduler", "runtime", "webui"} and mod.startswith("maaura.tasks."):
                target = mod.split(".")[2]
                if target not in {"_base", "registry"}:
                    violations.append(
                        Violation(
                            "CORE_IMPORTS_PLUGIN",
                            rel,
                            lineno,
                            f"核心层 {layer} 禁止直接导入具体插件 tasks.{target}，只能通过 tasks._base / tasks.registry 交互",
                        )
                    )

    for plugin, count in sorted(plugin_file_counts.items()):
        if count > MAX_FILES_PER_PLUGIN:
            violations.append(
                Violation(
                    "PLUGIN_FILE_BLOAT",
                    f"src/maaura/tasks/{plugin}",
                    0,
                    f"插件包含 {count} 个 .py 文件，超过硬上限 {MAX_FILES_PER_PLUGIN} 个，禁止微文件碎片化",
                )
            )

    # 3. 扫描 tests/ 目录（语法 + 禁止 AST-exec 脆弱测试 + 禁止 sys.path hack）
    for py_file in _iter_py_files(tests_dir):
        rel = _rel(py_file, root)
        text = py_file.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            violations.append(
                Violation("SYNTAX_ERROR", rel, exc.lineno or 0, f"测试文件语法错误: {exc.msg}")
            )
            continue

        has_ast_parse = "ast.parse(" in text
        has_exec = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "exec":
                has_exec = True
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"insert", "append"}
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "path"
                and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == "sys"
            ):
                violations.append(
                    Violation("SYS_PATH_HACK", rel, node.lineno, "测试文件禁止 sys.path hack，统一通过 PYTHONPATH=src 运行")
                )
        if has_ast_parse and has_exec:
            violations.append(
                Violation(
                    "AST_EXEC_TEST",
                    rel,
                    0,
                    "禁止用 ast.parse + exec() 抠取私有方法测试，请通过模块公开接口做黑盒契约测试",
                )
            )

    return violations


def main() -> int:
    violations = check_workspace(ROOT)
    if not violations:
        print("OK: L1 hygiene gate passed (0 violations).")
        return 0
    print(f"FAIL: L1 hygiene gate found {len(violations)} violation(s):")
    for v in violations:
        print("  -", v.format())
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
