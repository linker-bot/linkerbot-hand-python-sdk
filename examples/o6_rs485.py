"""Read O6 RS485 V1.0; no motion commands are sent.

python examples/o6_rs485.py --port /dev/ttyUSB2 --side left --force
"""

from __future__ import annotations

import argparse

from linkerbot_hand import DeviceConfig, HandDevice
from linkerbot_transport.modbus import ModbusRTUTransport


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--side", choices=("left", "right"), required=True)
    parser.add_argument("--slave-id", type=int, help="Default: right 39, left 40")
    parser.add_argument(
        "--force", action="store_true", help="Select and read five tactile sensors"
    )
    args = parser.parse_args()
    slave = (
        args.slave_id
        if args.slave_id is not None
        else (40 if args.side == "left" else 39)
    )
    hand = HandDevice(
        model="O6",
        side=args.side,
        protocol="modbus_rtu",
        transport=ModbusRTUTransport(args.port),
        config=DeviceConfig(modbus_slave_id=slave, command_rate_hz=20),
    )
    try:
        hand.open()
        info = hand.get_device_info(timeout=2)
        print("reported side:", info.reported_side)
        print("hardware:", info.pcb_version)
        print("firmware:", info.firmware_version)
        print("mechanical:", info.mechanical_version)
        print("identity verified:", hand.get_health().identity_verified)
        print("angles (raw):", hand.get_angles(timeout=2).raw)
        print("torques (raw):", hand.get_torques(timeout=2).raw)
        print("measured speeds (raw):", hand.get_speeds(timeout=2).raw)
        print("temperatures (raw):", hand.get_temperatures(timeout=2).raw)
        print("fault statuses:", hand.get_faults(timeout=2).fault_statuses)
        if args.force:
            for matrix in hand.get_force(timeout=5).tactile:
                print(matrix.name, matrix.rows, matrix.columns, matrix.raw)
    finally:
        hand.close()


if __name__ == "__main__":
    main()
