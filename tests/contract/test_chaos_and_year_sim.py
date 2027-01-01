import random
import tempfile
import unittest
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from maaura.core.atomic_io import backup_path_for
from maaura.core.clock import (
    game_day_key,
    game_month_key,
    next_game_day_reset,
    next_game_month_reset,
)
from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import LedgerSnapshot, ResourceLedger
from maaura.runtime.recovery import HardRecoveryResult, TaskCancelledError
from maaura.scheduler.runner import SchedulerRunner
from maaura.scheduler.store import SchedulerStore
from maaura.tasks._base import RiskLevel, ScheduleDecision, TaskResult
from maaura.tasks._base import TaskStatus as S
from maaura.tasks.registry import list_plugins as default_plugins
from maaura.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS, COMMON_REFILL_PANEL
from maaura.vision.engine import VisionEngine
from maaura.vision.matcher import MatchResult
from maaura.vision.navigator import Navigator

START = datetime(2027, 3, 3, 5, tzinfo=timezone(timedelta(hours=8)))
DAY = timedelta(days=1)
BLACK = np.zeros((1280, 720, 3), np.uint8)
LANDSCAPE = BLACK.transpose(1, 0, 2).copy()


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = ResourceLedger(runtime_root=self.root)
        self.rng = random.Random(20270101)


class Year(OfflineCase):
    def test_366_days_hourly(self):
        for i in range(366):
            start = START + i * DAY
            days = monthrange(start.year, start.month)[1]
            month_end = start + (days + 1 - start.day) * DAY
            expected = (str(start.date()), start.strftime('%Y-%m'), start + DAY, month_end)
            for hour in range(24):
                at = start + timedelta(hours=hour)
                self.assertEqual((game_day_key(at), game_month_key(at), next_game_day_reset(at),
                                  next_game_month_reset(at)), expected, at)

    def test_365_days_spend(self):
        ledger = self.ledger
        # 高频仿真只替换 JSON 传输，不绕过账本的编解码与扣款授权。
        raw = {}
        self.enterContext(patch('maaura.runtime.ledger.write_json_atomic', lambda path, data: raw.update(data)))
        self.enterContext(patch('maaura.runtime.ledger.read_json_with_backup', lambda path, **kw: (raw.copy(), False)))
        ledger.save(LedgerSnapshot(100, 100, START, 5, 5, START))
        # 逐点模拟到达时间，独立于生产的整周期除法。
        values, anchors = [100, 5], [START, START]
        counts = [0, 0]
        for day in range(365):
            for second in sorted(self.rng.sample(range(86400), 3)):
                now = START + day * DAY + timedelta(seconds=second)
                spend = [self.rng.choice((15, 30)), self.rng.choice((1, 2))]
                for k, (cap, minutes, estimate, afford) in enumerate((
                        (100, 10, ledger.estimate_tp, ledger.has_enough_tp),
                        (5, 120, ledger.estimate_rp, ledger.has_enough_rp))):
                    period = timedelta(minutes=minutes)
                    while values[k] < cap and anchors[k] + period <= now:
                        values[k] += 1
                        anchors[k] += period
                    if values[k] == cap:
                        anchors[k] = now
                    self.assertEqual(estimate(now), (values[k], anchors[k]))
                    self.assertEqual(afford(spend[k], now=now), values[k] >= spend[k])
                    if values[k] < spend[k]:
                        spend[k] = 0
                    values[k] -= spend[k]
                    counts[k] += spend[k]
                snapshot = ledger.record_spend(now=now, spent_tp=spend[0], spent_rp=spend[1])
                if day % 17 == 0:
                    self.assertEqual(ledger.estimate_tp(now - DAY), (snapshot.tp, snapshot.tp_at))
                    self.assertEqual(ledger.estimate_rp(now - DAY), (snapshot.rp, snapshot.rp_at))
        self.assertTrue(all(counts))
        print('365d TP/RP:', counts)

    def test_365_daily_restarts(self):
        plugins = [SimpleNamespace(id=k, label=k, verified=True, risk_level=RiskLevel.READ_ONLY,
                                   default_settings=lambda: {'enabled': True}, validate_settings=lambda raw: raw,
                                   can_schedule=lambda *a: ScheduleDecision(True), run=lambda ctx: TaskResult(S.SUCCESS))
                   for k in ('bad', 'a', 'b')]
        plugins[0].run = lambda ctx: TaskResult(S.FAILED)
        store = SchedulerStore(plugins, runtime_root=self.root)
        cfg = store.load()
        cfg.enabled = True
        # 年度热循环只替换持久层及设备互斥；损坏恢复单独走真实原子文件。
        store.load = lambda: cfg
        store.save = lambda updated: self.assertIs(updated, cfg)
        self.enterContext(patch('maaura.scheduler.runner.DeviceLease', lambda *a, **kw: nullcontext()))
        runs, resets = [], []

        def recover(*args, **kwargs):
            resets.append(True)
            return HardRecoveryResult(True, 'ok')

        runner = SchedulerRunner(store, lambda *a: SimpleNamespace(engine=None), self.ledger, runs,
                                 hard_recovery_fn=recover, maintenance_probe_fn=lambda *a: TaskResult(next(probes)))
        outages = self.rng.sample(range(1, 365), 24)
        for i in range(365):
            reset = START + i * DAY
            at = reset + timedelta(seconds=5)
            self.assertIsNone(runner.tick_once(reset - timedelta(minutes=2)))
            self.assertEqual(cfg.wake_at, at)
            self.assertIsNone(runner.tick_once(reset - timedelta(seconds=1)))
            self.assertIsNone(runner.tick_once(at))
            self.assertEqual((cfg.last_daily_restart_day, len(resets)), (str(reset.date()), i + 1))
            if i in outages:
                probes = iter([S.MAINTENANCE] * 3 + [S.SUCCESS])
                plugins[1].run = lambda ctx: TaskResult(S.MAINTENANCE)
                self.assertEqual(runner.tick_once(at).status, S.MAINTENANCE)
                plugins[1].run = plugins[2].run
                for delay in (300, 600, 1200, 1800):
                    at += timedelta(seconds=delay)
                    self.assertEqual(cfg.maintenance_next_probe, at)
                    self.assertIsNone(runner.tick_once(at - timedelta(seconds=1)))
                    runner.tick_once(at)
                self.assertFalse(cfg.maintenance_mode)
            if i == 0:
                self.assertEqual(runner.tick_once(at).status, S.FAILED)
                self.assertEqual(cfg.task_states['bad'].next_run, at + timedelta(minutes=5))
                at += timedelta(minutes=5)
            for key in ('a', 'b'):
                self.assertEqual(runner.tick_once(at).status, S.SUCCESS)
                self.assertEqual(runs[-1].task_id, key)
                self.assertEqual(cfg.task_states[key].consecutive_failures, 0)
            if i == 0:
                self.assertEqual(runner.tick_once(at).status, S.FAILED)
                at += timedelta(minutes=5)
                self.assertEqual(cfg.task_states['bad'].next_run, at)
                self.assertIsNone(runner.tick_once(at - timedelta(seconds=1)))
                self.assertEqual(runner.tick_once(at).status, S.NEEDS_REVIEW)
            self.assertIsNone(runner.tick_once(at))
            self.assertEqual(cfg.task_states['bad'].consecutive_failures, 3)
            self.assertTrue(store.load().enabled)
            self.assertEqual(store.load().task_states['bad'].last_status, S.NEEDS_REVIEW)
        self.assertEqual(len(runs), 730 + 3 + len(outages))


