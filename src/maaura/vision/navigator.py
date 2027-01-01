import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

import numpy as np

from maaura.tasks._base import PerfMetrics, ScreenSpec
from maaura.vision.common_screens import COMMON_GACHA, COMMON_REDLINE_SPECS
from maaura.vision.guards import LoadingGuard, ResourceGuard
from maaura.vision.diagnose import DiagnoseOutcome, PopupDiagnoser
from maaura.vision.fallback import (
    FallbackDecision, classify_unknown_screen, normalize_fallback_text, save_fallback_evidence,
)
from maaura.vision.matcher import MatchResult, is_black_frame
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import (
    DANGER_Y_MAX, DANGER_Y_MIN, RedlineKind, RedlineVerdict, RedlineViolationError, check_gem_screen,
    check_redline_screen, check_spend_guard, verdict_for_fallback,
)

if TYPE_CHECKING:
    from maaura.runtime.trace_log import TraceLogger

Root = str | Path | None
Handler = Callable[[MatchResult, np.ndarray], tuple[int, int] | bool | None]


def _frames_identical(a: np.ndarray | None, b: np.ndarray | None) -> bool:
    if not isinstance(a, np.ndarray) or not isinstance(b, np.ndarray):
        return False
    if a.shape != b.shape or a.dtype != b.dtype:
        return False
    if a is b:
        return True
    # 抽样只能否决，采样点外的单像素变化也必须重扫红线。
    return np.array_equal(a[::16, ::16], b[::16, ::16]) and np.array_equal(a, b)


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    action: Literal['dismissed', 'wait', 'service_notice', 'unknown']
    reason: str = ''
    service_kind: str | None = None
    matched_label: str = ''
    sample_path: Path | None = None


@dataclass(frozen=True, slots=True)
class UiLoopOutcome:
    status: Literal['matched', 'service_notice', 'timeout', 'stopped']
    match: MatchResult | None
    frame: np.ndarray | None
    steps: int
    elapsed_s: float
    reason: str = ''
    service_kind: str | None = None
    dumped_paths: tuple[Path, ...] = ()
    fallback_hits: int = 0


@dataclass(slots=True)
class _LoopState:
    deadline: float
    interval: float
    cancel: Any
    root: Root
    hard_deadline: float
    extension: float
    popup_rounds: int = 0
    next_scan: float = 0
    frame: np.ndarray | None = None
    last_miss_frame: np.ndarray | None = None
    screen: str = ''
    retry_at: float = 0
    unknown_frames: int = 0
    unknown_since: float = 0
    gentle_attempts: int = 0
    steps: int = 0
    fallback_hits: int = 0

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def renew(self, now: float) -> None:
        self.deadline = min(self.hard_deadline, max(self.deadline, now + self.extension))

    def ready(self, screen: str, now: float) -> bool:
        if screen != self.screen:
            self.screen, self.retry_at = screen, now
        return now >= self.retry_at and now < self.deadline and not self.cancelled()


class _Engine(Protocol):
    perf: Any
    def capture(self, *, tag: str) -> np.ndarray: ...
    def match(self, frame: np.ndarray, candidates: Sequence[ScreenSpec], *,
              redline_specs: Sequence[ScreenSpec]) -> MatchResult | None: ...
    def tap(self, x: int, y: int, *, asserted_screen: str | None, allow_danger_band: bool) -> None: ...
    def dump_failure_frames(self, reason: str, *, runtime_root: Root) -> Sequence[Path]: ...
    def fullscreen_ocr_fallback(self, frame: np.ndarray, *, reason: str) -> Sequence[OcrItem]: ...


class NavigationTimeoutError(TimeoutError):
    def __init__(self, expected: tuple[str, ...], dumped_paths: tuple[Path, ...]):
        self.expected = expected
        self.dumped_paths = dumped_paths
        super().__init__(f'等待屏幕超时：{expected}')


@dataclass(frozen=True, slots=True)
class WaitOutcome:
    match: MatchResult
    frame: np.ndarray
    attempts: int
    elapsed_s: float


def _validate(expected, timeout_s, poll_ms, loading_poll_ms, min_delay_ms):
    if not expected:
        raise ValueError(f'expected={expected!r}，期望非空')
    if not isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError(f'timeout_s={timeout_s!r}，期望有限正数')
    for name, value, lower in (('poll_ms', poll_ms, 1), ('loading_poll_ms', loading_poll_ms, poll_ms),
                               ('min_delay_ms', min_delay_ms, 0)):
        if type(value) is not int or value < lower:
            raise ValueError(f'{name}={value!r}，期望整数 >= {lower}')


