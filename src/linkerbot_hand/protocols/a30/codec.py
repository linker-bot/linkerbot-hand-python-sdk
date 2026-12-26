"""A30 preview physical slots and model-specific fault interpretation."""

from linkerbot_transport import _native

from ...api._readings import JointFaultStatus
from ...api.errors import ProtocolError
from .._native import fd

# Physical SI order from the workbook, not O30's compact V25 layout.
INSTALLED_JOINT_NAMES, PHYSICAL_JOINT_NAMES = map(tuple, fd.a30_joint_names())
JOINT_NAMES = PHYSICAL_JOINT_NAMES
COMMANDS, READS, MAPPING, WIRE_SLOT_COUNT = fd.a30_layout()
_INSTALLED_SLOTS = fd.a30_slots(INSTALLED_JOINT_NAMES)


class A30FaultStatus(JointFaultStatus):
    """A30 defines bit 5 as actuator reconnection; bit 4 remains reserved."""

    __slots__ = ()
    label = "A30"
    reserved_mask, bits, _codes = _native.hand_faults["A30"]


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[A30FaultStatus, ...]:
    if any(type(value) is not int or not 0 <= value <= 255 for value in raw):
        raise ProtocolError("A30 faults require unsigned bytes")
    return tuple(A30FaultStatus(value) for value in raw)


def wire_slots(names: tuple[str, ...]) -> tuple[int, ...]:
    """Resolve installed joint names without borrowing another model's mapping."""
    try:
        if names == INSTALLED_JOINT_NAMES:
            return _INSTALLED_SLOTS
        return tuple(JOINT_NAMES.index(name) for name in names)
    except ValueError as error:
        raise ProtocolError("A30 profile contains an unknown joint") from error
