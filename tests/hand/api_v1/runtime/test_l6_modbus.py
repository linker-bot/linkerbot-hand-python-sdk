"""Public L6 SDK over an independent byte-level Modbus slave emulator."""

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
    TelemetrySemantic,
    TimeoutError,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import CommandSemantic
from linkerbot_transport.modbus import ModbusRTUTransport, crc16
from tests.hand.api_v1.sample_contract import native_sample


class L6Slave:
    def __init__(self):
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.inputs = {slave: [0] * 164 for slave in (39, 40)}
        self.holding = {slave: [0] * 37 for slave in (39, 40)}
        for slave, side in ((39, ord("R")), (40, ord("L"))):
            self.inputs[slave][0:24] = list(range(24))
            self.inputs[slave][30:36] = list(range(30, 36))
            self.inputs[slave][154:164] = [6, 3, 1, 4, 1, side, 2, 4, 5, 1]
            self.holding[slave][12:18] = [170] * 6
        self.requests = []
        self.fail = None
        self.drop = None
        self.bad_sensor = None
        self.bad_cell = False
        self.dimensions = 0xC6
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
            if self.drop == (fc, address):
                return len(data)
            if self.fail == (fc, address):
                body = bytes((slave, fc | 0x80, 2))
            elif fc in (3, 4):
                if (fc, address) == (4, 56):
                    sensor = self.holding[slave][36]
                    actual = 0 if sensor == self.bad_sensor else sensor
                    cells = [sensor] * 70 + [254, 255]
                    if self.bad_cell:
                        cells[-1] = 256
                    values = ([actual, self.dimensions] + cells)[:quantity]
                else:
                    bank = self.holding if fc == 3 else self.inputs
                    values = bank[slave][address : address + quantity]
                body = bytes((slave, fc, len(values) * 2)) + struct.pack(
                    f">{len(values)}H", *values
                )
            else:
                assert fc in (6, 16)
                values = (
                    (quantity,)
                    if fc == 6
                    else struct.unpack(f">{quantity}H", data[7:-2])
                )
                self.holding[slave][address : address + len(values)] = values
                body = data[:6]
            self.buffer.extend(body + crc16(body).to_bytes(2, "little"))
        return len(data)

    def close(self):
        self.closed = True


def make_hand(slave=None, *, side="left", slave_id=40):
    slave = slave or L6Slave()
    transport = ModbusRTUTransport("l6-emulator", serial_factory=lambda _: slave)
    hand = HandDevice(
        model="L6",
        side=side,
        protocol="modbus_rtu",
        transport=transport,
        config=DeviceConfig(modbus_slave_id=slave_id, transaction_timeout_s=0.05),
    )
    return hand, slave, transport


def test_hand_releases_borrowed_rtu_without_closing_or_replacing_it():
    hand, slave, transport = make_hand()
    with closing(transport):
        transport.open()
        generation = transport.get_health().generation
        with closing(hand.open()):
            assert hand.get_angles(timeout=0.2).raw
            hand.recover(timeout=1)
            assert transport.get_health().generation == generation
        assert transport.get_health().connected
        assert not slave.closed
    assert slave.closed


def test_l6_profile_keeps_rs485_units_fault_codes_and_stall_rules_separate_from_can():
    caps = get_declared_capabilities("L6", side="left", protocol="modbus_rtu")
    assert caps.joint_names == (
        "thumb_flex",
        "thumb_abd",
        "index",
        "middle",
        "ring",
        "pinky",
    )
    assert all(j.physical_angle_mapping is None for j in caps.joints)
    assert not caps.operations.clear_faults and not caps.operations.save_parameters
    assert caps.stall_protection is None
    assert caps.operations.write_stall_protection
    assert not caps.operations.read_stall_protection
    assert caps.command(CommandSemantic.CURRENT_LIMITS) is None
    assert caps.command(CommandSemantic.STALL_HOLD_CURRENTS) is None
    times = caps.command(CommandSemantic.STALL_DETECTION_TIMES)
    assert times.raw_ranges[0].contains(0)
    assert "DISABLES" in times.raw_scale_note and "10 ms" not in times.raw_scale_note
    assert "position mode" not in caps.command(CommandSemantic.TORQUES).raw_scale_note
    faults = caps.telemetry_channel(TelemetrySemantic.FAULTS)
    assert not faults.decoded_statuses and faults.raw_range is None
    for semantic in (TelemetrySemantic.TEMPERATURES, TelemetrySemantic.CURRENTS):
        assert caps.telemetry_channel(semantic).raw_unit == "count"


