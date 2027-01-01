import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from maaura.core import paths
from maaura.core.region import DEFAULT_REGION_ID, get_region

DEVICE_CONFIG_SCHEMA_VERSION = 1

@dataclass(frozen=True, slots=True)
class DeviceConfig:
    adb_executable: Path
    mumu_manager_executable: Path | None
    instance_index: int
    adb_address: str | None
    schema_version: int = DEVICE_CONFIG_SCHEMA_VERSION
    region: str = DEFAULT_REGION_ID

    @property
    def is_direct_adb(self) -> bool:
        return self.adb_address is not None

def _check_index(index, source):
    if type(index) is not int or index < 0:
        raise ValueError(f'{source}: instance_index={index!r}，期望非负整数')

def _address_ok(value):
    match = isinstance(value, str) and re.fullmatch(r'[^:\s]+:([0-9]{1,5})', value)
    return match and 1 <= int(match[1]) <= 65535

def parse_device_config(raw: Any, *, source: str = '<dict>') -> DeviceConfig:
    if not isinstance(raw, dict):
        raise ValueError(f'{source}: raw={raw!r}，期望 dict')
    address = raw.get('adb_address')
    if address is not None and not _address_ok(address):
        raise ValueError(f'{source}: adb_address={address!r}，期望 host:port (1..65535)')
    version = raw.get('schema_version', DEVICE_CONFIG_SCHEMA_VERSION if address else None)
    if type(version) is not int or version != DEVICE_CONFIG_SCHEMA_VERSION:
        raise ValueError(f'{source}: schema_version={version!r}，期望整数 1')
    adb, manager = raw.get('adb_executable'), raw.get('mumu_manager_executable')
    if not isinstance(adb, str) or not adb.strip():
        raise ValueError(f'{source}: adb_executable={adb!r}，期望非空白字符串')
    index = raw.get('instance_index')
    if address is not None:
        if index is None:
            index = 0
        # 旧契约拒绝空字符串；仅非空的纯空白占位符等同于未指定。
        if isinstance(manager, str) and manager.isspace():
            manager = None
    elif manager is None:
        raise ValueError(f'{source}: adb_address=None, mumu_manager_executable=None，至少指定一项')
    if manager is not None and (not isinstance(manager, str) or not manager.strip()):
        raise ValueError(f'{source}: mumu_manager_executable={manager!r}，期望非空白字符串')
    _check_index(index, source)
    region = raw.get('region', DEFAULT_REGION_ID)
    if region is None:
        raise ValueError(f'{source}: region=None，期望 tw、cn 或 jp')
    return DeviceConfig(Path(adb), Path(manager) if manager else None, index, address, region=get_region(region).id)

def load_device_config(path: Path | None = None, *, runtime_root: str | Path | None = None) -> DeviceConfig:
    path = path or paths.device_config_path(runtime_root)
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except ValueError as exc:
        raise ValueError(f'{path}：期望 UTF-8 JSON，{exc}') from exc
    return parse_device_config(raw, source=str(path))

def query_mumu_adb_address(mumu_manager: Path, instance_index: int, *, timeout_s: float = 10.0) -> str:
    _check_index(instance_index, 'MuMuManager')
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError(f'timeout_s={timeout_s!r}，期望有限正数')
    if not isinstance(mumu_manager, Path) or not mumu_manager.name.strip():
        raise ValueError(f'mumu_manager={mumu_manager!r}，期望非空文件路径')
    key = str(instance_index)
    result = subprocess.run([str(mumu_manager), 'info', '-v', key], capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=timeout_s, check=False,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError(f'MuMuManager 返回码 {result.returncode}，期望 0：{result.stderr}')
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError(f'MuMuManager stdout={result.stdout!r}，期望 JSON') from exc
    if isinstance(data, dict):
        data = data.get(key, data)
    if isinstance(data, dict):
        host, port = data.get('adb_host_ip'), data.get('adb_port')
        if isinstance(host, str) and _address_ok(f'{host}:{port}'):
            return f'{host}:{port}'
    raise RuntimeError(f'MuMuManager[{key}]={data!r}，期望 adb_host_ip 和 adb_port (1..65535)')

def resolve_adb_address(config: DeviceConfig, *, timeout_s: float = 10.0) -> str:
    return config.adb_address or query_mumu_adb_address(
        config.mumu_manager_executable, config.instance_index, timeout_s=timeout_s)
