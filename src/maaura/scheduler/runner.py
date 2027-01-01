import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from uuid import uuid4
from maaura.core.clock import game_day_key, next_game_day_reset, now_local
from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.core.device_lease import DeviceLease
from maaura.runtime.context import TaskContext
from maaura.runtime.recovery import HardRecoveryResult, TaskCancelledError, perform_hard_recovery, probe_baseline
from maaura.runtime.server_probe import ProbeState, ServerStatusProbe, safe_probe_server
from maaura.core.paths import runtime_paths
from maaura.scheduler.models import TaskRuntimeState
from maaura.scheduler.policy import (HARD_RECOVERY_MAX_PER_TASK, PAUSED, RETRYABLE, clear_maintenance, compute_next_state,
                                     PRE_RESET_QUIET_S, enter_or_advance_maintenance, needs_daily_reset_restart,
                                     pick_next_due_task, pre_reset_quiet_until, refusal)
from maaura.vision.common_screens import COMMON_APP_UPDATE, COMMON_HOME, COMMON_MAINTENANCE, COMMON_REDLINE_SPECS
from maaura.vision.frame_buffer import FrameRingBuffer
from maaura.vision.maintenance import detect_maintenance_or_update
from maaura.scheduler.store import SchedulerStore
from maaura.tasks._base import (RecoveryMode, RiskLevel, TaskResult, TaskStatus, TaskTier,
                                get_plugin_tier, get_recovery_mode, is_home_baseline)
