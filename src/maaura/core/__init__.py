"""稳定底座：路径解析、设备配置、排他锁、原子 IO、文本归一化、游戏日历。"""

from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.clock import advance_recovery, game_day_key, next_game_day_reset
from maaura.core.device import (
    ConnectedDevice,
    DeviceConnectionError,
    FrameHealth,
    JobTimeoutError,
    capture_frame_bounded,
    check_frame_health,
    connect_controller,
    wait_job_bounded,
)
from maaura.core.device_config import DeviceConfig, load_device_config, resolve_adb_address
from maaura.core.device_lease import DeviceLease, DeviceLeaseError
from maaura.core.paths import RuntimePaths, runtime_paths
from maaura.core.region import (
    DEFAULT_REGION_ID,
    RegionProfile,
    get_region,
    list_regions,
    resolve_ocr_model_dir,
    resolve_template_path,
)
from maaura.core.text_norm import normalize_for_match, normalize_text

__all__ = (
    'DEFAULT_REGION_ID', 'RegionProfile', 'get_region', 'list_regions', 'resolve_ocr_model_dir', 'resolve_template_path',
    'read_json_with_backup', 'write_json_atomic', 'advance_recovery', 'game_day_key',
    'next_game_day_reset', 'RuntimePaths', 'runtime_paths', 'DeviceConfig', 'load_device_config',
    'resolve_adb_address', 'DeviceLease', 'DeviceLeaseError', 'ConnectedDevice',
    'DeviceConnectionError', 'FrameHealth', 'JobTimeoutError', 'capture_frame_bounded',
    'check_frame_health', 'connect_controller', 'wait_job_bounded', 'normalize_for_match', 'normalize_text',
)
