"""L20Lite multi-frame opcode layouts."""

from ...api._readings import L20LiteFaultStatus
from ...capabilities.types import CommandSemantic, TelemetrySemantic
from .._native import baseline, classic
from ..common.classic_layout import ClassicFrameLayout, ClassicObjectLayout, sdk_layouts


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[L20LiteFaultStatus, ...]:
    """Decode LHT10 bits without applying another model's fault layout."""
    return tuple(L20LiteFaultStatus(value) for value in raw)


(
    ANGLE_LAYOUT,
    SPEED_LAYOUT,
    CURRENT_LAYOUT,
    FAULT_LAYOUT,
    TEMPERATURE_LAYOUT,
    ACCELERATION_LAYOUT,
) = sdk_layouts(classic.lite_vectors)

# LHT10 fingertip quantities are five sensor values, not ten joint channels.
# Only the category queries are used; per-finger 0x28..0x32 are alternatives.
FORCE_SCALAR_LAYOUTS = {
    semantic: ClassicObjectLayout(
        channel_count=5,
        frames=(ClassicFrameLayout(opcode, (0, 1, 2, 3, 4)),),
    )
    for semantic, opcode in (
        (TelemetrySemantic.FORCE_FNS, classic.lite_force[0]),
        (TelemetrySemantic.FORCE_FTS, classic.lite_force[1]),
        (TelemetrySemantic.FORCE_FDS, classic.lite_force[2]),
        (TelemetrySemantic.FORCE_PX, classic.lite_force[3]),
    )
}

COMMAND_LAYOUTS = {
    CommandSemantic.ANGLES: ANGLE_LAYOUT,
    CommandSemantic.SPEEDS: SPEED_LAYOUT,
    CommandSemantic.CURRENT_LIMITS: CURRENT_LAYOUT,
}
STALL_COMMANDS = {
    CommandSemantic.STALL_THRESHOLDS: (
        classic.lite_stall[0],
        TelemetrySemantic.STALL_THRESHOLDS,
    ),
    CommandSemantic.STALL_DETECTION_TIMES: (
        classic.lite_stall[1],
        TelemetrySemantic.STALL_DETECTION_TIMES,
    ),
    CommandSemantic.STALL_HOLD_CURRENTS: (
        classic.lite_stall[2],
        TelemetrySemantic.STALL_HOLD_CURRENTS,
    ),
}
TELEMETRY_LAYOUTS = {
    **FORCE_SCALAR_LAYOUTS,
    TelemetrySemantic.ANGLES: ANGLE_LAYOUT,
    TelemetrySemantic.MEASURED_SPEEDS: SPEED_LAYOUT,
    TelemetrySemantic.CURRENTS: CURRENT_LAYOUT,
    TelemetrySemantic.TEMPERATURES: TEMPERATURE_LAYOUT,
    TelemetrySemantic.FAULTS: FAULT_LAYOUT,
}
BASELINE_SEMANTICS = baseline("L20Lite")
# Empty on purpose. The protocol states that a bare 0x05/0x06 or 0x02/0x03 query
# returns real-time speed and current; only a write is
# echoed back. Listing either here would label an actual measurement as
# DEVICE_CONFIG_RESPONSE, i.e. "the value you just wrote".
CONFIG_TELEMETRY: tuple[TelemetrySemantic, ...] = ()

__all__ = [
    "ACCELERATION_LAYOUT",
    "BASELINE_SEMANTICS",
    "COMMAND_LAYOUTS",
    "CONFIG_TELEMETRY",
    "FORCE_SCALAR_LAYOUTS",
    "TELEMETRY_LAYOUTS",
]
