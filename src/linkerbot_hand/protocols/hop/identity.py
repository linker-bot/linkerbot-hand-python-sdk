"""Shared HOP identity with model-specific layout and product validation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from ...api._device_info import DeviceInfo, VersionField
from ...api._readings import SampleMeta
from ...api.enums import HandSide
from ...api.errors import (
    IdentityMismatchError,
    ProtocolError,
    UnsupportedFirmwareError,
)
from ...capabilities.types import DeviceCapabilities
from .._native import fd
from ..base import IdentityResult, ProtocolTransaction, ResponseProgress
from .framing import HOPAddressing, build_read_message
from .objects import MI_PRODUCT_INFO
from .response import HOPRangeAssembler


def identity_transaction(
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
    *,
    on_identity: Callable[[IdentityResult], None] | None = None,
) -> ProtocolTransaction:
    """Read identity without imposing a firmware-version connection gate."""

    return _field_transaction(
        fd.HOPIdentity(capabilities.model), capabilities, addressing, on_identity
    )


def _field_transaction(reader, capabilities, addressing, on_identity):
    name, start, length, final = reader.stage()
    assembler = HOPRangeAssembler(
        MI_PRODUCT_INFO,
        sub_index=start,
        length=length,
        rts=False,
        response_id=addressing.response_id,
    )

    def consume(message: object) -> ResponseProgress:
        matched, complete = assembler.consume(message)
        if complete is None:
            return ResponseProgress(matched=matched)
        try:
            fields = reader.offer(complete)
        except fd.IdentityMismatch as error:
            raise IdentityMismatchError(str(error)) from error
        except fd.HOPUnsupported as error:
            raise UnsupportedFirmwareError(str(error)) from error
        except ValueError as error:
            raise ProtocolError(str(error)) from error
        result = None
        if fields is not None:
            # A short O6 model field can identify an O6B only after reading the UID.
            result = _identity_result(
                capabilities,
                *fields,
                product_code=getattr(reader, "product_code", None),
            )
            if on_identity is not None:
                on_identity(result)
        return ResponseProgress(matched=True, complete=True, result=result)

    def following():
        return _field_transaction(reader, capabilities, addressing, on_identity)

    transaction = ProtocolTransaction(
        key=("identity", capabilities.model, name),
        correlation_key=("hop", addressing.response_id),
        request_messages=(
            build_read_message(
                MI_PRODUCT_INFO,
                sub_index=start,
                length=length,
                request_id=addressing.request_id,
                brs=addressing.brs,
                can_fd=addressing.can_fd,
            ),
        ),
        response_timeout_s=0.1,
        estimated_duration_s=0.003,
        response_consumer=consume,
        late_response_consumer=assembler.discard,
        late_response_guard_s=0.01,
        next_transaction_factory=None if final else following,
    )
    return assembler.serialize(transaction, addressing)


def _identity_result(
    declared, raw, text, side, wire, *, product_code=None
) -> IdentityResult:
    if product_code is None:
        product_code = text["product_model"]
    # The native runtime uses "" for absent values; the transaction binding
    # uses None. C++ validates required fields and preserves the wire bytes.
    device_uid = text["device_uid"] or None
    protocol_name = text["protocol_name"]
    protocol_version = text["protocol_version"]
    build_time = text["build_time"] or None
    supported_interfaces = text["supported_interfaces"] or None
    power_supply_range = text["power_supply_range"] or None
    microcontroller_uid = text["microcontroller_uid"] or None
    interface, adapter, control, bootloader, mechanical = (
        _version_or_none(raw[name], text[name])
        for name in (
            "interface_board_version",
            "adapter_board_version",
            "control_board_version",
            "bootloader_version",
            "mechanical_version",
        )
    )
    firmware = _version(raw["application_version"], text["application_version"])
    reported_side = HandSide(side) if side else None
    resolved_side = reported_side or declared.side

    verified_identity = replace(
        declared.identity,
        side=resolved_side,
        verified=True,
        firmware=firmware.text,
        hardware_revision=None if interface is None else interface.text,
        mechanical_revision=None if mechanical is None else mechanical.text,
        sensor_variant=None,
        serial_number=device_uid,
        product_code=product_code,
        protocol_name=protocol_name,
        protocol_version=protocol_version,
        power_supply_range=power_supply_range,
        microcontroller_uid=microcontroller_uid,
        adapter_board_version=None if adapter is None else adapter.text,
        control_board_version=None if control is None else control.text,
        bootloader_version=None if bootloader is None else bootloader.text,
        build_time=build_time,
        supported_interfaces=supported_interfaces,
        reported_side=reported_side,
    )
    operations = declared.operations
    if declared.model == "O30" and protocol_version != "0.0.4":
        # Older HOP revisions assign 0x0C to a different register. Leave
        # discovery and ordinary operations available, but never write it.
        operations = replace(
            operations,
            clear_faults=False,
            force_set_angles=False,
            acknowledged_operations=tuple(
                op
                for op in operations.acknowledged_operations
                if op not in ("clear_faults", "force_set_angles")
            ),
        )
    verified = replace(declared, identity=verified_identity, operations=operations)
    info = DeviceInfo(
        model=verified.model,
        serial_number=device_uid,
        pcb_version=interface,
        firmware_version=firmware,
        mechanical_version=mechanical,
        product_code=product_code,
        sensor_variant=None,
        side=resolved_side,
        raw_identity=wire,
        meta=SampleMeta.unavailable(),
        adapter_board_version=adapter,
        control_board_version=control,
        bootloader_version=bootloader,
        build_time=build_time,
        supported_interfaces=supported_interfaces,
        reported_side=reported_side,
        protocol_name=protocol_name,
        protocol_version=protocol_version,
        power_supply_range=power_supply_range,
        microcontroller_uid=microcontroller_uid,
    )
    fingerprint = (
        product_code,
        device_uid,
        protocol_name,
        protocol_version,
        None if interface is None else interface.text,
        None if adapter is None else adapter.text,
        None if control is None else control.text,
        None if bootloader is None else bootloader.text,
        firmware.text,
        None if mechanical is None else mechanical.text,
        None if reported_side is None else reported_side.value,
    )
    return IdentityResult(
        capabilities=verified,
        device_info=info,
        fingerprint=fingerprint,
    )


def _version(raw: bytes, text: str) -> VersionField:
    semantic = text.removeprefix("V").removeprefix("v")
    semantic = semantic.removeprefix("M").removeprefix("m")
    parts = semantic.split(".")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        major, minor, patch = (int(part) for part in parts)
        return VersionField(
            raw=raw,
            text=text,
            major=major,
            minor=minor,
            patch=patch,
        )
    return VersionField(raw=raw, text=text)


def _version_or_none(raw: bytes, text: str | None) -> VersionField | None:
    return _version(raw, text) if text else None


__all__ = ["identity_transaction"]
