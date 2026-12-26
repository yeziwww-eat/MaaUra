import logging
from dataclasses import replace
from threading import Event, Lock, Thread, current_thread
from uuid import uuid4
from maaura.core.clock import now_local
from maaura.core.device_lease import DeviceLease
from maaura.runtime.context import TaskContext
from maaura.scheduler.policy import compute_next_state, pick_next_due_task, refusal
from maaura.scheduler.store import SchedulerStore
from maaura.tasks._base import TaskResult, TaskStatus
from maaura.vision.redline import RedlineViolationError


class SchedulerRunner:
    def __init__(self, store: SchedulerStore, context_factory, ledger, runs_store, *, on_event=None,
                 notifier=None):
        self.store, self.context_factory = store, context_factory
        self.ledger, self.runs_store = ledger, runs_store
        self.on_event, self.notifier = on_event, notifier
        self._serial, self._control, self._stop = Lock(), Lock(), Event()
        self._thread, self._delay = None, 1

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

    def tick_once(self, now=None):
        with self._serial:
            cfg, at = self.store.load(), now or now_local()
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

    def _run(self, key, cfg, now, allow):
        plugin = self.store.plugins[key]
        if reason := refusal(plugin, allow):
            raise PermissionError(reason)
        from maaura.runtime.runs_store import RunRecord
        start, run_id = now or now_local(), uuid4().hex
        state = cfg.task_states[key].for_day(start)
        with DeviceLease('scheduler', runtime_root=self.store.runtime_root, task_id=key):
            self._emit('started', {'task_id': key, 'run_id': run_id})
            try:
                ctx = self.context_factory(key, cfg.tasks[key], state)
                if isinstance(ctx, TaskContext):
                    ctx = replace(ctx, allow_unverified=allow is True)
                result = plugin.run(ctx)
            except RedlineViolationError as exc:
                result = TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))
            except Exception as exc:
                logging.exception('任务执行失败: %s', key)
                result = TaskResult(TaskStatus.FAILED, str(exc))
            end = now or now_local()
            updated = cfg.task_states[key] = compute_next_state(state, result, end)
            cfg.wake_at = None
            try:
                self.store.save(cfg)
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
        self._emit('finished', dict(task_id=key, run_id=run_id, status=result.status, reason=result.reason,
                                    next_run=wake), cfg.notify_enabled)
        return result

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception:
                logging.exception('调度异常')
                self._delay = 30
            self._stop.wait(timeout=self._delay)

    def start(self):
        with self._control:
            if not self._thread or not self._thread.is_alive():
                self._stop.clear()
                self._thread = Thread(target=self._loop, daemon=True)
                self._thread.start()

    def stop(self):
        with self._control:
            self._stop.set()
            thread = self._thread
        if thread and thread is not current_thread():
            thread.join(timeout=15)
