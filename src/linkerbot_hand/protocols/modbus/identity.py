"""Adapt one SDK identity decode to the public immutable Hand records."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import replace
from struct import iter_unpack
from typing import Literal

from ...api._device_info import DeviceInfo, VersionField
from ...api._readings import SampleMeta
from ...api.enums import HandSide
from ...api.errors import IdentityMismatchError, ProtocolError
from ...capabilities.registry import get_declared_capabilities
from ...capabilities.types import DeviceCapabilities
from .._native import modbus
from ..base import IdentityResult


def identity_from_registers(
    model: str,
    registers: tuple[int, ...],
    endpoint_id: Hashable,
    capabilities: DeviceCapabilities | None = None,
) -> IdentityResult | None:
    """Discovery requires model evidence; explicit open may retain opaque UIDs."""
    configured = capabilities.side.value if capabilities is not None else None
    try:
        decoded = modbus.identity(model, registers, configured)
    except modbus.IdentityMismatch as error:
        raise IdentityMismatchError(str(error)) from error
    except ValueError as error:
        raise ProtocolError(str(error)) from error
    if decoded is None:
        return None
    return project_identity(model, decoded, endpoint_id, capabilities)


def identity_from_bytes(
    model: str,
    raw: bytes,
    endpoint_id: Hashable,
    capabilities: DeviceCapabilities | None = None,
) -> IdentityResult | None:
    """Project a native device's register evidence using the same decoder."""
    if len(raw) % 2:
        raise ProtocolError("Modbus identity must contain complete registers")
    registers = tuple(word for (word,) in iter_unpack(">H", raw))
    return identity_from_registers(model, registers, endpoint_id, capabilities)


def project_identity(
    model: str,
    decoded: tuple[dict, tuple],
    endpoint_id: Hashable,
    capabilities: DeviceCapabilities | None = None,
) -> IdentityResult:
    """Adapt decoded native identity evidence for open and discovery."""
    fields, evidence = decoded
    if fields["reported_side"] is not None:
        fields["reported_side"] = HandSide(fields["reported_side"])
    if capabilities is None:
        capabilities = get_declared_capabilities(
            model, side=fields["reported_side"], protocol="modbus_rtu"
        )
    for key in (
        "hand_version",
        "pcb_version",
        "firmware_version",
        "mechanical_version",
    ):
        if fields.get(key) is not None:
            fields[key] = VersionField(*fields[key])
    info = DeviceInfo(
        model=model,
        side=capabilities.side,
        meta=SampleMeta.unavailable(),
        protocol_name="modbus_rtu",
        **fields,
    )
    supported = capabilities.identity.supported_fields
    if info.product_code is not None:
        supported = tuple(
            dict.fromkeys(
                (
                    *supported,
                    "serial_number",
                    "product_code",
                    "sensor_variant",
                    "reported_side",
                )
            )
        )
    identity = replace(
        capabilities.identity,
        verified=info.reported_side is not None,
        hardware_revision=info.pcb_version.text,
        firmware=info.firmware_version.text,
        mechanical_revision=info.mechanical_version.text
        if info.mechanical_version
        else None,
        serial_number=info.serial_number,
        product_code=info.product_code,
        sensor_variant=info.sensor_variant,
        reported_side=info.reported_side,
        supported_fields=supported,
    )
    return IdentityResult(
        replace(capabilities, identity=identity),
        info,
        ("modbus_rtu", endpoint_id, *evidence),
        configured_identity=not identity.verified,
    )


def register_bytes(
    registers: tuple[int, ...], *, word_byteorder: Literal["big", "little"] = "big"
) -> bytes:
    """Preserve register values; string byte order is profile-specific."""
    return modbus.register_bytes(registers, word_byteorder == "little")
