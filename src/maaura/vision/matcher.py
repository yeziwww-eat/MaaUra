"""内存帧 L0 特征与局部 L1 模板匹配。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from math import isfinite
from pathlib import Path
from time import perf_counter

import numpy as np
from PIL import Image

from maaura.core import paths
from maaura.core.region import DEFAULT_REGION_ID, get_region, resolve_template_path
from maaura.tasks._base import ColorPoint, ScreenAnchor, ScreenSpec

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


def match_color_points(frame: np.ndarray, points: Sequence[ColorPoint]) -> bool:
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError(f"frame.shape={frame.shape}，期望三通道 BGR")
    if not points:
        raise ValueError("points 不能为空")
    height, width = frame.shape[:2]
    matched = True
    for p in points:
        if not (0 <= p.x < width and 0 <= p.y < height):
            raise ValueError(f"point={(p.x, p.y)}，期望位于 frame.shape={frame.shape} 内")
        if not p.tolerance >= 0:
            raise ValueError(f"tolerance={p.tolerance}，期望非负数")
        b, g, r = map(int, frame[p.y, p.x])
        tr, tg, tb = p.rgb
        if max(abs(r - tr), abs(g - tg), abs(b - tb)) > p.tolerance:
            matched = False
    return matched


@lru_cache(maxsize=512)
def _next_smooth_len(n: int) -> int:
    best = 1 << (n - 1).bit_length()
    five = 1
    while five < best:
        base = five
        while base < best:
            best = min(best, base << ((n - 1) // base).bit_length())
            base *= 3
        five *= 5
    return best


def _window_sums(a: np.ndarray, h: int, w: int) -> np.ndarray:
    # 先对纵向前缀做差，横向只需累加有效行，尤其适合小偏移搜索。
    rows = np.empty((a.shape[0] + 1, *a.shape[1:]), dtype=np.float64)
    rows[0] = 0
    a.cumsum(0, dtype=np.float64, out=rows[1:])
    strips = rows[h:] - rows[:-h]
    cols = np.empty((len(strips), a.shape[1] + 1, *a.shape[2:]), dtype=np.float64)
    cols[:, 0] = 0
    strips.cumsum(1, out=cols[:, 1:])
    return cols[:, w:] - cols[:, :-w]


def _template_fft(tpl: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    return np.fft.rfft2(tpl.astype(np.float64, copy=False), s=shape, axes=(0, 1)).conj()


def _zncc_scores(patch_gray: np.ndarray, tpl_zero_mean: np.ndarray, tpl_norm: float,
                 tpl_fft_conj: np.ndarray | None = None,
                 fft_shape: tuple[int, int] | None = None) -> np.ndarray:
    h, w = tpl_zero_mean.shape
    height, width = patch_gray.shape
    if height < h or width < w:
        raise ValueError(f"patch.shape={patch_gray.shape}，期望至少 {(h, w)}")
    if tpl_norm <= 1e-6:
        raise ValueError(f"tpl_norm={tpl_norm}，期望 > 1e-6")

    # 仅保留模板完全落在 ROI 内的位移，循环相关的回卷部分不会进入有效区。
    p = patch_gray.astype(np.float64, copy=False)
    t = tpl_zero_mean.astype(np.float64, copy=False)
    if fft_shape is None:
        fft_shape = _next_smooth_len(height), _next_smooth_len(width)
    if tpl_fft_conj is None:
        tpl_fft_conj = _template_fft(t, fft_shape)
    spectrum = np.fft.rfft2(p, s=fft_shape, axes=(0, 1))
    spectrum *= tpl_fft_conj
    # 分轴执行 irfft2，纵向逆变换后即可丢弃回卷行，避免对无效行做横向逆变换。
    rows = np.fft.ifft(spectrum, axis=0)[:height-h+1]
    corr = np.fft.irfft(rows, n=fft_shape[1], axis=1)[:, :width-w+1]
    total = _window_sums(p, h, w)
    corr -= total * t.mean()
    squares = _window_sums(p * p, h, w)
    energy = squares - total * total / t.size
    # 积分图相减可能给纯色窗留下舍入残差，不能放大为相关峰。
    energy[energy <= squares * 1e-12] = 0
    denom = np.sqrt(energy) * tpl_norm
    return np.divide(corr, denom, out=np.zeros_like(corr), where=denom >= 1e-6)


def _peak(scores: np.ndarray) -> tuple[float, int, int]:
    y, x = divmod(int(scores.argmax()), scores.shape[1])
    return min(max(float(scores[y, x]), -1.0), 1.0), x, y


def match_template_zncc(patch_gray: np.ndarray, tpl_zero_mean: np.ndarray,
                        tpl_norm: float) -> tuple[float, int, int]:
    return _peak(_zncc_scores(patch_gray, tpl_zero_mean, tpl_norm))


def match_template_color(patch_bgr: np.ndarray, patch_gray: np.ndarray,
                         tpl_zero_mean: np.ndarray, tpl_norm: float,
                         tpl_mean_rgb: tuple[float, float, float], *,
                         color_tolerance: float, threshold: float = .85) -> tuple[float, int, int, float]:
    """返回原始结构分和色距，由调用方同时判定两项阈值。"""
    if not isfinite(color_tolerance) or color_tolerance < 0:
        raise ValueError(f"color_tolerance={color_tolerance}，期望有限非负数")
    if patch_bgr.shape != (*patch_gray.shape, 3):
        raise ValueError(f"patch_bgr.shape={patch_bgr.shape}，期望 {(*patch_gray.shape, 3)}")
    scores = _zncc_scores(patch_gray, tpl_zero_mean, tpl_norm)
    return _color_peak(scores, patch_bgr, tpl_zero_mean.shape, tpl_mean_rgb, color_tolerance, threshold)


def _color_peak(scores: np.ndarray, patch_bgr: np.ndarray, shape: tuple[int, int],
                tpl_mean_rgb: tuple[float, float, float], tolerance: float,
                threshold: float) -> tuple[float, int, int, float]:
    h, w = shape
    bgr = _window_sums(patch_bgr, h, w) / (h * w)
    dists = np.linalg.norm(bgr[:, :, ::-1] - tpl_mean_rgb, axis=2)
    valid = dists <= tolerance
    if valid.any():
        score, x, y = _peak(np.where(valid, scores, -np.inf))
        if score >= threshold:
            return score, x, y, float(dists[y, x])
    # 无可通过双阈值的峰时保留原始峰供调用方诊断。
    score, x, y = _peak(scores)
    return score, x, y, float(dists[y, x])


class TemplateMatcher:
    def __init__(self, templates_root: Path | None = None, *, region: str = DEFAULT_REGION_ID):
        self.region = get_region(region).id
        self.templates_root = paths.templates_dir() if templates_root is None else templates_root
        self._templates: dict[str, Template] = {}
        self._fft_cache: dict[tuple[str, int, int], np.ndarray] = {}
        self._mean_rgb: dict[str, tuple[float, float, float] | None] = {}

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
        if key in self._templates:
            for entry in tuple(self._fft_cache):
                if entry[0] == key:
                    del self._fft_cache[entry]
        self._templates[key] = centered, norm, gray.shape[::-1]
        self._mean_rgb[key] = (tuple(image.mean(axis=(0, 1), dtype=np.float64)[::-1].tolist())
                               if image.ndim == 3 else None)

    def match_anchor(self, frame_gray: np.ndarray, anchor: ScreenAnchor, *,
                     frame_bgr: np.ndarray | None = None) -> tuple[float, ROI]:
        return self._match_anchor(frame_bgr, frame_gray, anchor, {})

    def _scores(self, patch: np.ndarray, key: str, tpl: np.ndarray, norm: float) -> np.ndarray:
        shape = _next_smooth_len(patch.shape[0]), _next_smooth_len(patch.shape[1])
        entry = key, *shape
        if entry not in self._fft_cache:
            if len(self._fft_cache) >= 256:
                del self._fft_cache[next(iter(self._fft_cache))]
            self._fft_cache[entry] = _template_fft(tpl, shape)
        return _zncc_scores(patch, tpl, norm, self._fft_cache[entry], shape)

    def _match_anchor(self, frame: np.ndarray | None, frame_gray: np.ndarray | None,
                      anchor: ScreenAnchor, roi_gray_cache: dict[ROI, np.ndarray]) -> tuple[float, ROI]:
        dx, dy = anchor.offset
        if dx < 0 or dy < 0:
            raise ValueError(f"offset={anchor.offset}，期望非负像素")
        x, y, width, height = anchor.roi
        if min(x, y) < 0 or min(width, height) <= 0:
            raise ValueError(f"roi={anchor.roi}，期望非负坐标和正尺寸")
        left, top = max(0, x - dx), max(0, y - dy)
        shape = frame.shape[:2] if frame_gray is None else frame_gray.shape
        right = min(shape[1], x + width + dx)
        bottom = min(shape[0], y + height + dy)
        # 仅豁免旋转前能完整容纳的竖屏锚点，配置本身过小仍由匹配器报错。
        rotated = shape[0] < y + height <= shape[1] and x + width <= shape[0]
        if rotated and bottom <= top:
            return (0.0 if anchor.threshold > 0 else -float('inf')), anchor.roi
        roi = left, top, right - left, bottom - top
        if frame_gray is not None:
            patch = _crop(frame_gray, roi)
        else:
            if roi not in roi_gray_cache:
                roi_gray_cache[roi] = to_gray_f32(_crop(frame, roi))
            patch = roi_gray_cache[roi]
        tolerance = anchor.color_tolerance
        if tolerance is not None:
            if frame is None or frame.shape != (*shape, 3):
                raise ValueError(f"frame_bgr 期望与灰度帧对齐的三通道 BGR：{(*shape, 3)}")
            if not isfinite(tolerance) or tolerance < 0:
                raise ValueError(f"color_tolerance={tolerance}，期望有限非负数")
            color_patch = _crop(frame, roi)
        best = None
        for key in (anchor.template, *anchor.alternates):
            tpl, norm, (w, h) = self.load_template(key)
            if rotated and bottom - top < h <= y + height + dy - top and right - left >= w:
                continue
            scores = self._scores(patch, key, tpl, norm)
            if tolerance is None:
                score, u, v = _peak(scores)
            else:
                mean = self._mean_rgb[key]
                if mean is None:
                    raise ValueError(f"template={key!r}，颜色校验需要三通道 BGR 模板")
                score, u, v, dist = _color_peak(scores, color_patch, tpl.shape, mean, tolerance, anchor.threshold)
                if not dist <= tolerance:
                    continue
            hit = score, (left + u, top + v, w, h)
            if score >= anchor.threshold:
                return hit
            if best is None or score > best[0]:
                best = hit
        if best is not None:
            return best
        # 零阈值也不能放行被颜色否决的按钮。
        return (0.0 if anchor.threshold > 0 else -float('inf')), anchor.roi if rotated else roi

    def match_screen(self, frame: np.ndarray, spec: ScreenSpec, *,
                     frame_gray: np.ndarray | None = None) -> MatchResult | None:
        return self._match_screen(frame, spec, frame_gray, {})

    def _match_screen(self, frame: np.ndarray, spec: ScreenSpec, frame_gray: np.ndarray | None,
                      roi_gray_cache: dict[ROI, np.ndarray]) -> MatchResult | None:
        start = perf_counter()
        if spec.color_points:
            if not match_color_points(frame, spec.color_points):
                return None
            if not spec.anchors:
                xs, ys = zip(*((p.x, p.y) for p in spec.color_points), strict=True)
                x, y = min(xs), min(ys)
                roi = x, y, max(xs) - x + 1, max(ys) - y + 1
                return MatchResult(spec.screen_id, 1.0, roi, (perf_counter() - start) * 1000, spec.is_redline)
        weakest = None
        for anchor in spec.anchors:
            score, roi = self._match_anchor(frame, frame_gray, anchor, roi_gray_cache)
            if not score >= anchor.threshold:
                weakest = None
                break
            if weakest is None or score < weakest[0]:
                weakest = score, roi
        if weakest is None:
            for anchor in spec.alternatives:
                score, roi = self._match_anchor(frame, frame_gray, anchor, roi_gray_cache)
                if score >= anchor.threshold:
                    weakest = score, roi
                    break
            else:
                return None
        return MatchResult(spec.screen_id, *weakest, (perf_counter() - start) * 1000, spec.is_redline)

    def match_candidates(self, frame: np.ndarray, candidates: Sequence[ScreenSpec], *,
                         redline_specs: Sequence[ScreenSpec] = ()) -> MatchResult | None:
        roi_gray_cache: dict[ROI, np.ndarray] = {}
        # 已是 float32 灰度的输入可零拷贝复用，无需逐块转换。
        gray = to_gray_f32(frame) if frame.ndim == 2 and frame.dtype == np.float32 else None
        # 普通页锚点可能透过弹窗仍可见，必须先排除所有红线。
        redlines = [*redline_specs, *(s for s in candidates if s.is_redline)]
        seen = set()
        for spec in (*redlines, *candidates):
            if spec.screen_id in seen:
                continue
            seen.add(spec.screen_id)
            result = self._match_screen(frame, spec, gray, roi_gray_cache)
            if result is not None:
                return replace(result, is_redline=True) if spec in redlines else result
        return None
