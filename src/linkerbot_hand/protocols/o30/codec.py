"""O30 object indices, the V25 layout, and installed-joint mappings."""

from __future__ import annotations

from ...api._readings import JointFaultStatus, RawNumber
from ...api.errors import ProtocolError
from .._native import fd

JOINT_SLOT_INDICES = fd.v25_slots
PUBLIC_JOINT_COUNT = len(JOINT_SLOT_INDICES)
WIRE_SLOT_COUNT = fd.v25_size
COMMANDS, READS = fd.v25_profile()

(
    MI_POSITION,
    MI_SPEED,
    MI_ACCELERATION,
    MI_CURRENT,
    MI_VOLTAGE,
    MI_TEMPERATURE,
    MI_MOTION_TIME,
    MI_STALL_TIME,
    MI_STALL_THRESHOLD,
    MI_STALL_HOLD_CURRENT,
    MI_FAULT,
    MI_VALID_JOINT,
    MI_SENSOR_INFO,
    MI_SENSOR_DATA_1,
    MI_SENSOR_DATA_2,
    MI_SENSOR_DATA_3,
    MI_PRODUCT_INFO,
) = fd.hop_indices

FAULT_HAND_LAYER_STALL = JointFaultStatus.bits["hand_layer_stall"][0]
FAULT_ACTUATOR_LAYER_STALL = JointFaultStatus.bits["actuator_layer_stall"][0]
FAULT_OVER_CURRENT = JointFaultStatus.bits["over_current"][0]
FAULT_OVER_TEMPERATURE = JointFaultStatus.bits["over_temperature"][0]
FAULT_RESERVED = JointFaultStatus.reserved_mask
FAULT_ACTUATOR_ABNORMAL = JointFaultStatus.bits["actuator_abnormal"][0]
FAULT_ACTUATOR_OFFLINE = JointFaultStatus.bits["actuator_offline"][0]


def encode_v25(values: tuple[RawNumber, ...]) -> bytes:
    """Place twenty public values into one 25-byte object with zero gaps."""

    if len(values) != PUBLIC_JOINT_COUNT or any(
        type(value) is not int for value in values
    ):
        raise ProtocolError(
            f"O30 vector must contain {PUBLIC_JOINT_COUNT} integer values"
        )
    normalized = tuple(int(value) for value in values)
    if any(value < 0 or value > 0xFF for value in normalized):
        raise ProtocolError("O30 vector values must be within 0..255")
    return fd.encode_v25(normalized)


def decode_v25(data: bytes) -> tuple[int, ...]:
    """Project one exact V25 object onto the twenty installed joints."""

    if not isinstance(data, bytes) or len(data) != WIRE_SLOT_COUNT:
        raise ProtocolError(f"O30 V25 response must contain {WIRE_SLOT_COUNT} bytes")
    return fd.decode_v25(data)


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[JointFaultStatus, ...]:
    """Decode documented O30 fault bits while preserving each raw byte."""

    if len(raw) != PUBLIC_JOINT_COUNT or any(
        type(value) is not int or not 0 <= value <= 0xFF for value in raw
    ):
        raise ProtocolError(
            f"O30 faults must contain {PUBLIC_JOINT_COUNT} unsigned bytes"
        )
    from ..hop.objects import decode_fault_statuses as decode_hop_faults

    return decode_hop_faults(raw)


__all__ = [
    "JOINT_SLOT_INDICES",
    "MI_ACCELERATION",
    "MI_CURRENT",
    "MI_FAULT",
    "MI_MOTION_TIME",
    "MI_POSITION",
    "MI_PRODUCT_INFO",
    "MI_SENSOR_DATA_1",
    "MI_SENSOR_DATA_2",
    "MI_SENSOR_DATA_3",
    "MI_SENSOR_INFO",
    "MI_SPEED",
    "MI_STALL_HOLD_CURRENT",
    "MI_STALL_THRESHOLD",
    "MI_STALL_TIME",
    "MI_TEMPERATURE",
    "MI_VALID_JOINT",
    "MI_VOLTAGE",
    "PUBLIC_JOINT_COUNT",
    "WIRE_SLOT_COUNT",
    "decode_fault_statuses",
    "decode_v25",
    "encode_v25",
]
