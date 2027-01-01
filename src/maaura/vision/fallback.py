import logging
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from time import time_ns
from typing import Any, Literal

import numpy as np
from PIL import Image

from maaura.core.atomic_io import write_json_atomic
from maaura.core.paths import runtime_paths
from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import ScreenSpec
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.maintenance import classify_service_notice, is_date_changed_text
from maaura.vision.matcher import is_black_frame
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import (
    DANGER_Y_MAX, DANGER_Y_MIN, RedlineVerdict, check_redline_screen, check_spend_guard, verdict_for_fallback,
)


class FallbackCategory(StrEnum):
    REDLINE_SPEND = 'redline_spend'
    SERVICE_NOTICE = 'service_notice'
    LOADING_OR_TRANSITION = 'loading_or_transition'
    SAFE_POPUP = 'safe_popup'
    RESKINNED_TARGET = 'reskinned_target'
    UNKNOWN_UNSAFE = 'unknown_unsafe'


@dataclass(frozen=True, slots=True)
class FallbackDecision:
    category: FallbackCategory
    action: Literal['abort_redline', 'service_notice', 'wait', 'tap_dismiss', 'tap_target', 'unknown_stop']
    reason: str
    target_pos: tuple[int, int] | None = None
    allow_danger_band: bool = False
    service_kind: str | None = None
    matched_label: str = ''
    sample_path: Path | None = None
    redline_verdict: RedlineVerdict | None = None


_VARIANTS = str.maketrans('刪棄縮領報藥線錯誤敗訊連遊戲啟資載過參輪盤馬畢稱號頁編組價',
                          '删弃缩领报药线错误败讯连游戏启资载过参轮盘马毕称号页编组价')
SAFE_REWARD_CONTEXT_WORDS = (
    '活动报酬', '轮盘币', '活动pt', '开放赛马娘故事', '领取完毕', '已领取以上报酬',
    '称号获得', '登入奖励', '达成报酬', '获得报酬',
)
_REWARD_VETO = ('取消', '价格', '扣除', '耗费', '消费', '使用', '确认', '确定', '商店', '是否', '需要')
_NON_FALLBACK_WORDS = (
    '购买', '交换', '兑换', '删除', '放弃', '转籍', '重置', '消耗', '确定要继续', '确认要继续',
    '花费', '付费', '支付', '再次获得因子', '再次培育', '一起缩短时间', '再次参赛', '培育结束',
    '使用tp', '使用rp', '使用票', '使用金币',
)
_EXIT = ('关闭', '取消', '返回', '跳过', '略过')
_ADVANCE = ('ok', '确定', '继续', 'tap')
_LOADING = ('loading', 'connecting', '游戏启动中', '下载中')
_UNKNOWN = FallbackDecision(FallbackCategory.UNKNOWN_UNSAFE, 'unknown_stop', '无唯一安全按钮')


def normalize_fallback_text(text: str) -> str:
    return normalize_for_match(text).translate(_VARIANTS)


def _unsafe_word(text: str, *, semantics: bool = False) -> str:
    for word in _NON_FALLBACK_WORDS + ('转蛋', '彩虹结晶', '药水', '有偿'):
        if word in text:
            return word
    if '宝石' in text and (semantics or not any(w in text for w in ('获得', '领取', '报酬'))
                         or any(w in text for w in ('使用', '需要', '扣除', '耗费'))):
        return '宝石'
    return ''


def _scrub(text: str) -> str:
    from maaura.runtime.diag_bundle import sanitize_text

    text = re.sub(r'[a-zA-Z]:[\\/]+[^"\r\n|]*', '<PATH>', sanitize_text(text))
    text = re.sub(r'(?i)[\\/](?:home|users)[\\/][^\\/\r\n|]+', '/<USER>', text)
    username = os.environ.get('USERNAME') or os.environ.get('USER')
    if username:
        text = re.sub(rf'(?<!\w){re.escape(username)}(?!\w)', '<USER>', text, flags=re.I)
    return text


