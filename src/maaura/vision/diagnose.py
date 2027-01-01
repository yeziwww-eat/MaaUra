import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

import numpy as np

from maaura.tasks._base import ScreenSpec
from maaura.vision.common_screens import COMMON_REDLINE_SPECS, COMMON_SAFE_POPUPS
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.matcher import is_black_frame
from maaura.vision.redline import (
    DANGER_Y_MAX, DANGER_Y_MIN, RedlineVerdict, check_redline_screen, verdict_for_fallback,
)

Point = tuple[int, int]
Popup = tuple[ScreenSpec, Point | None]


@dataclass(frozen=True, slots=True)
class DiagnoseOutcome:
    source: str
    action: str
    reason: str
    screen_id: str | None = None
    target_pos: Point | None = None
    allow_danger_band: bool = False
    service_kind: str | None = None
    matched_label: str = ''
    sample_path: Path | None = None
    rounds_scanned: int = 0
    redline_verdict: RedlineVerdict | None = None


class PopupDiagnoser:
    """只在未知屏扫描，避免偶发弹窗数量影响正常导航成本。"""

    def __init__(self, popups: Sequence[Popup] = COMMON_SAFE_POPUPS, *, lru_rounds: int = 2,
                 round_interval_s: float = .2, sleep_fn: Callable[[float], None] = time.sleep):
        if type(lru_rounds) is not int or lru_rounds < 1:
            raise ValueError(f'lru_rounds={lru_rounds!r}，期望正整数')
        if not isfinite(round_interval_s) or round_interval_s < 0:
            raise ValueError(f'round_interval_s={round_interval_s!r}，期望非负有限数')
        self.lru_rounds = lru_rounds
        self.round_interval_s = round_interval_s
        self._sleep = sleep_fn
        self._library: OrderedDict[str, Popup] = OrderedDict()
        for spec, point in popups:
            self.register_popup(spec, point)

    def register_popup(self, spec: ScreenSpec, target_pos: Point | None = None) -> None:
        if target_pos is not None and not (0 <= target_pos[0] < 720 and 0 <= target_pos[1] < 1280):
            raise ValueError(f'target_pos={target_pos!r}，期望位于 720×1280 屏内')
        self._library[spec.screen_id] = spec, target_pos

    def order(self) -> tuple[str, ...]:
        return tuple(self._library)

    def popups(self) -> tuple[Popup, ...]:
        return tuple(self._library.values())

    def promote(self, sid: str) -> None:
        if sid in self._library:
            self._library.move_to_end(sid, last=False)

    def match_lru(self, frame: np.ndarray, *, engine, redline_specs=COMMON_REDLINE_SPECS,
                  rounds_scanned: int = 1) -> DiagnoseOutcome | None:
        specs = tuple(spec for spec, _ in self._library.values())
        hit = engine.match(frame, specs, redline_specs=redline_specs)
        if hit is None:
            return None
        sid = hit.screen_id
        if hit.is_redline or check_redline_screen(sid).blocked or any(s.screen_id == sid for s in redline_specs):
            return DiagnoseOutcome('popup_lru', 'abort_redline', sid, sid, rounds_scanned=rounds_scanned,
                                   redline_verdict=verdict_for_fallback(sid))
        if sid not in self._library:
            return None
        spec, point = self._library[sid]
        self.promote(sid)
        if point is None:
            # 多锚匹配返回最弱锚，不能把标题误当关闭按钮。
            x, y, w, h = spec.anchors[-1].roi if len(spec.anchors) > 1 else hit.matched_roi
            point = x + w // 2, y + h // 2
        return DiagnoseOutcome('popup_lru', 'tap_dismiss', f'安全弹窗模板：{sid}', sid, point,
                               DANGER_Y_MIN <= point[1] <= DANGER_Y_MAX, matched_label=sid,
                               rounds_scanned=rounds_scanned)

    def diagnose_unknown(self, frame: np.ndarray, *, engine, redline_specs=COMMON_REDLINE_SPECS,
                         cancel_event=None, items=None, refresh=True, task_id=None,
                         trigger_reason='fallback_classify', trace_logger=None, **fallback_options) -> DiagnoseOutcome:
        scanned = 0
        # 外部传入的 OCR 结果只对原帧有效，不得混用新帧或跳过业务守卫。
        if items is None:
            # 单帧探针由调用方掌握截帧时序，不能吃掉下一业务帧或在旧帧上重复扫描。
            for index in range(self.lru_rounds if refresh else 1):
                if index:
                    self._sleep(self.round_interval_s)
                    if cancel_event is not None and cancel_event.is_set():
                        return DiagnoseOutcome('popup_lru', 'unknown_stop', '取消请求', rounds_scanned=scanned)
                    frame = engine.capture(tag='popup_lru')
                if frame.shape != (1280, 720, 3) or is_black_frame(frame):
                    break
                scanned += 1
                hit = self.match_lru(frame, engine=engine, redline_specs=redline_specs, rounds_scanned=scanned)
                if hit is not None:
                    return hit
        decision = classify_unknown_screen(frame, engine=engine, redline_specs=redline_specs,
                                           items=items, task_id=task_id, trigger_reason=trigger_reason,
                                           trace_logger=trace_logger, **fallback_options)
        return DiagnoseOutcome(
            'ocr_fallback', decision.action, decision.reason,
            target_pos=decision.target_pos,
            allow_danger_band=decision.allow_danger_band,
            service_kind=decision.service_kind,
            matched_label=decision.matched_label,
            sample_path=decision.sample_path,
            rounds_scanned=scanned,
            redline_verdict=decision.redline_verdict,
        )
