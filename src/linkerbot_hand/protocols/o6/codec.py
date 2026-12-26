"""O6 opcode and semantic mappings."""

from ...api._readings import O6FaultStatus
from ...capabilities.types import CommandSemantic, TelemetrySemantic
from .._native import baseline, classic


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[O6FaultStatus, ...]:
    """Decode each joint's O6 fault byte without discarding undefined bits."""

    return tuple(O6FaultStatus(value) for value in raw)


_writes, _reads, _configured = classic.six_profile("O6")
COMMAND_OPCODES = {CommandSemantic(key): code for key, code in _writes.items()}
TELEMETRY_OPCODES = {TelemetrySemantic(key): code for key, code in _reads.items()}
CONFIG_TELEMETRY = tuple(map(TelemetrySemantic, _configured))

BASELINE_SEMANTICS = baseline("O6")

__all__ = [
    "BASELINE_SEMANTICS",
    "COMMAND_OPCODES",
    "CONFIG_TELEMETRY",
    "TELEMETRY_OPCODES",
    "decode_fault_statuses",
]