def save_fallback_evidence(frame, *, category_or_tag, runtime_root, task_id=None, trigger_reason='',
                           decision=None, ocr_items=(), trace_logger=None, trace_limit=20) -> Path | None:
    if not isinstance(frame, np.ndarray) or frame.dtype != np.uint8:
        return None
    if frame.shape != (1280, 720, 3) or is_black_frame(frame):
        return None
    tag = re.sub(r'[^a-zA-Z0-9_-]', '_', _scrub(str(category_or_tag)))[:64]
    fields = dict(category=tag, action='', reason='', target_pos=None, allow_danger_band=False,
                  service_kind=None, matched_label='')
    if isinstance(decision, FallbackDecision):
        fields = {key: getattr(decision, key) for key in fields}
    elif decision is not None:
        fields.update(decision)
    try:
        if trace_logger is None:
            from maaura.runtime.trace_log import TraceLogger
            trace_logger = TraceLogger(runtime_root=runtime_root)
        lines = trace_logger.recent_lines(limit=trace_limit)
        data = {
            'timestamp': datetime.now().astimezone().isoformat(),
            'task_id': _scrub(task_id or 'unknown'), 'trigger_reason': _scrub(trigger_reason),
            'decision': {k: _scrub(v) if isinstance(v, str) else v for k, v in fields.items()},
            'ocr_summary': [{'text': _scrub(i.text), 'score': round(float(i.score), 4),
                             'box': list(map(int, i.box))} for i in ocr_items[:40]],
            'recent_trace': [_scrub(line) for line in lines[-trace_limit:]] if trace_limit else [],
        }
        folder = runtime_paths(runtime_root).tmp / 'fallback_hits'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'{time_ns()}_{tag}.png'
        try:
            Image.fromarray(frame[:, :, ::-1]).save(path)
            write_json_atomic(path.with_suffix('.json'), data)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path
    except OSError as exc:
        logging.warning('兜底样本写入失败：%s', _scrub(str(exc)))
        return None


def _tap(frame, label, box, *, target=False, exact=False) -> FallbackDecision:
    x, y, w, h = box
    pos = x + w // 2, y + h // 2
    if not (0 <= x < x+w <= frame.shape[1] and 0 <= y < y+h <= frame.shape[0]) or pos[1] >= 1225:
        return _UNKNOWN
    category = FallbackCategory.RESKINNED_TARGET if target else FallbackCategory.SAFE_POPUP
    return FallbackDecision(category, 'tap_target' if target else 'tap_dismiss', f'安全按钮：{label}', pos,
                            exact and DANGER_Y_MIN <= pos[1] <= DANGER_Y_MAX, matched_label=label)


def _button_geometry(frame, item: OcrItem) -> bool:
    x, y, w, h = item.box
    return (12 <= h <= 120 and 24 <= w <= 560
            and 0 <= x <= frame.shape[1]-w and 0 <= y <= frame.shape[0]-h)


def _button(frame, item: OcrItem, *, target: bool) -> bool:
    cy = item.box[1] + item.box[3] // 2
    return (_button_geometry(frame, item) and (.85 if target else .88) <= item.score <= 1
            and cy < DANGER_Y_MIN and (target or cy >= 400))


