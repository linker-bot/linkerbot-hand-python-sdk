# Quick Start

English | [简体中文](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/1.2.0/README_zh.md)

## 1. Install from PyPI

Use Python 3.10 or newer. In your Python virtual environment, run:

```bash
python -m pip install --upgrade linkerbot-hand
```

Starting with 1.1.0, this command installs `linkerbot-transport` and the Python dependencies for CAN, CAN FD and RS485 by default. Import the SDK as `linkerbot_hand`.

For virtual environment setup on Linux or Windows, see [Quick Start](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/quick-start.md). For SDK development, see [Installing from source](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/source-install.md).

A30 protocol preview and RS485 support are available starting with version 1.0.1.

Starting with 1.1.0, A30 supports on-demand target angle reads. O30 devices verified as HOP `0.0.4` also support clearing faults and sending a single angle target after the clear acknowledgment.

Version 1.2.0 supports different versions of L30.

## 2. Configure the communication interface

For Classical CAN on Linux, configure and enable the SocketCAN interface as follows. CAN FD hands require the CAN FD configuration in [Interface preparation](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/connection/prepare.md).

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 1000000
sudo ip link set can0 up
```

Windows PCAN and SLCAN, and MiniCANFD on both platforms, use separate backends and do not need these SocketCAN commands. Adapter drivers and the MiniCANFD vendor library are configured separately; see [Manual connection](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/en/src/reference/connection/manual.md).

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

## Contributing and license

English and Chinese contributions are welcome. Follow the
[Linkerbot contribution guide](https://github.com/linker-bot/.github/blob/main/CONTRIBUTING.md).
Report vulnerabilities privately using the
[organization security policy](https://github.com/linker-bot/.github/blob/main/SECURITY.md).

Licensed under the [MIT License](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/LICENSE).
