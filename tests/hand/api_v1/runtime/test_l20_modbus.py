"""Public SDK against a serial RTU slave emulator, with no physical hardware."""

from __future__ import annotations

import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing

import pytest

from linkerbot_hand import (
    CommandStage,
    Confidence,
    DataOrigin,
    DeviceConfig,
    DeviceFaultError,
    DeviceNotReadyError,
    ErrorCode,
    HandDevice,
    IdentityMismatchError,
    PollingPlan,
    ProtocolError,
    ProtocolKind,
    TelemetrySemantic,
    TimeoutError,
    TransportKind,
    ValidationError,
)
from linkerbot_hand.api import AngleFeedbackPolicy
from linkerbot_hand.api._readings import L20ModbusFaultStatus
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import CommandSemantic
from linkerbot_hand.conversion import percent_to_raw_angles, raw_angles_to_percent
from linkerbot_hand.protocols.l20.modbus import L20_LAYOUT
from linkerbot_transport.modbus import ModbusRTUTransport, crc16
from linkerbot_transport.rs485 import SerialConfig
from tests.hand.api_v1.sample_contract import native_sample

from .test_l6_modbus import L6Slave
from .test_o6_modbus import O6Slave


def frame(payload: bytes) -> bytes:
    return payload + crc16(payload).to_bytes(2, "little")