@pytest.mark.parametrize(("side", "slave_id"), [("left", 40), ("right", 39)])
def test_open_reports_documented_side_and_versions_without_claiming_a_unique_model(
    side, slave_id
):
    hand, slave, transport = make_hand(side=side, slave_id=slave_id)
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        assert info.reported_side.value == side
        assert info.serial_number == "1-4-1"
        assert info.firmware_version.text == "2.4.5"
        assert (
            info.firmware_version.major,
            info.firmware_version.minor,
            info.firmware_version.patch,
        ) == (2, 4, 5)
        assert len(info.raw_identity) == 20
        assert hand.get_health().identity_verified
        assert info.identification_method == "modbus_direction_register:159"
        assert info.degrees_of_freedom == 6
        assert info.serial_number_parts == (1, 4, 1)
        assert slave.requests[:3] == [
            (slave_id, 4, 154, 10),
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
        (5, ord("?"), ProtocolError),
    ],
)
def test_wrong_or_malformed_identity_is_rejected_before_baseline(offset, value, error):
    slave = L6Slave()
    slave.inputs[40][154 + offset] = value
    hand, _, _ = make_hand(slave)
    try:
        with pytest.raises(error):
            hand.open()
        assert slave.requests == [(40, 4, 154, 10)]
    finally:
        hand.close()
    assert slave.closed


def test_l6_rejects_size_configuration_before_opening_transport():
    slave = L6Slave()
    with pytest.raises(ValidationError, match="matrix size"):
        HandDevice(
            model="L6",
            side="left",
            protocol="modbus_rtu",
            transport=ModbusRTUTransport("unused", serial_factory=lambda _: slave),
            config=DeviceConfig(modbus_matrix_size=(6, 3)),
        )
    assert not slave.requests


@pytest.mark.parametrize(
    ("method", "address"),
    [
        ("set_angles", 0),
        ("set_torques", 6),
        ("set_speeds", 12),
        ("set_stall_thresholds", 18),
        ("set_stall_detection_times", 24),
        ("set_stall_hold_torques", 30),
    ],
)
def test_documented_writes_are_six_words_and_ack_does_not_publish_measurements(
    method, address
):
    hand, slave, _ = make_hand()
    values = (0, 1, 2, 128, 254, 255)
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        assert getattr(hand, method)(values).wait(1) is CommandStage.ACKNOWLEDGED
        assert tuple(slave.holding[40][address : address + 6]) == values
        assert slave.requests[-1] == (40, 16, address, 6)
        assert hand.get_snapshot().angles.meta.sequence == before.meta.sequence
        with pytest.raises(ValidationError):
            getattr(hand, method)((256,) * 6)


