"""Classic CAN frame, identity, and fixed-width response codecs."""

from __future__ import annotations

from dataclasses import dataclass

import can

from linkerbot_transport import CANRouteKey

from ...api._device_info import VersionField
from ...api.enums import HandSide
from ...api.errors import IdentityMismatchError, ProtocolError, ValidationError
from .._native import classic

_LEFT_CAN_ID = classic.left_can_id
_RIGHT_CAN_ID = classic.right_can_id


class ClassicIdentityConflictError(ProtocolError):
    """Two product-code fragments disagree at the same byte offset."""


def classic_route(side: HandSide) -> CANRouteKey:
    """Return the exact standard-frame route assigned to a hand side."""

    if side is HandSide.LEFT:
        arbitration_id = _LEFT_CAN_ID
    elif side is HandSide.RIGHT:
        arbitration_id = _RIGHT_CAN_ID
    else:
        raise ValidationError("classic six-axis hands require a left or right side")
    return CANRouteKey(arbitration_id=arbitration_id, is_extended_id=False)


def build_classic_message(route: CANRouteKey, data: bytes) -> can.Message:
    """Build one classic CAN request without performing transport I/O."""

    if not isinstance(route, CANRouteKey) or route.is_extended_id:
        raise ValidationError("route must identify a standard CAN frame")
    if not isinstance(data, bytes) or not 1 <= len(data) <= 8:
        raise ValidationError("classic CAN payload must contain 1..8 bytes")
    return can.Message(
        arbitration_id=route.arbitration_id,
        data=data,
        is_extended_id=False,
    )


def matching_data(message: object, route: CANRouteKey) -> bytes | None:
    """Return bytes for one exact classic route, or ``None`` when unmatched."""

    if not isinstance(message, can.Message):
        return None
    if (
        message.arbitration_id != route.arbitration_id
        or message.is_extended_id
        or message.is_error_frame
        or message.is_remote_frame
        or message.is_fd
    ):
        return None
    return bytes(message.data)


def vector_request(
    route: CANRouteKey, opcode: int, raw: tuple[int, ...] = ()
) -> can.Message:
    data = classic.frame(route.arbitration_id, opcode, raw)
    return build_classic_message(route, data)


def decode_u8_vector(
    message: object,
    *,
    route: CANRouteKey,
    opcode: int,
    count: int,
    strict: bool = True,
) -> tuple[int, ...] | None:
    """Decode an exact opcode plus unsigned-byte vector response.

    ``strict`` treats a length mismatch on this opcode as a device protocol
    violation, which is what an active response consumer wants. Unsolicited
    report decoding must pass ``strict=False``: an opcode collision with
    unrelated bus traffic is "unmatched", not a protocol error, and raising
    there would fail whichever transaction happens to be in flight.
    """

    data = matching_data(message, route)
    if data is not None and 0 <= count <= 7:
        try:
            raw = classic.vector(data, opcode, count, strict)
        except ValueError as error:
            raise ProtocolError(
                f"opcode 0x{opcode:02X} response must contain {count + 1} bytes"
            ) from error
        return None if raw is None else tuple(raw)
    if data is None or not data or data[0] != opcode:
        return None
    expected = count + 1
    if len(data) != expected:
        if not strict:
            return None
        raise ProtocolError(
            f"opcode 0x{opcode:02X} response must contain {expected} bytes"
        )
    return tuple(data[1:])


@dataclass(frozen=True, slots=True)
class FactoryIdentity:
    """Structured fields from one classic factory product code."""

    product_code: str
    product_model: str
    product_version: str
    serial_number: str
    side: HandSide
    sensor_variant: str | None
    sensor_revision: str | None
    factory_code: str | None


def parse_factory_identity(
    product_code: str,
    *,
    expected_model: str | tuple[str, ...],
    configured_side: HandSide,
) -> FactoryIdentity:
    """Parse and verify the common dash-separated classic product code."""

    if not isinstance(product_code, str):
        raise ProtocolError("factory product code must be text")
    expected = (expected_model,) if isinstance(expected_model, str) else expected_model
    if not expected or any(
        not isinstance(value, str) or not value for value in expected
    ):
        raise ValidationError("expected_model must contain factory model names")
    try:
        normalized, model, version, serial, variant, revision, code = (
            classic.factory_identity(
                product_code.strip().strip("\x00"),
                expected,
                getattr(configured_side, "value", ""),
            )
        )
    except classic.IdentityMismatch as error:
        raise IdentityMismatchError(str(error)) from error
    except classic.IdentityProtocol as error:
        raise ProtocolError(str(error)) from error
    return FactoryIdentity(
        normalized, model, version, serial, configured_side, variant, revision, code
    )


class ClassicIdentityCollector:
    """Collect one C0/C1/C2/C4 identity transaction without I/O ownership."""

    def __init__(
        self,
        route: CANRouteKey,
        *,
        l6_pcb_format: bool,
        allow_short_product_code: bool = False,
    ) -> None:
        self._route = route
        self._native = classic.IdentityCollector(
            l6_pcb_format, allow_short_product_code
        )

    def requests(self) -> tuple[bytes, ...]:
        return self._native.requests()

    def offer(self, message: object) -> bool:
        data = matching_data(message, self._route)
        if not data:
            return False
        try:
            return self._native.offer(data)
        except classic.SerialConflict as error:
            raise ClassicIdentityConflictError(str(error)) from error
        except ValueError as error:
            raise ProtocolError(str(error)) from error

    @property
    def complete(self) -> bool:
        return self._native.complete()

    @property
    def product_code_complete(self) -> bool:
        return self._native.product_complete()

    @property
    def product_code_bytes(self) -> bytes:
        try:
            return self._native.product()
        except ValueError as error:
            raise ProtocolError(str(error)) from error

    def product_code(self) -> str:
        """Decode the complete factory product code as strict ASCII."""

        try:
            value = self.product_code_bytes.decode("ascii")
        except UnicodeDecodeError as error:
            raise ProtocolError("factory product code is not ASCII") from error
        if not value:
            raise ProtocolError("factory product code is empty")
        return value

    def version(self, opcode: int) -> VersionField:
        """Return a collected version field by its C1/C2/C4 opcode."""

        try:
            raw = tuple(self._native.version(opcode))
        except (TypeError, ValueError) as error:
            raise ProtocolError(
                f"version response 0x{opcode:02X} is missing"
            ) from error
        return VersionField(
            raw=raw,
            text=".".join(str(value) for value in raw),
            major=raw[0],
            minor=raw[1],
            patch=raw[2],
        )


__all__ = [
    "ClassicIdentityCollector",
    "FactoryIdentity",
    "build_classic_message",
    "classic_route",
    "decode_u8_vector",
    "matching_data",
    "parse_factory_identity",
]
