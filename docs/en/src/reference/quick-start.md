# Quick Start

Install the published SDK from [PyPI](https://pypi.org/project/linkerbot-hand/), prepare the interface, then read the first raw angle sample. Python 3.10 or newer is required; Git and repository access are not needed.

## 1. Install in a virtual environment

### Linux

Check that `python3 --version` is 3.10 or newer, then run:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --upgrade linkerbot-hand
```

### Windows PowerShell

Check that `py -3 --version` is 3.10 or newer, then run:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install --upgrade linkerbot-hand
```

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe -m pip` in place of `python -m pip`, and run your program with the same interpreter.

Starting with 1.1.0, `linkerbot-hand` automatically installs a compatible version of `linkerbot-transport` and the Python dependencies for CAN, CAN FD and RS485. The import name is `linkerbot_hand`. For 2.x, a compatible Transport wheel includes the native extension; no compiler or C++ checkout is needed.

Check the installed packages with:

```bash
python -m pip show linkerbot-hand linkerbot-transport
python -m pip check
```

A30 protocol preview and RS485 support are available starting with version 1.0.1. For SDK development, see the separate [source installation guide](./source-install.md).

<a id="local-wheels"></a>

### Install 2.0.0 from local wheels (optional)

In a fresh virtual environment, use these commands **instead of** installing from PyPI. Put the matching Hand wheel and the full Transport wheel in `./wheels`. The Transport wheel must match your Python version, operating system and CPU architecture.

```bash
python -m pip install --find-links ./wheels --only-binary=linkerbot-transport "linkerbot-hand==2.0.0" "linkerbot-transport==2.0.0"
python -m pip check
python -c "from linkerbot_hand import HandDevice, discover_hands; from linkerbot_transport._native import hand_classic, hand_fd, hand_modbus, hand_schedule"
```

## 2. Prepare the communication interface

For a Classical CAN hand using Linux SocketCAN at 1 Mbps:

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 1000000
sudo ip link set can0 up
```

Use the CAN FD configuration for CAN FD hands, and match the hand's bitrates. Windows PCAN and SLCAN, and MiniCANFD on both platforms, do not require these SocketCAN commands. Adapter drivers and the MiniCANFD vendor library are installed separately from the Python packages.

See [Interface preparation](./connection/prepare.md) and [Manual connection](./connection/manual.md) for adapter requirements. [Automatic connection](./connection/automatic.md) describes supported adapters and discovery options.

<a id="first-read"></a>

## 3. Read the first angles

Connect exactly one hand and run this code with the virtual environment's Python:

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

The sample only reads raw angles; it sends no motion target. For multiple hands, select a candidate as described in [Automatic connection](./connection/automatic.md).

To upgrade later, see [Updating the SDK](./sdk-update.md).

[Back to overview](./README.md#connecting-devices)
