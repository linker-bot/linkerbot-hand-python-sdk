"""The hand SDK uses the same native runtime as the transport and arm SDKs."""

from linkerbot_transport import _native

from ..capabilities.values import TelemetrySemantic

fd = _native.hand_fd
classic = _native.hand_classic
modbus = _native.hand_modbus
schedule = _native.hand_schedule


def baseline(
    model: str, *, hop: bool = False, thresholds: bool = True
) -> tuple[TelemetrySemantic, ...]:
    return tuple(map(TelemetrySemantic, schedule.baseline(model, hop, thresholds)))
