"""L6 opcode and semantic mappings."""

from ...api._readings import L6FaultStatus
from ...capabilities.types import CommandSemantic, TelemetrySemantic
from .._native import baseline, classic


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[L6FaultStatus, ...]:
    """Decode the L6-specific phase, overload and temperature bits."""

    return tuple(L6FaultStatus(value) for value in raw)


_writes, _reads, _configured = classic.six_profile("L6")
COMMAND_OPCODES = {CommandSemantic(key): code for key, code in _writes.items()}
TELEMETRY_OPCODES = {TelemetrySemantic(key): code for key, code in _reads.items()}
CONFIG_TELEMETRY = tuple(map(TelemetrySemantic, _configured))

BASELINE_SEMANTICS = baseline("L6")

CLEAR_FAULTS_PAYLOAD = classic.l6_clear_faults

__all__ = [
    "BASELINE_SEMANTICS",
    "CLEAR_FAULTS_PAYLOAD",
    "COMMAND_OPCODES",
    "CONFIG_TELEMETRY",
    "TELEMETRY_OPCODES",
    "decode_fault_statuses",
]
