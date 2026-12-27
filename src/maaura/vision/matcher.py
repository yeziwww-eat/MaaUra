"""内存帧 L0 特征与局部 L1 模板匹配。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter

import numpy as np
from PIL import Image

from maaura.core import paths
from maaura.core.region import DEFAULT_REGION_ID, get_region, resolve_template_path
from maaura.tasks._base import ScreenAnchor, ScreenSpec

ROI = tuple[int, int, int, int]
Template = tuple[np.ndarray, float, tuple[int, int]]
_BGR = np.array([0.114, 0.587, 0.299], dtype=np.float32)


@dataclass(frozen=True, slots=True)
class MatchResult:
    screen_id: str
    score: float
    matched_roi: ROI
    elapsed_ms: float
    is_redline: bool = False


def _crop(frame: np.ndarray, roi: ROI | None) -> np.ndarray:
    if roi is None:
        return frame
    x, y, w, h = roi
    if x < 0 or y < 0 or min(w, h) <= 0 or y+h > frame.shape[0] or x+w > frame.shape[1]:
        raise ValueError(f"roi={roi}，期望正尺寸且位于 frame.shape={frame.shape} 内")
    return frame[y:y+h, x:x+w]


def to_gray_f32(frame: np.ndarray) -> np.ndarray:
    if frame.ndim == 2:
        return frame.astype(np.float32, copy=False)
    if frame.ndim == 3 and frame.shape[2] == 3:
        return np.matmul(frame, _BGR, dtype=np.float32)
    raise ValueError(f"frame.shape={frame.shape}，期望二维灰度或三通道 BGR")


def frame_diff_score(frame_a: np.ndarray, frame_b: np.ndarray, *, roi: ROI | None = None) -> float:
    if frame_a.shape != frame_b.shape:
        raise ValueError(f"frame_b.shape={frame_b.shape}，期望 {frame_a.shape}")
    delta = np.subtract(_crop(frame_a, roi), _crop(frame_b, roi), dtype=np.float32)
    return float(np.clip(np.abs(delta, out=delta).mean() / 255, 0, 1))


def is_black_frame(frame: np.ndarray, *, mean_threshold: float = 12.0, roi: ROI | None = None) -> bool:
    return bool(to_gray_f32(_crop(frame, roi)).mean() <= mean_threshold)


def color_ratio_in_roi(frame: np.ndarray, roi: ROI,
                       predicate: Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray]) -> float:
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError(f"frame.shape={frame.shape}，期望三通道 BGR")
    # 技能绿色判据含通道差，uint8 负差回绕会把非绿色误判为绿色。
    b, g, r = np.moveaxis(_crop(frame, roi).astype(np.float32, copy=False), -1, 0)
    return np.count_nonzero(predicate(b, g, r)) / b.size


def match_template_zncc(patch_gray: np.ndarray, tpl_zero_mean: np.ndarray,
                        tpl_norm: float) -> tuple[float, int, int]:
    h, w = tpl_zero_mean.shape
    height, width = patch_gray.shape
    if height < h or width < w:
        raise ValueError(f"patch.shape={patch_gray.shape}，期望至少 {(h, w)}")
    if tpl_norm <= 1e-6:
        raise ValueError(f"tpl_norm={tpl_norm}，期望 > 1e-6")

    def sums(a: np.ndarray) -> np.ndarray:
        s = np.pad(a.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
        return s[h:, w:] - s[:-h, w:] - s[h:, :-w] + s[:-h, :-w]

    # 仅保留模板完全落在 ROI 内的位移，循环相关的回卷部分不会进入有效区。
    p = patch_gray.astype(np.float64, copy=False)
    t = tpl_zero_mean.astype(np.float64, copy=False)
    spectrum = np.fft.rfft2(p) * np.fft.rfft2(t, s=p.shape, axes=(0, 1)).conj()
    corr = np.fft.irfft2(spectrum, s=p.shape, axes=(0, 1))[:height-h+1, :width-w+1]
    total = sums(p)
    corr -= total * t.mean()
    squares = sums(p * p)
    energy = squares - total * total / t.size
    # 积分图相减可能给纯色窗留下舍入残差，不能放大为相关峰。
    energy[energy <= squares * 1e-12] = 0
    denom = np.sqrt(energy) * tpl_norm
    scores = np.divide(corr, denom, out=np.zeros_like(corr), where=denom >= 1e-6)
    y, x = np.unravel_index(scores.argmax(), scores.shape)
    return float(np.clip(scores[y, x], -1, 1)), int(x), int(y)


class TemplateMatcher:
    def __init__(self, templates_root: Path | None = None, *, region: str = DEFAULT_REGION_ID):
        self.region = get_region(region).id
        self.templates_root = paths.templates_dir() if templates_root is None else templates_root
        self._templates: dict[str, Template] = {}

    def load_template(self, rel_path: str) -> Template:
        if rel_path not in self._templates:
            path = resolve_template_path(self.templates_root, rel_path, region=self.region)
            with Image.open(path) as image:
                self.register_template_array(rel_path, np.asarray(image.convert("RGB"))[:, :, ::-1])
        return self._templates[rel_path]

    def register_template_array(self, key: str, image: np.ndarray) -> None:
        gray = to_gray_f32(image)
        centered = gray - gray.mean(dtype=np.float64)
        norm = float(np.sqrt(np.sum(centered * centered)))
        if norm <= 1e-6:
            raise ValueError(f"template={key!r}，期望非纯色模板")
        centered.flags.writeable = False
        self._templates[key] = centered, norm, gray.shape[::-1]

    def match_anchor(self, frame_gray: np.ndarray, anchor: ScreenAnchor) -> tuple[float, ROI]:
        patch = _crop(frame_gray, anchor.roi)
        tpl, norm, (w, h) = self.load_template(anchor.template)
        score, x, y = match_template_zncc(patch, tpl, norm)
        return score, (anchor.roi[0] + x, anchor.roi[1] + y, w, h)

    def match_screen(self, frame: np.ndarray, spec: ScreenSpec, *,
                     frame_gray: np.ndarray | None = None) -> MatchResult | None:
        start = perf_counter()
        gray = to_gray_f32(frame) if frame_gray is None else frame_gray
        weakest = None
        for anchor in spec.anchors:
            score, roi = self.match_anchor(gray, anchor)
            if not score >= anchor.threshold:
                weakest = None
                break
            if weakest is None or score < weakest[0]:
                weakest = score, roi
        if weakest is None:
            for anchor in spec.alternatives:
                score, roi = self.match_anchor(gray, anchor)
                if score >= anchor.threshold:
                    weakest = score, roi
                    break
            else:
                return None
        return MatchResult(spec.screen_id, *weakest, (perf_counter() - start) * 1000, spec.is_redline)

    def match_candidates(self, frame: np.ndarray, candidates: Sequence[ScreenSpec], *,
                         redline_specs: Sequence[ScreenSpec] = ()) -> MatchResult | None:
        gray = to_gray_f32(frame)
        # 普通页锚点可能透过弹窗仍可见，必须先排除所有红线。
        redlines = [*redline_specs, *(s for s in candidates if s.is_redline)]
        seen = set()
        for spec in (*redlines, *candidates):
            if spec.screen_id in seen:
                continue
            seen.add(spec.screen_id)
            result = self.match_screen(frame, spec, frame_gray=gray)
            if result is not None:
                return replace(result, is_redline=True) if spec in redlines else result
        return None
