import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from maaura.tasks._base import PerfMetrics, ScreenSpec
from maaura.vision.matcher import MatchResult
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import (
    RedlineKind, RedlineVerdict, RedlineViolationError, check_gem_screen,
    check_redline_screen, check_spend_guard,
)

Root = str | Path | None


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


class Navigator:
    def __init__(self, engine: _Engine, *, redline_specs: Sequence[ScreenSpec] = (),
                 loading_specs: Sequence[ScreenSpec] = (), sleep_fn: Callable[[float], None] = time.sleep,
                 monotonic_fn: Callable[[], float] = time.monotonic):
        self.engine = engine
        self.redline_specs = tuple(redline_specs)
        self.loading_specs = tuple(loading_specs)
        self._sleep = sleep_fn
        self._now = monotonic_fn
        self.steps = 0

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
        started = self._now()
        deadline = started + timeout_s
        attempts = 0
        if min_delay_ms:
            self._sleep(min(min_delay_ms / 1000, timeout_s))
        while self._now() < deadline:
            attempts += 1
            frame = self.engine.capture(tag='wait')
            match = self.engine.match(frame, candidates, redline_specs=self.redline_specs)
            interval = poll_ms
            if match is not None:
                sid = match.screen_id
                verdict = check_redline_screen(sid)
                if match.is_redline and not verdict.blocked:
                    verdict = RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (sid,), f'红线屏 {sid}')
                self._guard(verdict, sid, runtime_root)
                if sid in targets:
                    return WaitOutcome(match, frame, attempts, self._now() - started)
                if sid in loading:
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
