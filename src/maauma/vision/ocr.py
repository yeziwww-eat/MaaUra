from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from maa.pipeline import JOCR, JRecognitionType

from maauma.core.device import DEFAULT_JOB_TIMEOUT_S, wait_job_bounded
from maauma.core.text_norm import parse_ratio

ROI = tuple[int, int, int, int]
TP_ROI = (268, 22, 100, 58)
RP_ROI = (508, 22, 95, 58)
RP_WIDE_ROI = (420, 18, 210, 64)
GOLD_GEM_ROI = (190, 75, 480, 45)


@dataclass(frozen=True, slots=True)
class OcrItem:
    text: str
    score: float
    box: ROI


class OcrRunner:
    def __init__(self, tasker: Any, *, timeout_s: float = DEFAULT_JOB_TIMEOUT_S,
                 on_call: Callable[[bool], None] | None = None):
        self._tasker, self._timeout, self._on_call = tasker, timeout_s, on_call

    def _run(self, image, x, y, *, only_rec, fullscreen, expected=None, model=''):
        h, w = image.shape[:2]
        params = JOCR(roi=(0, 0, w, h), only_rec=only_rec, expected=expected or [], model=model)
        if self._on_call is not None:
            self._on_call(fullscreen)
        job = self._tasker.post_recognition(JRecognitionType.OCR, params, image)
        wait_job_bounded(job, timeout_s=self._timeout, require_succeeded=False, label='OCR')
        detail = job.get(wait=False)
        # MaaFw 5.14.3 的 post_recognition 返回 TaskDetail，而非裸 RecognitionDetail。
        if not hasattr(detail, 'all_results'):
            for node in getattr(detail, 'nodes', ()):
                if (recognition := node.recognition) is not None:
                    detail = recognition
                    break
            else:
                return ()
        items = []
        for result in detail.all_results:
            if text := result.text.strip():
                dx, dy, width, height = result.box
                items.append(OcrItem(text, result.score, (x + dx, y + dy, width, height)))
        return tuple(items)

    def ocr_roi(self, frame: np.ndarray, roi: ROI, *, only_rec: bool = True,
                expected: list[str] | None = None, model: str = '') -> tuple[OcrItem, ...]:
        x, y, w, h = roi
        if (any(type(i) is not int for i in roi) or min(x, y) < 0 or min(w, h) <= 0
                or x+w > frame.shape[1] or y+h > frame.shape[0]):
            raise ValueError(f'roi={roi!r}，期望正尺寸整数框且位于 frame.shape={frame.shape} 内')
        if (h, w) == frame.shape[:2]:
            raise ValueError(f'roi={roi!r} 覆盖全帧，须显式调用 fullscreen_ocr_fallback 并提供 reason')
        crop = np.ascontiguousarray(frame[y:y+h, x:x+w])
        return self._run(crop, x, y, only_rec=only_rec, fullscreen=False, expected=expected, model=model)

    def ocr_roi_text(self, frame: np.ndarray, roi: ROI, *, only_rec: bool = True) -> str:
        return ' '.join(item.text for item in self.ocr_roi(frame, roi, only_rec=only_rec))

    @staticmethod
    def validate_reason(reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f'reason={reason!r}，期望非空白字符串')

    def fullscreen_ocr_fallback(self, frame: np.ndarray, *, reason: str) -> tuple[OcrItem, ...]:
        self.validate_reason(reason)
        return self._run(frame, 0, 0, only_rec=False, fullscreen=True)

    def read_tp(self, frame: np.ndarray) -> tuple[int, int] | None:
        return parse_ratio(self.ocr_roi_text(frame, TP_ROI), min_denominator=100, max_denominator=100)

    def read_rp(self, frame: np.ndarray) -> tuple[int, int] | None:
        for roi in (RP_ROI, RP_WIDE_ROI):
            text = self.ocr_roi_text(frame, roi, only_rec=roi == RP_ROI)
            if ratio := parse_ratio(text, min_denominator=5, max_denominator=5):
                return ratio
        return None
