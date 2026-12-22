# Changelog

## [Unreleased]

## [1.2.0] - 2026-12-22

### Added
- Support different versions of L30.

## [1.1.0] - 2026-12-19

### Added
- On O30 devices verified as HOP `0.0.4`, use `clear_faults()` to request a fault clear for all installed joints.
- Use `force_set_angles(values, percent=False)` on the same devices to validate 20 targets, clear once, then send one angle command only after a matching acknowledgment. Later angle commands stay behind the queued target. A failed clear prevents the angle write; there is no automatic retry. An acknowledgment does not confirm fault resolution or mechanical arrival. Ordinary `set_angles()` still does not clear faults.

### Fixed
- Enable `get_configured_angles(timeout=1)` on A30 for all 21 joints over Classical CAN and CAN FD. This on-demand read is separate from measured `get_angles()` feedback and adds no background polling.

### Changed
- Installing `linkerbot-hand` now includes the Python dependencies for CAN, CAN FD and RS485 by default. Existing `linkerbot-hand[rs485]` installs remain supported.

## [1.0.1] - 2026-12-14

### Added
- Add A30 HOP protocol preview support for 21 installed joints: position, speed, acceleration, current/voltage/torque/temperature limits, motion time, stall settings, decoded faults, identity and descriptor-based tactile data. Support whole-hand CAN FD frames and response-gated Classical CAN fragments; require an explicit endpoint ID. A30 hardware validation remains pending.
- Add raw voltage-limit and temperature-limit APIs and samples. A30 temperatures use Celsius and support explicit `formats=("fahrenheit",)` conversion from the same reply.
- Support L6, O6 and L20 RS485 through the existing HandDevice facade, including explicit RS485 discovery, model-specific register mappings and minimal samples. Keep undocumented registers, physical units and device baudrate writes unsupported.

### Fixed
- Invalidate A30 joint-mapping verification when identity changes, preventing reuse of the previous device mapping after a failed refresh; preserve verification on transient same-identity timeouts.

### Changed
- Set the distribution version to 1.0.1 and require `linkerbot-transport[can,canfd]>=1.0.1,<2.0.0`; the RS485 extra also requires Transport >=1.0.1.
- Install from PyPI by default and keep source development in a separate guide.
- Preserve the existing cross-repository regression groups and pin the compatible Transport source revision in GitHub CI.

### Migration
- Upgrade Transport together with Hand; Transport 1.0.0 does not provide the Modbus modules imported by this release. Existing raw control and read calls retain their usage.

## 1.0.0 — 2026-12-13

首次独立发布灵巧手 SDK `linkerbot-hand`，支持 Python 3.10 及以上版本。
使用 `import linkerbot_hand`，与原合并包 `linkerbot` 的 `linkerbot.hand` 导入路径不同。

- 支持设备发现、连接管理、关节控制、状态查询和后台轮询，具体功能取决于型号与固件。
- 角度默认提供原始值，可按需请求百分比；提供温度单位和可选华氏度换算、故障解码。
- 通过 `get_sensor_info()` 查询触觉类型、布局和支持字段，`get_force()` 复用传感器信息。
- 依赖 `linkerbot-transport[can,canfd]>=1.0.0,<2.0.0`，安装 SDK 时自动安装兼容的传输层。MiniCANFD 厂商库需另行安装。
