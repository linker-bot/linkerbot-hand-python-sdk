# Quick Start

English | [简体中文](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/2.1.1/README_zh.md)

## 1. Install from PyPI

Use Python 3.10 or newer. In your Python virtual environment, run:

```bash
python -m pip install --upgrade linkerbot-hand
```

This installs the released SDK, `linkerbot-transport` and the Python dependencies for CAN, CAN FD and RS485. Keep using `import linkerbot_hand`. In 2.x, a matching Transport wheel includes the C++ extension, so you do not need a compiler or a separate C++ SDK.

Hand 2.1.1 requires a full Transport wheel (>=2.1.1,<3). Upgrading Hand with pip also upgrades Transport 2.1.0. Do not mix 2.1.0 and 2.1.1 packages. To install from local files, use the [matching wheels](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/quick-start.md#local-wheels).

For virtual environment setup on Linux or Windows, see [Quick Start](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/quick-start.md). For SDK development, see [Installing from source](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/source-install.md).

A30 protocol preview and RS485 support are available starting with version 1.0.1.

Starting with 1.1.0, A30 supports on-demand target angle reads. O30 devices verified as HOP `0.0.4` also support clearing faults and sending a single angle target after the clear acknowledgment.

Version 1.2.0 supports different versions of L30.

For O6B use `model="O6B"`, `protocol="hop"` and the matching Classical CAN or CAN FD interface. CAN FD uses BRS only when requested. `A9 ` is a reply header, not part of the product code. Reopening a verified device rechecks its identity. Construct a new device when replacing the hand.

## 2. Configure the communication interface

For Classical CAN on Linux, configure and enable the SocketCAN interface as follows. CAN FD hands require the CAN FD configuration in [Interface preparation](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/connection/prepare.md).

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 1000000
sudo ip link set can0 up
```

Windows PCAN and SLCAN, and MiniCANFD on both platforms, use separate backends and do not need these SocketCAN commands. Adapter drivers and the MiniCANFD vendor library are configured separately; see [Manual connection](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/connection/manual.md).

In 2.x, built-in CAN, CAN FD and RS485 use C++ Transport automatically. Complete
discovery before opening either device. In one process, matching classic CAN
settings share one handle, reader and writer. On built-in CAN and CAN FD,
C++ schedules feedback and queued commands. Fixed exchanges such as the five
O30 classic CAN ranges advance on replies without waiting for Python.
For tactile polling, C++ assembles classic CAN rows per finger and checks
HOP selector echoes and data ranges. At the protocol's permitted boundaries,
a waiting command or angle query can run before the next sensor stage.
For built-in connections, the C++ Hand runtime owns sensor discovery, polling,
and optional automatic recovery. Devices on the same compatible RS485 line
share one transaction queue. Python supplies new targets and presents results.
ROS 2 can project native acquisition timestamps onto ROS time without
replacing the C++ scheduler. Pausing simulation time does not pause SDK timeouts.
Injected protocol backends, custom scheduling clocks, custom I/O and externally
opened serial ports retain their existing ownership and scheduling. Reconnection is off by
default; when enabled, it verifies identity before restoring polling and never
replays old targets.

Before discovery or `set_can_id()`, check that the HOP request ID is unique
on the bus. For example, a right P7 uses standard IDs `0x33` through `0x39`.
A hand's `open()` checks for conflicting transmit IDs among native sessions
already open on that channel in this process. On conflict, it raises
`ValidationError` before sending the handshake.

Native scheduling requires the system monotonic clock. A hand cannot reset
the shared channel while an arm is connected. If an arm is already online,
`recover()` raises `ValidationError` and preserves the current hand session.
Close all arms before a physical reset.

<a id="first-read"></a>

## 3. Read the first angles

Connect exactly one hand, then run:

```python
from linkerbot_hand import discover_hands

# Connect exactly one hand for this example.
hand = discover_hands().require_one().create_hand_device()
try:
    hand.open()
    print(hand.get_angles(timeout=1.0).raw)
finally:
    hand.close()
```

[Full user manual](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/README.md): connection settings and examples for each model. [Updating the SDK](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/sdk-update.md): upgrade an existing installation.
