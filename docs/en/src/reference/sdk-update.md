# Updating the SDK

If you have already installed or used the SDK and need to update the local source, run the following commands from the shared parent directory of both repositories (for example, `linkerbot_sdk`). The commands use the default directory names for new clones. If your existing hand directory is still named `linkerbot-hand`, substitute that name for `linkerbot-hand-python-sdk` in the commands; you do not need to rename the local directory.

If your existing clones still use the old repository URLs, update `origin` first:

```bash
git -C linkerbot-transport remote set-url origin https://github.com/linker-bot/linkerbot-transport.git
git -C linkerbot-hand-python-sdk remote set-url origin https://github.com/linker-bot/linkerbot-hand-python-sdk.git
```

Update the current branch of both repositories:

```bash
# Update the transport source
git -C linkerbot-transport pull --ff-only
# Update the hand SDK source
git -C linkerbot-hand-python-sdk pull --ff-only
```

If Git reports local changes or diverging branches, resolve those issues before continuing.

After updating the source, run the appropriate commands from the current directory to update the SDK in your environment.

## Linux

If originally installed with uv:

```bash
# Activate the SDK virtual environment
source py-linkerbot/bin/activate
# Install both source packages and adapter dependencies
uv pip install -e "./linkerbot-transport[all]"
uv pip install -e ./linkerbot-hand-python-sdk
```

If originally installed with pip:

```bash
# Activate the SDK virtual environment
source py-linkerbot/bin/activate
# Install both source packages and adapter dependencies
python -m pip install -e "./linkerbot-transport[all]"
python -m pip install -e ./linkerbot-hand-python-sdk
```

## Windows PowerShell

```powershell
# Activate the SDK virtual environment
.\py-linkerbot\Scripts\Activate.ps1
# Install both source packages and adapter dependencies
python -m pip install -e "./linkerbot-transport[all]"
python -m pip install -e ./linkerbot-hand-python-sdk
```

After updating the SDK, restart any Python programs that use it.

## Migrating to minimal samples

This changes public data structures. Raw control with `set_angles(values)` and raw reads with `get_angles(timeout=...).raw` keep their existing usage. Consumers of default percentages, old metadata, or raw fault codes need changes. Existing ROS/Web drivers require a corresponding adapter update before replacing their SDK environment.

### Angles and timestamps

```python
sample = hand.get_angles(timeout=1)  # raw + meta by default
sample = hand.get_angles(timeout=1, formats=("percent",))
print(sample.raw, sample.percent)  # Converted from the same reply; no extra query
print(sample.to_dict())
```

`formats` accepts `raw`, `percent`, and `rad`, with `("raw",)` as the default. An empty tuple also selects raw only; raw is always retained. Unrequested `percent/rad` attributes are `None` and omitted by `to_dict()`. The old `physical_rad` name becomes `rad`. Any missing joint mapping rejects the entire requested representation with `UnsupportedOperationError` before device I/O. Current default profiles have no physical radian calibration; requesting `rad` is unsupported. URDF display interpolation is not physical calibration.

Percent conversion covers L6 (6 joints), O6 (6), L20Lite (10), L20 (16), O20 (16), L30 (17), and O30 (20), including both legacy and HOP L6/O6 profiles. Models share `raw_angles_to_percent()` / `percent_to_raw_angles()` with their own per-joint `percent_mapping` endpoints and directions. HOP L6/O6 mappings are currently marked `APPROXIMATE`.

`get_angles()` calls a converter only for an explicitly requested `percent` or `rad` representation. Receive and cache paths retain raw only. All default profiles currently reject `rad` before device I/O because no calibrated radians converter is configured; percentages or URDF display angles do not substitute for calibration. Existing raw values can also be converted locally without another query:

```python
from linkerbot_hand.conversion import raw_angles_to_percent

sample = hand.get_angles(timeout=1)
percent = raw_angles_to_percent(sample.raw, hand)
```

Vector samples retain `raw` and two metadata fields:

- `sequence`: a new sample number for this channel; identical new replies still increment it. Cache reads do not increment it, and reconnection restarts it.
- `collected_at`: a `SampleTimestamp(sec, nanosec)` recorded when the complete sample enters the cache. The default uses Unix system time, not a hardware acquisition timestamp.

Copy the two integers directly into ROS `builtin_interfaces/Time`. ROS simulation time requires the existing injected `clock` to use the node clock at acquisition. An optional `time_ns()` retains integer nanosecond precision; older `time()` clocks retain their original precision. Scheduling and timeouts still use the monotonic clock.

Sample metadata no longer repeats validity, age, staleness, origin, connection generation, or range status. Use `get_health()` for these diagnostics. An unavailable channel, a closed connection, or an incomplete recovery is represented by `None` in snapshots. Compare generations from health when tracking samples across reconnections.

### Snapshots and tactile fields

Snapshots serialize channel samples without repeating device identity or per-joint expansions. Read identity with `get_device_info()` and joint order with `hand.joint_names`. `snapshot.joints` remains an explicit convenience view. Unchanged channel samples are reused, so angle updates do not repeatedly project tactile arrays.

`get_force("t", timeout=...)` returns only the selected field. A shared physical transaction may still read the whole fingertip stream. Use `.fields`, `.field(name)`, or named properties such as `.fn/.xyz`:

- Each field contains `name/raw/meta`, with a fixed sensor order. Missing sensor data is `None`; a real zero remains zero.
- `valid_values=None` means all present elements are valid. A mask is returned only for partial invalidity; an xyz mask entry refers to one three-axis point.
- Read static layout, units, encoding, and sensor information through explicit sensor or matrix views. `.units` is an explicit layout view.
- `.raw/.tactile/.sensors` remain explicit compatibility or native diagnostic views. Outer `.meta` only summarizes the last query; independently queried fields retain their own metadata.
- Native `TactileFieldSample` stores a shared `descriptor` and `values`; semantic and offset properties read the descriptor. Use these two arguments when constructing one manually.

Use `to_dict()` for minimal JSON export. Standard `dataclasses.asdict()` still includes optional fields whose value is `None`.

### Device information and joint order

Use `get_device_info()` for identity and `hand.joint_names` for joint order. Read angles and tactile values through their APIs; sensor samples carry actual layout metadata. Internal model profiles are no longer a public capability directory. Unsupported operations still raise explicit errors.


### Decoded faults

```python
sample = hand.get_faults(timeout=1)
print(sample.fault_statuses)  # Ordered joint entries, each a tuple of active identifiers
print(sample.descriptions)   # Chinese explanations generated on demand
print(hand.get_snapshot().fault_statuses)
```

The getter name remains `get_faults()`. Samples and snapshots expose `fault_statuses`, without raw fault codes or the old `.statuses`. Model-specific raw fault classes are no longer public exports. An empty joint tuple means decoded and normal; `unknown_fault` denotes set reserved bits, and `unknown_status` denotes an unavailable protocol interpretation. Use `describe_fault(code)` for a Chinese explanation.

L30 uses bits 0/1/2/3/5 for voltage, magnetic encoder, temperature, current, and load faults; bits 4/6/7 are reserved. L20 bits 7 through 0 mean motor communication, software-detected overcurrent (`soft_rotor_lock`), temperature, self-test, voltage, stall, overcurrent, and rotor lock. Other models retain their documented definitions; O20 reports `unknown_status` until a reliable bit definition is available.
