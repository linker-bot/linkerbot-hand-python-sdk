"""ACK-gated O30 V25 command transactions."""

from __future__ import annotations

from dataclasses import dataclass

from ...api._readings import RawNumber
from ...api.errors import ProtocolError, UnsupportedOperationError
from ...capabilities.types import (
    CommandSemantic,
    DeviceCapabilities,
)
from ..base import ProtocolTransaction
from ..hop.response import byte_vector
from .codec import (
    COMMANDS,
    MI_FAULT,
    PUBLIC_JOINT_COUNT,
    WIRE_SLOT_COUNT,
    decode_v25,
    encode_v25,
)
from .framing import HOPAddressing


@dataclass(frozen=True, slots=True)
class _CommandObject:
    """One writable V25 object and the view requested in its response."""

    main_index: int
    # RTS selects returned actual state (0) or configured values (1); the
    # payload performs the write in either case. Only verified angle feedback
    # is published as current state; config acknowledgements are kept separate.
    rts: bool = False


_COMMAND_OBJECTS = {
    CommandSemantic(name): _CommandObject(*fields) for name, fields in COMMANDS.items()
}


def command_transaction(
    semantic: CommandSemantic,
    values: tuple[RawNumber, ...],
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
) -> ProtocolTransaction:
    """Build one FD write or five response-gated classic CAN range writes."""

    try:
        command = _COMMAND_OBJECTS[semantic]
    except KeyError as error:
        raise UnsupportedOperationError(
            f"O30 has no protocol command for {semantic.value}"
        ) from error
    raw = _validated_values(values, semantic, capabilities)
    return _write_v25(
        ("command", semantic), command, encode_v25(raw), capabilities, addressing
    )


def fault_operation_transaction(
    operation: str,
    values: tuple[RawNumber, ...],
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
) -> ProtocolTransaction:
    """Clear installed joints, optionally followed by one ordinary angle command."""

    if operation not in ("clear_faults", "force_set_angles") or not getattr(
        capabilities.operations, operation
    ):
        raise UnsupportedOperationError(f"O30 does not support {operation}")
    # On HOP 0.0.3 the same index controls valid joints, not faults.
    identity = capabilities.identity
    if not identity.verified or identity.protocol_version != "0.0.4":
        raise UnsupportedOperationError(f"O30 {operation} requires verified HOP 0.0.4")

    following = None
    if operation == "force_set_angles":
        # Validate and encode the entire target before allowing any clear to run.
        following = command_transaction(
            CommandSemantic.ANGLES, values, capabilities, addressing
        )
    elif values:
        raise ProtocolError("O30 clear_faults does not take values")
    return _write_v25(
        ("operation", operation),
        _CommandObject(MI_FAULT),
        encode_v25((1,) * PUBLIC_JOINT_COUNT),
        capabilities,
        addressing,
        following=following,
    )


def _write_v25(
    key: tuple[str, str],
    command: _CommandObject,
    payload: bytes,
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
    *,
    following: ProtocolTransaction | None = None,
) -> ProtocolTransaction:
    return byte_vector(
        key,
        addressing,
        capabilities,
        command.main_index,
        command.rts,
        WIRE_SLOT_COUNT,
        decode_v25,
        payload=payload,
        following=following,
    )


def _validated_values(
    values: tuple[RawNumber, ...],
    semantic: CommandSemantic,
    capabilities: DeviceCapabilities,
) -> tuple[RawNumber, ...]:
    command = capabilities.command(semantic)
    if command is None:
        raise UnsupportedOperationError(f"O30 does not support {semantic.value}")
    if len(values) != len(command.channels) or any(
        type(value) is not int for value in values
    ):
        raise ProtocolError(
            f"O30 {semantic.value} must contain {len(command.channels)} integers"
        )
    if any(
        not command.range_for(index).contains(value)
        for index, value in enumerate(values)
    ):
        raise ProtocolError(f"O30 {semantic.value} exceed declared ranges")
    return values


__all__ = ["command_transaction", "fault_operation_transaction"]
