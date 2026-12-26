"""Read-only L30 device address, version triplets and factory code."""

from __future__ import annotations

from dataclasses import replace

from ...api._device_info import DeviceInfo, VersionField
from ...api._readings import SampleMeta
from ...api.enums import HandSide
from ...api.errors import IdentityMismatchError, ProtocolError
from ...capabilities.types import DeviceCapabilities
from .._native import fd
from ..base import IdentityResult, ResponseProgress


def _version(raw: bytes) -> VersionField:
    major, minor, patch = raw
    return VersionField(
        raw=tuple(raw),
        text=f"V{major}.{minor}.{patch}",
        major=major,
        minor=minor,
        patch=patch,
    )


class IdentityReader:
    """Adapt one native handshake to the public identity types."""

    commands = fd.z_identity_commands

    def __init__(self, capabilities: DeviceCapabilities, node_id: int) -> None:
        self._capabilities = capabilities
        self._node_id = node_id
        self._reader = fd.L30ZIdentity(node_id)

    def consume(self, command: int, payload: bytes) -> ResponseProgress:
        try:
            parsed = self._reader.offer(command, payload)
        except fd.IdentityMismatch as exc:
            raise IdentityMismatchError(str(exc)) from exc
        except ValueError as exc:
            raise ProtocolError(str(exc)) from exc
        if parsed is None:
            return ResponseProgress(matched=True, complete=True)
        right, code, raw, triplets = parsed
        side = HandSide.RIGHT if right else HandSide.LEFT
        pcb, firmware, mechanical = map(_version, triplets)
        identity = replace(
            self._capabilities.identity,
            verified=True,
            firmware=firmware.text,
            hardware_revision=pcb.text,
            mechanical_revision=mechanical.text,
            product_code=code,
            reported_side=side,
        )
        info = DeviceInfo(
            model="L30",
            serial_number=None,
            product_code=code,
            sensor_variant=None,
            pcb_version=pcb,
            firmware_version=firmware,
            mechanical_version=mechanical,
            side=HandSide.NOT_APPLICABLE,
            reported_side=side,
            raw_identity=raw,
            meta=SampleMeta.unavailable(),
        )
        result = IdentityResult(
            capabilities=replace(self._capabilities, identity=identity),
            device_info=info,
            fingerprint=("l30_z", self._node_id, side.value, code),
        )
        return ResponseProgress(matched=True, complete=True, result=result)
