# Troubleshooting

## Import Failures

Make sure you use the same Python environment to install the SDK and run your program.

```bash
# Show the current Python path
python -c "import sys; print(sys.executable)"
# Show the SDK import path
python -c "import linkerbot_hand; print(linkerbot_hand.__file__)"
```

If a module is missing, activate the environment used for installation and install dependencies according to the [installation instructions](../quick-start.md).

## No Devices Found

Check the interface name, bus type, and bit rates, and close other programs using the same channel. Linux SocketCAN requires you to [configure and enable the interface](../connection/prepare.md) first.

For manual connections, check the model and hand side. For automatic connections, inspect error codes and messages in `report.failures`:

```python
# report is the scan result returned by discover_hands()
for failure in report.failures:
    print(failure.code, failure.message)
```

Install the MiniCANFD driver and vendor library. Linux checks channel `0` first, then `1` if no candidate is found and cleanup succeeds. `no_hand_found` means the checks finished without finding a hand. Handle missing libraries, busy channels, and cleanup failures according to their diagnostics; see [Automatic Connection](../connection/automatic.md#minicanfd).

Windows SLCAN auto enumeration selects only `16D0:117E`; specify ports for other USB identifiers. Check CAN FD firmware and serial baud rate, which defaults to `115200`. For Linux CAN / CAN FD, confirm that the driver or firmware exposes the appropriate SocketCAN interface.

If multiple devices are found, use the multiple-device example on the Automatic Connection page. The single-device example requires exactly one discovered device.

## Connection or Read Timeouts

Check the interface, model, and hand side, and close other programs using the same channel. See [Manual Connection](../connection/manual.md) for connection settings.

The `timeout` parameter in read methods is measured in seconds. You may increase it for a slow response; persistent timeouts indicate that communication settings should be checked.

## Paused Polling and Error Diagnostics

Three consecutive automatic read failures pause only that channel. Other channels and explicit reads remain available.
`get_health().channels` exposes `paused=True`, retaining the requested rate, error category and failure counters.
After fixing communication, a successful explicit getter resumes the channel, or reapply the same `start_polling(plan)` to retry.
Resumption starts at the next period without replaying missed requests. Explicit reads after `stop_polling()` do not restart a cancelled plan.
Timeouts and malformed responses do not establish firmware support; only an explicit protocol rejection changes that capability.

Unknown software exceptions use `internal`, preserving the original `cause` and runtime traceback.
Known transport, timeout, validation and protocol errors retain their categories.

`get_health().transport.bus_errors` uses Transport's cache. Linux SocketCAN samples the kernel interface's
cumulative `bus_error` about once per second, without sending CAN requests or creating a thread.
The counter may reset independently of SDK connection generations and includes all devices sharing the interface.
A driver-reported zero does not prove that the driver records every bus error. MiniCANFD and other backends without
an equivalent source, initial sampling and failed sampling return `None`, never an invented zero.

## Control Failures

Make sure `hand.open()` has been called. Check the control mode, parameter ranges, and value order against the [feature guide for your model](../README.md#models).

Sending a command does not mean the device has reached its target position. Use the corresponding read method to verify device status. Use the appropriate setter for raw angles or angle percentages.

[Back to overview](../README.md)