class FaultEngine(VisionEngine):
    def __init__(self, fault):
        super().__init__(controller=object())
        self.fault = fault
        self.calls = 0
        self.actions = []

    def capture(self, **kwargs):
        self.calls += 1
        if isinstance(self.fault, type):
            raise self.fault('offline-capture')
        if self.calls > 4:
            raise AssertionError('超出帧预算')
        if self.fault == 'mid' and self.calls == 1:
            self.cancel()
        if self.fault == 'black' and self.calls > 2:
            # 前两帧保持纯黑，第三帧起模拟恢复弹窗出现。
            frame = BLACK.copy()
            frame[0, 0, 0] = 1
            return frame
        return LANDSCAPE if self.fault == 'landscape' and self.calls <= 2 else BLACK

    def match(self, frame, candidates, *, redline_specs=()):
        if self.fault == 'refill' or self.calls > 2:
            if COMMON_REFILL_PANEL in redline_specs:
                return MatchResult(COMMON_REFILL_PANEL.screen_id, 1., (0, 0, 1, 1), 0., True)
        return super().match(frame, candidates, redline_specs=redline_specs)

    def tap(self, *args, **kwargs):
        self.actions.append(args)

    swipe = press_key = start_app = stop_app = tap

    def ocr_roi(self, *args, **kwargs):
        return ()

    fullscreen_ocr_fallback = ocr_roi

    def ocr_roi_text(self, *args, **kwargs):
        return ''


