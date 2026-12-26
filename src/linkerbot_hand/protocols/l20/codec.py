"""L20 per-finger classic CAN object layouts."""

from ...api._readings import L20FaultStatus
from ...capabilities.types import CommandSemantic, TelemetrySemantic
from .._native import baseline, classic
from ..common.classic_layout import sdk_layouts


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[L20FaultStatus, ...]:
    """Decode each effective joint using the L20 fault table."""
    return tuple(L20FaultStatus(value) for value in raw)


ANGLE_LAYOUT, SPEED_LAYOUT, CURRENT_LAYOUT, FAULT_LAYOUT, TEMPERATURE_LAYOUT = (
    sdk_layouts(classic.l20_vectors)
)

COMMAND_LAYOUTS = {
    CommandSemantic.ANGLES: ANGLE_LAYOUT,
    CommandSemantic.SPEEDS: SPEED_LAYOUT,
    CommandSemantic.CURRENT_LIMITS: CURRENT_LAYOUT,
}
TELEMETRY_LAYOUTS = {
    TelemetrySemantic.ANGLES: ANGLE_LAYOUT,
    TelemetrySemantic.MEASURED_SPEEDS: SPEED_LAYOUT,
    TelemetrySemantic.CURRENTS: CURRENT_LAYOUT,
    TelemetrySemantic.TEMPERATURES: TEMPERATURE_LAYOUT,
    TelemetrySemantic.FAULTS: FAULT_LAYOUT,
}
BASELINE_SEMANTICS = baseline("L20")
# Empty on purpose. Speed and current queries return live measurements, even
# though writes to these objects carry settings. Listing either here would
# label an actual measurement as DEVICE_CONFIG_RESPONSE.
CONFIG_TELEMETRY: tuple[TelemetrySemantic, ...] = ()
CLEAR_FAULT_PAYLOADS = tuple(
    bytes((opcode, 1, 1, 1, 1, 1, 1)) for opcode in FAULT_LAYOUT.opcodes
)

__all__ = [
    "BASELINE_SEMANTICS",
    "CLEAR_FAULT_PAYLOADS",
    "COMMAND_LAYOUTS",
    "CONFIG_TELEMETRY",
    "TELEMETRY_LAYOUTS",
]