from maaura.vision.redline import RedlineViolationError, check_redline_screen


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

    def _clear_task_errors(self, cfg, key):
        state = cfg.task_states[key]
        state.consecutive_failures = 0
        if state.last_status in (*PAUSED, *RETRYABLE):
            state.last_status = state.next_run = None
            state.last_reason = ''
        cfg.alerts = [a for a in cfg.alerts if a['task_id'] != key]

    def reset_task_on_enable(self, task_id: str):
        with self._serialized():
            cfg = self.store.load()
            if cfg.task_states[task_id].last_status in (*PAUSED, *RETRYABLE):
                self._needs_home_reset = True
            self._clear_task_errors(cfg, task_id)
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

        return replace(ctx, cancel_event=cancel, event_sink=forward, **kwargs)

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

    def _halt_redline(self, cfg, key, reason):
        cfg.enabled = False
        self._stop.set()
        self._wake.set()
        message = f'触发红线保护已停止调度：{reason}'
        self._alert(cfg, key, 'error', message)
        self._log(key, message, level='ERROR')

    def _halt_for_app_update(self, cfg, key, reason):
        self._log(key, f'检测到客户端强更已停止调度：{reason}', level='ERROR')
        clear_maintenance(cfg)
        cfg.enabled = False
        self._stop.set()
        self._wake.set()
        hint = '请前往应用商店更新客户端后再恢复挂机'
        if any(a['level'] == 'error' and a['message'].endswith(hint) for a in cfg.alerts):
            self._save(cfg)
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
        elif result.status == TaskStatus.APP_UPDATE_REQUIRED:
            self._halt_for_app_update(cfg, 'maintenance', result.reason)
        elif result.status == TaskStatus.BLOCKED_REDLINE:
            self._halt_redline(cfg, 'maintenance', result.reason)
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

    def _daily_recovery(self, engine, cancel):
        buffer = engine.frame_buffer if hasattr(engine, 'frame_buffer') else None
        previous = buffer.latest() if isinstance(buffer, FrameRingBuffer) else None
        if self._recover is None:
            outcome = perform_hard_recovery(engine, self.ledger, cancel_event=cancel, home_timeout_s=90.0)
        else:
            outcome = self._recover(engine, self.ledger, cancel_event=cancel)
        # 续接弹窗也可能恢复成功，只读本次恢复新增且确认为主页的缓存帧。
        if (outcome.ok and not cancel.is_set() and isinstance(buffer, FrameRingBuffer)
                and hasattr(engine, 'read_gold_gems') and (latest := buffer.latest()) and latest is not previous):
            hit = engine.match(latest.frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
            if hit and hit.is_redline:
                return HardRecoveryResult(False, hit.screen_id, status=TaskStatus.BLOCKED_REDLINE)
            if hit and hit.screen_id == COMMON_HOME.screen_id:
                assets = engine.read_gold_gems(latest.frame)
                if assets is not None:
                    self.ledger.observe_assets(gold=assets[0], gems=assets[1])
        return outcome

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
                outcome = self._daily_recovery(ctx.engine, cancel)
            except RedlineViolationError as exc:
                outcome = HardRecoveryResult(False, str(exc), status=TaskStatus.BLOCKED_REDLINE)
            except (DeviceConnectionError, JobTimeoutError, TaskCancelledError, OSError) as exc:
                outcome = HardRecoveryResult(False, str(exc))
            finally:
                with self._control:
                    self._current = self._cancel = None
        if outcome.status == TaskStatus.MAINTENANCE:
            return self._advance_maintenance(cfg, at, outcome.reason)
        if outcome.status == TaskStatus.APP_UPDATE_REQUIRED:
            return self._halt_for_app_update(cfg, 'daily_reset', outcome.reason)
        if outcome.status == TaskStatus.BLOCKED_REDLINE:
            return self._halt_redline(cfg, 'daily_reset', outcome.reason)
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

    def _close_idle(self, cfg, at):
        if not cfg.enabled or cfg.idle_action != 'close_game' or self._game_closed_idle:
            return
        if not self._has_touched_game and not (cfg.wake_at and cfg.wake_at > at):
            return
        try:
            with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id='idle_close'):
                ctx = self.context_factory('idle', {}, TaskRuntimeState())
                if not hasattr(ctx.engine, 'stop_app'):
                    return
                ctx.engine.stop_app()
                self._game_closed_idle = self._needs_home_reset = True
        except (DeviceConnectionError, JobTimeoutError, OSError) as exc:
            self._log(None, f'空闲关闭游戏失败：{exc}', level='WARNING')
            return
        wake = f'，下次唤醒 {cfg.wake_at:%H:%M}' if cfg.wake_at else ''
        self._log(None, f'队列空闲，已关闭游戏省电{wake}')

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
            wake = pick.wake_at
            if cfg.enabled and cfg.daily_reset_restart:
                quiet = next_game_day_reset(at) - timedelta(seconds=PRE_RESET_QUIET_S)
                wake = min(wake, quiet) if wake else quiet
            if changed or cfg.wake_at != wake:
                cfg.wake_at = wake
                self._save(cfg)
            self._close_idle(cfg, at)
            self._delay = cfg.poll_interval_s
            if wake:
                self._delay = min(self._delay, (wake - at).total_seconds())

    def _at_home(self, engine):
        frame = engine.capture(tag='scheduler.isolation')
        hit = engine.match(frame, (COMMON_HOME,), redline_specs=COMMON_REDLINE_SPECS)
        if hit and hit.is_redline:
            raise RedlineViolationError(check_redline_screen(hit.screen_id))
        if hit and hit.screen_id == COMMON_HOME.screen_id:
            self._needs_home_reset = False
            return True
        return False

    def _is_baseline(self, plugin):
        if any(is_home_baseline(p) for p in self.store.plugins.values()):
            return is_home_baseline(plugin)
        # 仅兼容未声明归位能力的旧注册表；只读业务也可能停留在子页。
        return plugin.risk_level == RiskLevel.READ_ONLY and get_plugin_tier(plugin) == TaskTier.CORE_SAFE

    def _isolate(self, plugin, ctx, cfg, now, cancel):
        terminal = (TaskStatus.BLOCKED_REDLINE, TaskStatus.MAINTENANCE, TaskStatus.APP_UPDATE_REQUIRED)
        try:
            if self._at_home(ctx.engine):
                return None
            baseline = next((p for p in self.store.plugins.values() if p.id != plugin.id
                             and self._is_baseline(p) and not refusal(p)
                             and get_recovery_mode(p) == RecoveryMode.SESSION_REENTER
                             and cfg.task_states[p.id].consecutive_failures == 0), None)
            if baseline:
                settings = baseline.default_settings() | dict(cfg.tasks.get(baseline.id, {})) | {'enabled': True}
                if 'max_steps' in settings:
                    settings['max_steps'] = max(int(settings['max_steps']), 60)
                probe = self.context_factory(baseline.id, settings, TaskRuntimeState())
                result = baseline.run(self._bind_context(probe, cancel))
                if result.status in terminal:
                    return TaskResult(result.status, result.reason)
                if self._at_home(ctx.engine):
                    return None
            # 隔离恢复不占用尚未启动的任务的重试和熔断额度。
            recover = self._recover or perform_hard_recovery
            outcome = recover(ctx.engine, self.ledger, cancel_event=cancel)
            if outcome.status in terminal:
                return TaskResult(outcome.status, outcome.reason)
            if self._at_home(ctx.engine):
                return None
            reason = outcome.reason
        except RedlineViolationError:
            raise
        except Exception as exc:
            logging.exception('前置清场异常，未启动任务：%s', plugin.id)
            reason = str(exc)
        # 尚未重入任务，不能把清场失败当成业务跳过清零连败。
        status = TaskStatus.WAITING if cfg.task_states[plugin.id].consecutive_failures else TaskStatus.SKIPPED
        return TaskResult(status, f'隔离未确认主页，暂缓启动：{reason}',
                          (now or now_local()) + timedelta(seconds=30))

    def _prepare(self, plugin, ctx, cfg, now, cancel):
        baseline = self._is_baseline(plugin)
        # 业务成功也可能停留在子页，同一任务续跑则保留现场。
        switching = self._last_business_id is not None and self._last_business_id != plugin.id
        retrying = cfg.task_states[plugin.id].consecutive_failures > 0
        if ((retrying or (not baseline and (self._needs_home_reset or switching)))
                and hasattr(ctx.engine, 'capture') and hasattr(ctx.engine, 'match')):
            if cancel.is_set():
                raise TaskCancelledError(plugin.id)
            return self._isolate(plugin, ctx, cfg, now, cancel)

    def _execute(self, plugin, ctx, cfg, now, cancel, manual):
        baseline = self._is_baseline(plugin)
        recover = self._recover or perform_hard_recovery
        ready = True
        for attempt in range(HARD_RECOVERY_MAX_PER_TASK + 1):
            if cancel.is_set():
                raise TaskCancelledError(plugin.id)
            try:
                if ready:
                    result = plugin.run(ctx)
                    self._last_business_id = None if baseline else plugin.id
                    if result.status != TaskStatus.RECOVERABLE:
                        break
            except (DeviceConnectionError, JobTimeoutError) as exc:
                result = TaskResult(TaskStatus.RECOVERABLE, str(exc))
            if (cancel.is_set() or attempt == HARD_RECOVERY_MAX_PER_TASK
                    or get_recovery_mode(plugin) != RecoveryMode.SESSION_REENTER):
                return replace(result, status=TaskStatus.NEEDS_REVIEW)
            if not manual:
                # 队列空闲才提前清场一次，以便及时识别维护、强更；本轮绝不重放业务。
                if cfg.task_states[plugin.id].consecutive_failures + 1 >= HARD_RECOVERY_MAX_PER_TASK:
                    return result
                at = now or now_local()
                others = (p for p in self.store.plugins.values() if p.id != plugin.id)
                if pick_next_due_task(others, cfg, at).wake_at == at:
                    return result
            else:
                self._log(plugin.id, f'{plugin.label} 异常（{result.reason}），正在重启游戏重试'
                          f'（第 {attempt + 1}/{HARD_RECOVERY_MAX_PER_TASK} 次）', level='WARNING')
            try:
                recovery = recover(ctx.engine, self.ledger, cancel_event=cancel)
                if recovery.status in (TaskStatus.MAINTENANCE, TaskStatus.APP_UPDATE_REQUIRED, TaskStatus.BLOCKED_REDLINE):
                    return replace(result, status=recovery.status, reason=recovery.reason)
                ready = recovery.ok
                if not ready:
                    result = replace(result, reason=recovery.reason)
            except (DeviceConnectionError, JobTimeoutError) as exc:
                ready, result = False, replace(result, reason=str(exc))
            if not manual:
                return result
        return result

    def _summary(self, plugin, result, end, wake):
        text = {TaskStatus.SUCCESS: '完成', TaskStatus.WAITING: '进入等待', TaskStatus.SKIPPED: '已跳过'}
        message = f'{plugin.label} {text[result.status]}'
        if result.reason and result.status != TaskStatus.SUCCESS:
            message += f'（{result.reason}）'
        details = [f'消耗 {n} {unit}' for n, unit in ((result.spent_tp, 'TP'), (result.spent_rp, 'RP')) if n > 0]
        if isinstance(result.payload, dict):
            for key, label in [('score', '评分 '), ('fans', '粉丝 +'), ('exp', '经验 +'), ('gold', '金币 +'), ('gems', '宝石 +')]:
                value = result.payload.get(key)
                if type(value) is int and value > 0:
                    details.append(f'{label}{value:,}')
        if details:
            message += '，' + ' · '.join(details)
        if wake:
            message += '，下次 ' + wake.strftime('%H:%M' if wake.date() == end.date() else '%m-%d %H:%M')
        self._log(plugin.id, message)

    def _dumps(self):
        try:
            root = runtime_paths(self.store.runtime_root).tmp / 'dumps'
            return {p: p.stat().st_mtime_ns for p in root.glob('*') if p.is_dir()}
        except OSError:
            logging.warning('现场截图目录不可读', exc_info=True)
            return None

    def _failure_dump(self, before, ctx, key):
        if before is not None and (after := self._dumps()):
            changed = [p for p in after if before.get(p) != after[p]]
            if changed:
                return max(changed, key=after.__getitem__)
        if ctx is None or not hasattr(ctx, 'engine') or not hasattr(ctx.engine, 'frame_buffer'):
            return None
        buffer = ctx.engine.frame_buffer
        if isinstance(buffer, FrameRingBuffer) and buffer.latest():
            try:
                paths = buffer.dump_to_dir(key, runtime_root=self.store.runtime_root)
                if paths:
                    return paths[-1].parent
            except (OSError, ValueError):
                logging.warning('现场截图保存失败：%s', key, exc_info=True)
        return None

    def _settle(self, cfg, plugin, result, end, wake, before, ctx):
        key = plugin.id
        if result.status == TaskStatus.MAINTENANCE:
            self._advance_maintenance(cfg, end, result.reason)
        elif result.status == TaskStatus.APP_UPDATE_REQUIRED:
            self._halt_for_app_update(cfg, key, result.reason)
        elif result.status == TaskStatus.BLOCKED_REDLINE:
            self._halt_redline(cfg, key, result.reason)
        elif result.status in RETRYABLE:
            count = cfg.task_states[key].consecutive_failures
            self._save_result(cfg, plugin, result.payload)
            self._log(key, f'{plugin.label} 异常，已退避排后让位给健康任务（第 {count}/{HARD_RECOVERY_MAX_PER_TASK} 次）'
                      f'：{result.reason}，下次 {wake:%H:%M}', level='WARNING')
        elif result.status == TaskStatus.NEEDS_REVIEW:
            message = f'{plugin.label} 已暂停：{result.reason}'
            if path := self._failure_dump(before, ctx, key):
                message += f'（现场截图：{path}）'
            self._log(key, message, level='ERROR')
            alert = self._save_result(cfg, plugin, result.payload, error=message)
            if cfg.task_states[key].consecutive_failures >= HARD_RECOVERY_MAX_PER_TASK:
                self._emit('alert', alert)
        else:
            self._save_result(cfg, plugin, result.payload)
            self._summary(plugin, result, end, wake)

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
            try:
                cold = self._game_closed_idle
                self._game_closed_idle, self._has_touched_game = False, True
                before = self._dumps()
                self._emit('started', {'task_id': key, 'run_id': run_id})
                self._log(key, f'开始执行：{plugin.label}')
                ctx = self.context_factory(key, cfg.tasks[key], state)
                ctx = self._bind_context(ctx, cancel, allow_unverified=allow is True)
                if cold and not cancel.is_set() and hasattr(ctx.engine, 'start_app'):
                    ctx.engine.start_app()
                result = self._prepare(plugin, ctx, cfg, now, cancel)
                if result is None:
                    if manual:
                        self._clear_task_errors(cfg, key)
                        state = cfg.task_states[key].for_day(start)
                    result = self._execute(plugin, ctx, cfg, now, cancel, manual)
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
                self._emit('finished', dict(task_id=key, run_id=run_id, status=deferred.status,
                                            reason=deferred.reason, next_run=deferred.next_run.isoformat()))
                return deferred
            if result.status == TaskStatus.SUCCESS or (result.status == TaskStatus.WAITING and not state.consecutive_failures):
                self._needs_home_reset = False
            elif result.status in (TaskStatus.FAILED, TaskStatus.NEEDS_REVIEW, TaskStatus.RECOVERABLE):
                self._needs_home_reset = True
            end = now or now_local()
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
        self._emit('finished', dict(task_id=key, run_id=run_id, status=result.status, reason=result.reason,
                                    next_run=wake), cfg.notify_enabled and result.status in (TaskStatus.SUCCESS, TaskStatus.WAITING))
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
