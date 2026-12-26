"""O6 RS485 V1.0 public API against an FC04/FC16-only byte-level slave."""

from __future__ import annotations

import struct
import threading
import time
from contextlib import closing

import pytest

from linkerbot_hand import (
    CommandStage,
    DataOrigin,
    DeviceConfig,
    DeviceFaultError,
    HandDevice,
    IdentityMismatchError,
    PollingPlan,
    ProtocolError,
    ProtocolKind,
    TelemetrySemantic,
    TimeoutError,
    TransportKind,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import CommandSemantic
from linkerbot_transport.modbus import ModbusRTUTransport, crc16
from tests.hand.api_v1.sample_contract import native_sample


class O6Slave:
    def __init__(self):
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.inputs = {slave: list(range(45)) for slave in (39, 40)}
        self.holding = {slave: [0] * 20 for slave in (39, 40)}
        for slave, side in ((39, ord("R")), (40, ord("L"))):
            self.inputs[slave][24:30] = [0] * 6
            # Captured complete identity; hardware 3.0.0 != firmware 3.1.3.
            self.inputs[slave][30:45] = [6, 4, 8, 3, 1, side, 3, 0, 0, 3, 1, 3, 0, 4, 1]
        self.geometry = {sensor: 0xA4 for sensor in range(1, 6)}
        self.selected = {39: 0, 40: 0}
        self.requests = []
        self.fail = None
        self.drop = None
        self.wrong_sensor = None
        self.bad_cell = False
        self.fail_data_sensor = None
        self.on_write = None
        self.closed = False

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.buffer)

    def read(self, size=1):
        with self.lock:
            data = bytes(self.buffer[:size])
            del self.buffer[:size]
            return data

    def reset_input_buffer(self):
        with self.lock:
            self.buffer.clear()

    def write(self, data):
        assert crc16(data[:-2]) == int.from_bytes(data[-2:], "little")
        slave, fc, address, quantity = struct.unpack(">BBHH", data[:6])
        with self.lock:
            self.requests.append((slave, fc, address, quantity))
            sensor = self.selected[slave]
            if self.drop == (fc, address):
                return len(data)
            if self.fail == (fc, address) or (
                address >= 47 and sensor == self.fail_data_sensor
            ):
                body = bytes((slave, fc | 0x80, 2))
            elif fc == 4:
                if address == 45:
                    assert quantity == 2  # metadata must precede data length
                    values = [
                        0 if self.wrong_sensor == sensor else sensor,
                        self.geometry[sensor],
                    ]
                elif address >= 47:
                    dimensions = self.geometry[sensor]
                    cells = ((dimensions >> 4) & 15) * (dimensions & 15)
                    offset = address - 47
                    assert 1 <= quantity <= 125 and offset + quantity <= cells
                    values = [
                        (sensor + i) % 256 for i in range(offset, offset + quantity)
                    ]
                    if self.bad_cell:
                        values[-1] = 256
                else:
                    values = self.inputs[slave][address : address + quantity]
                body = bytes((slave, fc, len(values) * 2)) + struct.pack(
                    f">{len(values)}H", *values
                )
            elif fc == 16:
                values = struct.unpack(f">{quantity}H", data[7:-2])
                assert address in (0, 6, 12, 18)
                assert quantity == (1 if address == 18 else 6)
                self.holding[slave][address : address + quantity] = values
                if address == 18:
                    self.selected[slave] = values[0]
                body = data[:6]
            else:
                body = bytes((slave, fc | 0x80, 1))
            self.buffer.extend(body + crc16(body).to_bytes(2, "little"))
        if self.on_write is not None:
            self.on_write(slave, fc, address, quantity)
        return len(data)

    def close(self):
        self.closed = True


