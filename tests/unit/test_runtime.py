from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, call, patch

from maaura.core.device import DeviceConnectionError
from maaura.core.paths import ledger_path
from maaura.runtime import restart_game_app
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import ResourceLedger
from maaura.runtime.recovery import AwakeGuard, TaskCancelledError, run_with_reconnect_retry
from maaura.runtime.runs_store import RunRecord, RunsStore
from maaura.vision.redline import DangerZoneClickError, RedlineViolationError


class RuntimeTests(TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.ledger = ResourceLedger(runtime_root=self.root)
        self.start = datetime(2026, 1, 1)

    def test_restart_game_app(self):
        engine = Mock()
        for key in ('wait_after_stop_s', 'wait_after_start_s'):
            for delay in (-.1, 1, True, float('nan'), '0'):
                with self.assertRaisesRegex(ValueError, key):
                    restart_game_app(engine, **{key: delay})
        self.assertEqual(engine.mock_calls, [])
        restart_game_app(engine, package='test.app', wait_after_stop_s=.2, sleep_fn=engine.sleep)
        self.assertEqual(engine.mock_calls, [call.stop_app('test.app'), call.sleep(.2),
                                             call.start_app('test.app'), call.sleep(.5)])

    def test_anchors(self):
        ledger, start = self.ledger, self.start
        rp_at = start + timedelta(minutes=3)
        now = start + timedelta(minutes=129)
        ledger.observe_tp(10, now=start)
        ledger.observe_rp(1, now=rp_at)
        self.assertEqual(ledger.record_spend(now=now, spent_tp=2).rp_at, rp_at)
        state = ledger.record_spend(now=now, spent_rp=1)
        self.assertEqual((state.rp, state.rp_at), (1, rp_at + timedelta(hours=2)))
        self.assertEqual((state.tp, state.tp_at), (20, start + timedelta(hours=2)))
        self.assertEqual(ledger.estimate_tp(now + timedelta(minutes=1))[0], 21)
        self.assertEqual(ledger.load(), state)

    def test_unknown_and_backup(self):
        ledger, now = self.ledger, self.start
        self.assertFalse(ledger.can_afford(now=now, need_tp=1))
        first = ledger.observe_tp(1, now=now)
        self.assertFalse(ledger.can_afford(now=now, need_tp=1, need_rp=1))
        self.assertRaises(ValueError, ledger.record_spend, now=now, spent_rp=-1)
        ledger.observe_rp(2, now=now)
        ledger_path(self.root).write_bytes(b'{')
        self.assertEqual(ledger.load(), first)
        self.assertFalse(ledger.has_enough_tp(1, now=now))

    def test_partial_update_never_reauthorizes_backup(self):
        ledger, now = self.ledger, self.start
        for update, tp, rp in ((lambda: ledger.observe_tp(4, now=now), 4, None),
                               (lambda: ledger.observe_rp(1, now=now), None, 1),
                               (lambda: ledger.observe_assets(gold=12), None, None),
                               (lambda: ledger.record_spend(now=now, spent_tp=1), None, None)):
            with self.subTest(tp=tp, rp=rp):
                ledger.observe_tp(30, now=now)
                ledger.observe_rp(5, now=now)
                ledger.record_spend(now=now, spent_tp=30, spent_rp=5)
                ledger.path.write_bytes(b'{')
                backup = ledger.load()
                self.assertEqual((backup.tp, backup.rp), (30, 5))
                update()
                state = ledger.load(fallback_to_backup=False)
                self.assertEqual((state.tp, state.rp), (tp, rp))
                self.assertEqual((state.tp_at, state.rp_at), (now if tp else None, now if rp else None))
                self.assertFalse(ledger.has_enough_tp(30, now=now))
                self.assertFalse(ledger.has_enough_rp(5, now=now))

    def test_naive_anchor_denies_aware_request(self):
        self.ledger.observe_tp(30, now=self.start)
        self.assertFalse(self.ledger.has_enough_tp(1, now=self.start.astimezone()))

    def test_runs(self):
        store = RunsStore(runtime_root=self.root, max_records=2)
        rows = [RunRecord(k, k, 'a', 'b', 'success', '', None, 0, 0) for k in 'abc']
        for row in rows:
            store.append(row)
        self.assertEqual(RunsStore(runtime_root=self.root).list_recent(), (rows[2], rows[1]))
        self.assertEqual(store.list_recent(1, task_id='b'), (rows[1],))

    def test_awake(self):
        with patch('sys.platform', 'win32'), patch('ctypes.windll', create=True) as api:
            with self.assertRaises(ValueError), AwakeGuard():
                raise ValueError
            self.assertEqual(api.kernel32.SetThreadExecutionState.call_args_list, [call(0x80000001), call(0x80000000)])

    def test_retry(self):
        engine, sleep = Mock(), Mock()
        fn = Mock(side_effect=[DeviceConnectionError(), 42])
        self.assertEqual(run_with_reconnect_retry(fn, engine=engine, sleep_fn=sleep), 42)
        for error in (RedlineViolationError(Mock()), DangerZoneClickError(), TaskCancelledError(), ValueError()):
            with self.assertRaises(type(error)):
                run_with_reconnect_retry(Mock(side_effect=error), engine=engine, sleep_fn=sleep)
        engine.close.assert_called_once_with()
        sleep.assert_called_once_with(0.5)

    def test_context(self):
        event, logs = Event(), []
        ctx = TaskContext('x', {}, None, None, self.ledger, cancel_event=event, log_sink=logs.append)
        ctx.check_cancelled()
        ctx.log('ok')
        self.assertEqual(logs, ['ok'])
        event.set()
        self.assertRaises(TaskCancelledError, ctx.check_cancelled)
