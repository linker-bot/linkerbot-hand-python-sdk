"""L6 RS485 V1.0.0 register profile, independently mapped from classic CAN."""

from ..modbus.backend import ModbusRegisterBackend, sdk_registers

L6_LAYOUT, _WRITES, _READS, _IDENTITY, L6_MATRIX = sdk_registers("L6")


class L6ModbusBackend(ModbusRegisterBackend):
    _sdk_model = "L6"
    _matrix_layout = L6_MATRIX

    def __init__(
        self,
        *,
        slave_id: int = 1,
        response_timeout_s: float = 0.2,
        identity_timeout_s: float = 0.2,
    ) -> None:
        super().__init__(
            slave_id=slave_id,
            layout=L6_LAYOUT,
            command_addresses=_WRITES,
            telemetry_addresses=_READS,
            response_timeout_s=response_timeout_s,
        )
        self._identity_timeout_s = identity_timeout_s
