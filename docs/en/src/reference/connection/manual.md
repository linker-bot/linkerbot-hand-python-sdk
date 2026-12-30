# Manual Connection

Choose the connection example for your adapter, specify the channel, model, and hand side, and call `hand.open()` to connect. L30 does not require a hand side.

With a built-in transport, the first successful `open()` fixes the identity for this
`HandDevice`. Closing releases the connection but retains that identity. If a device
at the same address reports different identifying data, reopening raises
`IdentityMismatchError`, even when L30 protocol detection runs again. To use a
different hand, create a new `HandDevice`.

For [O6B](../tutorials/o6.md#o6b), select HOP and match the device's CAN or CAN FD mode.
`command_rate_hz` limits command batch starts, including angle commands inserted
between tactile reads. At 5 Hz the scheduler leaves at least 200 ms between starts;
actual bus timing can vary.

For Linux SocketCAN, [prepare the communication interface](./prepare.md) first.

<a id="socketcan"></a>

## SocketCAN（CAN / CAN FD）

[Prepare the communication interface](./prepare.md) first and replace `can0` with your actual interface name. In the examples, `model` and `side` specify the model and hand side. L30 does not require `side`.

### Classical CAN

<a id="can-classic"></a>

This example connects to a right O6 hand and also applies to L6, L20Lite, and L20.

```python
from linkerbot_hand import HandDevice
from linkerbot_transport.can import CANTransport
# Create the device object
hand = HandDevice(
    model="O6",  # Device model
    side="right",  # Hand side: left or right; omit for L30
    transport=CANTransport("can0"),
)
try:
    # Open the device connection
    hand.open()
    # Read current raw angles
    print(hand.get_angles(timeout=1.0).raw)
finally:
    # Close the connection and release resources
    hand.close()
```

### CAN FD

This example connects to a right O30 hand and also applies to L30.

```python
from linkerbot_hand import HandDevice
from linkerbot_transport.canfd import SocketCANFDTransport
# Create the device object
hand = HandDevice(
    model="O30",  # Device model
    side="right",  # Hand side: left or right; omit for L30
    transport=SocketCANFDTransport("can0"),
)
try:
    # Open the device connection
    hand.open()
    # Read current raw angles
    print(hand.get_angles(timeout=1.0).raw)
finally:
    # Close the connection and release resources
    hand.close()
```

<a id="pcan-slcan"></a>

## PCAN and SLCAN (Windows)

Replace the example channel, model, and hand side with your actual settings. L30 does not require `side`.

### PCAN Classical CAN

<a id="pcan"></a>

This Windows example connects to a right O6 hand through `PCAN_USBBUS1`; replace it with your actual PCAN channel name. Install the vendor driver and PCANBasic library, matching Python's architecture (32-bit or 64-bit). On Linux, use the SocketCAN examples above once the driver exposes an interface such as `can0`.

```python
from linkerbot_hand import HandDevice
from linkerbot_transport.can import CANTransport
# Create the device object
hand = HandDevice(
    model="O6",  # Device model
    side="right",  # Hand side: left or right; omit for L30
    transport=CANTransport("PCAN_USBBUS1", "pcan", bitrate=1_000_000),
)
try:
    # Open the device connection
    hand.open()
    # Read current raw angles
    print(hand.get_angles(timeout=1.0).raw)
finally:
    # Close the connection and release resources
    hand.close()
```

### SLCAN CAN FD

<a id="slcan"></a>

This Windows example connects to a right O30 hand through `COM5`; replace it with your actual serial port. The adapter must run firmware supporting the CANable 2.0 CAN FD extension. Serial baud rate defaults to `115200`; set `tty_baudrate` in `bus_options` only to override it. On Linux, use SocketCAN CAN FD with a driver, firmware, and interface that support CAN FD.

```python
from linkerbot_hand import HandDevice
from linkerbot_transport.canfd import PythonCANFDTransport
# Create the device object
hand = HandDevice(
    model="O30",  # Device model
    side="right",  # Hand side: left or right; omit for L30
    transport=PythonCANFDTransport(
        "COM5",
        "slcan",
        bitrate=1_000_000,  # Arbitration bitrate in bit/s
        data_bitrate=5_000_000,  # Data bitrate in bit/s
    ),
)
try:
    # Open the device connection
    hand.open()
    # Read current raw angles
    print(hand.get_angles(timeout=1.0).raw)
finally:
    # Close the connection and release resources
    hand.close()
```

<a id="minicanfd"></a>

## MiniCANFD

MiniCANFD supports Linux and Windows. This example connects to a right O30 hand. Adjust the channel index, model, and hand side for your device. L30 does not require `side`.

```python
from linkerbot_hand import HandDevice
from linkerbot_transport.canfd import CANFDConfigOptions, CANFDTransport
# Create the device object
hand = HandDevice(
    model="O30",  # Device model
    side="right",  # Hand side: left or right; omit for L30
    transport=CANFDTransport(
        # Channel index on Windows; device index on Linux
        device_index=0,
        # Always 0 on Windows; channel index on Linux
        channel_index=0,
        # Set arbitration and data bitrates in bit/s
        config=CANFDConfigOptions(nom_baud=1_000_000, dat_baud=5_000_000),
    ),
)
try:
    # Open the device connection
    hand.open()
    # Read current raw angles
    print(hand.get_angles(timeout=1.0).raw)
finally:
    # Close the connection and release resources
    hand.close()
```

> **Platform difference:** On Windows, `device_index` is the channel index and `channel_index` must be `0`. On Linux, `device_index` and `channel_index` are the device and channel indices, respectively.

For three Linux adapters with hands on channel `0`, use `(device_index, channel_index)=(0, 0)`, `(1, 0)`, and `(2, 0)`. For a hand on channel `1`, set `channel_index=1`. Manual connections do not try other channels; use [Automatic Connection](./automatic.md#minicanfd) to detect the adapter count and enable fallback. Pass `library_path` to `CANFDTransport` if the vendor library cannot be found.

After connecting, call the [features for your model](../README.md#models) between `hand.open()` and `hand.close()`. Call `hand.close()` when finished to release the connection.

Keep `hand.open()` inside `try` so `finally` also calls `hand.close()` after a failed
open. If cleanup fails, keep the same `HandDevice` and retry `hand.close()` after
resolving the driver or connection error, before reopening it. Cleanup retries do
not reopen the channel or close a connection still leased by another device.

## Concurrent close, recovery and configuration

- Vector commands such as `set_angles()` and `set_percent_angles()` bind to the connection before iterating the input. Reopening or recovering while a generator is paused rejects the old command.
- Saving parameters, clearing faults, enabling, disabling and calibrating also bind to the connection at entry. A reconnect during validation rejects the pending operation. Check the new state before issuing a fresh command.
- `close()` shares one `shutdown_timeout_s` budget across waits for an ongoing `open()`, native cleanup, notification worker exit and final snapshot publication. Retry a timed-out close on the same object. A late open result is cleaned up, and an earlier concurrent close cannot retire a reopened connection. A custom driver controls the time spent in its own synchronous close. A `recover(timeout)` call that expires before admission has not started recovery; an already shared recovery can continue after a caller times out.
- Stop polling before changing the CAN ID, BRS, frame format or bitrate on a writable HOP model. Each change belongs to its original connection. If the connection changes after `set_can_mode("can")` checks BRS, the old call cannot write to or close the new connection. After dispatch, reconnect using the actual settings and verify them before considering another write.
- Waiting for configuration access counts toward both active read and configuration write timeouts. Expiry before admission sends no frame for that operation.
- If CAN recovery fails, call `close()` on the same hand. It releases the replacement endpoint even if the original exception is retained for logging.
- Repeated `get_snapshot()` calls for an unchanged connection and revision reuse the tactile projection. Read current sample ages and connection state from `get_health()`.
- `get_cached_angles()`: Return fresh measured angles from the current connection without sending a request. Returns None when unavailable or stale. Repeated reads may have the same sequence.
- `wait_for_snapshot(previous, timeout)` includes contention for the native result and public view in its wait budget. On timeout it can return the last published snapshot unchanged. Compare the generation and sequence before treating it as new.

[Back to overview](../README.md)
