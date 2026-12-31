import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from maa.pipeline import JOCR, JRecognitionType
from PIL import Image

from maaura.core.device import DEFAULT_JOB_TIMEOUT_S, wait_job_bounded
from maaura.core.text_norm import parse_ratio

ROI = tuple[int, int, int, int]
# 紧贴数字，排除左侧倒计时和下方绿色进度条对单行识别的干扰。
TP_ROI = (275, 32, 81, 26)
TP_WIDE_ROI = (256, 18, 128, 66)
# 排除左侧倒计时末位、右侧加号及下方进度条，避免单行识别混入杂字。
RP_ROI = (521, 36, 37, 19)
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

    def _run(self, image, x, y, *, only_rec, fullscreen, expected=None, model='', scale=1):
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
                dx, dy, width, height = (n // scale for n in result.box)
                items.append(OcrItem(text, result.score, (x + dx, y + dy, width, height)))
        return tuple(items)

    @staticmethod
    def _crop(frame: np.ndarray, roi: ROI) -> np.ndarray:
        x, y, w, h = roi
        if (any(type(i) is not int for i in roi) or min(x, y) < 0 or min(w, h) <= 0
                or x+w > frame.shape[1] or y+h > frame.shape[0]):
            raise ValueError(f'roi={roi!r}，期望正尺寸整数框且位于 frame.shape={frame.shape} 内')
        if (h, w) == frame.shape[:2]:
            raise ValueError(f'roi={roi!r} 覆盖全帧，须显式调用 fullscreen_ocr_fallback 并提供 reason')
        return np.ascontiguousarray(frame[y:y+h, x:x+w])

    def ocr_roi(self, frame: np.ndarray, roi: ROI, *, only_rec: bool = True,
                expected: list[str] | None = None, model: str = '') -> tuple[OcrItem, ...]:
        crop = self._crop(frame, roi)
        x, y = roi[:2]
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

    def _read_ratio(self, frame: np.ndarray, narrow: ROI, wide: ROI, cap: int) -> tuple[int, int] | None:
        # 原尺寸容易丢失分母末位或把斜线读成 7，宽框检测可将倒计时与数值分开。
        for roi, only_rec in ((narrow, True), (wide, False)):
            x, y, w, h = roi
            image = Image.fromarray(self._crop(frame, roi)).resize((w * 2, h * 2), Image.Resampling.BICUBIC)
            items = self._run(np.ascontiguousarray(image), x, y, only_rec=only_rec, fullscreen=False, scale=2)
            text = ' '.join(item.text for item in items if item.score >= .85)
            if len(re.findall(r'\d+\s*[/／]\s*\d+', text)) > 1:
                continue
            if ratio := parse_ratio(text, min_denominator=cap, max_denominator=cap):
                return ratio
        return None

    def read_gold_gems(self, frame: np.ndarray) -> tuple[int, int] | None:
        items = self.ocr_roi(frame, GOLD_GEM_ROI, only_rec=False)
        numbers = sorted((item.box[0], item.text) for item in items
                         if item.score >= .85 and re.fullmatch(r'\d{1,3}(?:,\d{3})+|\d{1,12}', item.text))
        # 2.30.5 宽框会把金币千分逗号读成点；仅在原位窄框独立读出相同数字和正确逗号时采信。
        dotted = [i for i in items if i.score >= .85 and 220 <= i.box[0] <= 335
                  and re.fullmatch(r'\d{1,3}(?:[.,]\d{3})+', i.text) and '.' in i.text]
        if len(dotted) == 1 and len(numbers) == 1 and numbers[0][0] >= 430:
            check = self.ocr_roi(frame, (224, 92, 116, 26), only_rec=True)
            if len(check) == 1 and check[0].score >= .85 and check[0].text == dotted[0].text.replace('.', ','):
                numbers.insert(0, (dotted[0].box[0], check[0].text))
        if len(numbers) != 2:
            return None
        (left, gold), (right, gems) = numbers
        x, _, width, _ = GOLD_GEM_ROI
        if not x <= left < x + width // 2 <= right < x + width or right - left < 80:
            return None
        return int(gold.replace(',', '')), int(gems.replace(',', ''))

    def read_tp(self, frame: np.ndarray) -> tuple[int, int] | None:
        return self._read_ratio(frame, TP_ROI, TP_WIDE_ROI, 100)

    def read_rp(self, frame: np.ndarray) -> tuple[int, int] | None:
        return self._read_ratio(frame, RP_ROI, RP_WIDE_ROI, 5)
