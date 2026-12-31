from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from maa.resource import Resource
from maa.tasker import Tasker

from maaura.core import paths
from maaura.core.region import get_region
from maaura.core.device import (DEFAULT_JOB_TIMEOUT_S, ConnectedDevice, DeviceConnectionError,
                                capture_frame_bounded, check_frame_health, connect_controller, wait_job_bounded)
from maaura.core.device_config import DeviceConfig, load_device_config
from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import PerfMetrics, ScreenSpec
from maaura.vision.common_screens import continue_career_cancel
from maaura.vision.frame_buffer import FrameRingBuffer
from maaura.vision.matcher import MatchResult, TemplateMatcher
from maaura.vision.ocr import ROI, OcrItem, OcrRunner
from maaura.vision.redline import assert_safe_click
from maaura.vision.redline import GEM_SPEND_VERBS, check_gem_screen, check_spend_guard


@dataclass(slots=True)
class PerfCounter:
    captures: int = 0
    template_hits: int = 0
    roi_ocr_calls: int = 0
    fullscreen_ocr_calls: int = 0

    def reset(self):
        self.captures = self.template_hits = self.roi_ocr_calls = self.fullscreen_ocr_calls = 0

    def count_ocr(self, fullscreen: bool):
        if fullscreen:
            self.fullscreen_ocr_calls += 1
        else:
            self.roi_ocr_calls += 1

    def to_metrics(self, total_seconds: float, steps: int) -> PerfMetrics:
        return PerfMetrics(total_seconds, steps, self.captures, self.template_hits,
                           self.roi_ocr_calls, self.fullscreen_ocr_calls)


_AUTO_PACKAGE = object()


class _RegionOcr(OcrRunner):
    def __init__(self, tasker, model, **kwargs):
        super().__init__(tasker, **kwargs)
        self.model = model

    def _run(self, image, x, y, *, model='', **kwargs):
        # 比例读数与全屏兜底不经过 ocr_roi，必须在共同入口选择模型。
        return super()._run(image, x, y, model=model or self.model, **kwargs)


