import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT: Path = Path(__file__).resolve().parents[3]


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    root: Path
    config: Path
    state: Path
    logs: Path
    locks: Path
    shots: Path
    tmp: Path

    def ensure_dirs(self) -> None:
        for directory in (self.config, self.state, self.logs, self.locks, self.shots, self.tmp):
            directory.mkdir(parents=True, exist_ok=True)


def project_root() -> Path:
    return PROJECT_ROOT


def assets_dir(root: Path | None = None) -> Path:
    return (PROJECT_ROOT if root is None else root) / "assets"


def templates_dir(root: Path | None = None) -> Path:
    return assets_dir(root) / "templates"


def resource_dir(root: Path | None = None) -> Path:
    return assets_dir(root) / "resource"


def ocr_model_dir(root: Path | None = None) -> Path:
    return resource_dir(root) / "model" / "ocr"


def _checked_path(name: str, value: str | Path) -> Path:
    if not str(value).strip():
        raise ValueError(f"{name}={value!r}，期望非空白路径")
    return Path(value)


def runtime_paths(runtime_root: str | Path | None = None) -> RuntimePaths:
    if runtime_root is not None:
        root = _checked_path("runtime_root", runtime_root)
    elif "MAAURA_RUNTIME_DIR" in os.environ:
        root = _checked_path("MAAURA_RUNTIME_DIR", os.environ["MAAURA_RUNTIME_DIR"])
    else:
        root = PROJECT_ROOT / ".runtime"
    return RuntimePaths(root, root / "config", root / "state", root / "logs",
                        root / "locks", root / "shots", root / "tmp")


def device_config_path(runtime_root: str | Path | None = None) -> Path:
    if runtime_root is None and "MAA_DEVICE_CONFIG" in os.environ:
        return _checked_path("MAA_DEVICE_CONFIG", os.environ["MAA_DEVICE_CONFIG"])
    return runtime_paths(runtime_root).config / "device.local.json"


def scheduler_config_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).config / "scheduler.json"


def task_state_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).state / "task_state.json"


def ledger_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).state / "resource_ledger.json"


def stats_db_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).state / 'stats.sqlite3'


def runs_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).state / "runs.json"


def device_lock_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).locks / "device-owner.lock"


def desktop_lock_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).locks / "desktop.json"


def desktop_icon_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).state / "maaura.ico"


def webui_pid_path(runtime_root: str | Path | None = None) -> Path:
    return runtime_paths(runtime_root).locks / "webui.pid"