def _reward_button(frame, pairs, text):
    if frame.shape != (1280, 720, 3) or not any(word in text for word in SAFE_REWARD_CONTEXT_WORDS):
        return None
    if any(word in text for word in _REWARD_VETO):
        return None
    # 任何额外底部文字都否决，包括 1210 以下的转蛋、主页面、竞赛、故事、编组强化及低分残字。
    bottom = [(s, i) for s, i in pairs if i.box[1] + i.box[3] // 2 >= DANGER_Y_MIN or s in _EXIT + _ADVANCE]
    if len(bottom) != 1:
        return None
    label, row = bottom[0]
    x, y, w, h = row.box
    if not (label in ('继续', '关闭', 'ok') and .90 <= row.score <= 1
            and 200 <= x+w//2 <= 520 and DANGER_Y_MIN <= y+h//2 <= 1220
            and _button_geometry(frame, row)):
        return None
    b, g, r = frame[y:y+h, x:x+w].astype(np.int16).transpose(2, 0, 1)
    green = (g > 145) & (g-r > 30) & (g-b > 30)
    white = (r > 210) & (g > 210) & (b > 210)
    if green.mean() > .25 or white.mean() > .35:
        return _tap(frame, label, row.box, exact=True)
    return None


def _choose(frame, pairs, semantics) -> FallbackDecision:
    expected = {normalize_fallback_text(s) for s in semantics} - {''}
    labels = {s for s, _ in pairs}
    # 即使取消置信度过低也不降级去点旁边的确定。
    if '取消' in labels:
        choices = ('取消',)
    elif expected & labels:
        hits = [(s, i) for s, i in pairs if s in expected]
        if len(hits) != 1:
            return _UNKNOWN
        label, item = hits[0]
        if _button(frame, item, target=label not in _EXIT + _ADVANCE):
            return _tap(frame, label, item.box, target=True)
        return _UNKNOWN
    else:
        choices = _EXIT + _ADVANCE
    for label in choices:
        hits = [i for s, i in pairs if s == label]
        if hits:
            if len(hits) == 1 and _button(frame, hits[0], target=False):
                return _tap(frame, label, hits[0].box)
            return _UNKNOWN
    return _UNKNOWN


def classify_unknown_screen(frame: np.ndarray, *, engine: Any, expected_semantics: Sequence[str] = (),
                            extra_templates: Sequence[ScreenSpec] = (),
                            redline_specs: Sequence[ScreenSpec] = COMMON_REDLINE_SPECS,
                            runtime_root: str | Path | None = None, save_sample: bool = True,
                            items: Sequence[OcrItem] | None = None,
                            on_items: Callable[[Sequence[OcrItem]], None] | None = None,
                            task_id: str | None = None, trigger_reason: str = 'fallback_classify',
                            trace_logger: Any = None) -> FallbackDecision:
    if frame.ndim != 3 or frame.shape[0] < frame.shape[1] or not frame.size or is_black_frame(frame):
        return FallbackDecision(FallbackCategory.LOADING_OR_TRANSITION, 'wait', '非竖屏或黑屏')
    hit = engine.match(frame, extra_templates, redline_specs=redline_specs)
    if hit is not None:
        sid = hit.screen_id
        if hit.is_redline or check_redline_screen(sid).blocked or any(s.screen_id == sid for s in redline_specs):
            return FallbackDecision(FallbackCategory.REDLINE_SPEND, 'abort_redline', sid, matched_label=sid,
                                    redline_verdict=verdict_for_fallback(sid))
    if items is None and hit is None:
        items = engine.fullscreen_ocr_fallback(frame, reason='fallback_classify')
    if items is not None and on_items is not None:
        on_items(items)
    if items is None:
        items = ()
    decision = _decide(frame, items, hit, expected_semantics, extra_templates)
    if save_sample and decision.action in ('tap_dismiss', 'tap_target', 'unknown_stop'):
        path = save_fallback_evidence(frame, category_or_tag=decision.category, runtime_root=runtime_root,
                                      task_id=task_id, trigger_reason=trigger_reason, decision=decision,
                                      ocr_items=items, trace_logger=trace_logger)
        return replace(decision, sample_path=path)
    return decision


def _decide(frame, items, hit, expected_semantics, extra_templates) -> FallbackDecision:
    pairs = [(normalize_fallback_text(i.text), i) for i in items]
    # 只排除底栏独立页签，不放过正文里的抽卡提示。
    body = [(s, i) for s, i in pairs if not (s == '转蛋' and i.box[1] + i.box[3] // 2 >= 1225)]
    labels = {s for s, _ in pairs}
    # 同屏取消与确认仍按确认框处理，不能因漏读消费动词而放宽。
    confirmation = '取消' in labels and bool(labels.intersection(('确定', '确认', 'ok', '继续')))
    # 顶栏余额不能与「商店兑换券」拼成消费句；仍保留在危险词检查中，不能因此放行 OK。
    guard_text = ''.join(s for s, i in body if not (
        not confirmation and 0 <= i.box[1] < 100 and re.fullmatch(r'宝石\s*\d+(?:,\d{3})*', s)))
    verdict = check_spend_guard(guard_text, strict_currency=confirmation)
    if verdict.blocked:
        return FallbackDecision(FallbackCategory.REDLINE_SPEND, 'abort_redline', verdict.reason,
                                redline_verdict=verdict)
    text = ''.join(s for s, _ in body)
    if word := _unsafe_word(text):
        return FallbackDecision(FallbackCategory.UNKNOWN_UNSAFE, 'unknown_stop', f'不可兜底页面：{word}')
    if any(check_spend_guard(s).blocked or _unsafe_word(s, semantics=True)
           for s in map(normalize_fallback_text, expected_semantics)):
        return _UNKNOWN
    if hit is not None:
        if any(s.screen_id == hit.screen_id for s in extra_templates):
            return _tap(frame, hit.screen_id, hit.matched_roi, exact=True)
        return _UNKNOWN
    button = next((s for s in ('确定', '确认', 'ok', '返回标题', '下载') if s in labels), '')
    kind = classify_service_notice(text, text, button)
    if not kind and is_date_changed_text(text):
        kind = 'common.date_changed'
    if any(s in text for s in ('连线错误', '通信错误', '通讯错误', '连接失败')):
        kind = 'common.connection_error'
    if kind:
        return FallbackDecision(FallbackCategory.SERVICE_NOTICE, 'service_notice', kind, service_kind=kind)
    if not text or (any(s in text for s in _LOADING) and not labels.intersection(_EXIT + _ADVANCE)):
        return FallbackDecision(FallbackCategory.LOADING_OR_TRANSITION, 'wait', '加载或过渡')
    return (_reward_button(frame, pairs, text)
            or _choose(frame, pairs, expected_semantics))