def _validate_loop(click_interval_s, fallback_after_s, fallback_after_frames, max_gentle_attempts):
    for name, value in [('click_interval_s', click_interval_s), ('fallback_after_s', fallback_after_s)]:
        if not isfinite(value) or value < 0:
            raise ValueError(f'{name}={value!r}，期望非负有限数')
    for name, value, low in [('fallback_after_frames', fallback_after_frames, 1),
                             ('max_gentle_attempts', max_gentle_attempts, 0)]:
        if type(value) is not int or value < low:
            raise ValueError(f'{name}={value!r}，期望整数 >= {low}')


class Navigator:
    def __init__(self, engine: _Engine, *, redline_specs: Sequence[ScreenSpec] = (),
                 loading_specs: Sequence[ScreenSpec] = (), sleep_fn: Callable[[float], None] = time.sleep,
                 monotonic_fn: Callable[[], float] = time.monotonic, diagnoser: PopupDiagnoser | None = None,
                 loading_guard: LoadingGuard | None = None, resource_guard: ResourceGuard | None = None,
                 trace_logger: 'TraceLogger | None' = None, gacha_back_pos: tuple[int, int] | None = None):
        if gacha_back_pos is not None and not (
                isinstance(gacha_back_pos, tuple) and len(gacha_back_pos) == 2
                and all(type(v) is int for v in gacha_back_pos)
                and 0 <= gacha_back_pos[0] < 720 and 0 <= gacha_back_pos[1] < DANGER_Y_MIN):
            raise ValueError(f'gacha_back_pos={gacha_back_pos!r}，期望屏内且位于危险带上方')
        self.gacha_back_pos = gacha_back_pos
        self.loading_guard = loading_guard if loading_guard is not None else LoadingGuard()
        self.resource_guard = resource_guard if resource_guard is not None else ResourceGuard()
        self.trace_logger, self.trace_task_id = trace_logger, 'navigator'
        self.engine = engine
        self.diagnoser = diagnoser or PopupDiagnoser(sleep_fn=sleep_fn)
        self.redline_specs = tuple(redline_specs)
        self.loading_specs = tuple(loading_specs)
        self._sleep = sleep_fn
        self._now = monotonic_fn
        self.steps = 0

    def _trace(self, action, outcome, detail=''):
        if self.trace_logger is not None:
            self.trace_logger.record(task_id=self.trace_task_id, module='navigator', action=action,
                                     outcome=outcome, detail=detail)

    def _guard(self, verdict: RedlineVerdict, source: str, root: Root) -> None:
        if verdict.blocked:
            try:
                self.engine.dump_failure_frames(f'redline_{source}', runtime_root=root)
            except OSError as exc:
                raise RedlineViolationError(verdict) from exc
            raise RedlineViolationError(verdict)

    def wait_for_screen(self, expected: Sequence[ScreenSpec], *, timeout_s: float = 8.0,
                        poll_ms: int = 150, loading_poll_ms: int = 400, min_delay_ms: int = 0,
                        dump_on_timeout: bool = True, runtime_root: Root = None) -> WaitOutcome:
        _validate(expected, timeout_s, poll_ms, loading_poll_ms, min_delay_ms)
        targets = tuple(s.screen_id for s in expected)
        loading = {s.screen_id for s in self.loading_specs}
        candidates = (*expected, *self.loading_specs)
        redline_specs = self.redline_specs or COMMON_REDLINE_SPECS
        started = self._now()
        deadline = started + timeout_s
        attempts = 0
        last_miss_frame: np.ndarray | None = None
        if min_delay_ms:
            self._sleep(min(min_delay_ms / 1000, timeout_s))
        while self._now() < deadline:
            attempts += 1
            frame = self.engine.capture(tag='wait')
            match = None
            interval = poll_ms
            if not _frames_identical(last_miss_frame, frame):
                match = self.engine.match(frame, candidates, redline_specs=redline_specs)
                last_miss_frame = frame if match is None else None
                # 黑帧沿用短轮询和精确帧差，避免错过刚出现的红线。
                if match is None and self.loading_guard.is_loading_frame(frame) and not is_black_frame(frame):
                    interval, last_miss_frame = loading_poll_ms, None
            if match is not None:
                sid = match.screen_id
                if self._guard_hit(match, redline_specs, runtime_root, frame):
                    interval = loading_poll_ms
                elif sid in targets:
                    return WaitOutcome(match, frame, attempts, self._now() - started)
                elif sid in loading:
                    interval = loading_poll_ms
            remaining = deadline - self._now()
            if remaining > 0:
                self._sleep(min(interval / 1000, remaining))
        paths = self.engine.dump_failure_frames('timeout', runtime_root=runtime_root) if dump_on_timeout else ()
        raise NavigationTimeoutError(targets, tuple(paths))

    def tap_and_wait(self, pos: tuple[int, int], expected: Sequence[ScreenSpec], *,
                     asserted_screen: str | None, allow_danger_band: bool = False, min_delay_ms: int = 150,
                     poll_ms: int = 150, loading_poll_ms: int = 400, timeout_s: float = 8.0,
                     runtime_root: Root = None) -> WaitOutcome:
        _validate(expected, timeout_s, poll_ms, loading_poll_ms, min_delay_ms)
        self.engine.tap(*pos, asserted_screen=asserted_screen, allow_danger_band=allow_danger_band)
        self.record_step()
        return self.wait_for_screen(expected, timeout_s=timeout_s, poll_ms=poll_ms, loading_poll_ms=loading_poll_ms,
                                    min_delay_ms=min_delay_ms, runtime_root=runtime_root)

    def should_trigger_l3(self, consecutive_unknown_frames: int, unknown_elapsed_s: float, *,
                          min_frames: int = 3, min_elapsed_s: float = 1.5) -> bool:
        return consecutive_unknown_frames >= min_frames and unknown_elapsed_s >= min_elapsed_s

    def recover_unknown_with_l3(self, frame: np.ndarray, consecutive_unknown_frames: int,
                                unknown_elapsed_s: float, *, reason: str = 'unknown',
                                runtime_root: Root = None) -> tuple[str, RedlineVerdict] | None:
        if not self.should_trigger_l3(consecutive_unknown_frames, unknown_elapsed_s):
            return None
        return self.inspect_unknown_l3(frame, reason=reason, runtime_root=runtime_root)

    def inspect_unknown_l3(self, frame: np.ndarray, *, reason: str,
                           runtime_root: Root = None) -> tuple[str, RedlineVerdict]:
        """仅供已过门控的恢复流程或高危弹窗二次复核。"""
        items = self.engine.fullscreen_ocr_fallback(frame, reason=reason)
        text = '\n'.join(item.text for item in items)
        self._guard(check_gem_screen(text), 'l3', runtime_root)
        verdict = check_spend_guard(text)
        self._guard(verdict, 'l3', runtime_root)
        return text, verdict

    def record_step(self) -> None:
        self.steps += 1

    def _loop_tap(self, state: _LoopState, sid: str, pos: tuple[int, int], danger: bool) -> bool:
        if state.ready(sid, self._now()):
            self.engine.tap(*pos, asserted_screen=sid, allow_danger_band=danger)
            state.retry_at = self._now() + state.interval
            state.steps += 1
            self.record_step()
            return True
        return False

    def _guard_hit(self, hit, redlines, root, frame, state=None) -> bool:
        sid = hit.screen_id
        if sid == COMMON_GACHA.screen_id and self.gacha_back_pos is not None:
            # 横幅可能在确认框后方；仅显式授权回退时才做同帧二次复核。
            items = self.engine.fullscreen_ocr_fallback(frame, reason='gacha_back_check')
            text = ''.join(item.text for item in items).strip()
            if not text or any(word in normalize_fallback_text(text) for word in ('确认', '确定', '取消')):
                self._guard(check_redline_screen(sid), sid, root)
            decision = self.resource_guard.guard_frame(frame, matcher_hit=hit, ocr_text=text,
                                                       back_pos=self.gacha_back_pos)
            if decision.action == 'back_out_once' and decision.back_pos == self.gacha_back_pos:
                if state is None:
                    self.engine.tap(*decision.back_pos, asserted_screen=sid, allow_danger_band=False)
                    self.record_step()
                elif not self._loop_tap(state, sid, decision.back_pos, False):
                    return True
                self._trace('resource_guard', 'back_out_once', sid)
                return True
        verdict = check_redline_screen(sid)
        if not verdict.blocked and (hit.is_redline or any(s.screen_id == sid for s in redlines)):
            verdict = RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (sid,), f'红线屏 {sid}')
        self._guard(verdict, sid, root)
        return False

    def _known(self, state, hit, targets, popups, callbacks, redlines):
        sid = hit.screen_id
        state.unknown_frames = 0
        state.popup_rounds = 0
        if self._guard_hit(hit, redlines, state.root, state.frame, state):
            return False
        if sid in targets:
            return True
        if not state.ready(sid, self._now()):
            return False
        if sid in popups:
            if sid in self.diagnoser.order():
                self._trace('popup_lru', 'matched', sid)
            self.diagnoser.promote(sid)
            x, y, w, h = hit.matched_roi
            action = popups[sid] or (x + w // 2, y + h // 2)
        elif sid in callbacks:
            action = callbacks[sid](hit, state.frame)
        else:
            return False
        if isinstance(action, tuple):
            if self._loop_tap(state, sid, action, DANGER_Y_MIN <= action[1] <= DANGER_Y_MAX) and sid in popups:
                state.renew(self._now())
        elif action is True:
            self.record_step()
            state.steps += 1
        return False

    def _unknown(self, state, gentle, max_attempts, frames, seconds, semantics, extras, redlines, common, poll):
        now = self._now()
        if not state.unknown_frames:
            state.unknown_since = now
        state.unknown_frames += 1
        if state.cancelled() or now >= state.deadline:
            return None
        # 首轮只提前一个轮询周期，短暂的正常过渡不应触发弹窗库。
        if state.unknown_frames + 1 < frames or now + poll < state.unknown_since + seconds:
            return None
        # 复用循环的新帧做第二轮，期间正常后继屏仍可立即抢占。
        if common and state.popup_rounds < self.diagnoser.lru_rounds:
            if state.popup_rounds and now < state.next_scan:
                return None
            state.popup_rounds += 1
            state.next_scan = now + self.diagnoser.round_interval_s
            popup = self.diagnoser.match_lru(state.frame, engine=self.engine, redline_specs=redlines)
            if popup is not None:
                self._trace('popup_lru', popup.action, popup.screen_id)
                state.popup_rounds = state.unknown_frames = 0
                if popup.action == 'abort_redline':
                    self._fallback_guard(popup, state.root)
                if self._loop_tap(state, popup.screen_id, popup.target_pos, popup.allow_danger_band):
                    state.renew(self._now())
                return popup
            if state.popup_rounds < self.diagnoser.lru_rounds:
                return None
        if not self.should_trigger_l3(state.unknown_frames, now-state.unknown_since,
                                      min_frames=frames, min_elapsed_s=seconds):
            return None
        # 每次探测都重新积累未知帧，避免静止画面每轮都触发全屏识别。
        state.popup_rounds = state.unknown_frames = 0
        if state.cancelled() or self._now() >= state.deadline:
            return None
        if gentle and state.gentle_attempts < max_attempts and not is_black_frame(state.frame):
            state.gentle_attempts += 1
            # 回调返回 False 只是无动作探针，不能将每次探测误记成一次回退。
            if gentle(state.frame):
                if state.root is not None and not state.cancelled():
                    save_fallback_evidence(state.frame, category_or_tag='gentle_recover', runtime_root=state.root,
                                           task_id=self.trace_task_id, trigger_reason='ui_loop_gentle_recover',
                                           decision={'action': 'gentle_recover', 'attempt': state.gentle_attempts},
                                           trace_logger=self.trace_logger)
                state.steps += 1
                self.record_step()
            return None
        decision = classify_unknown_screen(state.frame, engine=self.engine, expected_semantics=semantics,
                                           task_id=self.trace_task_id, trigger_reason='ui_loop_unknown',
                                           trace_logger=self.trace_logger,
                                           extra_templates=extras, redline_specs=redlines, runtime_root=state.root)
        if decision.action not in ('wait', 'unknown_stop'):
            self._trace('ocr_fallback', decision.action)
        if decision.action == 'abort_redline':
            self._fallback_guard(decision, state.root)
        if decision.action in ('tap_target', 'tap_dismiss') and decision.target_pos is not None:
            if state.cancelled() or (decision.target_pos[1] >= DANGER_Y_MIN and decision.allow_danger_band is not True):
                return None
            sid = f'fallback.{decision.matched_label}'
            if self._loop_tap(state, sid, decision.target_pos, decision.allow_danger_band):
                state.fallback_hits += 1
                if decision.action == 'tap_dismiss':
                    state.renew(self._now())
        return decision

    def _fallback_guard(self, decision: FallbackDecision | DiagnoseOutcome, root: Root) -> None:
        verdict = decision.redline_verdict or verdict_for_fallback(decision.reason)
        self._guard(verdict, 'fallback', root)

    def probe_unknown(
        self, frame: np.ndarray, *, asserted_prefix: str, items: Sequence[OcrItem] | None = None,
        expected_semantics: Sequence[str] = (), extra_templates: Sequence[ScreenSpec] = (),
        redline_specs: Sequence[ScreenSpec] | None = None, allow_danger_band: bool = False,
        forbid_labels: Sequence[str] = (), forbid_words: Sequence[str] = (),
        forbid_boxes: Sequence[tuple[int, int, int, int]] = (),
        forbid_cancel_with_confirm: bool = False,
        extra_guard: Callable[[str, Sequence[OcrItem]], RedlineVerdict | None] | None = None,
        cancel_event: Any = None, runtime_root: Root = None, save_sample: bool = True,
    ) -> ProbeOutcome:
        if redline_specs is None:
            redline_specs = self.redline_specs or COMMON_REDLINE_SPECS
        text = ''
        labels = set()
        if cancel_event is not None and cancel_event.is_set():
            return ProbeOutcome('unknown', '取消请求')

        # 复用分类器模板未命中后的唯一一次识别，避免业务守卫抢在红线模板之前触发 OCR。
        def inspect_items(rows):
            nonlocal text, labels
            normalized = [normalize_fallback_text(i.text) for i in rows]
            text, labels = ''.join(normalized), set(normalized)
            if extra_guard is not None and (verdict := extra_guard(text, rows)) is not None:
                self._guard(verdict, 'fallback', runtime_root)

        decision = self.diagnoser.diagnose_unknown(
            frame, engine=self.engine, items=items, expected_semantics=expected_semantics,
            cancel_event=cancel_event, refresh=False,
            task_id=self.trace_task_id, trigger_reason='probe_unknown', trace_logger=self.trace_logger,
            extra_templates=extra_templates, redline_specs=redline_specs, runtime_root=runtime_root,
            save_sample=save_sample, on_items=inspect_items if extra_guard or forbid_words or forbid_cancel_with_confirm else None,
        )
        if decision.action not in ('wait', 'unknown_stop'):
            self._trace(decision.source, decision.action, decision.screen_id or '')
        if decision.action == 'abort_redline':
            self._fallback_guard(decision, runtime_root)
        if decision.action == 'service_notice':
            return ProbeOutcome('service_notice', decision.reason, service_kind=decision.service_kind)
        if decision.action == 'wait':
            return ProbeOutcome('wait', decision.reason)
        pos = decision.target_pos
        if decision.action not in ('tap_target', 'tap_dismiss') or pos is None:
            return ProbeOutcome('unknown', decision.reason)
        label = normalize_fallback_text(decision.matched_label)
        if any(x <= pos[0] < x+w and y <= pos[1] < y+h for x, y, w, h in forbid_boxes):
            return ProbeOutcome('unknown', '命中禁点区域')
        extra = any(s.screen_id == decision.matched_label for s in extra_templates)
        if pos[1] >= DANGER_Y_MIN and (decision.allow_danger_band is not True or (
                extra and not allow_danger_band and decision.source != 'popup_lru')):
            return ProbeOutcome('unknown', '危险带未授权')
        if label in map(normalize_fallback_text, forbid_labels) or any(normalize_fallback_text(w) in text for w in forbid_words):
            return ProbeOutcome('unknown', '命中禁点标签或页面词')
        if forbid_cancel_with_confirm and label == '取消' and labels.intersection(('确认', '确定', 'ok', '继续')):
            return ProbeOutcome('unknown', '取消与确认同屏')
        if cancel_event is not None and cancel_event.is_set():
            return ProbeOutcome('unknown', '取消请求')
        sid = decision.screen_id or f'{asserted_prefix}.fallback'
        self.engine.tap(*pos, asserted_screen=sid, allow_danger_band=decision.allow_danger_band)
        self.record_step()
        return ProbeOutcome('dismissed', decision.reason, matched_label=decision.matched_label,
                            sample_path=decision.sample_path)

    def ui_loop(self, expected: Sequence[ScreenSpec], handlers: Sequence[tuple[ScreenSpec, Handler]] = (), *,
                safe_popups: Sequence[tuple[ScreenSpec, tuple[int, int] | None]] = (),
                use_common_safe_popups: bool = True,
                gentle_recover: Callable[[np.ndarray], bool] | None = None, max_gentle_attempts: int = 1,
                expected_semantics: Sequence[str] = (), extra_fallback_templates: Sequence[ScreenSpec] = (),
                click_interval_s: float = 2.0, fallback_after_frames: int = 3, fallback_after_s: float = 3.0,
                stuck_timeout_s: float = 60.0, poll_ms: int = 150, cancel_event: Any = None,
                runtime_root: Root = None, loading_poll_ms: int | None = None) -> UiLoopOutcome:
        if loading_poll_ms is None:
            loading_poll_ms = max(400, poll_ms)
        _validate(expected, stuck_timeout_s, poll_ms, loading_poll_ms, 0)
        _validate_loop(click_interval_s, fallback_after_s, fallback_after_frames, max_gentle_attempts)
        targets = {s.screen_id for s in expected}
        # 单帧恢复回调必须收到原帧；预期屏未命中后在同一批次短路匹配弹窗。
        if use_common_safe_popups and gentle_recover:
            safe_popups = (*safe_popups, *self.diagnoser.popups())
            use_common_safe_popups = False
        elif use_common_safe_popups:
            common_ids = set(self.diagnoser.order())
            handlers = [(s, fn) for s, fn in handlers if s.screen_id not in common_ids]
        popups = {s.screen_id: p for s, p in reversed(safe_popups)}
        callbacks = {s.screen_id: fn for s, fn in handlers}
        candidates = (*expected, *(s for s, _ in safe_popups), *(s for s, _ in handlers), *self.loading_specs)
        redlines = self.redline_specs or COMMON_REDLINE_SPECS
        start = self._now()
        hard_deadline = start + max(stuck_timeout_s * 3.0, stuck_timeout_s + 20.0)
        state = _LoopState(start + stuck_timeout_s, click_interval_s, cancel_event, runtime_root,
                           hard_deadline, min(stuck_timeout_s, 12.0))
        loading = False

        def finish(status, match=None, **kwargs):
            return UiLoopOutcome(status, match, state.frame, state.steps, self._now()-start,
                                 fallback_hits=state.fallback_hits, **kwargs)

        while self._now() < state.deadline:
            if state.cancelled():
                return finish('stopped', reason='取消请求')
            frame = state.frame = self.engine.capture(tag='ui_loop')
            previous_miss, state.last_miss_frame = state.last_miss_frame, None
            delay = poll_ms / 1000
            if frame.ndim != 3 or frame.shape[0] < frame.shape[1]:
                state.popup_rounds = state.unknown_frames = 0
            elif not (same := _frames_identical(previous_miss, frame)) and (
                    hit := self.engine.match(frame, candidates, redline_specs=redlines)) is not None:
                if self._known(state, hit, targets, popups, callbacks, redlines):
                    return finish('matched', hit)
            elif (loading := loading if same else self.loading_guard.is_loading_frame(frame)):
                state.popup_rounds = state.unknown_frames = 0
                delay = loading_poll_ms / 1000
                state.last_miss_frame = frame
                if not same:
                    self._trace('loading_guard', 'wait')
            else:
                steps_before = state.steps
                decision = self._unknown(state, gentle_recover, max_gentle_attempts, fallback_after_frames,
                                         fallback_after_s, expected_semantics, extra_fallback_templates, redlines,
                                         use_common_safe_popups, delay)
                if state.steps == steps_before:
                    state.last_miss_frame = frame
                if decision and decision.action == 'service_notice':
                    return finish('service_notice', reason=decision.reason, service_kind=decision.service_kind)
                if decision and decision.action == 'wait':
                    delay = max(delay, .4)
            remaining = state.deadline - self._now()
            if remaining > 0 and not state.cancelled():
                self._sleep(min(delay, remaining))
        paths = self.engine.dump_failure_frames('ui_loop_stuck', runtime_root=runtime_root)
        return finish('timeout', reason='ui_loop_stuck', dumped_paths=tuple(paths))

    def reset_perf(self) -> float:
        self.steps = 0
        self.engine.perf.reset()
        return self._now()

    def snapshot_perf(self, started_at: float) -> PerfMetrics:
        p = self.engine.perf
        return PerfMetrics(self._now() - started_at, self.steps, p.captures, p.template_hits,
                           p.roi_ocr_calls, p.fullscreen_ocr_calls)

    @contextmanager
    def measure_perf(self, task_id: str, emit: Callable[[str], None] = print) -> Iterator[None]:
        started = self.reset_perf()
        try:
            yield
        finally:
            emit(self.snapshot_perf(started).format_line(task_id))
