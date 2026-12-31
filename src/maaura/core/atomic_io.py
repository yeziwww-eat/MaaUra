import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Iterator


def backup_path_for(path: Path) -> Path:
    return path.with_name(f"{path.name}.bak")


@contextmanager
def _staged(path: Path, data: bytes) -> Iterator[Path]:
    stream = NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def write_text_atomic(
    path: Path, content: str, *, keep_backup: bool = True, encoding: str = "utf-8"
) -> Path:
    if path.is_dir():
        raise IsADirectoryError(path)
    if not isinstance(content, str):
        raise TypeError(f"content 类型为 {type(content).__name__}，期望 str")
    return _write_atomic(path, content.encode(encoding), keep_backup, json_backup=False)


def _valid_json(data: bytes) -> bool:
    try:
        json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


def _write_atomic(path: Path, data: bytes, keep_backup: bool, *, json_backup: bool) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _staged(path, data) as tmp:
        if keep_backup and path.exists():
            # 旧文件可能不是 UTF-8，备份必须保留原始字节。
            previous = path.read_bytes()
            if not json_backup or _valid_json(previous):
                backup = backup_path_for(path)
                with _staged(backup, previous) as staged_backup:
                    os.replace(staged_backup, backup)
        os.replace(tmp, path)
    return path


def write_json_atomic(
    path: Path, data: Any, *, keep_backup: bool = True, indent: int = 2
) -> Path:
    content = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    if path.is_dir():
        raise IsADirectoryError(path)
    return _write_atomic(path, content.encode('utf-8'), keep_backup, json_backup=True)


def read_json_with_backup(path: Path, *, fallback_to_backup: bool = True) -> tuple[Any, bool]:
    candidates = (path, backup_path_for(path)) if fallback_to_backup else (path,)
    errors = []
    for candidate in candidates:
        try:
            return json.loads(candidate.read_text(encoding="utf-8")), candidate != path
        except FileNotFoundError:
            continue
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            errors.append(f"{candidate}: {exc}")
    if errors:
        raise ValueError(f"无法恢复 JSON {path}：{'；'.join(errors)}")
    raise FileNotFoundError(path)
