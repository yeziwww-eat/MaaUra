"""分级视觉识别层：L0 特征 → L1 ROI 模板主力 → L2 小 ROI OCR → L3 全屏 OCR 兜底。"""

from maaura.vision.engine import PerfCounter, VisionEngine
from maaura.vision.frame_buffer import BufferedFrame, FrameRingBuffer
from maaura.vision.matcher import (
    MatchResult,
    TemplateMatcher,
    color_ratio_in_roi,
    frame_diff_score,
    is_black_frame,
    match_template_zncc,
    to_gray_f32,
)
from maaura.vision.navigator import NavigationTimeoutError, Navigator, WaitOutcome
from maaura.vision.ocr import GOLD_GEM_ROI, RP_ROI, RP_WIDE_ROI, TP_ROI, OcrItem, OcrRunner
from maaura.vision.redline import (
    DangerZoneClickError,
    RedlineKind,
    RedlineVerdict,
    RedlineViolationError,
    assert_safe_click,
    check_gem_screen,
    check_redline_screen,
    check_spend_guard,
    fail_closed_analyze,
)

__all__ = [
    'PerfCounter', 'VisionEngine', 'BufferedFrame', 'FrameRingBuffer', 'MatchResult',
    'TemplateMatcher', 'color_ratio_in_roi', 'frame_diff_score', 'is_black_frame',
    'match_template_zncc', 'to_gray_f32', 'NavigationTimeoutError', 'Navigator', 'WaitOutcome',
    'GOLD_GEM_ROI', 'RP_ROI', 'RP_WIDE_ROI', 'TP_ROI', 'OcrItem', 'OcrRunner',
    'DangerZoneClickError', 'RedlineKind', 'RedlineVerdict', 'RedlineViolationError',
    'assert_safe_click', 'check_gem_screen', 'check_redline_screen', 'check_spend_guard',
    'fail_closed_analyze',
]
