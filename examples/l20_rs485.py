"""Read L20 V10/V11 over RS485. Basic invocation sends no motion commands.

python examples/l20_rs485.py --port /dev/ttyUSB0 --slave-id 1 --side right
python examples/l20_rs485.py --port COM5 --force --matrix-size 6 3
"""

from __future__ import annotations

import argparse

from linkerbot_hand import DeviceConfig, HandDevice
from linkerbot_transport.modbus import ModbusRTUTransport


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, help="RS485 serial port")
    parser.add_argument("--slave-id", type=int, default=1, help="Modbus slave 1..247")
    parser.add_argument("--side", choices=("left", "right"), default="right")
    parser.add_argument(
        "--force", action="store_true", help="Read five tactile matrices"
    )
    parser.add_argument(
        "--matrix-size",
        type=int,
        nargs=2,
        metavar=("ROWS", "COLUMNS"),
        help="Optional tactile output size; must divide native dimensions",
    )
    args = parser.parse_args()
    if args.matrix_size is not None and not args.force:
        parser.error("--matrix-size requires --force")
    config = DeviceConfig(
        command_rate_hz=20,
        modbus_slave_id=args.slave_id,
        modbus_matrix_size=tuple(args.matrix_size) if args.matrix_size else None,
    )
    hand = HandDevice(
        model="L20",
        side=args.side,
        protocol="modbus_rtu",
        transport=ModbusRTUTransport(args.port),
        config=config,
    )
    try:
        hand.open()
        health = hand.get_health()
        print(
            "connected:",
            health.connected,
            "identity_verified:",
            health.identity_verified,
        )
        angles = hand.get_angles(timeout=2, formats=("percent",))
        print("angles (raw counts):", angles.raw)
        print("angles (% of protocol range):", angles.percent)
        print("torques (raw counts):", hand.get_torques(timeout=2).raw)
        print("currents (raw counts):", hand.get_currents(timeout=2).raw)
        print("faults:", hand.get_faults(timeout=2).fault_statuses)
        if args.force:
            field = hand.get_force("fn", timeout=5).fn
            for (name, sensor), points in zip(
                hand.get_sensor_info().items(), field.raw, strict=True
            ):
                rows = len(sensor.layout) if sensor.layout else 0
                columns = len(sensor.layout[0]) if sensor.layout else 0
                print(name, rows, columns, points)
    finally:
        hand.close()


if __name__ == "__main__":
    main()