def make_hand(slave=None, *, side="left", slave_id=40, **config):
    slave = slave or O6Slave()
    transport = ModbusRTUTransport("o6-emulator", serial_factory=lambda _: slave)
    hand = HandDevice(
        model="O6",
        side=side,
        protocol="modbus_rtu",
        transport=transport,
        config=DeviceConfig(
            modbus_slave_id=slave_id, transaction_timeout_s=0.05, **config
        ),
    )
    return hand, slave, transport


def test_profile_excludes_unrelated_can_and_l6_operations():
    caps = get_declared_capabilities("O6", side="left", protocol="modbus_rtu")
    assert (
        caps.protocol is ProtocolKind.MODBUS_RTU
        and caps.transport.kind is TransportKind.RS485
    )
    assert caps.joint_names == (
        "thumb_flex",
        "thumb_abd",
        "index",
        "middle",
        "ring",
        "pinky",
    )
    for semantic in (
        CommandSemantic.CURRENT_LIMITS,
        CommandSemantic.ACCELERATIONS,
        CommandSemantic.STALL_THRESHOLDS,
    ):
        assert caps.command(semantic) is None
    for semantic in (
        TelemetrySemantic.CURRENTS,
        TelemetrySemantic.CONFIGURED_SPEEDS,
        TelemetrySemantic.STALL_DETECTION_TIMES,
    ):
        assert caps.telemetry_channel(semantic) is None
    assert caps.stall_protection is None
    assert not caps.operations.clear_faults and not caps.operations.save_parameters
    assert (
        caps.telemetry_channel(TelemetrySemantic.TEMPERATURES).raw_range.maximum == 70
    )
    assert caps.telemetry_channel(TelemetrySemantic.TEMPERATURES).raw_unit == "count"
    assert not caps.telemetry_channel(TelemetrySemantic.FAULTS).decoded_statuses


@pytest.mark.parametrize(("side", "slave_id"), [("left", 40), ("right", 39)])
def test_identity_decodes_all_three_version_triplets_without_inventing_model_evidence(
    side, slave_id
):
    hand, slave, transport = make_hand(side=side, slave_id=slave_id)
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        assert info.pcb_version.text == "3.0.0"
        assert info.firmware_version.text == "3.1.3"
        assert info.mechanical_version.text == "0.4.1"
        assert (
            info.firmware_version.major,
            info.firmware_version.minor,
            info.firmware_version.patch,
        ) == (3, 1, 3)
        assert info.reported_side.value == side and info.serial_number == "8-3-1"
        assert len(info.raw_identity) == 30
        assert hand.get_health().identity_verified
        assert info.identification_method == "modbus_direction_register:35"
        assert info.degrees_of_freedom == 6
        assert info.serial_number_parts == (8, 3, 1)
        assert slave.requests[:3] == [
            (slave_id, 4, 30, 15),
            (slave_id, 4, 0, 6),
            (slave_id, 4, 24, 6),
        ]
        assert all(fc == 4 for _, fc, _, _ in slave.requests)
    assert slave.closed and not transport.get_health().connected


@pytest.mark.parametrize(
    ("offset", "value", "error"),
    [
        (0, 20, IdentityMismatchError),
        (5, ord("R"), IdentityMismatchError),
        (5, 0, ProtocolError),
    ],
)
def test_identity_mismatch_or_malformed_side_fails_before_baseline(
    offset, value, error
):
    hand, slave, _ = make_hand()
    slave.inputs[40][30 + offset] = value
    try:
        with pytest.raises(error):
            hand.open()
        assert slave.requests == [(40, 4, 30, 15)]
    finally:
        hand.close()


def test_matrix_size_configuration_rejected_without_io():
    slave = O6Slave()
    with pytest.raises(ValidationError, match="matrix size"):
        make_hand(slave, modbus_matrix_size=(10, 4))
    assert not slave.requests


