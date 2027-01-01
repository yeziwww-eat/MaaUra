from __future__ import annotations

import logging
import sqlite3
from bisect import bisect_right
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock

from maaura.core.clock import format_iso, game_day_key, game_day_of, now_local
from maaura.core.paths import runtime_paths, stats_db_path
from maaura.runtime.ledger import LedgerSnapshot

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS run_metrics (
    run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, game_day TEXT NOT NULL,
    ended_at TEXT NOT NULL, status TEXT NOT NULL, spent_tp INTEGER NOT NULL,
    spent_rp INTEGER NOT NULL, fans INTEGER NOT NULL, exp INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS asset_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, game_day TEXT NOT NULL,
    recorded_at TEXT NOT NULL, gold INTEGER, gems INTEGER, exp_total INTEGER
);
CREATE TABLE IF NOT EXISTS reveal_state (
    id INTEGER PRIMARY KEY CHECK(id=1), gems INTEGER, gold INTEGER, exp INTEGER, revealed_at TEXT
);
CREATE INDEX IF NOT EXISTS metrics_day ON run_metrics(game_day);
CREATE INDEX IF NOT EXISTS assets_day ON asset_snapshots(game_day, recorded_at);
CREATE INDEX IF NOT EXISTS assets_time ON asset_snapshots(recorded_at);
'''
_COLUMNS = {'gems': 'gems', 'gold': 'gold', 'exp': 'exp_total'}


def gem_celebration_tier(delta: int) -> int:
    return bisect_right((100, 500, 1000, 5000, 10000), delta)


def _summary(db, bounds):
    rows = db.execute('''
        SELECT task_id, SUM(spent_tp), SUM(spent_rp), SUM(fans), SUM(exp),
               SUM(status IN ('success','waiting') AND spent_tp > 0),
               SUM(status = 'success' AND spent_rp > 0), SUM(status IN ('success','waiting'))
        FROM run_metrics WHERE game_day BETWEEN ? AND ? GROUP BY task_id
    ''', bounds)
    fields = ('spent_tp', 'spent_rp', 'fans', 'exp_delta', 'tp_runs', 'rp_runs', 'total_completed')
    result = dict.fromkeys(fields, 0)
    counts = {}
    for task, *values in rows:
        for key, value in zip(fields, values, strict=True):
            result[key] += value
        if values[-1]:
            counts[task] = values[-1]
    result['by_task'] = counts
    for key in ('gold', 'gems'):
        first, last = (_value(db, key, order, bounds) for order in ('ASC', 'DESC'))
        result[key + '_delta'] = 0 if first is None else last - first
    return result


def _value(db, column, order, bounds=None):
    # 列名与排序只能来自内部白名单；日期边界走参数绑定，绝不拼接外部输入。
    if column not in _COLUMNS.values() or order not in ('ASC', 'DESC'):
        raise ValueError(f'column={column!r} order={order!r} 不在允许清单')
    # 部分观测可能缺列，不能用整行首尾相减。
    where = 'AND game_day BETWEEN ? AND ?' if bounds else ''
    # 列名/排序来自上方白名单，日期边界走参数绑定；nosec 仅豁免"字符串拼 SQL"静态误报。
    query = f'SELECT {column} FROM asset_snapshots WHERE {column} IS NOT NULL {where} ORDER BY recorded_at {order}, id {order} LIMIT 1'  # nosec B608
    row = db.execute(query, bounds or ()).fetchone()
    return row[0] if row else None


def _observations(db):
    state = db.execute('SELECT gems, gold, exp, revealed_at FROM reveal_state').fetchone()
    latest = {key: _value(db, column, 'DESC') for key, column in _COLUMNS.items()}
    if state:
        locked = dict(state)
        changed = any(value is not None and value != locked[key] for key, value in latest.items())
        return locked, latest, changed
    first = db.execute('''SELECT gems, gold, exp_total AS exp FROM asset_snapshots
                          ORDER BY recorded_at, id LIMIT 1''').fetchone()
    locked = dict(first) if first else dict.fromkeys(_COLUMNS)
    return dict(locked, revealed_at=None), latest, first is not None


class StatsStore:
    gem_celebration_tier = staticmethod(gem_celebration_tier)

    def __init__(self, runtime_root: str | Path | None = None):
        runtime_paths(runtime_root).ensure_dirs()
        self.path = stats_db_path(runtime_root)
        self._lock = Lock()
        with closing(sqlite3.connect(self.path, timeout=5.0)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)

    @classmethod
    def open_safe(cls, runtime_root=None, logger=None) -> StatsStore | None:
        try:
            return cls(runtime_root)
        except sqlite3.DatabaseError as exc:
            (logger or logging.getLogger(__name__)).warning('统计库打开失败，已停用统计并保留原文件：%s', exc)
            return None

    @contextmanager
    def _transaction(self, *, write=False):
        with self._lock, closing(sqlite3.connect(self.path, timeout=5.0)) as db, db:
            db.row_factory = sqlite3.Row
            # 多实例也须在读取旧基准前取得写锁，避免并发重复开箱。
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db

    def record_run(self, run_id, task_id, *, status, ended_at: datetime, spent_tp=0, spent_rp=0, fans=0, exp=0):
        with self._transaction(write=True) as db:
            db.execute('''INSERT INTO run_metrics VALUES (?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(run_id) DO NOTHING''',
                       (run_id, task_id, game_day_key(ended_at), format_iso(ended_at), status,
                        spent_tp, spent_rp, fans, exp))

    def record_assets(self, *, recorded_at: datetime, gold=None, gems=None, exp_total=None):
        if gold is None and gems is None and exp_total is None:
            return
        with self._transaction(write=True) as db:
            db.execute('''INSERT INTO asset_snapshots(game_day, recorded_at, gold, gems, exp_total)
                          VALUES (?,?,?,?,?)''', (game_day_key(recorded_at), format_iso(recorded_at),
                                                 gold, gems, exp_total))

    def query_stats(self, period: str, *, now=None) -> dict:
        if period not in ('day', 'week', 'month', 'all'):
            raise ValueError(f'period={period!r}，期望 day/week/month/all')
        day = game_day_of(now or now_local())
        start = day
        if period == 'week':
            start -= timedelta(days=6)
        elif period == 'month':
            start = day.replace(day=1)
        bounds = (start.isoformat(), day.isoformat()) if period != 'all' else ('', '9999-12-31')
        with self._transaction() as db:
            locked, _, changed = _observations(db)
            return dict(period=period, game_day=day.isoformat(), summary=_summary(db, bounds),
                        locked=locked, has_newer_observation=changed)

    def reveal(self, *, now=None, fallback_ledger: LedgerSnapshot | None = None) -> dict:
        with self._transaction(write=True) as db:
            ts = format_iso(now or now_local())
            locked, after, _ = _observations(db)
            before = {key: locked[key] for key in _COLUMNS}
            if locked['revealed_at'] is None and not db.execute('SELECT 1 FROM asset_snapshots LIMIT 1 OFFSET 1').fetchone():
                before = dict.fromkeys(_COLUMNS)
            delta = {}
            for key, column in _COLUMNS.items():
                if after[key] is None and fallback_ledger is not None:
                    after[key] = getattr(fallback_ledger, column)
                if after[key] is None:
                    after[key] = before[key]
                if before[key] is not None and after[key] is not None:
                    delta[key] = after[key] - before[key]
                else:
                    delta[key] = after[key] if key == 'exp' and after[key] is not None else 0
            db.execute('''INSERT OR REPLACE INTO reveal_state(id, gems, gold, exp, revealed_at)
                          VALUES (1,?,?,?,?)''', (after['gems'], after['gold'], after['exp'], ts))
            return dict(before=before, after=after, delta=delta,
                        gem_tier=gem_celebration_tier(delta['gems']), revealed_at=ts)
