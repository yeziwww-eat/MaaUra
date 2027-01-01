from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from maaura.core.atomic_io import read_json_with_backup, write_json_atomic
from maaura.core.clock import (
    RP_MAX,
    RP_RECOVERY_SECONDS,
    TP_MAX,
    TP_RECOVERY_SECONDS,
    advance_recovery,
    format_iso,
    parse_iso,
)
from maaura.core.paths import ledger_path


def _check(**values: int) -> None:
    for name, value in values.items():
        minimum = int(name.endswith('_max'))
        if type(value) is not int or value < minimum:
            raise ValueError(f'{name}={value!r}，期望 >= {minimum} 的整数')


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    tp: int | None
    tp_max: int
    tp_at: datetime | None
    rp: int | None
    rp_max: int
    rp_at: datetime | None
    gold: int | None = None
    gems: int | None = None
    exp_total: int = 0

    def __post_init__(self):
        _check(tp_max=self.tp_max, rp_max=self.rp_max, exp_total=self.exp_total)
        if self.gold is not None:
            _check(gold=self.gold)
        if self.gems is not None:
            _check(gems=self.gems)
        for name, value, at in [('tp', self.tp, self.tp_at), ('rp', self.rp, self.rp_at)]:
            if (value is None) != (at is None):
                raise ValueError(f'{name}={value!r} 与锚点 {at!r} 必须同时存在或同时为空')
            if value is not None:
                _check(**{name: value})

    def _estimate(self, key: str, now: datetime) -> tuple[int, datetime] | None:
        if key == 'tp':
            value, at, cap, period = self.tp, self.tp_at, self.tp_max, TP_RECOVERY_SECONDS
        else:
            value, at, cap, period = self.rp, self.rp_at, self.rp_max, RP_RECOVERY_SECONDS
        if value is None:
            return None
        return advance_recovery(value, at, now, maximum=cap, interval_seconds=period)


class ResourceLedger:
    def __init__(self, path: Path | None = None, *, runtime_root: str | Path | None = None):
        self.path = path if path is not None else ledger_path(runtime_root)

    def load(self, *, fallback_to_backup: bool = True) -> LedgerSnapshot:
        return self._read(fallback_to_backup)[0]

    def _read(self, fallback_to_backup: bool) -> tuple[LedgerSnapshot, bool]:
        try:
            data, from_backup = read_json_with_backup(self.path, fallback_to_backup=fallback_to_backup)
        except FileNotFoundError:
            return LedgerSnapshot(None, TP_MAX, None, None, RP_MAX, None), False
        try:
            for key in ('tp_at', 'rp_at'):
                if data[key] is not None:
                    data[key] = parse_iso(data[key])
            return LedgerSnapshot(**data), from_backup
        except (KeyError, TypeError) as exc:
            raise ValueError(f'{self.path} 账本结构错误：{exc}') from exc

    def _for_update(self) -> LedgerSnapshot:
        snapshot, from_backup = self._read(True)
        # 备份可能早于扣款，局部观测不能恢复其他余额的消费授权。
        if from_backup:
            return replace(snapshot, tp=None, tp_at=None, rp=None, rp_at=None, gold=None, gems=None)
        return snapshot

    def save(self, snapshot: LedgerSnapshot) -> LedgerSnapshot:
        data = asdict(snapshot)
        for key in ('tp_at', 'rp_at'):
            if data[key] is not None:
                data[key] = format_iso(data[key])
        write_json_atomic(self.path, data)
        return snapshot

    def observe_tp(self, tp: int, *, now: datetime, maximum: int = TP_MAX) -> LedgerSnapshot:
        return self.save(replace(self._for_update(), tp=tp, tp_at=now, tp_max=maximum))

    def observe_rp(self, rp: int, *, now: datetime, maximum: int = RP_MAX) -> LedgerSnapshot:
        return self.save(replace(self._for_update(), rp=rp, rp_at=now, rp_max=maximum))

    def observe_assets(self, *, gold: int | None = None, gems: int | None = None,
                       exp_gain: int = 0) -> LedgerSnapshot:
        _check(exp_gain=exp_gain)
        snapshot = self._for_update()
        return self.save(replace(snapshot, gold=snapshot.gold if gold is None else gold,
                                 gems=snapshot.gems if gems is None else gems,
                                 exp_total=snapshot.exp_total + exp_gain))

    def estimate_tp(self, now: datetime) -> tuple[int, datetime] | None:
        return self.load()._estimate('tp', now)

    def estimate_rp(self, now: datetime) -> tuple[int, datetime] | None:
        return self.load()._estimate('rp', now)

    def record_spend(self, *, now: datetime, spent_tp: int = 0, spent_rp: int = 0) -> LedgerSnapshot:
        _check(spent_tp=spent_tp, spent_rp=spent_rp)
        snapshot = self._for_update()
        for key, spent in [('tp', spent_tp), ('rp', spent_rp)]:
            if spent and (estimate := snapshot._estimate(key, now)) is not None:
                value, anchor = estimate
                snapshot = replace(snapshot, **{key: max(0, value - spent), key + '_at': anchor})
        return self.save(snapshot)

    def can_afford(self, *, now: datetime, need_tp: int = 0, need_rp: int = 0) -> bool:
        _check(need_tp=need_tp, need_rp=need_rp)
        # 备份可能早于最近一次扣款，不能据此授权消费。
        try:
            snapshot = self.load(fallback_to_backup=False)
            for key, need in [('tp', need_tp), ('rp', need_rp)]:
                if need and ((estimate := snapshot._estimate(key, now)) is None or estimate[0] < need):
                    return False
        except (ValueError, OSError):
            return False
        return True

    def has_enough_tp(self, need: int, *, now: datetime) -> bool:
        return self.can_afford(now=now, need_tp=need)

    def has_enough_rp(self, need: int, *, now: datetime) -> bool:
        return self.can_afford(now=now, need_rp=need)
