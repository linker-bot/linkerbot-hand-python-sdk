"""Discover L6/O6/L20 using FC04 only, then optionally read verified hands.

python examples/rs485_discovery.py --port /dev/ttyUSB0 --port /dev/ttyUSB1 --read
python examples/rs485_discovery.py --port COM5 --slave-id 40
"""

from __future__ import annotations

import argparse
from contextlib import closing

from linkerbot_hand import DiscoveryConfig, RS485DiscoveryConfig, discover_hands


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--port", action="append", help="Repeat to select ports; default: enumerate"
    )
    parser.add_argument(
        "--slave-id", type=int, action="append", help="Repeat IDs; default: 1,39,40"
    )
    parser.add_argument("--baudrate", type=int, default=115200)
    parser.add_argument(
        "--timeout", type=float, default=30, help="Total discovery budget in seconds"
    )
    parser.add_argument(
        "--read",
        action="store_true",
        help="Open verified candidates and read angle/fault/current values",
    )
    args = parser.parse_args()
    report = discover_hands(
        DiscoveryConfig(
            backends=("rs485",),
            total_timeout_s=args.timeout,
            rs485=RS485DiscoveryConfig(
                ports=tuple(args.port) if args.port else None,
                slave_ids=tuple(args.slave_id) if args.slave_id else (1, 39, 40),
                baudrate=args.baudrate,
            ),
        )
    )
    for failure in report.failures:
        print("failure:", failure.code, failure.message)
    for candidate in report.partial_candidates:
        print("partial:", candidate.channel.name, candidate.address, candidate.problems)
    for name, candidate in report.named_candidates().items():
        print(
            name,
            candidate.channel.name,
            "slave",
            candidate.address.request_id,
            "serial",
            candidate.identity.serial_number,
            "rule",
            candidate.device_info.identification_method
            if candidate.device_info
            else None,
        )
        if args.read:
            with closing(candidate.create_hand_device().open()) as hand:
                print("angles:", hand.get_angles(timeout=2).raw)
                print("faults:", hand.get_faults(timeout=2).fault_statuses)
                if candidate.model in ("L6", "L20"):
                    print("currents:", hand.get_currents(timeout=2).raw)
    print("elapsed seconds:", report.elapsed_s)


if __name__ == "__main__":
    main()