@pytest.mark.parametrize(
    ("method", "address"), [("set_angles", 0), ("set_torques", 6), ("set_speeds", 12)]
)
def test_documented_commands_acknowledge_six_uint16_words_without_faking_measurements(
    method, address
):
    hand, slave, _ = make_hand()
    values = (0, 1, 127, 128, 254, 255)
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        assert getattr(hand, method)(values).wait(1) is CommandStage.ACKNOWLEDGED
        assert slave.requests[-1] == (40, 16, address, 6)
        assert tuple(slave.holding[40][address : address + 6]) == values
        assert hand.get_snapshot().angles.meta.sequence == before.meta.sequence
        with pytest.raises(ValidationError):
            getattr(hand, method)((256,) * 6)


@pytest.mark.parametrize(
    ("method", "address"),
    [
        ("get_angles", 0),
        ("get_torques", 6),
        ("get_speeds", 12),
        ("get_temperatures", 18),
        ("get_faults", 24),
    ],
)
def test_input_telemetry_has_no_config_or_can_unit_interpretation(method, address):
    hand, slave, _ = make_hand()
    slave.inputs[40][24] = 0x8001
    with closing(hand.open()):
        sample = getattr(hand, method)(timeout=1)
        assert native_sample(sample).raw == tuple(
            slave.inputs[40][address : address + 6]
        )
        assert slave.requests[-1] == (40, 4, address, 6)
        assert native_sample(sample).meta.origin is DataOrigin.DEVICE_RESPONSE
        if method == "get_faults":
            assert native_sample(sample).statuses == ()
            assert sample.fault_statuses == (("unknown_status",),) * 6


def test_temperature_outside_documented_range_is_retained_and_marked():
    hand, slave, _ = make_hand()
    slave.inputs[40][18] = 71
    with closing(hand.open()):
        sample = hand.get_temperatures(timeout=1)
        assert (
            sample.raw[0] == 71 and not native_sample(sample).meta.within_declared_range
        )


def test_percent_angles_use_documented_directions_without_physical_calibration():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        assert (
            hand.set_percent_angles((0, 100, 0, 100, 0, 100)).wait(1)
            is CommandStage.ACKNOWLEDGED
        )
        assert slave.holding[40][0:6] == [0, 255, 0, 255, 0, 255]
        assert all(j.physical_angle_mapping is None for j in hand._get_profile().joints)


def test_force_queries_actual_per_finger_geometry_and_never_uses_fc03_or_fc06():
    hand, slave, _ = make_hand()
    slave.geometry = {1: 0xA4, 2: 0xC6, 3: 0x23, 4: 0x11, 5: 0x64}
    with closing(hand.open()):
        sample = hand.get_force(timeout=2)
        assert len(sample.fn.raw) == 5
        for sensor, (shape, points) in enumerate(
            zip(native_sample(sample).matrix_shapes, sample.fn.raw, strict=True), 1
        ):
            rows, columns = slave.geometry[sensor] >> 4, slave.geometry[sensor] & 15
            assert shape == (rows, columns)
            assert points == tuple((sensor + i) % 256 for i in range(rows * columns))
        assert all(fc in (4, 16) for _, fc, _, _ in slave.requests)
        assert [r[3] for r in slave.requests if r[1:3] == (4, 47)] == [40, 72, 6, 1, 24]
        assert [r for r in slave.requests if r[1] == 16] == [(40, 16, 18, 1)] * 5


def test_large_matrix_is_split_at_modbus_read_limit_and_assembled_in_order():
    hand, slave, _ = make_hand()
    slave.geometry = dict.fromkeys(range(1, 6), 0xFF)
    with closing(hand.open()):
        sample = hand.get_force(timeout=2)
        for sensor, (shape, points) in enumerate(
            zip(native_sample(sample).matrix_shapes, sample.fn.raw, strict=True), 1
        ):
            assert shape == (15, 15)
            assert points == tuple((sensor + i) % 256 for i in range(225))
        assert [r[2:] for r in slave.requests if r[1] == 4 and r[2] >= 47] == [
            (47, 125),
            (172, 100),
        ] * 5


