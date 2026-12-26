"""Pure model protocol-profile selection for the Hand SDK runtime."""

from __future__ import annotations

from importlib import import_module

from linkerbot_transport import _native

from ..api.enums import HandSide, ProtocolKind, TransportKind
from ..api.errors import UnsupportedOperationError, ValidationError
from ..capabilities.types import DeviceCapabilities
from .base import ProtocolBackend


def create_protocol_backend(
    capabilities: DeviceCapabilities,
    *,
    l30_node_id: int | None = None,
    o30_request_id: int | None = None,
    hop_request_id: int | None = None,
    hop_brs: bool = False,
    o30_tactile_batch_reads: bool = True,
    modbus_slave_id: int = 1,
    modbus_matrix_size: tuple[int, int] | None = None,
    modbus_timeout_s: float = 0.2,
    identity_timeout_s: float = 0.2,
) -> ProtocolBackend:
    """Create the stateless backend declared by one capability profile.

    Args:
        capabilities: Declared capabilities selected from the public model and side.

    Returns:
        A stateless protocol transaction factory for the configured endpoint.

    Raises:
        ValidationError: If the profile cannot describe a classic CAN endpoint.
        UnsupportedOperationError: If the model protocol has not been migrated.
    """

    if not isinstance(capabilities, DeviceCapabilities):
        raise ValidationError("capabilities must be DeviceCapabilities")
    profile = _native.hand_profiles.get(capabilities.model)
    families = profile["families"] if profile else {}
    family = families.get(capabilities.protocol.value)
    if "l30_z" not in families and (
        l30_node_id is not None or capabilities.protocol is ProtocolKind.L30_Z
    ):
        raise ValidationError("L30 protocol settings require an L30 profile")
    if families.get("hop") == "a30":
        if family != "a30":
            raise ValidationError("A30 requires protocol='hop'")
        if hop_request_id is None:
            raise ValidationError("A30 requires an explicit hop_request_id")
        if o30_request_id is not None:
            raise ValidationError("o30_request_id is only valid for O30")
        if capabilities.transport.kind not in (TransportKind.CAN_FD, TransportKind.CAN):
            raise ValidationError("HOP requires a supported CAN or CAN FD profile")
        if capabilities.side not in {HandSide.LEFT, HandSide.RIGHT}:
            raise ValidationError("A30 protocol backend has an invalid side")
        from .a30 import A30ProtocolBackend

        return A30ProtocolBackend(
            capabilities.side,
            request_id=hop_request_id,
            brs=hop_brs,
            can_fd=capabilities.transport.kind is TransportKind.CAN_FD,
        )
    if capabilities.protocol is ProtocolKind.MODBUS_RTU:
        from ..capabilities.registry import validate_modbus_matrix_size

        if family != "modbus" or capabilities.transport.kind is not TransportKind.RS485:
            raise ValidationError("Modbus RTU requires a supported RS485 profile")
        if o30_request_id is not None or hop_request_id is not None or hop_brs:
            raise ValidationError("HOP endpoint settings cannot be used with Modbus")
        validate_modbus_matrix_size(capabilities.model, modbus_matrix_size)
        module = import_module(f".{capabilities.model.lower()}.modbus", __package__)
        backend = getattr(module, f"{capabilities.model}ModbusBackend")
        options = (
            {} if modbus_matrix_size is None else {"matrix_size": modbus_matrix_size}
        )
        return backend(
            slave_id=modbus_slave_id,
            response_timeout_s=modbus_timeout_s,
            identity_timeout_s=identity_timeout_s,
            **options,
        )
    if profile is None:
        raise UnsupportedOperationError(
            f"{capabilities.model} protocol profile is not available",
            operation="open",
            model=capabilities.model,
        )
    if family == "hop_six":
        from .hop.six_axis import HOPSixAxisBackend

        if o30_request_id is not None:
            raise ValidationError("o30_request_id is only valid for O30")
        if capabilities.transport.kind not in (TransportKind.CAN_FD, TransportKind.CAN):
            raise ValidationError("HOP requires a supported CAN or CAN FD profile")
        return HOPSixAxisBackend(
            capabilities.model,
            capabilities.side,
            request_id=hop_request_id,
            brs=hop_brs,
            can_fd=capabilities.transport.kind is TransportKind.CAN_FD,
        )
    expected_transport = TransportKind(profile["transport"])
    classic_o30 = (
        families.get("hop") == "o30"
        and capabilities.transport.kind is TransportKind.CAN
    )
    if capabilities.transport.kind is not expected_transport and not classic_o30:
        raise ValidationError(
            f"{capabilities.model} protocol backend requires "
            f"{expected_transport.value} capabilities"
        )
    valid_sides = (
        {HandSide.NOT_APPLICABLE}
        if not profile["sided"]
        else {HandSide.LEFT, HandSide.RIGHT}
    )
    if capabilities.side not in valid_sides:
        raise ValidationError(
            f"{capabilities.model} protocol backend has an invalid side"
        )
    if hop_request_id is not None or hop_brs:
        if families.get("hop") != "o30":
            raise ValidationError("HOP configuration requires a HOP backend")
        if o30_request_id is not None and hop_request_id not in (None, o30_request_id):
            raise ValidationError("conflicting HOP request IDs")
    if families.get("hop") == "o30":
        from .o30 import O30ProtocolBackend

        return O30ProtocolBackend(
            capabilities.side,
            request_id=hop_request_id if hop_request_id is not None else o30_request_id,
            brs=hop_brs,
            can_fd=not classic_o30,
            tactile_batch_reads=o30_tactile_batch_reads,
        )
    if o30_request_id is not None:
        raise ValidationError("o30_request_id is only valid for O30")
    if "l30_z" in families:
        node_id = 1 if l30_node_id is None else l30_node_id
        if family == "l30_z":
            from .l30_z import L30ZProtocolBackend

            return L30ZProtocolBackend(capabilities.side, node_id=node_id)
        if capabilities.protocol is not ProtocolKind.LEGACY:
            raise ValidationError("unsupported L30 protocol")
        from .l30 import L30ProtocolBackend

        return L30ProtocolBackend(capabilities.side, node_id=node_id)
    module = import_module(f".{capabilities.model.lower()}", __package__)
    backend = getattr(module, f"{capabilities.model}ProtocolBackend")
    return backend(capabilities.side)


__all__ = ["create_protocol_backend"]
