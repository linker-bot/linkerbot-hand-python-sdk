# linkerbot-hand User Manual

`linkerbot-hand` is a Python SDK for connecting to and controlling LinkerHand dexterous hands. It supports L6, O6, O6B, L20Lite, L20, L30, and O30, with A30 available as a protocol preview.

> [!TIP]
> For your first session, follow this workflow:
>
> 1. [Quick Start](./quick-start.md): install the SDK from PyPI.
> 2. [Connecting Devices](#connecting-devices): [prepare the communication interface](./connection/prepare.md), then choose [manual connection](./connection/manual.md) or [automatic connection](./connection/automatic.md).
> 3. [Device Features](#models): choose your model to open its feature guide.

## Quick Start

[Quick Start](./quick-start.md): install the SDK from PyPI and read device angles.

A30 protocol preview and RS485 support are available starting with version 1.0.1. For SDK development, see [Installing from source](./source-install.md).

## Connecting Devices

Linux SocketCAN users should [prepare the communication interface](./connection/prepare.md) before choosing a manual or automatic connection.

- [Manual Connection](./connection/manual.md): choose an example for your adapter and supply its connection parameters.
- [Automatic Connection](./connection/automatic.md): let the SDK identify and connect to one or more devices.

<a id="models"></a>

## Device Features

| Model | Features |
| --- | --- |
| [L6](./tutorials/l6.md) | Device Identity, Device Capabilities, Angle Control, Speed Control, Torque Control, Reading Sensor Data |
| [O6](./tutorials/o6.md) | Device Identity, Device Capabilities, Angle Control, Speed Control, Setting Acceleration, Reading Sensor Data |
| [O6B](./tutorials/o6.md#o6b) | HOP only over Classical CAN or CAN FD, with O6 six-axis control and tactile data |
| [L20Lite](./tutorials/l20lite.md) | Device Identity, Device Capabilities, Angle Control, Speed Control, Setting Acceleration, Reading Sensor Data |
| [L20](./tutorials/l20.md) | Device Identity, Device Capabilities, Angle Control, Speed Control, Reading Sensor Data |
| [L30](./tutorials/l30.md) | Device Identity, Device Capabilities, Angle Control, Speed Control, Reading Sensor Data, Enabling and Disabling, Device Calibration |
| [O30](./tutorials/o30.md) | Device Identity, Device Capabilities, Angle Control, Speed Control, Current Limits, Reading Sensor Data |
| [A30 (Protocol Preview)](./tutorials/a30.md) | HOP Classic CAN / CAN FD, 21-joint raw reads/writes, limits and descriptor-based tactile data; discovery and reads verified on a right hand over CAN FD |

## Further Information

- [Troubleshooting](./troubleshooting/README.md): resolve installation, connection, reading, and control issues.
- [Updating the SDK](./sdk-update.md): update your SDK installation.

## Sensor information and live tactile values

After opening `hand`, call `information = hand.get_sensor_info(timeout=1.0)`.
The result maps sensor slot names to immutable `SensorInfo` objects with `sensor_type`, `layout`, `fields` and `units`. Unknown type/layout is `None`; `NO_SENSOR`
means explicit device-reported absence. Layout is a static 0/1 occupancy matrix:
ones describe physical touchpoints, regardless of pressure, validity or online state.
Regular grids contain ones. Verified TSSP_YC 19-point values follow row-major ones;
`get_force()` keeps packed values and their original order without zero padding.
On every model, `fns` comes directly from the device and is never calculated from
the `fn` matrix. Devices without `fns` do not expose the field.
`get_normal_force_resultant()` requires one reported value for each fingertip.
Unknown geometry is never inferred from point count alone.

HOP discovers descriptors through 0x31; classic L20V10 discovers types through B0.
Other classic models use their existing documented fixed layouts with unknown type
when no type query exists. Information requests never acquire tactile values.
`get_force()` still discovers missing information before its first acquisition;
both APIs share the same connection-local cache. Reconnection invalidates it;
failed discovery can be retried. Unverified L20 large-matrix response framing
remains unsupported, even when its sensor type can be read.

```python
from dataclasses import asdict

information = hand.get_sensor_info(timeout=1.0)
print({name: asdict(info) for name, info in information.items()})
force = hand.get_force(timeout=1.0)  # Reuses information; values are unchanged.
```

Tactile samples on all models omit sensor `online` or `valid` flags. The common
`TactileMatrix` contains only the name, dimensions and raw values. Zero remains
valid; missing fields and invalid points keep their existing representations.

## Temperature units and optional formats

`get_temperatures()` returns `raw`, `meta` and the known `unit` by default.
`unit` always describes `raw`. Legacy L6, O6, L20Lite, L20 and L30, plus HOP
[A30](tutorials/a30.md), use `degree_celsius`; no duplicate Celsius array is generated.

```python
sample = hand.get_temperatures(timeout=1.0)
print(sample.raw, sample.unit)  # Original Celsius values, degree_celsius

sample = hand.get_temperatures(timeout=1.0, formats=("fahrenheit",))
print(sample.raw, sample.unit)  # Unchanged raw values and unit
print(sample.fahrenheit)  # Converted from the same device reply
```

`formats` accepts `raw` and `fahrenheit`. Conversion runs only when requested
and is never stored in the canonical cache or subsequent snapshots. Joint
temperature units for O30 and HOP L6/O6/O6B remain unverified: their existing
count/unknown units are preserved and Fahrenheit requests raise
`UnsupportedOperationError` before I/O. This does not change tactile sensor
temperature returned by `get_force("t")`.

## Unit fields

Numeric samples expose `sample.unit`, describing `raw`. Existing protocol metadata is reused; unknown units are `None` and omitted by `to_dict()` as usual. `count` denotes unconverted protocol counts. Unit metadata is projected without adding it to the canonical raw cache.

`ForceFieldSample.units[i]` corresponds to sensor slot `raw[i]` and is included in serialization. Low-frequency `SensorInfo.units[j]` corresponds to `fields[j]`. Both use the same SDK unit definitions; unknown entries remain `None` without shifting indices. Units are not repeated per touchpoint.

This change defines and connects the fields only. It adds no model scales, physical conversions or device requests. Raw values and ordering remain unchanged; callers reading `.raw` continue to work, while strict serialized-key checks must accept the new unit fields.

Discovery's `candidate.device_info` and `hand.get_device_info()` share the public `DeviceInfo` type and support `to_dict()`. Version fields serialize only `text` by default. Discovery timestamps record completed identity verification, independently of the later connection; opening still verifies the device again. Raw verification frames and fingerprints stay outside the default identity output.

Both `get_normal_force_resultant()` and `NormalForceResultantSample.from_force_sample()` serialize per-sensor `units`, aligned with `raw`. Unknown units remain `None`, and heterogeneous sensor units are not collapsed into one unit.

Independent tactile axis descriptors retain their `x/y/z` names. Read them through `get_force("x", "y", "z")` or default `get_force()`; units come from sensor metadata. `force_x_hz`, `force_y_hz` and `force_z_hz` share the complete tactile query at the highest requested rate. Axes are neither renamed to `fn/fd` nor combined into a fabricated `xyz` field.
RS485: see [connection and discovery](connection/rs485.md) and [protocol coverage](connection/rs485-coverage.md). After the first complete matrix read, `get_sensor_info()` returns the device-reported layout without acquiring live force data.
