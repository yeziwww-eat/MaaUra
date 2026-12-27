import logging
from dataclasses import replace
from threading import Event, Lock, Thread, current_thread
from uuid import uuid4
from maaura.core.clock import now_local
from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.core.device_lease import DeviceLease
from maaura.runtime.context import TaskContext
from maaura.runtime.recovery import TaskCancelledError, perform_hard_recovery, probe_baseline
from maaura.runtime.server_probe import ProbeState, ServerStatusProbe, safe_probe_server
from maaura.scheduler.models import TaskRuntimeState
from maaura.scheduler.policy import (HARD_RECOVERY_MAX_GLOBAL, HARD_RECOVERY_MAX_PER_TASK, PAUSED,
                                     clear_maintenance, compute_next_state, enter_or_advance_maintenance,
                                     pick_next_due_task, prune_recovery_timestamps, record_hard_recovery, refusal)
from maaura.vision.common_screens import COMMON_APP_UPDATE, COMMON_MAINTENANCE
from maaura.vision.maintenance import detect_maintenance_or_update
from maaura.scheduler.store import SchedulerStore
from maaura.tasks._base import RecoveryMode, TaskResult, TaskStatus, TaskTier, get_plugin_tier, get_recovery_mode
from maaura.vision.redline import RedlineViolationError


def _default_maintenance_probe(engine, ledger, cancel):
    frame = engine.capture()
    baseline = probe_baseline(engine, ledger, frame)
    notice = detect_maintenance_or_update(engine, frame)
    if notice == COMMON_APP_UPDATE:
        return TaskResult(TaskStatus.APP_UPDATE_REQUIRED, '客户端需要前往商店更新')
    # 停在旧维护弹窗不代表仍在维护；重新进入比盲点确认按钮安全。
    if notice == COMMON_MAINTENANCE or not baseline:
        baseline = perform_hard_recovery(engine, ledger, cancel_event=cancel)
        if baseline.status is not None:
            return TaskResult(baseline.status, baseline.reason)
    if baseline.ok and baseline.tp is not None and baseline.rp is not None:
        return TaskResult(TaskStatus.SUCCESS, '官服已开服并同步主页')
    return TaskResult(TaskStatus.MAINTENANCE, '尚未确认主页与资源，继续等待重探')


def _maintenance_snapshot(cfg):
    return dict(maintenance_mode=cfg.maintenance_mode, maintenance_reason=cfg.maintenance_reason,
                maintenance_attempts=cfg.maintenance_attempts, maintenance_backoff_s=cfg.maintenance_backoff_s,
                maintenance_next_probe=cfg.maintenance_next_probe.isoformat() if cfg.maintenance_next_probe else None,
                maintenance_since=cfg.maintenance_since.isoformat() if cfg.maintenance_since else None)