@pytest.mark.parametrize(
    ("method", "fc", "address"),
    [
        ("get_angles", 4, 0),
        ("get_torques", 4, 6),
        ("get_speeds", 4, 12),
        ("get_temperatures", 4, 18),
        ("get_faults", 4, 24),
        ("get_currents", 4, 30),
        ("get_configured_speeds", 3, 12),
        ("get_stall_thresholds", 3, 18),
        ("get_stall_detection_times", 3, 24),
        ("get_stall_hold_torques", 3, 30),
        ("get_configured_angles", 3, 0),
        ("get_configured_torques", 3, 6),
    ],
)
def test_telemetry_uses_correct_register_space_and_preserves_raw_values(
    method, fc, address
):
    hand, slave, _ = make_hand()
    if method == "get_faults":
        slave.inputs[40][24] = 0x8001
    with closing(hand.open()):
        sample = getattr(hand, method)(timeout=1)
        bank = slave.inputs if fc == 4 else slave.holding
        assert native_sample(sample).raw == tuple(bank[40][address : address + 6])
        assert native_sample(sample).meta.origin is (
            DataOrigin.DEVICE_RESPONSE if fc == 4 else DataOrigin.DEVICE_CONFIG_RESPONSE
        )
        assert slave.requests[-1] == (40, fc, address, 6)
        if method == "get_faults":
            assert native_sample(sample).statuses == ()
            assert sample.fault_statuses == (("unknown_status",),) * 6


def test_force_reads_all_72_cells_including_registers_beyond_the_sheet_end():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        sample = hand.get_force(timeout=2)
        assert len(sample.fn.raw) == 5
        for sensor, (shape, points) in enumerate(
            zip(native_sample(sample).matrix_shapes, sample.fn.raw, strict=True), 1
        ):
            assert shape == (12, 6)
            flat = points
            assert flat == (sensor,) * 70 + (254, 255)
        assert [r for r in slave.requests if r[1:3] == (4, 56)] == [(40, 4, 56, 74)] * 5
        assert all(address == 36 for _, fc, address, _ in slave.requests if fc == 6)
        slave.bad_sensor = 5
        with pytest.raises(ProtocolError, match="selector"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == sample.meta.sequence


@pytest.mark.parametrize("dimensions", [0, 0x10, 0xD6, 0xFF])
def test_bad_force_geometry_preserves_the_last_complete_batch(dimensions):
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_force(timeout=2)
        slave.dimensions = dimensions
        with pytest.raises(ProtocolError, match="dimensions"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == previous.meta.sequence


def test_undocumented_cell_value_is_rejected_and_no_partial_batch_is_published():
    hand, slave, _ = make_hand()
    slave.bad_cell = True
    with closing(hand.open()):
        with pytest.raises(ProtocolError, match="matrix cells"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force is None


def test_device_exception_and_timeout_preserve_cache_and_failed_write_is_not_replayed():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_snapshot().angles
        slave.fail = (4, 0)
        with pytest.raises(DeviceFaultError):
            hand.get_angles(timeout=1)
        slave.fail = None
        slave.drop = (4, 0)
        with pytest.raises(TimeoutError):
            hand.get_angles(timeout=1)
        assert hand.get_snapshot().angles.meta.sequence == previous.meta.sequence
        slave.drop = None
        slave.fail = (16, 0)
        assert hand.set_angles((100,) * 6).wait(1) is CommandStage.FAILED
        assert [r for r in slave.requests if r[1] == 16] == [(40, 16, 0, 6)]
        with pytest.raises(UnsupportedOperationError):
            hand.set_current_limits((1,) * 6)


def test_recovery_accepts_firmware_upgrade_but_rejects_swapped_serial():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        slave.inputs[40][162] = 6
        hand.recover(timeout=2)
        assert hand.get_device_info(timeout=1).firmware_version.text == "2.4.6"
        slave.inputs[40][156] += 1
        with pytest.raises(IdentityMismatchError):
            hand.recover(timeout=2)


def test_polling_queries_without_sending_motion_commands():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        initial = hand.get_snapshot().angles.meta.sequence
        hand.start_polling(PollingPlan(angles_hz=10, current_hz=5))
        deadline = time.monotonic() + 2
        while hand.get_snapshot().angles.meta.sequence == initial:
            assert time.monotonic() < deadline
            time.sleep(0.005)
        hand.stop_polling()
        assert all(fc in (3, 4) for _, fc, _, _ in slave.requests)
