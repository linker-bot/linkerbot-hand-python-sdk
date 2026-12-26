"""L20 V10/V11 documented Modbus register profile, separate from classic CAN."""

from __future__ import annotations

from dataclasses import replace

from ...api._readings import L20ModbusFaultStatus
from ...capabilities.types import DeviceCapabilities, TelemetrySemantic
from ..base import SamplePayload
from ..modbus.backend import ModbusRegisterBackend, sdk_registers

# Same public 16-axis ordering as the CAN profile. Wire registers are group-major
# ROLL, YAW, ROOT1, ROOT2, ROOT3, TIP, with five fingers in each group.
# thumb_rotation is the wire YAW channel. The Modbus profile normalizes raw
# counts to percent; physical direction and radian calibration remain unverified.
L20_LAYOUT, _WRITES, _READS, _IDENTITY, L20_MATRIX = sdk_registers("L20")


class L20ModbusBackend(ModbusRegisterBackend):
    _sdk_model = "L20"
    _matrix_layout = L20_MATRIX

    def __init__(
        self,
        *,
        slave_id: int = 1,
        matrix_size: tuple[int, int] | None = None,
        response_timeout_s: float = 0.2,
        identity_timeout_s: float = 0.2,
    ) -> None:
        super().__init__(
            slave_id=slave_id,
            layout=L20_LAYOUT,
            command_addresses=_WRITES,
            telemetry_addresses=_READS,
            response_timeout_s=response_timeout_s,
        )
        self._matrix_size = matrix_size
        self._identity_timeout_s = identity_timeout_s

    def vector_payload(
        self,
        semantic: TelemetrySemantic,
        raw: tuple[int, ...],
        capabilities: DeviceCapabilities,
    ) -> SamplePayload:
        payload = super().vector_payload(semantic, raw, capabilities)
        if semantic is TelemetrySemantic.FAULTS:
            return replace(
                payload, fault_statuses=tuple(L20ModbusFaultStatus(v) for v in raw)
            )
        return payload
