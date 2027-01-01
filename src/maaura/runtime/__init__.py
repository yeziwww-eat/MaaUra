"""运行态内核：常驻引擎、资源账本、加载/断连恢复、TaskContext。"""

from maaura.runtime.apk_updater import (
    ApkUpdateError,
    ApkUpdateResult,
    capture_official_apk_url,
    download_official_apk,
    extract_official_apk_url,
    install_official_apk,
    perform_official_apk_update,
    read_package_version_code,
    stop_foreground_browser,
    validate_official_apk_url,
    verify_apk_archive,
)
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import LedgerSnapshot, ResourceLedger
from maaura.runtime.power import AwakeGuard, launch_game_app, restart_game_app
from maaura.runtime.recovery import (
    HardRecoveryResult,
    RecoveryOutcome,
    TaskCancelledError,
    perform_hard_recovery,
    run_with_reconnect_retry,
)
from maaura.runtime.runs_store import RunRecord, RunsStore
from maaura.runtime.server_probe import (
    ProbeState,
    ServerProbeResult,
    ServerStatusProbe,
    safe_probe_server,
)
from maaura.runtime.stats_store import StatsStore, gem_celebration_tier
from maaura.runtime.updater import (
    UpdateApplyResult,
    UpdateCheckResult,
    UpdateError,
    UpdateIntegrityError,
    UpdateSecurityError,
    apply_update_zip,
    check_for_update,
    is_newer_version,
    parse_version,
    verify_sha256,
)

__all__ = (
    'ApkUpdateError', 'ApkUpdateResult', 'capture_official_apk_url', 'download_official_apk', 'extract_official_apk_url',
    'install_official_apk', 'perform_official_apk_update', 'read_package_version_code', 'stop_foreground_browser',
    'validate_official_apk_url', 'verify_apk_archive',
    'UpdateApplyResult', 'UpdateCheckResult', 'UpdateError', 'UpdateIntegrityError', 'UpdateSecurityError',
    'apply_update_zip', 'check_for_update', 'is_newer_version', 'parse_version', 'verify_sha256',
    'ProbeState', 'ServerProbeResult', 'ServerStatusProbe', 'safe_probe_server', 'RecoveryOutcome',
    'StatsStore', 'gem_celebration_tier',
    'HardRecoveryResult', 'perform_hard_recovery',
    'ResourceLedger', 'LedgerSnapshot', 'RunRecord', 'RunsStore',
    'AwakeGuard', 'launch_game_app', 'restart_game_app', 'TaskCancelledError', 'run_with_reconnect_retry', 'TaskContext',
)
