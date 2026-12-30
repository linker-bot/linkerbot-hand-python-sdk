# RS485 register coverage audit

Audited against the L6 V1.0.0, O6 V1.0 and L20 V10/V11 workbooks, plus the L20 DOCX manual. Addresses below are decimal and zero-based. Input and holding spaces are distinct; FC16 means decimal 16 (0x10). Implemented codecs are distinguished from hardware-verified effects. Business method names and joint ordering remain; returned fields use the [shared minimal contract](rs485.md).

Hardware observations below describe the earlier implementation tested on 2026-12-08. The version realigned with Python SDK PR #248 and transport PR #115 has passed offline regression tests and has not been retested on hardware. Earlier observations do not establish motion, timing or protection behavior for this revision.

Device RS485 baudrate changes are unsupported on all three profiles. `set_modbus_baudrate()` raises `UnsupportedOperationError`, and no device baudrate write path is provided. Connection/discovery `baudrate` configures the host port.

## L6

- FC04 inputs 0..35: angle, torque, measured speed, temperature, full uint16 errors, and current in six-word groups already have public getters. **Current was already implemented and was rechecked on hardware.**
- FC03/FC16 holding 0..17: angle/torque/speed settings. Added configured angle/torque getters; configured speed reading existed. Holding 18..29 stall threshold/time reading and writing existed; time 0 disables protection and physical time units are undocumented.
- Holding registers 30..35: stall hold current, six raw counts in 0..255. Read and write via the legacy `get_stall_hold_torques` / `set_stall_hold_torques` names. Input registers at the same addresses return measured current.
- Holding 36 selects tactile sensors; inputs 56/57 report selection/geometry and cells start at 58. The sheet's end address 122 contradicts 12×6; firmware 2.4.5 supports all 72 cells through 129, covered by SDK/emulator/hardware reads.
- Inputs 154..163 decode DOF, structural revision, serial components, side at 159, firmware and PCB revision. Added named fields and provisional layout recognition; no globally unique product code is inferred.
- Clearing, saving, calibration, address changes and baud changes remain unsupported because they are undefined or explicitly unavailable in this protocol.

## O6

- FC04 inputs 0..29: six-word groups for angle, torque, measured speed, raw temperature and complete errors already have getters.
- FC16 holding 0..17: angle/torque/speed writes existed. FC03 is not documented, so configured reads remain unsupported; inputs 30..35 must not be used as L6 current.
- Holding 18 selects tactile data, inputs 45/46 report selection/geometry, cells start at 47. Dynamic geometry, chunks up to 125 words, atomic full publication and errors were implemented. Hardware reports five 10×4 matrices.
- Inputs 30..44 separately decode DOF, hand version, serial components, side at 35, hardware/software/mechanical versions. Added named fields and provisional recognition. Hand version 4 differs from mechanical version 0.4.1.
- Holding 19 baud selection remains unavailable: its definition conflicts with the header's unsupported status. The SDK uniformly disallows device baudrate changes and never writes this register.
- Current, protection, fault bits, clearing, saving, calibration and slave changes are undocumented and remain unsupported.

## L20

Joint blocks contain 30 wire slots mapped to the same 16 public joints. Bulk writes put zero in reserved actuator slots.

- Holding 0..29 angles and 30..59 speeds had writes and input feedback. Added configured angle reading alongside configured speeds.
- Added holding/input 60..89 torque via `set_torques/get_torques/get_configured_torques`.
- Input faults 90..119 existed. Added holding clears through `clear_faults()`, writing 1 only for active joints, without an implicit save.
- Input temperature 120..149 existed. Added holding threshold getters/setters. The DOCX defines writable thresholds, whereas parts of the workbook label them reserved. Actual holding readback resembles live temperature; protection and persistence are unverified.
- Added input current 150..179 and holding limits at the same addresses. Values remain raw; zero feedback does not establish calibrated current measurement.
- Added inputs 180..199: normal force, tangential force, direction and proximity delta, five words each, through `get_force("fns", "fts", "fds", "px")`. Matrix data remains `fn`; defaults still request `fn`+`fns`. No matrix summation, physical conversion, or other model's direction sentinels are applied.
- Inputs 200..205 preserve three opaque versions privately, omitted from public identity until their encoding is confirmed; 206..211 are reserved. Inputs 212..222 preserve UID; only complete known factory codes verify model/side/serial.
- Holding selector 198, size 199 and input selector/size/cells 223..320 already support five-finger matrix reads and optional `modbus_matrix_size`.

## Validation scope

On 2026-12-08 at 115200 8N1, discovery identified L6 left slave 40 on ttyUSB0, L20 right slave 1 on ttyUSB1, and O6 left slave 40 on ttyUSB2 in 7.47 seconds. Discovery sent FC04 only. Candidate-created devices passed identity, new getters and full five-finger matrices with zero faults; sessions closed.

New torque/protection/temperature/clearing writes have emulator coverage only. Emulator tests verify that all three profiles reject baudrate changes. Zero current/tactile values do not establish sensor installation or calibration. Reserved, undefined and conflicting entries are explicitly retained as such.
