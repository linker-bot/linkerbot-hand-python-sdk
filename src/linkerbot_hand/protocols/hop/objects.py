"""Standard HOP object indices shared by supported model layouts."""

from ...api._readings import JointFaultStatus
from ...api.errors import ProtocolError
from .._native import fd

(
    MI_SENSOR_INFO,
    MI_SENSOR_DATA_1,
    MI_SENSOR_DATA_2,
    MI_SENSOR_DATA_3,
    MI_PRODUCT_INFO,
) = fd.hop_indices[-5:]


def decode_fault_statuses(raw: tuple[int, ...]) -> tuple[JointFaultStatus, ...]:
    """Decode shared HOP fault bits, keeping the original byte and reserved bits."""
    if any(type(value) is not int or not 0 <= value <= 255 for value in raw):
        raise ProtocolError("HOP faults require unsigned bytes")
    return tuple(JointFaultStatus(value) for value in raw)
