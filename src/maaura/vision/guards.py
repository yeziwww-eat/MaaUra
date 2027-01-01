"""同帧加载与资源红线守卫。"""

import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from maaura.vision.common_screens import (
    COMMON_GACHA,
    COMMON_REFILL_CONFIRM,
    COMMON_REFILL_PANEL,
)
from maaura.vision.matcher import is_black_frame, to_gray_f32
from maaura.vision.redline import check_spend_guard


@dataclass(frozen=True, slots=True)
class LoadingState:
    is_loading: bool
    reason: str
    luma_mean: float
    luma_std: float


@dataclass(frozen=True, slots=True)
class GuardOutcome:
    action: str
    reason: str
    screen_id: str | None = None
    verdict: object | None = None
    back_pos: tuple[int, int] | None = None


class LoadingGuard:
    def __init__(self, low_variance_std: float = 3.0):
        if low_variance_std < 0:
            raise ValueError(f"low_variance_std={low_variance_std!r}，期望非负数")
        self.low_variance_std = low_variance_std

    def classify_frame(self, frame: np.ndarray) -> LoadingState:
        frame = np.asarray(frame)
        sub = frame[::8, ::8] if frame.ndim in (2, 3) else frame
        sample = to_gray_f32(sub)
        mean, std = float(sample.mean()), float(sample.std())
        if (mean <= 24.0 or self._could_be_black(frame)) and is_black_frame(frame):
            return LoadingState(True, 'black_frame', mean, std)
        if std < self.low_variance_std and (mean < 25 or mean > 235):
            return LoadingState(True, 'extreme_flat_transition', mean, std)
        if self._has_dark_stripes(sample, mean, std):
            return LoadingState(True, 'dark_stripes', mean, std)
        return LoadingState(False, 'ready', mean, std)

    def is_loading_frame(self, frame: np.ndarray) -> bool:
        return self.classify_frame(frame).is_loading

    @staticmethod
    def _could_be_black(frame: np.ndarray) -> bool:
        # 亮点可能恰好覆盖采样网格。部分行亮度和超过全帧黑屏上限时，才能跳过复核。
        if frame.dtype != np.uint8:
            return True
        limit = 12.1 * frame.shape[0] * frame.shape[1]
        if frame.ndim == 2:
            return frame[::5].sum() <= limit
        # 绿色权重略向下取整，给浮点误差留余量。
        return frame[::5, :, 1].sum() * 0.58 <= limit

    @staticmethod
    def _has_dark_stripes(sample: np.ndarray, mean: float, std: float) -> bool:
        if mean >= 90 or std < 8:
            return False
        row_means = sample.mean(axis=1)
        dark_rows = row_means < max(35.0, mean * 0.48)
        return bool(dark_rows.mean() >= 0.18 and np.count_nonzero(dark_rows) >= 2)

    def wait_until_ready(
        self,
        capture_fn: Callable[[], np.ndarray],
        *,
        initial_frame: np.ndarray | None = None,
        cancel_event=None,
        max_wait_s: float = 15.0,
        poll_s: float = 0.15,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> tuple[np.ndarray, bool, int]:
        if max_wait_s < 0 or poll_s <= 0:
            raise ValueError(f"max_wait_s={max_wait_s!r}, poll_s={poll_s!r}，期望等待非负且轮询间隔为正")
        frame = initial_frame if initial_frame is not None else capture_fn()
        if not self.is_loading_frame(frame):
            return frame, True, 0
        deadline = clock() + max_wait_s
        waited = 0
        while clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return frame, False, waited
            sleep_fn(min(poll_s, max(0.0, deadline - clock())))
            if cancel_event is not None and cancel_event.is_set():
                return frame, False, waited
            frame = capture_fn()
            waited += 1
            if not self.is_loading_frame(frame):
                return frame, True, waited
        return frame, False, waited


class ResourceGuard:
    def __init__(self, max_back_out_per_task: int = 1):
        if type(max_back_out_per_task) is not int or max_back_out_per_task < 0:
            raise ValueError(f"max_back_out_per_task={max_back_out_per_task!r}，期望非负整数")
        self.max_back_out_per_task = max_back_out_per_task
        self._back_out_count = 0

    def reset(self) -> None:
        self._back_out_count = 0

    def guard_frame(
        self,
        frame: np.ndarray,
        *,
        matcher_hit=None,
        ocr_text: str = '',
        back_pos: tuple[int, int] | None = None,
    ) -> GuardOutcome:
        screen_id = self._screen_id(matcher_hit)
        verdict = check_spend_guard(ocr_text, strict_currency=False)
        if screen_id in (COMMON_REFILL_PANEL.screen_id, COMMON_REFILL_CONFIRM.screen_id) or verdict.blocked:
            reason = verdict.reason if verdict.blocked else '恢复道具弹窗需询问用户'
            return GuardOutcome('abort_redline', reason, screen_id, verdict)
        if screen_id == COMMON_GACHA.screen_id:
            if self._has_confirmation_words(ocr_text):
                return GuardOutcome('abort_redline', '转蛋消费或抽取确认', screen_id, verdict)
            if self._back_out_count >= self.max_back_out_per_task or back_pos is None:
                return GuardOutcome('abort_redline', '转蛋页无法安全回退或回退次数已用尽', screen_id, verdict)
            self._back_out_count += 1
            return GuardOutcome('back_out_once', '安全离开转蛋页', screen_id, verdict, back_pos)
        return GuardOutcome('allow', '未发现消费或抽卡红线', screen_id, verdict)

    @staticmethod
    def _screen_id(matcher_hit) -> str | None:
        if matcher_hit is None:
            return None
        if isinstance(matcher_hit, str):
            return matcher_hit
        if hasattr(matcher_hit, 'screen_id'):
            return matcher_hit.screen_id
        if hasattr(matcher_hit, 'spec') and hasattr(matcher_hit.spec, 'screen_id'):
            return matcher_hit.spec.screen_id
        raise TypeError(f"matcher_hit={matcher_hit!r}，期望 screen id 或包含 screen_id 的匹配结果")

    @staticmethod
    def _has_confirmation_words(text: str) -> bool:
        return any(word in text for word in ('确认转蛋', '轉蛋確認', '抽取确认', '抽取確認', '抽1次', '抽10次', '进行转蛋', '進行轉蛋'))
