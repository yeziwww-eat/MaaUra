import unittest
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory

from maaura.core.atomic_io import write_json_atomic
from maaura.runtime import ResourceLedger, StatsStore, gem_celebration_tier
from maaura.webui import WebApi


class StatsTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.store = StatsStore(runtime_root=self.root)
        self.now = datetime(2026, 3, 3, 5)

    def test_safe_open_preserves_corrupt_database(self):
        self.assertIsInstance(StatsStore.open_safe(self.root), StatsStore)
        damaged = b'not a sqlite database'
        self.store.path.write_bytes(damaged)
        with self.assertLogs('maaura.runtime.stats_store', level='WARNING'):
            self.assertIsNone(StatsStore.open_safe(self.root))
        self.assertEqual(self.store.path.read_bytes(), damaged)

    def test_periods(self):
        for i, when in enumerate((datetime(2026, 2, 24, 5), datetime(2026, 2, 25, 5),
                                  datetime(2026, 3, 1, 5), self.now - timedelta(seconds=1), self.now)):
            self.store.record_run(str(i), 'a', ended_at=when, status='success', spent_tp=3,
                                  spent_rp=1, exp=10, fans=20)
            self.store.record_assets(recorded_at=when, gems=i * 100, gold=500 - i)
        self.store.record_run('4', 'duplicate', ended_at=self.now, status='success', spent_tp=100)
        for period, n in [('day', 1), ('month', 3), ('week', 4), ('all', 5)]:
            stats = self.store.query_stats(period, now=self.now)
            self.assertEqual(stats['game_day'], '2026-03-03')
            self.assertEqual(stats['summary'], dict(spent_tp=3*n, spent_rp=n, tp_runs=n, rp_runs=n,
                             fans=20*n, exp_delta=10*n, gems_delta=100*(n-1), gold_delta=1-n,
                             total_completed=n, by_task={'a': n}))
        self.assertRaises(ValueError, self.store.query_stats, 'year')
        before = self.store.query_stats('month', now=datetime(2026, 3, 1, 4, 59))
        self.assertEqual((before['game_day'], before['summary']['total_completed']), ('2026-02-28', 2))

    def test_status_and_sparse_values(self):
        for status in ('waiting', 'success', 'failed'):
            self.store.record_run(status, status, status=status, ended_at=self.now, spent_tp=2, spent_rp=1)
        for values in (dict(gems=0), dict(gold=100), dict(gems=90), dict(gold=30)):
            self.store.record_assets(recorded_at=self.now, **values)
        summary = self.store.query_stats('all')['summary']
        self.assertEqual(summary['by_task'], dict(waiting=1, success=1))
        self.assertEqual((summary['tp_runs'], summary['rp_runs']), (2, 1))
        self.assertEqual((summary['gold_delta'], summary['gems_delta']), (-70, 90))

    def test_reveal(self):
        api = WebApi(runtime_root=self.root, plugins=[])
        self.store.record_assets(recorded_at=self.now)
        self.assertFalse(api.stats.query_stats('all')['has_newer_observation'])
        self.store.record_assets(recorded_at=self.now, gems=1, gold=300, exp_total=10)
        initial = api.stats.query_stats('all')['locked']
        self.assertEqual(initial, dict(gems=1, gold=300, exp=10, revealed_at=None))
        self.store.record_assets(recorded_at=self.now, gems=501, gold=20, exp_total=11)
        self.assertEqual(api.stats.query_stats('all')['locked'], initial)
        self.assertTrue(api.stats.query_stats('all')['has_newer_observation'])
        code, result = api.dispatch('POST', '/api/ledger/reveal', '', {})
        self.assertEqual((code, result['gem_tier']), (200, 2))
        self.assertEqual(result['delta'], dict(gems=500, gold=-280, exp=1))
        self.assertFalse(self.store.query_stats('all')['has_newer_observation'])
        self.store.record_assets(recorded_at=self.now, gems=0, gold=40)
        self.assertEqual(StatsStore(self.root).query_stats('day')['locked']['gems'], 501)
        _, result = api.dispatch('POST', '/api/ledger/reveal', '', {})
        self.assertEqual(result['delta'], dict(gems=-501, gold=20, exp=0))
        self.assertEqual(result['gem_tier'], 0)
        self.assertEqual(self.store.reveal()['delta'], dict(gems=0, gold=0, exp=0))

    def test_legacy_ledger(self):
        ledger = ResourceLedger(runtime_root=self.root)
        write_json_atomic(ledger.path, dict(tp=None, tp_at=None, rp=None, rp_at=None, tp_max=100, rp_max=5))
        self.assertEqual(ledger.load().exp_total, 0)
        ledger.observe_assets(gold=200, exp_gain=3)
        ledger.observe_assets(gems=0, exp_gain=5)
        result = self.store.reveal(fallback_ledger=ledger.load())
        self.assertEqual(result['after'], dict(gold=200, gems=0, exp=8))
        self.assertEqual(result['delta'], dict(gold=0, gems=0, exp=8))

    def test_tiers(self):
        values = (99, 100, 499, 500, 999, 1000, 4999, 5000, 9999, 10000)
        self.assertEqual(list(map(gem_celebration_tier, values)), [0, 1, 1, 2, 2, 3, 3, 4, 4, 5])
