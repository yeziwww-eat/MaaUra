import logging
from contextlib import contextmanager
from dataclasses import replace
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from uuid import uuid4
from maaura.core.clock import game_day_key, now_local
from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.core.device_lease import DeviceLease
from maaura.runtime.context import TaskContext
from maaura.runtime.trace_log import TraceLogger
from maaura.runtime.recovery import HardRecoveryResult, TaskCancelledError
from maaura.runtime.server_probe import ProbeState, ServerStatusProbe, safe_probe_server
from maaura.scheduler.actions import (_close_idle, _daily_recovery, _default_maintenance_probe, _dumps, _maintenance_snapshot,
                                      action_defer_task, action_pause_scheduler, action_remove_from_queue,
                                      action_retry_now, action_return_home, is_baseline)
from maaura.scheduler.models import TaskRuntimeState
from maaura.scheduler.policy import (GLOBAL_STOPS, IMMEDIATE_RETRY_LIMIT, PAUSED, RETRYABLE, clear_maintenance,
                                     clear_task_errors, compute_next_state, enter_or_advance_maintenance,
                                     format_summary, idle_wake, needs_daily_reset_restart,
                                     pick_next_due_task, pre_reset_quiet_until, refusal)
from maaura.scheduler.store import SchedulerStore
from maaura.tasks._base import RecoveryMode, TaskResult, TaskStatus, get_recovery_mode
from maaura.vision.navigator import Navigator
from maaura.vision.redline import RedlineViolationError