class VisionEngine:
    def __init__(self, config: DeviceConfig | None = None, *, resource_dir: Path | None = None,
                 templates_root: Path | None = None, buffer_capacity: int = 8,
                 job_timeout_s: float = DEFAULT_JOB_TIMEOUT_S, controller: Any = None,
                 resource: Any = None, tasker: Any = None, matcher: TemplateMatcher | None = None):
        self._config, self._timeout = config, job_timeout_s
        self._injected = controller, resource, tasker
        self._root = resource_dir or paths.resource_dir()
        self._owns_matcher = matcher is None
        self.matcher = matcher if matcher is not None else TemplateMatcher(
            templates_root, region=get_region(config.region if config is not None else None).id)
        self.frame_buffer = FrameRingBuffer(buffer_capacity)
        self.perf = PerfCounter()
        self._device: ConnectedDevice | None = None
        self._resource = self._runner = None

    @property
    def is_connected(self):
        return self._device is not None

    @property
    def address(self):
        return self._device.address if self.is_connected else None

    def adb_connection_info(self) -> tuple[str, str] | None:
        if self._device is None or self._config is None or self._injected[0] is not None:
            return None
        return str(self._config.adb_executable), self._device.address

    @property
    def screencap_method(self):
        return self._device.screencap_method if self.is_connected else None

    @property
    def region(self):
        if self._config is None and self._injected[0] is None:
            self._config = load_device_config()
        return get_region(self._config.region if self._config is not None else None)

    @property
    def package_name(self) -> str:
        return self.region.package_name

    def connect(self, *, address: str | None = None) -> ConnectedDevice:
        if self._device is not None:
            return self._device
        controller, resource, tasker = self._injected
        region = self.region
        if self._owns_matcher and self.matcher.region != region.id:
            self.matcher.region = region.id
            self.matcher._templates.clear()
        model = region.ocr_model_subdir
        if not (self._root / 'model' / 'ocr' / model).is_dir():
            model = ''
        if controller is None:
            device = connect_controller(self._config, address=address,
                                        connect_timeout_s=self._timeout, screencap_timeout_s=self._timeout)
        else:
            health = check_frame_health(controller.cached_image, expected_resolution=None)
            device = ConnectedDevice(controller, address or 'injected', 'injected', health)
        if resource is None:
            resource = Resource()
        wait_job_bounded(resource.post_bundle(self._root), timeout_s=self._timeout, label='bundle')
        if tasker is None:
            tasker = Tasker()
        if not tasker.bind(resource, device.controller):
            raise DeviceConnectionError('Tasker.bind 失败')
        self._runner = _RegionOcr(tasker, model, timeout_s=self._timeout, on_call=self.perf.count_ocr)
        self._device, self._resource = device, resource
        return device

    def capture(self, *, tag: str = '') -> np.ndarray:
        frame = capture_frame_bounded(self.connect().controller, timeout_s=self._timeout)
        self.frame_buffer.push(frame, tag=tag)
        self.perf.captures += 1
        return frame

    def match(self, frame: np.ndarray, candidates: Sequence[ScreenSpec], *,
              redline_specs: Sequence[ScreenSpec] = ()) -> MatchResult | None:
        hit = self.matcher.match_candidates(frame, candidates, redline_specs=redline_specs)
        if hit is not None and hit.screen_id == 'common.refill_confirm' and self._is_continue_career_false_positive(frame):
            remaining = tuple(s for s in redline_specs if s.screen_id != hit.screen_id)
            hit = self.matcher.match_candidates(frame, candidates, redline_specs=remaining)
        self.perf.template_hits += int(hit is not None)
        return hit

    def _is_continue_career_false_positive(self, frame) -> bool:
        if self._runner is None:
            return False
        try:
            items = self.ocr_roi(frame, (25, 280, 670, 560), only_rec=False)
            # 通用双钮误撞继续培育；仅增强按钮对比度，避免降低原始置信门槛。
            enhanced = frame.copy()
            buttons = enhanced[860:980, 40:680]
            buttons[:] = np.clip(buttons.astype(np.float32) * 1.5 - 64, 0, 255)
            items += self.ocr_roi(enhanced, (40, 860, 640, 120), only_rec=False)
            text = normalize_for_match(''.join(i.text for i in items))
            unsafe = GEM_SPEND_VERBS + ('药', '藥', '物品', '消费', '支付', '扣除', '补给', '补給', '付费', 'tp', 'rp')
            b, g, r = frame[895:945, 395:640, :3].astype(np.int16).transpose(2, 0, 1)
            return (not check_spend_guard(text).blocked and not check_gem_screen(text).blocked
                    and not any(word in text for word in unsafe) and ((g > 150) & (g > r+25) & (g > b+40)).mean() > .55
                    and continue_career_cancel(frame, text, items) is not None)
        except Exception:  # 复核失败必须保留恢复红线。
            return False

    @property
    def _ocr(self) -> OcrRunner:
        self.connect()
        return self._runner

    def ocr_roi(self, frame: np.ndarray, roi: ROI, *, only_rec: bool = True) -> tuple[OcrItem, ...]:
        return self._ocr.ocr_roi(frame, roi, only_rec=only_rec)

    def ocr_roi_text(self, frame: np.ndarray, roi: ROI, *, only_rec: bool = True) -> str:
        return self._ocr.ocr_roi_text(frame, roi, only_rec=only_rec)

    def read_gold_gems(self, frame: np.ndarray) -> tuple[int, int] | None:
        return self._ocr.read_gold_gems(frame)

    def read_tp(self, frame: np.ndarray) -> tuple[int, int] | None:
        return self._ocr.read_tp(frame)

    def read_rp(self, frame: np.ndarray) -> tuple[int, int] | None:
        return self._ocr.read_rp(frame)

    def fullscreen_ocr_fallback(self, frame: np.ndarray, *, reason: str) -> tuple[OcrItem, ...]:
        OcrRunner.validate_reason(reason)
        return self._ocr.fullscreen_ocr_fallback(frame, reason=reason)

    def tap(self, x: int, y: int, *, asserted_screen: str | None, allow_danger_band: bool = False) -> None:
        assert_safe_click(x, y, asserted_screen=asserted_screen, allow_danger_band=allow_danger_band)
        wait_job_bounded(self.connect().controller.post_click(x, y), timeout_s=self._timeout, label='tap')

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300, *,
              asserted_screen: str | None = None, allow_danger_band: bool = False) -> None:
        for x, y in ((x1, y1), (x2, y2)):
            assert_safe_click(x, y, asserted_screen=asserted_screen, allow_danger_band=allow_danger_band)
        job = self.connect().controller.post_swipe(x1, y1, x2, y2, duration_ms)
        wait_job_bounded(job, timeout_s=self._timeout, label='swipe')

    def start_app(self, package=_AUTO_PACKAGE) -> None:
        if package is _AUTO_PACKAGE:
            package = self.package_name
        if not isinstance(package, str) or not package.strip():
            raise ValueError(f'package={package!r}，期望非空白字符串')
        wait_job_bounded(self.connect().controller.post_start_app(package), timeout_s=self._timeout, label='start_app')

    def stop_app(self, package=_AUTO_PACKAGE) -> None:
        if package is _AUTO_PACKAGE:
            package = self.package_name
        if not isinstance(package, str) or not package.strip():
            raise ValueError(f'package={package!r}，期望非空白字符串')
        wait_job_bounded(self.connect().controller.post_stop_app(package), timeout_s=self._timeout, label='stop_app')

    def press_key(self, keycode: int) -> None:
        wait_job_bounded(self.connect().controller.post_click_key(keycode), timeout_s=self._timeout, label='key')

    def dump_failure_frames(self, reason: str, *, runtime_root: str | Path | None = None) -> tuple[Path, ...]:
        return self.frame_buffer.dump_to_dir(reason, runtime_root=runtime_root)

    def close(self) -> None:
        self._runner = self._resource = self._device = None
