"""O6 RS485 V1.0: FC04 input reads and FC16 holding-register writes."""

from ..modbus.backend import ModbusRegisterBackend, sdk_registers

O6_LAYOUT, _WRITES, _READS, _IDENTITY, O6_MATRIX = sdk_registers("O6")


class O6ModbusBackend(ModbusRegisterBackend):
    _sdk_model = "O6"
    _matrix_layout = O6_MATRIX

    def __init__(
        self,
        *,
        slave_id: int = 1,
        response_timeout_s: float = 0.2,
        identity_timeout_s: float = 0.2,
    ) -> None:
        super().__init__(
            slave_id=slave_id,
            layout=O6_LAYOUT,
            command_addresses=_WRITES,
            telemetry_addresses=_READS,
            response_timeout_s=response_timeout_s,
        )
        self._identity_timeout_s = identity_timeout_s