class SchedulerRunner:
    def __init__(self, store: SchedulerStore, context_factory, ledger, runs_store, *, on_event=None,
                 notifier=None, hard_recovery_fn=None, stats_store=None,
                 server_probe: ServerStatusProbe | None = None, maintenance_probe_fn=None,
                 trace_logger: TraceLogger | None = None):
        self.trace_logger = trace_logger if trace_logger is not None else TraceLogger(runtime_root=store.runtime_root)
        self.server_probe = server_probe
        self._maintenance_probe = maintenance_probe_fn or _default_maintenance_probe
        self._wake = Event()
        self.stats_store = stats_store
        self.store, self.context_factory = store, context_factory
        self.ledger, self.runs_store = ledger, runs_store
        self.on_event, self.notifier = on_event, notifier
        self._serial, self._control, self._stop = Lock(), Lock(), Event()
        self._thread, self._delay = None, 1
        self._pending_disable: bool = False
        self._stop_generation: int = 0
        self._needs_home_reset: bool = False
        self._game_closed_idle = self._has_touched_game = False
        self._last_business_id: str | None = None
        self._daily_restart_retries: dict[str, int] = {}
        self._recover, self._current, self._cancel = hard_recovery_fn, None, None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def current_task_id(self) -> str | None:
        return self._current

    @property
    def pending_disable(self) -> bool:
        with self._control:
            return self._pending_disable

    @property
    def stop_generation(self) -> int:
        with self._control:
            return self._stop_generation

    def _save(self, cfg):
        with self._control:
            if self._pending_disable:
                cfg.enabled = False
        self.store.save(cfg)
        # 落盘期间不能阻塞取消，写失败也不能提前清除关闭意图。
        if not cfg.enabled:
            with self._control:
                self._pending_disable = False

    @contextmanager
    def _serialized(self):
        with self._serial:
            try:
                yield
            finally:
                # 兼顾没有业务结算的提前返回，以及落盘后才收到的急停。
                if self.pending_disable:
                    self._save(self.store.load())

    def cancel_current(self):
        with self._control:
            if self._cancel is None:
                return False
            self._cancel.set()
            return True

    def reset_task_on_enable(self, task_id: str):
        with self._serialized():
            cfg = self.store.load()
            if cfg.task_states[task_id].last_status in (*PAUSED, *RETRYABLE):
                self._needs_home_reset = True
            clear_task_errors(cfg, task_id)
            state = cfg.task_states[task_id]
            state.last_status = state.next_run = None
            state.last_reason = ''
            cfg.wake_at = cfg.maintenance_next_probe
            self._save(cfg)
            self._wake.set()

    reset_task = reset_task_on_enable

    def _log(self, task_id: str | None, message: str, *, level: str = 'INFO', kind: str = 'user'):
        self._emit('log', dict(ts=now_local().isoformat(), level=level, kind=kind, task_id=task_id, message=message))

    def _bind_context(self, ctx, cancel, **kwargs):
        if not isinstance(ctx, TaskContext):
            return ctx

        def forward(event):
            self._emit('log', event)
            if ctx.event_sink is not None:
                ctx.event_sink(event)

        logger = ctx.trace_logger if ctx.trace_logger is not None else self.trace_logger
        if isinstance(ctx.navigator, Navigator):
            ctx.navigator.trace_task_id = ctx.task_id
            if ctx.navigator.trace_logger is None:
                ctx.navigator.trace_logger = logger
        return replace(ctx, cancel_event=cancel, event_sink=forward, trace_logger=logger, **kwargs)

    def _alert(self, cfg, task_id, level, message):
        alert = dict(id=uuid4().hex, task_id=task_id, level=level, message=message, created_at=now_local().isoformat())
        cfg.alerts.append(alert)
        self._save(cfg)
        self._emit(level, alert, cfg.notify_enabled)
        return alert

    def push_alert(self, task_id, level, message):
        with self._serialized():
            return self._alert(self.store.load(), task_id, level, message)

    def dismiss_alert(self, alert_id):
        with self._serialized():
            cfg = self.store.load()
            cfg.alerts = [a for a in cfg.alerts if a['id'] != alert_id]
            self._save(cfg)

    def _emit(self, kind, payload, notify=False):
        for hook in (self.on_event, self.notifier if notify else None):
            if hook:
                try:
                    hook(kind, payload)
                except Exception:
                    logging.exception('非关键通知失败: %s', kind)

    def run_task_now(self, task_id, *, allow_unverified=False, generation: int | None = None):
        with self._serialized():
            if generation is not None and generation != self.stop_generation:
                return TaskResult(TaskStatus.SKIPPED, '手动请求已被急停取消')
            return self._run(task_id, self.store.load(), None, allow_unverified, manual=True, generation=generation)

    def _advance_maintenance(self, cfg, at, reason):
        self._delay = enter_or_advance_maintenance(cfg, at, reason or '官服维护中')
        self._save(cfg)
        self._log(None, f'官服维护中：{cfg.maintenance_reason}，下次探测 {cfg.wake_at:%H:%M}', level='WARNING')
        self._emit('maintenance', _maintenance_snapshot(cfg), cfg.notify_enabled)

    def _probe_maintenance(self, cfg, at):
        external = safe_probe_server(self.server_probe)
        if external.state == ProbeState.MAINTENANCE:
            self._advance_maintenance(cfg, at, external.reason or '外部探针确认维护中')
            return
        with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id='maintenance'):
            cancel = Event()
            with self._control:
                if current_thread() is self._thread and self._stop.is_set():
                    return
                self._current, self._cancel = 'maintenance', cancel
            try:
                ctx = self.context_factory('maintenance', {}, TaskRuntimeState())
                result = self._maintenance_probe(ctx.engine, self.ledger, cancel)
            except RedlineViolationError as exc:
                result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
            except (DeviceConnectionError, JobTimeoutError, OSError, TaskCancelledError) as exc:
                result = TaskResult(TaskStatus.MAINTENANCE, f'重探未完成：{exc}')
            finally:
                with self._control:
                    self._current = self._cancel = None
        if result.status == TaskStatus.SUCCESS:
            clear_maintenance(cfg)
            self._save(cfg)
            self._delay = 0.1
            self._log(None, '维护结束，恢复调度')
            self._emit('maintenance_cleared', _maintenance_snapshot(cfg), cfg.notify_enabled)
        elif result.status in GLOBAL_STOPS:
            action_pause_scheduler(self, cfg, 'maintenance', result)
        else:
            self._advance_maintenance(cfg, at, result.reason)
        return result

    def probe_maintenance_now(self, now=None) -> dict:
        with self._serialized():
            cfg = self.store.load()
            if cfg.maintenance_mode:
                self._probe_maintenance(cfg, now or now_local())
                self._wake.set()
            return _maintenance_snapshot(cfg)

    def _run_daily_reset_restart(self, cfg, at):
        day = game_day_key(at)
        with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id='daily_reset'):
            cancel = Event()
            with self._control:
                if current_thread() is self._thread and self._stop.is_set():
                    return
                self._current, self._cancel = 'daily_reset', cancel
            try:
                self._log(None, '跨日定例重启，正在重新进入游戏')
                self._game_closed_idle, self._has_touched_game = False, True
                ctx = self.context_factory('daily_reset', {}, TaskRuntimeState())
                outcome = _daily_recovery(self, ctx.engine, cancel)
            except RedlineViolationError as exc:
                outcome = HardRecoveryResult(False, str(exc), status=TaskStatus.BLOCKED_REDLINE)
            except (DeviceConnectionError, JobTimeoutError, TaskCancelledError, OSError) as exc:
                outcome = HardRecoveryResult(False, str(exc))
            finally:
                with self._control:
                    self._current = self._cancel = None
        if outcome.status == TaskStatus.MAINTENANCE:
            return self._advance_maintenance(cfg, at, outcome.reason)
        if outcome.status in GLOBAL_STOPS:
            return action_pause_scheduler(self, cfg, 'daily_reset', outcome)
        if not outcome.ok:
            retries = self._daily_restart_retries.get(day, 0)
            self._log(None, f'跨日重启第 {retries + 1} 次失败：{outcome.reason}', level='WARNING')
            logging.warning('跨日重启 %s 第 %d 次失败：%s', day, retries + 1, outcome.reason)
            if retries < 2:
                self._daily_restart_retries = {day: retries + 1}
                self._delay = 30
                return
        self._daily_restart_retries.clear()
        cfg.last_daily_restart_day, cfg.wake_at = day, None
        self._save(cfg)
        self._delay = 0.1
        if outcome.ok:
            self._log(None, '跨日重启完成')
            self._emit('daily_reset_completed', {'day': day}, False)

    def tick_once(self, now=None):
        with self._serialized():
            cfg, at = self.store.load(), now or now_local()
            if cfg.maintenance_mode:
                if not cfg.enabled:
                    self._delay = cfg.poll_interval_s
                    return
                if cfg.maintenance_next_probe and at < cfg.maintenance_next_probe:
                    self._delay = (cfg.maintenance_next_probe - at).total_seconds()
                    return
                return self._probe_maintenance(cfg, at)
            if cfg.enabled and cfg.daily_reset_restart:
                if not cfg.last_daily_restart_day:
                    cfg.last_daily_restart_day = game_day_key(at)
                    self._save(cfg)
                if resume_at := pre_reset_quiet_until(at):
                    cfg.wake_at = resume_at
                    self._save(cfg)
                    self._delay = (resume_at - at).total_seconds()
                    return
                if needs_daily_reset_restart(cfg, at):
                    return self._run_daily_reset_restart(cfg, at)
            states = {k: s.for_day(at) for k, s in cfg.task_states.items()}
            changed = states != cfg.task_states
            cfg.task_states = states
            pick = pick_next_due_task(self.store.plugins.values(), cfg, at)
            if pick.plugin_id and pick.wake_at <= at:
                self._delay = 0.1
                return self._run(pick.plugin_id, cfg, now, False)
            wake = idle_wake(cfg, at, pick.wake_at)
            if changed or cfg.wake_at != wake:
                cfg.wake_at = wake
                self._save(cfg)
            _close_idle(self, cfg, at)
            self._delay = cfg.poll_interval_s
            if wake:
                self._delay = min(self._delay, (wake - at).total_seconds())

    def _execute(self, plugin, ctx, cancel):
        result = None
        for attempt in range(IMMEDIATE_RETRY_LIMIT + 1):
            if cancel.is_set():
                raise TaskCancelledError(plugin.id)
            if attempt:
                result = action_retry_now(self, plugin, ctx, cancel, result, attempt)
                if result is not None:
                    if result.status != TaskStatus.RECOVERABLE:
                        return result
                    continue
            self._last_business_id = None if is_baseline(self.store.plugins.values(), plugin) else plugin.id
            try:
                result = plugin.run(ctx)
            except (DeviceConnectionError, JobTimeoutError) as exc:
                result = TaskResult(TaskStatus.RECOVERABLE, str(exc))
            if result.status != TaskStatus.RECOVERABLE or get_recovery_mode(plugin) != RecoveryMode.SESSION_REENTER:
                return result
            if cancel.is_set():
                raise TaskCancelledError(plugin.id)
        return result

    def _settle(self, cfg, plugin, result, end, wake, before, ctx):
        key = plugin.id
        if result.status == TaskStatus.MAINTENANCE:
            self._advance_maintenance(cfg, end, result.reason)
        elif result.status in GLOBAL_STOPS:
            action_pause_scheduler(self, cfg, key, result)
        elif result.status in RETRYABLE:
            action_defer_task(self, cfg, plugin, result)
        elif result.status == TaskStatus.NEEDS_REVIEW:
            action_remove_from_queue(self, cfg, plugin, result, before, ctx)
        else:
            self._save_result(cfg, plugin, result.payload)
            self._log(key, format_summary(plugin, result, end, wake))

    def _save_result(self, cfg, plugin, payload, *, error=None):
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
                        if not error:
                            return
        if error:
            return self._alert(cfg, key, 'error', error)
        self._save(cfg)

    def _record_run(self, run_id, key, start, end, result, updated):
        from maaura.runtime.runs_store import RunRecord
        perf = result.perf.format_line(key) if result.perf else ''
        if perf:
            logging.info(perf)
        wake = updated.next_run.isoformat() if updated.next_run else None
        self.runs_store.append(RunRecord(run_id, key, start.isoformat(), end.isoformat(), result.status.value,
                                         result.reason, wake, result.spent_tp, result.spent_rp, perf, result.payload))
        self._record_metrics(run_id, key, end, result)
        return wake

    def _run(self, key, cfg, now, allow, *, manual=False, generation=None):
        plugin = self.store.plugins[key]
        if reason := refusal(plugin, allow):
            raise PermissionError(reason)
        start, run_id = now or now_local(), uuid4().hex
        with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id=key):
            cancel = Event()
            with self._control:
                if generation is not None and generation != self._stop_generation:
                    return TaskResult(TaskStatus.SKIPPED, '手动请求已被急停取消')
                if current_thread() is self._thread and self._stop.is_set():
                    return
                self._current, self._cancel = key, cancel
            state = cfg.task_states[key].for_day(start)
            ctx = deferred = None
            started = monotonic()
            try:
                cold = self._game_closed_idle
                self._game_closed_idle, self._has_touched_game = False, True
                before = _dumps(self.store.runtime_root)
                self.trace_logger.record(task_id=key, module='scheduler', action='task_start', outcome='started')
                self._emit('started', {'task_id': key, 'run_id': run_id})
                self._log(key, f'开始执行：{plugin.label}')
                ctx = self.context_factory(key, cfg.tasks[key], state)
                ctx = self._bind_context(ctx, cancel, allow_unverified=allow is True)
                if cold and not cancel.is_set() and hasattr(ctx.engine, 'start_app'):
                    ctx.engine.start_app()
                result = action_return_home(self, plugin, ctx, cfg, now or now_local(), cancel)
                if result is None:
                    if manual:
                        clear_task_errors(cfg, key)
                        state = cfg.task_states[key].for_day(start)
                    result = self._execute(plugin, ctx, cancel)
                elif result.status in (TaskStatus.SKIPPED, TaskStatus.WAITING):
                    deferred = result
            except RedlineViolationError as exc:
                result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
            except TaskCancelledError:
                result = TaskResult(TaskStatus.NEEDS_REVIEW, '任务已取消')
            except Exception as exc:
                logging.exception('任务执行失败: %s', key)
                result = TaskResult(TaskStatus.FAILED, str(exc))
            finally:
                with self._control:
                    self._current = self._cancel = None
            if deferred is not None:
                self._needs_home_reset = True
                cfg.task_states[key].next_run = deferred.next_run
                self._save(cfg)
                self._log(key, deferred.reason, level='WARNING')
                wake = deferred.next_run.isoformat()
            else:
                result, wake = self._finish(cfg, plugin, result, state, run_id, start, now or now_local(), before, ctx)
            self.trace_logger.record(task_id=key, module='scheduler', action='task_finish', outcome=result.status,
                                     elapsed_ms=round((monotonic() - started) * 1000))
            if deferred is not None:
                self._emit('finished', dict(task_id=key, run_id=run_id, status=result.status,
                                            reason=result.reason, next_run=wake))
                return result
        self._emit('finished', dict(task_id=key, run_id=run_id, status=result.status, reason=result.reason,
                                    next_run=wake), cfg.notify_enabled and result.status in (TaskStatus.SUCCESS, TaskStatus.WAITING))
        return result

    def _finish(self, cfg, plugin, result, state, run_id, start, end, before, ctx):
        key = plugin.id
        if result.status == TaskStatus.SUCCESS or (result.status == TaskStatus.WAITING and not state.consecutive_failures):
            self._needs_home_reset = False
        elif result.status in (TaskStatus.FAILED, TaskStatus.NEEDS_REVIEW, TaskStatus.RECOVERABLE):
            self._needs_home_reset = True
        updated = cfg.task_states[key] = compute_next_state(state, result, end, recovery_mode=get_recovery_mode(plugin))
        if result.status in RETRYABLE:
            result = replace(result, status=updated.last_status, reason=updated.last_reason, next_run=updated.next_run)
        cfg.wake_at = cfg.maintenance_next_probe
        try:
            self._settle(cfg, plugin, result, end, updated.next_run, before, ctx)
            if result.spent_tp or result.spent_rp:
                self.ledger.record_spend(now=end, spent_tp=result.spent_tp, spent_rp=result.spent_rp)
        except Exception:
            self._stop.set()  # 持久化失败后不得按旧状态重复消费。
            raise
        wake = self._record_run(run_id, key, start, end, result, updated)
        return result, wake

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
                self._needs_home_reset = True
                self._thread = Thread(target=self._loop, daemon=True)
                self._thread.start()

    def request_stop(self):
        with self._control:
            self._pending_disable = True
            self._stop_generation += 1
            self._stop.set()
            self._wake.set()
            if self._cancel is not None:
                self._cancel.set()

    def stop_and_disable(self, *, timeout_s: float = 15.0, **fields) -> bool:
        deadline = monotonic() + timeout_s
        self.request_stop()
        if not self._serial.acquire(timeout=max(0, deadline - monotonic())):
            return False
        try:
            # 必须等旧任务用旧快照完成结算，再从最新状态合并关闭请求。
            fields['enabled'] = False
            self._save(replace(self.store.load(), **fields))
        finally:
            self._serial.release()
        # 后台线程可能还在排队进入 tick_once，持锁 join 会互等。
        self._join(max(0, deadline - monotonic()))
        self._emit('scheduler', fields)
        return not self.is_running

    def stop(self, *, timeout_s: float = 15.0):
        self.request_stop()
        if self._serial.acquire(blocking=False):
            try:
                if self.pending_disable:
                    self._save(self.store.load())
            finally:
                self._serial.release()
        self._join(timeout_s)

    def _join(self, timeout_s):
        with self._control:
            thread = self._thread
        if thread and thread is not current_thread():
            thread.join(timeout=timeout_s)
