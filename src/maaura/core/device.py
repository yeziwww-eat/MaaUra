import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from maaura.core.device_config import DeviceConfig, resolve_adb_address

DEFAULT_JOB_TIMEOUT_S = 15.0
DEFAULT_POLL_INTERVAL_S = 0.05
EXPECTED_RESOLUTION = (720, 1280)
DEFAULT_PACKAGE_NAME = 'com.komoe.umamusumeofficial'


class JobTimeoutError(TimeoutError):
    pass


class DeviceConnectionError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class FrameHealth:
    ok: bool
    width: int
    height: int
    r_sat: float
    g_sat: float
    b_sat: float
    reason: str = ''


@dataclass(frozen=True, slots=True)
class ConnectedDevice:
    controller: Any
    address: str
    screencap_method: str
    health: FrameHealth


def _validate_seconds(name: str, value: float) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f'{name}={value!r}，期望有限正数')


def wait_job_bounded(job: Any, *, timeout_s: float = DEFAULT_JOB_TIMEOUT_S,
                     poll_interval_s: float = DEFAULT_POLL_INTERVAL_S, label: str = 'job',
                     require_succeeded: bool = True) -> Any:
    _validate_seconds('timeout_s', timeout_s)
    _validate_seconds('poll_interval_s', poll_interval_s)
    # ADB 断连时 MaaFW 的阻塞等待会永久卡死工作线程，只轮询完成状态。
    deadline = time.monotonic() + timeout_s
    while not job.done:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise JobTimeoutError(f'{label} 等待超时：{timeout_s}s')
        time.sleep(min(poll_interval_s, remaining))
    if require_succeeded and not job.succeeded:
        raise RuntimeError(f'{label} 失败：status={job.status}')
    return job


def _unexpected_landscape(width: int, height: int, expected_resolution: tuple[int, int] | None) -> bool:
    return width > height and (expected_resolution is None or expected_resolution[0] < expected_resolution[1])


def check_frame_health(frame: Any, *, expected_resolution: tuple[int, int] | None = EXPECTED_RESOLUTION
                       ) -> FrameHealth:
    if not isinstance(frame, np.ndarray):
        return FrameHealth(False, 0, 0, 0, 0, 0, f'frame 类型为 {type(frame).__name__}，期望 ndarray')
    if frame.ndim != 3 or frame.shape[2] < 3 or 0 in frame.shape:
        return FrameHealth(False, 0, 0, 0, 0, 0, f'frame.shape={frame.shape}，期望非空 BGR 图像')
    height, width = frame.shape[:2]
    if _unexpected_landscape(width, height, expected_resolution):
        reason = (f'检测到横屏画面 {(width, height)}（宽 > 高），'
                  '请将模拟器（如雷电/MuMu）切换为手机版 720×1280 竖屏后重试')
        return FrameHealth(False, width, height, 0, 0, 0, reason)
    if expected_resolution is not None and (width, height) != expected_resolution:
        reason = f'分辨率为 {(width, height)}，期望 {expected_resolution}'
        return FrameHealth(False, width, height, 0, 0, 0, reason)
    b, g, r = (np.count_nonzero(frame[:, :, i] >= 255) / (width * height) for i in range(3))
    # 亮画面三通道都会有 13%~22% 饱和，单看 g_sat < 0.05 会误拦。
    if g > 2.0 * max(r, b) + 0.02:
        return FrameHealth(False, width, height, r, g, b, f'绿通道异常饱和：G={g:.2%}, R={r:.2%}, B={b:.2%}')
    return FrameHealth(True, width, height, r, g, b)


def capture_frame_bounded(controller: Any, *, timeout_s: float = DEFAULT_JOB_TIMEOUT_S) -> np.ndarray:
    _validate_seconds('timeout_s', timeout_s)
    wait_job_bounded(controller.post_screencap(), timeout_s=timeout_s, label='screencap')
    frame = controller.cached_image
    if not isinstance(frame, np.ndarray) or not frame.size:
        raise DeviceConnectionError('cached_image 为空或非 ndarray')
    return frame


def screencap_method_plan() -> tuple[tuple[str, int], ...]:
    from maa.define import MaaAdbScreencapMethodEnum as Method

    return (('RawWithGzip', int(Method.RawWithGzip)), ('Default', int(Method.Default & ~Method.RawByNetcat)))


def connect_controller(
    config: DeviceConfig, *, address: str | None = None,
    connect_timeout_s: float = DEFAULT_JOB_TIMEOUT_S, screencap_timeout_s: float = DEFAULT_JOB_TIMEOUT_S,
    expected_resolution: tuple[int, int] | None = EXPECTED_RESOLUTION,
    controller_factory: Callable[..., Any] | None = None,
    method_plan: tuple[tuple[str, int], ...] | None = None,
) -> ConnectedDevice:
    from maa.define import MaaAdbScreencapMethodEnum as Method

    _validate_seconds('connect_timeout_s', connect_timeout_s)
    _validate_seconds('screencap_timeout_s', screencap_timeout_s)
    if address is not None and (not isinstance(address, str) or not address.strip()):
        raise ValueError(f'address={address!r}，期望非空白字符串')
    plan = screencap_method_plan() if method_plan is None else method_plan
    if any(bits & int(Method.RawByNetcat) for _, bits in plan):
        raise ValueError(f'method_plan={plan!r}，禁止使用 RawByNetcat')
    target = resolve_adb_address(config) if address is None else address
    if controller_factory is None:
        from maa.controller import AdbController
        controller_factory = AdbController

    failures = []
    for name, bits in plan:
        try:
            controller = controller_factory(adb_path=config.adb_executable, address=target, screencap_methods=bits)
            wait_job_bounded(controller.post_connection(), timeout_s=connect_timeout_s, label='connection')
            frame = capture_frame_bounded(controller, timeout_s=screencap_timeout_s)
            health = check_frame_health(frame, expected_resolution=expected_resolution)
            if health.ok:
                return ConnectedDevice(controller, target, name, health)
            failures.append(f'{name}: {health.reason}')
            if _unexpected_landscape(health.width, health.height, expected_resolution):
                break
        except (JobTimeoutError, DeviceConnectionError, RuntimeError, OSError) as exc:
            failures.append(f'{name}: {exc}')
    detail = '; '.join(failures) if failures else '截图方案为空'
    raise DeviceConnectionError(f'{target} 连接失败：{detail}')
