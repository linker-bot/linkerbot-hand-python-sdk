"""L30 CAN FD identifiers, transaction bytes and response lengths."""

from __future__ import annotations

from linkerbot_transport import CANRouteKey
from linkerbot_transport.canfd import CANFDMessage

from ...api.errors import DeviceFaultError, ProtocolError
from .._native import fd

(
    RESPONSE_BIT,
    _WRITE_BIT,
    POSITION,
    TORQUE,
    SPEED,
    ENABLE,
    TEMPERATURE,
    FAULT,
    CURRENT,
    FINGERS,
    PRODUCT_CODE,
    VERSION,
    DEVICE_ADDRESS,
) = fd.z_commands

_STATUS = {
    0x01: "hand side not configured",
    0x02: "motor disabled",
    0x03: "zero point not calibrated",
    0xF0: "motor read failed",
}


def _request_id(node_id: int, command: int, write: bool) -> int:
    if type(node_id) is not int or not 1 <= node_id <= 31:
        raise ProtocolError("L30 node_id must be within 1..31")
    if type(command) is not int or not 0 <= command <= 0xFF or type(write) is not bool:
        raise ProtocolError("L30 requires a byte command and boolean write flag")
    # Priority and subcommand are zero for every supported object.
    return fd.z_id(node_id, command, write)


def response_route(node_id: int, command: int, *, write: bool = False) -> CANRouteKey:
    """Replies keep the device ID, command and R/W bit and set bit 26."""
    return CANRouteKey(
        arbitration_id=RESPONSE_BIT | _request_id(node_id, command, write),
        is_extended_id=True,
    )


def build_request(
    node_id: int,
    command: int,
    *,
    counter: int = 0,
    write: bool = False,
    payload: bytes = b"",
) -> CANFDMessage:
    """Encode one single-frame request. The transport pads the chosen DLC."""
    if type(counter) is not int or not 0 <= counter <= 15:
        raise ProtocolError("L30 frame counter must be within 0..15")
    if not isinstance(payload, bytes) or len(payload) > 62 or bool(payload) != write:
        raise ProtocolError("invalid L30 request payload")
    return CANFDMessage(
        arbitration_id=_request_id(node_id, command, write),
        data=fd.l30_request(payload, counter),
        is_extended_id=True,
    )


def response_data(
    message: object,
    request: CANFDMessage,
    *,
    fragmented: bool = False,
) -> tuple[int, bytes] | None:
    """Keep the full transaction control byte alongside the unpadded payload."""
    if (
        not isinstance(message, CANFDMessage)
        or not message.is_extended_id
        or message.arbitration_id != (request.arbitration_id | RESPONSE_BIT)
    ):
        return None
    data = message.data
    try:
        decoded = fd.z_response(
            data, request.arbitration_id, request.data[1], fragmented
        )
    except ValueError as exc:
        detail = str(exc).replace("L30-Z", "L30")
        if detail == "invalid L30 transaction control":
            raise ProtocolError(f"{detail} 0x{data[1]:02X}") from exc
        raise ProtocolError(detail) from exc
    if decoded is None:
        return None
    control, status, payload = decoded
    _check_status(status)
    return control, payload


def _check_status(status: int) -> None:
    if status:
        reason = _STATUS.get(status, "unknown device status")
        raise DeviceFaultError(f"L30 status 0x{status:02X}: {reason}")
