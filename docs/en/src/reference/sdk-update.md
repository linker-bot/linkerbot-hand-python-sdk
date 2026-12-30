# Updating the SDK

## Update a PyPI installation

Activate the environment where the SDK is installed, then run:

```bash
python -m pip install --upgrade linkerbot-hand
python -m pip check
python -m pip show linkerbot-hand linkerbot-transport
```

This installs the latest compatible SDK release and updates Transport only when needed. It does not fetch changes that exist only in Git. Restart programs using the SDK after updating.

Hand 2.1.1 requires Transport >=2.1.1,<3. Update older pins before upgrading. If `linkerbot-arm` shares the environment, upgrade it to a compatible version at the same time or use a separate environment. To use local files, follow the [wheel installation instructions](./quick-start.md#local-wheels).

Do not mix Hand and Transport 2.1.0 and 2.1.1. Installing `linkerbot-hand==2.1.1` with normal dependency resolution also upgrades Transport 2.1.0. An explicit pin to the old Transport conflicts with this upgrade. Do not upgrade only Transport: Hand 2.1.0 cannot reject the newer native extension through its published metadata. Remove `o30_tactile_batch_reads` from existing configurations; HOP now reads tactile pages using the device layout.

To roll back, install both previous versions together:

```bash
python -m pip install "linkerbot-hand==2.1.0" "linkerbot-transport==2.1.0"
python -m pip check
```

## Update a source installation

For editable installs, follow [Installing from source](./source-install.md#3-update-an-existing-source-installation). That guide covers updating the SDK, optionally updating Transport and returning to PyPI packages. A package-index upgrade does not update a source checkout.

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

Percent conversion covers L6 (6 joints), O6 (6), L20Lite (10), L20 (16), L30 (17), and O30 (20), including both legacy and HOP L6/O6 profiles. Models share `raw_angles_to_percent()` / `percent_to_raw_angles()` with their own per-joint `percent_mapping` endpoints and directions. HOP L6/O6 mappings are currently marked `APPROXIMATE`.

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
- Read static layout and sensor information with `get_sensor_info()`; units remain on each ForceFieldSample. ForceSample exposes only selected business fields and query metadata, without another matrix view, raw vector, or sensor sample collection.
- Outer `.meta` summarizes the last query; independently queried fields retain their own metadata. `.raw` remains available on each ForceFieldSample and NormalForceResultantSample.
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

L30 uses bits 0/1/2/3/5 for voltage, magnetic encoder, temperature, current, and load faults; bits 4/6/7 are reserved. L20 bits 7 through 0 mean motor communication, software-detected overcurrent (`soft_rotor_lock`), temperature, self-test, voltage, stall, overcurrent, and rotor lock. Other models retain their documented definitions.