class Chaos(OfflineCase):
    def test_backup_matrix(self):
        for plugin in default_plugins():
            for data in (b'{"enabled":', b'\xff'):
                with self.subTest(plugin=plugin.id, data=data):
                    store = SchedulerStore([plugin], runtime_root=self.root / plugin.id)
                    cfg = store.load()
                    cfg.poll_interval_s = 47
                    store.save(cfg)
                    cfg.poll_interval_s = 48
                    store.save(cfg)
                    store.path.write_bytes(data)
                    self.assertEqual(store.load().poll_interval_s, 47)
                    self.assertEqual(store.path.read_bytes(), backup_path_for(store.path).read_bytes())
                    old = self.ledger.save(LedgerSnapshot(15, 100, START, 1, 5, START, 500, 20))
                    self.ledger.record_spend(now=START, spent_tp=15, spent_rp=1)
                    self.ledger.path.write_bytes(data)
                    self.assertEqual(self.ledger.load(), old)
                    self.assertFalse(self.ledger.has_enough_tp(1, now=START))
                    self.assertFalse(self.ledger.has_enough_rp(1, now=START))
                    self.ledger.observe_assets(exp_gain=1)
                    self.assertEqual(self.ledger.load(), LedgerSnapshot(None, 100, None, None, 5, None, exp_total=1))
                    self.assertFalse(self.ledger.has_enough_tp(1, now=START + DAY))
                    self.assertFalse(self.ledger.has_enough_rp(1, now=START + DAY))
                    backup_path_for(self.ledger.path).write_bytes(data)
                    self.assertEqual(self.ledger.load().exp_total, 1)

    def test_plugins(self):
        plugins = default_plugins()
        self.assertEqual(len(plugins), 9)
        faults = (DeviceConnectionError, JobTimeoutError, OSError, 'black', 'landscape', 'pre', 'mid', 'refill')
        with patch('maaura.scheduler.runner.logging.exception'), ThreadPoolExecutor(max_workers=9) as pool:
            for fault in faults:
                jobs = [(p.id, pool.submit(self.exercise, p, fault)) for p in plugins]
                for key, job in jobs:
                    with self.subTest(plugin=key, fault=fault):
                        job.result(timeout=3)

    def exercise(self, p, fault):
        root = self.root / p.id / (fault.__name__ if isinstance(fault, type) else fault)
        ledger = ResourceLedger(runtime_root=root)
        engine = FaultEngine(fault)
        nav = Navigator(engine, redline_specs=COMMON_REDLINE_SPECS, sleep_fn=lambda _: None)
        settings = p.validate_settings(p.default_settings() | {'enabled': True})
        event = Event()
        ctx = TaskContext(p.id, settings, engine, nav, ledger, root, event)
        before = ledger.save(LedgerSnapshot(100, 100, START, 5, 5, START, 500, 20))
        if fault == 'pre':
            event.set()
            try:
                result = p.run(ctx)
            except TaskCancelledError:
                result = TaskResult(S.NEEDS_REVIEW)
            self.assertEqual(engine.calls, 0)
        else:
            store = SchedulerStore([p], runtime_root=root)
            runner = SchedulerRunner(store, lambda *a: ctx, ledger, [],
                                     hard_recovery_fn=lambda *a, **kw: HardRecoveryResult(False, 'offline'))
            engine.cancel = lambda: self.assertTrue(runner.cancel_current())
            result = runner.run_task_now(p.id)
            self.assertGreater(engine.calls, 0, result)
            if result.status in (S.FAILED, S.RECOVERABLE, S.NEEDS_REVIEW) and not result.perf:
                self.assertTrue(result.reason in ('offline-capture', 'offline', '任务已取消') or
                                (fault == 'landscape' and 'frame.shape=(720, 1280' in result.reason), result)
            if fault == 'refill':
                self.assertEqual(result.status, S.BLOCKED_REDLINE, result)
        self.assertNotEqual(result.status, S.SUCCESS)
        self.assertEqual((result.spent_tp, result.spent_rp, engine.actions), (0, 0, []))
        self.assertEqual(ledger.load(), before)
        return engine.calls

    def test_no_capture_after_cancel(self):
        # 首帧急停后，局部循环的退出信号不能遮蔽宿主取消事件。
        calls = {p.id: self.exercise(p, 'mid') for p in default_plugins()}
        self.assertEqual(calls, dict.fromkeys(calls, 1))

    def test_maintenance_capture_oserror(self):
        store = SchedulerStore([], runtime_root=self.root)
        cfg = store.load()
        cfg.enabled = cfg.maintenance_mode = True
        store.save(cfg)
        runner = SchedulerRunner(store, lambda *a: SimpleNamespace(engine=FaultEngine(OSError)), self.ledger, [])
        runner.tick_once(START)
        self.assertEqual(store.load().maintenance_next_probe, START + timedelta(seconds=300))

    def test_landscape_outside_portrait_anchor(self):
        self.assertIsNone(VisionEngine(controller=object()).match(
            LANDSCAPE, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS))
