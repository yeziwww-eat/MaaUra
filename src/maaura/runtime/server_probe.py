import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable


class ProbeState(StrEnum):
    MAINTENANCE = 'maintenance'
    ONLINE = 'online'
    UNKNOWN = 'unknown'


@dataclass(frozen=True, slots=True)
class ServerProbeResult:
    state: ProbeState
    reason: str = ''
    source: str = ''


@runtime_checkable
class ServerStatusProbe(Protocol):
    def probe(self) -> ServerProbeResult: ...


def safe_probe_server(probe: ServerStatusProbe | None) -> ServerProbeResult:
    if probe is None:
        return ServerProbeResult(ProbeState.UNKNOWN)
    try:
        result = probe.probe()
        if (not isinstance(result, ServerProbeResult) or not isinstance(result.state, ProbeState)
                or not isinstance(result.reason, str) or not isinstance(result.source, str)):
            raise TypeError(f'probe={result!r}，期望有效的 ServerProbeResult')
        return result
    except Exception:
        logging.exception('外部状态探针不可用，回落游戏内确认')
        return ServerProbeResult(ProbeState.UNKNOWN)