class RegisterSlave:
    """Two independent slaves on one serial port; target != live position."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.writes: list[tuple[int, int, int, int]] = []
        self.holding = {slave: [0] * 200 for slave in (1, 2)}
        self.inputs = {slave: list(range(321)) for slave in (1, 2)}
        for slave in (1, 2):
            self.inputs[slave][90:120] = [0] * 30
            self.inputs[slave][212:223] = [0x4100 + slave] * 11
        self.closed = False
        self.fail_address: int | None = None
        self.drop_address: int | None = None
        self.wrong_sensor = False
        self.actual_matrix_size: int | None = None
        self.matrix_cell_value: int | None = None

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
        slave, function, address, quantity = struct.unpack(">BBHH", data[:6])
        with self.lock:
            self.writes.append((slave, function, address, quantity))
            if address == self.drop_address:
                return len(data)
            if address == self.fail_address:
                response = bytes((slave, function | 0x80, 2))
            elif function in (3, 4):
                if function == 4 and address == 223:
                    sensor = self.holding[slave][198]
                    size = (
                        self.actual_matrix_size
                        if self.actual_matrix_size is not None
                        else self.holding[slave][199] or 0x23
                    )
                    actual = 0 if self.wrong_sensor else sensor
                    cell = (
                        sensor
                        if self.matrix_cell_value is None
                        else self.matrix_cell_value
                    )
                    values = ([actual, size] + [cell] * 96)[:quantity]
                else:
                    registers = self.holding if function == 3 else self.inputs
                    values = registers[slave][address : address + quantity]
                response = bytes((slave, function, len(values) * 2)) + struct.pack(
                    f">{len(values)}H", *values
                )
            else:
                values = (
                    (quantity,)
                    if function == 6
                    else struct.unpack(f">{quantity}H", data[7:-2])
                )
                self.holding[slave][address : address + len(values)] = values
                response = data[:6]
            self.buffer.extend(frame(response))
        return len(data)

    def close(self):
        self.closed = True


def make_hand(slave=None, *, slave_id=1, matrix_size=None):
    slave = RegisterSlave() if slave is None else slave
    transport = ModbusRTUTransport("emulated", serial_factory=lambda _: slave)
    hand = HandDevice(
        model="L20",
        side="right",
        protocol="modbus_rtu",
        transport=transport,
        config=DeviceConfig(
            command_rate_hz=20,
            modbus_slave_id=slave_id,
            modbus_matrix_size=matrix_size,
            transaction_timeout_s=0.05,
        ),
    )
    return hand, slave, transport


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.002)


@pytest.mark.parametrize("side", ("left", "right"))
def test_profile_is_extensible_and_does_not_inherit_unverified_can_features(side):
    caps = get_declared_capabilities("L20", side=side, protocol="modbus_rtu")
    assert caps.protocol is ProtocolKind.MODBUS_RTU
    assert caps.transport.kind is TransportKind.RS485
    assert not caps.identity.verified
    assert caps.command(CommandSemantic.CURRENT_LIMITS) is not None
    assert caps.telemetry_channel(TelemetrySemantic.CURRENTS) is not None
    assert caps.operations.clear_faults
    for joint in caps.joints:
        mapping = joint.percent_mapping
        assert mapping is not None
        assert (mapping.raw_at_zero, mapping.raw_at_hundred) == (0, 255)
        assert (mapping.zero_label, mapping.hundred_label) == (
            "protocol_minimum",
            "protocol_maximum",
        )
        assert mapping.confidence is Confidence.DOCUMENTED
    assert all(j.physical_angle_mapping is None for j in caps.joints)
    assert caps.command(CommandSemantic.ANGLES).percent_mappings == tuple(
        joint.percent_mapping for joint in caps.joints
    )
    can = get_declared_capabilities("L20", side=side)
    assert caps.joint_names == can.joint_names
    assert can.joints[0].percent_mapping.zero_label == "toward_index_finger"
    assert not caps.command(CommandSemantic.ANGLES).returns_current_state
    assert L20_LAYOUT.offsets == (
        5,
        0,
        10,
        25,
        6,
        11,
        26,
        7,
        12,
        27,
        8,
        13,
        28,
        9,
        14,
        29,
    )
    with pytest.raises(ValidationError):
        get_declared_capabilities("O30", side="right", protocol="modbus_rtu")
    with pytest.raises(ValidationError):
        get_declared_capabilities(
            "L20", side="right", protocol="modbus_rtu", transport_kind="can"
        )


@pytest.mark.parametrize(
    "options",
    [
        {"modbus_slave_id": 0},
        {"modbus_slave_id": 248},
        {"modbus_slave_id": True},
        {"modbus_matrix_size": (0, 6)},
        {"modbus_matrix_size": (15, 15)},
        {"modbus_matrix_size": [12, 6]},
    ],
)
def test_modbus_configuration_rejects_invalid_endpoint_or_matrix(options):
    with pytest.raises(ValidationError):
        DeviceConfig(**options)


def test_open_reads_baseline_and_keeps_model_and_side_unverified():
    hand, slave, transport = make_hand()
    assert slave.writes == []
    with closing(hand.open()):
        assert hand.get_health().connected
        assert not hand.get_health().identity_verified
        assert not hand._get_profile().identity.verified
        sample = hand.get_snapshot().angles
        assert sample.raw == L20_LAYOUT.offsets
        assert sample.percent is sample.rad is None
        explicit = hand.get_angles(timeout=1, formats=("percent",))
        assert explicit.percent == pytest.approx(
            tuple(value * 100 / 255 for value in sample.raw)
        )
        assert slave.writes[:3] == [(1, 4, 200, 23), (1, 4, 0, 30), (1, 4, 90, 30)]
        info = hand.get_device_info(timeout=1)
        assert info.serial_number is None and info.reported_side is None
        assert info.pcb_version is None
        assert native_sample(info).pcb_version.text.startswith("raw:")
        assert len(info.raw_identity) == 46
    assert slave.closed
    assert not transport.get_health().connected


@pytest.mark.parametrize(
    ("config", "expected_rate"),
    [
        (None, DeviceConfig().command_rate_hz),
        (DeviceConfig(modbus_slave_id=2), DeviceConfig().command_rate_hz),
        (DeviceConfig(command_rate_hz=20, modbus_slave_id=2), 20),
    ],
)
def test_endpoint_configuration_preserves_command_admission_rate(config, expected_rate):
    from linkerbot_hand.api._device_core import _default_runtime_factory

    captured = []

    def runtime_factory(**kwargs):
        captured.append(kwargs["config"].command_rate_hz)
        return _default_runtime_factory(**kwargs)

    slave = RegisterSlave()
    hand = HandDevice(
        model="L20",
        side="right",
        protocol="modbus_rtu",
        transport=ModbusRTUTransport("defaults", serial_factory=lambda _: slave),
        config=config,
        runtime_factory=runtime_factory,
    )
    with closing(hand.open()):
        assert captured == [expected_rate]


def test_modbus_software_protection_has_no_can_automatic_clear_description():
    hand, slave, _ = make_hand()
    slave.inputs[1][90:120] = [0xC2] * 30
    with closing(hand.open()):
        sample = hand.get_faults(timeout=1)
        for status in native_sample(sample).statuses:
            assert type(status) is L20ModbusFaultStatus
            assert status.raw == 0xC2
            assert status.soft_rotor_lock and status.software_over_current
            assert status.over_current and status.motor_communication_abnormal
            assert status.descriptions == (
                "Motor communication abnormal",
                "Software overcurrent or equivalent protection",
                "Overcurrent",
            )


def test_write_ack_does_not_publish_target_as_measured_angles_and_reads_are_distinct():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_snapshot().angles
        target = tuple(range(100, 116))
        assert hand.set_angles(target).wait(1) is CommandStage.ACKNOWLEDGED
        assert L20_LAYOUT.decode(tuple(slave.holding[1][:30])) == target
        assert slave.holding[1][1:5] == [0, 0, 0, 0]
        assert hand.get_snapshot().angles.raw == previous.raw
        assert hand.get_snapshot().angles.meta.sequence == previous.meta.sequence
        assert hand.get_angles(timeout=1).raw == L20_LAYOUT.offsets
        assert hand.set_speeds((123,) * 16).wait(1) is CommandStage.ACKNOWLEDGED
        configured = hand.get_configured_speeds(timeout=1)
        measured = hand.get_speeds(timeout=1)
        assert configured.raw == (123,) * 16
        assert (
            native_sample(configured).meta.origin is DataOrigin.DEVICE_CONFIG_RESPONSE
        )
        assert measured.raw == tuple(i + 30 for i in L20_LAYOUT.offsets)
        assert native_sample(measured).meta.origin is DataOrigin.DEVICE_RESPONSE
        assert hand.set_current_limits((1,) * 16).wait(1) is CommandStage.ACKNOWLEDGED
        assert hand.clear_faults().wait(1) is CommandStage.ACKNOWLEDGED


@pytest.mark.parametrize("side", ("left", "right"))
def test_percent_feedback_round_trips_every_protocol_position(side):
    caps = get_declared_capabilities("L20", side=side, protocol="modbus_rtu")
    for raw in range(256):
        values = (raw,) * 16
        percent = raw_angles_to_percent(values, caps)
        assert percent == pytest.approx((raw * 100 / 255,) * 16)
        assert percent_to_raw_angles(percent, caps) == values


def test_percent_command_preserves_wire_order_and_only_reads_publish_feedback():
    hand, slave, _ = make_hand()
    percent = (0, 100, 50, 25, 75, 20, 40, 60, 80, 10, 30, 70, 90, 1, 99, 12.5)
    expected_raw = (
        0,
        255,
        128,
        64,
        191,
        51,
        102,
        153,
        204,
        26,
        77,
        179,
        230,
        3,
        252,
        32,
    )
    # Explicit wire order also checks that percentages pass through the same
    # 16-public-joint to 30-register mapping as raw commands.
    expected_wire = (
        255,
        0,
        0,
        0,
        0,
        0,
        191,
        153,
        77,
        3,
        128,
        51,
        204,
        179,
        252,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        64,
        102,
        26,
        230,
        32,
    )
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        assert hand.set_percent_angles(percent).wait(1) is CommandStage.ACKNOWLEDGED
        assert tuple(slave.holding[1][:30]) == expected_wire
        after_ack = hand.get_snapshot().angles
        assert after_ack.raw == before.raw and after_ack.percent == before.percent
        assert after_ack.meta.sequence == before.meta.sequence
        assert after_ack.meta.collected_at == before.meta.collected_at
        actual = hand.get_angles(timeout=1)
        assert actual.raw == before.raw
        assert actual.percent == before.percent
        assert native_sample(actual).meta.origin is DataOrigin.DEVICE_RESPONSE
        # Simulate measured positions changing independently of the write ACK.
        with slave.lock:
            slave.inputs[1][:30] = expected_wire
        actual = hand.get_angles(timeout=1, formats=("percent",))
        assert actual.raw == expected_raw
        assert actual.percent == pytest.approx(
            tuple(value * 100 / 255 for value in expected_raw)
        )
        assert actual.percent != percent  # Feedback reflects integer quantization.
        assert actual.rad is None
        assert native_sample(actual).meta.origin is DataOrigin.DEVICE_RESPONSE


def test_invalid_percent_targets_are_rejected_without_register_writes():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        requests = list(slave.writes)
        invalid = ((50,) * 15, (50,) * 17) + tuple(
            (value,) + (50,) * 15
            for value in (-0.1, 100.1, float("nan"), float("inf"), True, "50")
        )
        for values in invalid:
            with pytest.raises(ValidationError):
                hand.set_percent_angles(values)
        assert slave.writes == requests
        after = hand.get_snapshot().angles
        assert after.raw == before.raw and after.percent == before.percent
        assert after.meta.sequence == before.meta.sequence
        assert after.meta.collected_at == before.meta.collected_at


def test_device_exception_and_timeout_leave_last_complete_sample_intact():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_snapshot().angles
        slave.fail_address = 0
        with pytest.raises(DeviceFaultError) as caught:
            hand.get_angles(timeout=1)
        assert caught.value.cause.exception_code == 2
        slave.fail_address = None
        slave.drop_address = 0
        with pytest.raises(TimeoutError):
            hand.get_angles(timeout=1)
        assert hand.get_snapshot().angles.meta.sequence == previous.meta.sequence
        slave.drop_address = None
        assert hand.get_angles(timeout=1).meta.sequence == previous.meta.sequence + 1


@pytest.mark.parametrize("matrix_size", [None, (6, 3)])
def test_matrix_reads_actual_geometry_and_publishes_only_complete_five_finger_sample(
    matrix_size,
):
    hand, slave, _ = make_hand(matrix_size=matrix_size)
    with closing(hand.open()):
        sample = hand.get_force(timeout=2)
        rows, columns = matrix_size or (2, 3)
        assert len(sample.fn.raw) == 5
        assert native_sample(sample).matrix_shapes == ((rows, columns),) * 5
        assert sample.fn.raw == tuple(
            (index,) * (rows * columns) for index in range(1, 6)
        )
        assert not hasattr(sample, "tactile")
        slave.wrong_sensor = True
        with pytest.raises(ProtocolError, match="selector not ready"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == sample.meta.sequence


def test_polling_uses_queries_and_stops_cleanly():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        initial = hand.get_snapshot().angles.meta.sequence
        hand.start_polling(PollingPlan(angles_hz=10))
        wait_until(lambda: hand.get_snapshot().angles.meta.sequence > initial)
        hand.stop_polling()
        assert all(function in (3, 4) for _, function, _, _ in slave.writes)


@pytest.mark.parametrize("size", [0x00, 0x10, 0x01, 0xFF])
def test_invalid_matrix_dimensions_do_not_replace_complete_samples(size):
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_force(timeout=2)
        slave.actual_matrix_size = size
        with pytest.raises(ProtocolError, match="invalid matrix dimensions"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == previous.meta.sequence


@pytest.mark.parametrize("size", [0x23, 0xAB23])
def test_matrix_size_uses_only_low_byte_and_cells_preserve_unsigned_words(size):
    hand, slave, _ = make_hand()
    slave.actual_matrix_size = size
    slave.matrix_cell_value = 65535
    with closing(hand.open()):
        sample = hand.get_force(timeout=2)
        assert native_sample(sample).meta.within_declared_range
        assert native_sample(sample).matrix_shapes == ((2, 3),) * 5
        assert sample.fn.raw == ((65535,) * 6,) * 5
        capability = hand._get_profile().telemetry_channel(TelemetrySemantic.FORCE)
        assert capability.raw_encoding == "uint16_be"
        assert capability.raw_range is None


def test_requested_matrix_dimensions_must_be_confirmed_by_device():
    hand, slave, _ = make_hand(matrix_size=(6, 3))
    slave.actual_matrix_size = 0x23
    with closing(hand.open()):
        with pytest.raises(ProtocolError, match="dimensions have not applied"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force is None


def test_rejected_write_is_not_retried_or_published_as_state():
    hand, slave, _ = make_hand()
    with closing(hand.open()):
        previous = hand.get_snapshot().angles
        slave.fail_address = 0
        handle = hand.set_angles((100,) * 16)
        assert handle.wait(timeout=1) is CommandStage.FAILED
        assert handle.error is not None
        assert handle.error.code is ErrorCode.DEVICE_FAULT
        writes = [item for item in slave.writes if item[1] == 0x10]
        assert writes == [(1, 0x10, 0, 30)]
        assert slave.holding[1][:30] == [0] * 30
        assert hand.get_snapshot().angles.meta.sequence == previous.meta.sequence


def test_two_slaves_share_one_port_and_duplicate_slave_is_rejected():
    slave = RegisterSlave()
    opens = []

    def factory(config):
        opens.append(config)
        return slave

    def device(slave_id):
        return HandDevice(
            model="L20",
            side="right",
            protocol="modbus_rtu",
            transport=ModbusRTUTransport("shared", serial_factory=factory),
            config=DeviceConfig(command_rate_hz=20, modbus_slave_id=slave_id),
        )

    first, second, duplicate = device(1), device(2), device(1)
    try:
        first.open()
        second.open()
        assert len(opens) == 1
        with pytest.raises(DeviceNotReadyError, match="endpoint already"):
            duplicate.open()
        first.close()
        assert not slave.closed
        assert second.get_angles(timeout=1).meta.sequence > 0
    finally:
        duplicate.close()
        first.close()
        second.close()
    assert slave.closed


def test_mixed_l6_o6_l20_share_one_rtu_reader_and_keep_their_matrix_selectors():
    l20 = RegisterSlave()
    stations = {1: l20, 39: O6Slave(), 40: L6Slave()}
    write = l20.write

    def dispatch(data):
        unit = data[0]
        if unit == 1:
            return write(data)
        device = stations[unit]
        count = device.write(data)
        result = device.read(device.in_waiting)
        if result:
            with l20.lock:
                l20.buffer.extend(result)
        return count

    l20.write = dispatch
    opens = []

    def factory(config):
        opens.append(config)
        return l20

    def hand(model, side, station):
        return HandDevice(
            model=model,
            side=side,
            protocol="modbus_rtu",
            transport=ModbusRTUTransport("mixed-rtu", serial_factory=factory),
            config=DeviceConfig(modbus_slave_id=station, transaction_timeout_s=0.15),
        )

    def readers():
        return [t for t in threading.enumerate() if t.name == "modbus-rtu:mixed-rtu"]

    with ExitStack() as stack, ThreadPoolExecutor(3) as pool:
        hands = [
            stack.enter_context(closing(hand(model, side, address).open()))
            for model, side, address in (
                ("L6", "left", 40),
                ("O6", "right", 39),
                ("L20", "right", 1),
            )
        ]
        assert len(opens) == len(readers()) == 1
        futures = [pool.submit(h.get_force, timeout=2) for h in hands]
        for future, shape in zip(futures, ((12, 6), (10, 4), (2, 3)), strict=True):
            sample = future.result(3)
            assert native_sample(sample).matrix_shapes == (shape,) * 5
            assert [points[0] for points in sample.fn.raw] == [1, 2, 3, 4, 5]
    assert not readers()
    assert l20.closed


def test_rtu_round_timeout_leaves_no_partial_sample_and_keeps_later_reader():
    slave = RegisterSlave()
    hand = HandDevice(
        model="L20",
        side="right",
        protocol="modbus_rtu",
        transport=ModbusRTUTransport(
            "rtu-round-budget",
            serial_factory=lambda _: slave,
            late_response_guard_s=0.005,
        ),
        config=DeviceConfig(transaction_timeout_s=0.25),
    )
    with closing(hand.open()), ThreadPoolExecutor(2) as pool:
        original_write = slave.write
        first_read = threading.Event()
        first_selector = len(slave.writes)

        def drop_first_metadata(data):
            if data[1:4] == b"\x04\x00\xdf" and not first_read.is_set():
                with slave.lock:
                    slave.writes.append(struct.unpack(">BBHH", data[:6]))
                first_read.set()
                return len(data)
            return original_write(data)

        slave.write = drop_first_metadata
        short = pool.submit(hand.get_force, "fn", timeout=0.12)
        assert first_read.wait(0.5)
        later = pool.submit(hand.get_force, timeout=2)
        wait_until(lambda: hand._runtime._transactions.waiter_count == 2)
        with pytest.raises(TimeoutError):
            short.result(1)
        assert hand.get_snapshot().force is None
        assert slave.writes[first_selector:] == [(1, 6, 198, 1), (1, 4, 223, 98)]
        assert later.result(3).fn.raw[4][0] == 5


def test_reconnect_uses_opaque_uid_evidence_without_parsing_model():
    slave = RegisterSlave()
    hand, _, _ = make_hand(slave)
    with closing(hand.open()):
        slave.inputs[1][212] ^= 1
        with pytest.raises(IdentityMismatchError):
            hand.recover(timeout=2)


def test_observed_l20_uid_encoding_reports_model_side_and_serial():
    # Captured from the real right-hand L20 on 2026-12-07. Modbus register
    # numbers are BE on wire, while the two ASCII bytes within each word are LE.
    slave = RegisterSlave()
    slave.inputs[1][212:223] = [
        18508,
        12884,
        11568,
        12592,
        11569,
        13618,
        11571,
        11602,
        11586,
        11569,
        68,
    ]
    hand, _, _ = make_hand(slave)
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        assert info.product_code == "LHT20-011-253-R-B-1-D"
        assert info.serial_number == "253"
        assert info.reported_side.value == "right"
        assert info.sensor_variant == "B"
        assert hand._get_profile().identity.verified
        assert hand.get_health().identity_verified
        # Versions are independent evidence; keep their unresolved encoding raw.
        assert info.firmware_version is None
        assert native_sample(info).firmware_version.text.startswith("raw:")
        assert hand.get_device_info(timeout=1).product_code == info.product_code
        hand.recover(timeout=2)
        assert hand.get_device_info(timeout=1).product_code == info.product_code


def test_recognized_uid_side_conflict_is_rejected_before_baseline():
    slave = RegisterSlave()
    data = b"LHT20-011-253-L-B-1-D".ljust(22, b"\0")
    slave.inputs[1][212:223] = [
        int.from_bytes(data[i : i + 2], "little") for i in range(0, 22, 2)
    ]
    hand, _, _ = make_hand(slave)
    try:
        with pytest.raises(IdentityMismatchError, match="side"):
            hand.open()
        assert slave.writes == [(1, 4, 200, 23)]
    finally:
        hand.close()


@pytest.mark.parametrize(
    "data",
    [
        b"LHT20-011-253",
        b"LHT20-011-253-?-B-1-D",
        b"UNKNOWN-011-253-R",
        b"LHT20-011\0-253-R-B",
        b"\xff" * 22,
        b"\0" * 22,
    ],
)
def test_unknown_or_incomplete_uid_encoding_keeps_configured_identity_unverified(data):
    data = data.ljust(22, b"\0")
    slave = RegisterSlave()
    slave.inputs[1][212:223] = [
        int.from_bytes(data[i : i + 2], "little") for i in range(0, 22, 2)
    ]
    hand, _, _ = make_hand(slave)
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        assert info.product_code is None and info.reported_side is None
        assert not hand.get_health().identity_verified


def test_command_response_timeout_starts_after_request_wire_time():
    class SlowWireSlave(RegisterSlave):
        def __init__(self):
            super().__init__()
            self.timers = []

        def write(self, data):
            written = super().write(data)
            if data[1] == 0x10:
                with self.lock:
                    response = bytes(self.buffer)
                    self.buffer.clear()

                def reply():
                    with self.lock:
                        self.buffer.extend(response)

                # 69 bytes take about 72ms at 9600 8N1. Reply 20ms after
                # transmission, within the configured 50ms response window.
                timer = threading.Timer(len(data) * 10 / 9600 + 0.02, reply)
                self.timers.append(timer)
                timer.start()
            return written

    slave = SlowWireSlave()
    hand = HandDevice(
        model="L20",
        side="right",
        protocol="modbus_rtu",
        transport=ModbusRTUTransport(
            SerialConfig("slow-wire", baudrate=9600), serial_factory=lambda _: slave
        ),
        config=DeviceConfig(transaction_timeout_s=0.05, command_rate_hz=20),
    )
    try:
        hand.open()
        previous = hand.get_snapshot().angles
        assert hand.set_angles((100,) * 16).wait(1) is CommandStage.ACKNOWLEDGED
        assert hand.get_snapshot().angles.meta.sequence == previous.meta.sequence
    finally:
        hand.close()
        for timer in slave.timers:
            timer.cancel()
            timer.join(1)


def test_configured_matrix_size_reduces_registers_transferred():
    hand, slave, _ = make_hand(matrix_size=(6, 3))
    with closing(hand.open()):
        sample = hand.get_force(timeout=2)
        assert native_sample(sample).matrix_shapes == ((6, 3),) * 5
        reads = [item for item in slave.writes if item[1:3] == (4, 223)]
        assert reads == [(1, 4, 223, 20)] * 5


@pytest.mark.parametrize("matrix_size", [None, (6, 3)])
def test_matrix_read_yields_to_angles_only_between_complete_fingers(
    monkeypatch, matrix_size
):
    hand, slave, _ = make_hand(matrix_size=matrix_size)
    with closing(hand.open()):
        original_write = slave.write
        handle = None
        snapshots = []

        def write(data):
            nonlocal handle
            slave_id, function, address, _quantity = struct.unpack(">BBHH", data[:6])
            if function == 6 and address == 198:
                snapshots.append(hand.get_snapshot().force)
            written = original_write(data)
            if function == 4 and address == 223 and slave.holding[slave_id][198] == 1:
                hand.start_polling(
                    PollingPlan(
                        angles_hz=100,
                        angle_feedback=AngleFeedbackPolicy.QUERY_ONLY,
                    )
                )
                handle = hand.set_angles((42,) * 16)
            return written

        monkeypatch.setattr(slave, "write", write)
        first = len(slave.writes)
        force = hand.get_force(timeout=2)
        assert handle is not None
        assert handle.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        hand.stop_polling()
        requests = slave.writes[first:]
        select_first = requests.index((1, 6, 198, 1))
        select_second = requests.index((1, 6, 198, 2))
        between = requests[select_first + 1 : select_second]
        count = 98 if matrix_size is None else 20
        read_first = between.index((1, 4, 223, count))
        # Keep sensor selection/size/read together; only complete finger data
        # may yield to another transaction before selecting the next finger.
        assert all(item[2] in (199, 223) for item in between[: read_first + 1])
        assert (1, 16, 0, 30) in between[read_first + 1 :]
        assert (1, 4, 0, 30) in between[read_first + 1 :]
        assert len(snapshots) == 5
        assert all(sample is None for sample in snapshots)
        assert len(force.fn.raw) == 5
        assert force.meta.sequence == 1
