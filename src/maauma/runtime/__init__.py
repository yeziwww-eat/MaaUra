"""运行态内核：常驻引擎、资源账本、加载/断连恢复、TaskContext。"""

from maauma.runtime.context import TaskContext
from maauma.runtime.ledger import LedgerSnapshot, ResourceLedger
from maauma.runtime.power import AwakeGuard, launch_game_app, restart_game_app
from maauma.runtime.recovery import TaskCancelledError, run_with_reconnect_retry
from maauma.runtime.runs_store import RunRecord, RunsStore

__all__ = (
    'ResourceLedger', 'LedgerSnapshot', 'RunRecord', 'RunsStore',
    'AwakeGuard', 'launch_game_app', 'restart_game_app', 'TaskCancelledError', 'run_with_reconnect_retry', 'TaskContext',
)
