"""Read L6 over RS485; the default invocation sends no motion commands.

python examples/l6_rs485.py --port /dev/ttyUSB0 --side left
python examples/l6_rs485.py --port COM5 --side right --slave-id 39 --force
"""

from __future__ import annotations

import argparse

from linkerbot_hand import DeviceConfig, HandDevice
from linkerbot_transport.modbus import ModbusRTUTransport


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, help="RS485 serial port")
    parser.add_argument("--side", required=True, choices=("left", "right"))
    parser.add_argument("--slave-id", type=int, help="Default: left 40, right 39")
    parser.add_argument(
        "--force", action="store_true", help="Read five tactile matrices"
    )
    args = parser.parse_args()
    slave = (
        args.slave_id
        if args.slave_id is not None
        else (40 if args.side == "left" else 39)
    )
    hand = HandDevice(
        model="L6",
        side=args.side,
        protocol="modbus_rtu",
        transport=ModbusRTUTransport(args.port),
        config=DeviceConfig(command_rate_hz=20, modbus_slave_id=slave),
    )
    try:
        hand.open()
        info = hand.get_device_info(timeout=2)
        print("reported side:", info.reported_side)
        print("firmware:", info.firmware_version)
        print("identity verified:", hand.get_health().identity_verified)
        print("angles (raw):", hand.get_angles(timeout=2).raw)
        print("measured speeds (raw):", hand.get_speeds(timeout=2).raw)
        print("configured speeds (raw):", hand.get_configured_speeds(timeout=2).raw)
        print("currents (raw counts):", hand.get_currents(timeout=2).raw)
        print("stall output torques (raw):", hand.get_stall_hold_torques(timeout=2).raw)
        print("temperatures (raw counts):", hand.get_temperatures(timeout=2).raw)
        print("fault statuses:", hand.get_faults(timeout=2).fault_statuses)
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