@pytest.mark.parametrize(
    "failure", ["selector", "dimensions", "cell", "exception", "timeout"]
)
def test_partial_force_failure_preserves_previous_batch_and_next_read_starts_fresh(
    failure,
):
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_force(timeout=2)
        error = ProtocolError
        if failure == "selector":
            slave.wrong_sensor = 5
        elif failure == "dimensions":
            slave.geometry[5] = 0x10
        elif failure == "cell":
            slave.bad_cell = True
        elif failure == "exception":
            slave.fail_data_sensor = 5
            error = DeviceFaultError
        else:
            slave.drop = (4, 47)
            error = TimeoutError
        with pytest.raises(error):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == previous.meta.sequence
        slave.wrong_sensor = slave.fail_data_sensor = slave.drop = None
        slave.geometry[5] = 0xA4
        slave.bad_cell = False
        assert hand.get_force(timeout=2).fn.raw == previous.fn.raw


def test_second_chunk_failure_cannot_publish_a_short_or_partial_matrix():
    hand, slave, _ = make_hand()
    slave.geometry = dict.fromkeys(range(1, 6), 0xFF)
    slave.fail = (4, 172)
    with closing(hand.open()):
        with pytest.raises(DeviceFaultError):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force is None


def test_angle_work_is_serviced_only_between_complete_fingers():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        handle = None

        def on_write(_slave, fc, address, _quantity):
            nonlocal handle
            if fc == 16 and address == 18 and slave.selected[40] == 2:
                handle = hand.set_angles((120,) * 6)

        slave.on_write = on_write
        hand.get_force(timeout=2)
        assert handle.wait(1) is CommandStage.ACKNOWLEDGED
        writes = slave.requests[3:]
        angle = writes.index((40, 16, 0, 6))
        assert writes[angle - 1] == (40, 4, 47, 40)
        assert writes[angle + 1] == (40, 16, 18, 1)


def test_unsupported_features_fail_without_writing_adjacent_tactile_or_baud_registers():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        for method in (
            hand.set_stall_thresholds,
            hand.set_stall_detection_times,
            hand.set_current_limits,
            hand.set_accelerations,
        ):
            with pytest.raises(UnsupportedOperationError):
                method((1,) * 6)
        for method in (hand.get_currents, hand.get_configured_speeds):
            with pytest.raises(UnsupportedOperationError):
                method(timeout=1)
        with pytest.raises(UnsupportedOperationError):
            hand.clear_faults()
        assert all(fc == 4 for _, fc, _, _ in slave.requests)


def test_rejected_write_is_not_retried_or_published_and_next_read_succeeds():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_snapshot().angles
        slave.fail = (16, 0)
        assert hand.set_angles((100,) * 6).wait(1) is CommandStage.FAILED
        assert [r for r in slave.requests if r[1] == 16] == [(40, 16, 0, 6)]
        assert hand.get_snapshot().angles.meta.sequence == previous.meta.sequence
        slave.fail = None
        assert hand.get_angles(timeout=1).raw == previous.raw


def test_recovery_accepts_firmware_upgrade_but_rejects_changed_hardware_or_serial():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        slave.inputs[40][41] = 4
        hand.recover(timeout=2)
        assert hand.get_device_info(timeout=1).firmware_version.text == "3.1.4"
        slave.inputs[40][32] += 1
        with pytest.raises(IdentityMismatchError):
            hand.recover(timeout=2)


def test_polling_reads_measurements_without_repeating_targets():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        initial = hand.get_snapshot().angles.meta.sequence
        hand.start_polling(PollingPlan(angles_hz=10, torques_hz=5))
        deadline = time.monotonic() + 2
        while hand.get_snapshot().angles.meta.sequence == initial:
            assert time.monotonic() < deadline
            time.sleep(0.005)
        hand.stop_polling()
        assert all(fc == 4 for _, fc, _, _ in slave.requests)