class SchedulerRunner:
    def __init__(self, store: SchedulerStore, context_factory, ledger, runs_store, *, on_event=None,
                 notifier=None, hard_recovery_fn=None, stats_store=None,
                 server_probe: ServerStatusProbe | None = None, maintenance_probe_fn=None):
        self.server_probe = server_probe
        self._maintenance_probe = maintenance_probe_fn or _default_maintenance_probe
        self._wake = Event()
        self.stats_store = stats_store
        self.store, self.context_factory = store, context_factory
        self.ledger, self.runs_store = ledger, runs_store
        self.on_event, self.notifier = on_event, notifier
        self._serial, self._control, self._stop = Lock(), Lock(), Event()
        self._thread, self._delay = None, 1
        self._recover, self._current, self._cancel = hard_recovery_fn, None, None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def current_task_id(self) -> str | None:
        return self._current

    def cancel_current(self):
        with self._control:
            if self._cancel is None:
                return False
            self._cancel.set()
            return True

    def reset_task(self, task_id):
        with self._serial:
            cfg = self.store.load()
            state = cfg.task_states[task_id]
            state.consecutive_failures = 0
            if state.last_status in (*PAUSED, TaskStatus.FAILED):
                state.last_status = state.next_run = cfg.wake_at = None
                state.last_reason = ''
            cfg.alerts = [a for a in cfg.alerts if a['task_id'] != task_id]
            self.store.save(cfg)

    def _clear(self, cfg):
        cfg.degraded, cfg.degraded_reason, cfg.recovery_timestamps = False, '', []
        self.store.save(cfg)
        self._emit('degraded_cleared', {})

    def clear_degraded(self):
        with self._serial:
            self._clear(self.store.load())

    def _alert(self, cfg, task_id, level, message):
        alert = dict(id=uuid4().hex, task_id=task_id, level=level, message=message, created_at=now_local().isoformat())
        cfg.alerts.append(alert)
        self.store.save(cfg)
        self._emit(level, alert, cfg.notify_enabled)
        return alert

    def push_alert(self, task_id, level, message):
        with self._serial:
            return self._alert(self.store.load(), task_id, level, message)

    def dismiss_alert(self, alert_id):
        with self._serial:
            cfg = self.store.load()
            cfg.alerts = [a for a in cfg.alerts if a['id'] != alert_id]
            self.store.save(cfg)

    def _emit(self, kind, payload, notify=False):
        for hook in (self.on_event, self.notifier if notify else None):
            if hook:
                try:
                    hook(kind, payload)
                except Exception:
                    logging.exception('非关键通知失败: %s', kind)

    def run_task_now(self, task_id, *, allow_unverified=False):
        with self._serial:
            return self._run(task_id, self.store.load(), None, allow_unverified)

    def _advance_maintenance(self, cfg, at, reason):
        self._delay = enter_or_advance_maintenance(cfg, at, reason or '官服维护中')
        self.store.save(cfg)
        self._emit('maintenance', _maintenance_snapshot(cfg), cfg.notify_enabled)

    def _halt_for_app_update(self, cfg, key, reason):
        clear_maintenance(cfg)
        cfg.enabled = False
        self._stop.set()
        self._wake.set()
        hint = '请前往应用商店更新客户端后再恢复挂机'
        if any(a['level'] == 'error' and a['message'].endswith(hint) for a in cfg.alerts):
            self.store.save(cfg)
        else:
            self._alert(cfg, key, 'error', f'{reason or "客户端强制更新"}；{hint}')

    def _probe_maintenance(self, cfg, at):
        external = safe_probe_server(self.server_probe)
        if external.state == ProbeState.MAINTENANCE:
            self._advance_maintenance(cfg, at, external.reason or '外部探针确认维护中')
            return
        with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id='maintenance'):
            cancel = Event()
            with self._control:
                self._current, self._cancel = 'maintenance', cancel
            try:
                ctx = self.context_factory('maintenance', {}, TaskRuntimeState())
                result = self._maintenance_probe(ctx.engine, self.ledger, cancel)
            except RedlineViolationError as exc:
                result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
            except (DeviceConnectionError, JobTimeoutError, TaskCancelledError) as exc:
                result = TaskResult(TaskStatus.MAINTENANCE, f'重探未完成：{exc}')
            finally:
                with self._control:
                    self._current = self._cancel = None
        if result.status == TaskStatus.SUCCESS:
            clear_maintenance(cfg)
            self.store.save(cfg)
            self._delay = 0.1
            self._emit('maintenance_cleared', _maintenance_snapshot(cfg), cfg.notify_enabled)
        elif result.status == TaskStatus.APP_UPDATE_REQUIRED:
            self._halt_for_app_update(cfg, 'maintenance', result.reason)
        elif result.status == TaskStatus.BLOCKED_REDLINE:
            cfg.enabled = False
            self._stop.set()
            self._alert(cfg, 'maintenance', 'error', result.reason)
        else:
            self._advance_maintenance(cfg, at, result.reason)
        return result

    def probe_maintenance_now(self, now=None) -> dict:
        with self._serial:
            cfg = self.store.load()
            if cfg.maintenance_mode:
                self._probe_maintenance(cfg, now or now_local())
                self._wake.set()
            return _maintenance_snapshot(cfg)

    def tick_once(self, now=None):
        with self._serial:
            cfg, at = self.store.load(), now or now_local()
            if cfg.maintenance_mode:
                if not cfg.enabled:
                    self._delay = cfg.poll_interval_s
                    return
                if cfg.maintenance_next_probe and at < cfg.maintenance_next_probe:
                    self._delay = (cfg.maintenance_next_probe - at).total_seconds()
                    return
                return self._probe_maintenance(cfg, at)
            states = {k: s.for_day(at) for k, s in cfg.task_states.items()}
            changed = states != cfg.task_states
            cfg.task_states = states
            pick = pick_next_due_task(self.store.plugins.values(), cfg, at)
            if pick.plugin_id and pick.wake_at <= at:
                self._delay = 0.1
                return self._run(pick.plugin_id, cfg, now, False)
            if changed or cfg.wake_at != pick.wake_at:
                cfg.wake_at = pick.wake_at
                self.store.save(cfg)
            self._delay = cfg.poll_interval_s
            if pick.wake_at:
                self._delay = min(self._delay, (pick.wake_at - at).total_seconds())

    def _execute(self, plugin, ctx, cfg, now, cancel):
        recover = self._recover or perform_hard_recovery
        ready = True
        for attempt in range(HARD_RECOVERY_MAX_PER_TASK + 1):
            if cancel.is_set():
                raise TaskCancelledError(plugin.id)
            try:
                if ready:
                    result = plugin.run(ctx)
                    if result.status != TaskStatus.RECOVERABLE:
                        break
            except (DeviceConnectionError, JobTimeoutError) as exc:
                result = TaskResult(TaskStatus.RECOVERABLE, str(exc))
            if (cancel.is_set() or attempt == HARD_RECOVERY_MAX_PER_TASK
                    or get_recovery_mode(plugin) != RecoveryMode.SESSION_REENTER):
                return replace(result, status=TaskStatus.NEEDS_REVIEW)
            at = now or now_local()
            # 第三次仍须在重启前熔断；实际执行的恢复则先排除官服通知再计数。
            if len(prune_recovery_timestamps(cfg.recovery_timestamps, at)) + 1 >= HARD_RECOVERY_MAX_GLOBAL:
                record_hard_recovery(cfg, at, result.reason)
                self._alert(cfg, plugin.id, 'degraded', cfg.degraded_reason)
                return replace(result, status=TaskStatus.NEEDS_REVIEW, reason=cfg.degraded_reason)
            try:
                recovery = recover(ctx.engine, self.ledger, cancel_event=cancel)
                if recovery.status in (TaskStatus.MAINTENANCE, TaskStatus.APP_UPDATE_REQUIRED):
                    return replace(result, status=recovery.status, reason=recovery.reason)
                ready = recovery.ok
                if not ready:
                    result = replace(result, reason=recovery.reason)
            except (DeviceConnectionError, JobTimeoutError) as exc:
                ready, result = False, replace(result, reason=str(exc))
            record_hard_recovery(cfg, at, result.reason)
            self.store.save(cfg)
        if (cfg.degraded and result.status == TaskStatus.SUCCESS and not cancel.is_set()
                and get_plugin_tier(plugin) == TaskTier.CORE_SAFE):
            baseline = probe_baseline(ctx.engine, self.ledger, ctx.engine.capture())
            if baseline and baseline.tp is not None and baseline.rp is not None:
                self._clear(cfg)
        return result

    def _save_result(self, cfg, plugin, payload):
        key = plugin.id
        if isinstance(payload, dict):
            updates = payload.get('persist_settings')
            if isinstance(updates, dict) and updates:
                cfg.tasks[key] = plugin.validate_settings(cfg.tasks[key] | updates)
            match payload.get('alert'):
                case {'level': ('info' | 'warning' | 'error' | 'degraded') as level, 'message': str(message)}:
                    if message.strip() and not any(a['task_id'] == key and a['message'] == message for a in cfg.alerts):
                        # _alert 在发布事件前已原子保存整个配置，避免重复写盘覆盖备份。
                        self._alert(cfg, key, level, message)
                        return
        self.store.save(cfg)

    def _run(self, key, cfg, now, allow):
        plugin = self.store.plugins[key]
        if reason := refusal(plugin, allow):
            raise PermissionError(reason)
        from maaura.runtime.runs_store import RunRecord
        start, run_id = now or now_local(), uuid4().hex
        state = cfg.task_states[key].for_day(start)
        with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id=key):
            cancel = Event()
            with self._control:
                self._current, self._cancel = key, cancel
            self._emit('started', {'task_id': key, 'run_id': run_id})
            try:
                ctx = self.context_factory(key, cfg.tasks[key], state)
                if isinstance(ctx, TaskContext):
                    ctx = replace(ctx, allow_unverified=allow is True, cancel_event=cancel)
                result = self._execute(plugin, ctx, cfg, now, cancel)
            except RedlineViolationError as exc:
                result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
            except TaskCancelledError:
                result = TaskResult(TaskStatus.NEEDS_REVIEW, '任务已取消')
            except Exception as exc:
                logging.exception('任务执行失败: %s', key)
                transaction = get_recovery_mode(plugin) == RecoveryMode.TRANSACTION_VERIFY
                result = TaskResult(TaskStatus.NEEDS_REVIEW if transaction else TaskStatus.FAILED, str(exc))
            finally:
                with self._control:
                    self._current = self._cancel = None
            end = now or now_local()
            updated = cfg.task_states[key] = compute_next_state(state, result, end)
            cfg.wake_at = cfg.maintenance_next_probe
            try:
                if result.status == TaskStatus.MAINTENANCE:
                    self._advance_maintenance(cfg, end, result.reason)
                elif result.status == TaskStatus.APP_UPDATE_REQUIRED:
                    self._halt_for_app_update(cfg, key, result.reason)
                else:
                    self._save_result(cfg, plugin, result.payload)
                if result.spent_tp or result.spent_rp:
                    self.ledger.record_spend(now=end, spent_tp=result.spent_tp, spent_rp=result.spent_rp)
            except Exception:
                self._stop.set()  # 持久化失败后不得按旧状态重复消费。
                raise
            perf = result.perf.format_line(key) if result.perf else ''
            if perf:
                logging.info(perf)
            wake = updated.next_run.isoformat() if updated.next_run else None
            self.runs_store.append(RunRecord(run_id, key, start.isoformat(), end.isoformat(), result.status.value,
                                             result.reason, wake, result.spent_tp, result.spent_rp, perf, result.payload))
            self._record_metrics(run_id, key, end, result)
        self._emit('finished', dict(task_id=key, run_id=run_id, status=result.status, reason=result.reason,
                                    next_run=wake), cfg.notify_enabled)
        return result

    def _record_metrics(self, run_id, key, end, result):
        payload = result.payload if isinstance(result.payload, dict) else {}
        exp, fans = payload.get('exp'), payload.get('fans')
        if type(exp) is int and exp > 0:
            self.ledger.observe_assets(exp_gain=exp)
        else:
            exp = 0
        if self.stats_store is None:
            return
        self.stats_store.record_run(run_id, key, status=result.status.value, ended_at=end,
                                    spent_tp=result.spent_tp, spent_rp=result.spent_rp,
                                    fans=fans if type(fans) is int else 0, exp=exp)
        assets = self.ledger.load()
        self.stats_store.record_assets(recorded_at=end, gold=assets.gold, gems=assets.gems,
                                       exp_total=assets.exp_total)

    def _loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.tick_once()
            except Exception:
                logging.exception('调度异常')
                self._delay = 30
            if not self._stop.is_set():
                self._wake.wait(timeout=self._delay)

    def start(self):
        with self._control:
            if not self._thread or not self._thread.is_alive():
                self._stop.clear()
                self._thread = Thread(target=self._loop, daemon=True)
                self._thread.start()

    def stop(self):
        with self._control:
            self._stop.set()
            self._wake.set()
            thread = self._thread
        if thread and thread is not current_thread():
            thread.join(timeout=15)
