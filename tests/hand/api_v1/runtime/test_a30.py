"""A30 preview runtime contract, exercised without a physical hand."""

import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from linkerbot_hand import (
    CommandStage,
    DataOrigin,
    DeviceConfig,
    ErrorCode,
    HandDevice,
    HandSide,
    PollingPlan,
    TelemetrySemantic,
    TimeoutError,
    TransportKind,
    UnsupportedOperationError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.protocols.a30 import A30ProtocolBackend, codec
from linkerbot_hand.protocols.base import SamplePayload
from linkerbot_transport.canfd import CANFDMessage
from tests.hand.api_v1.sample_contract import (
    assert_force_matches_payloads,
    native_sample,
)

from .a30_fake import A30DeviceScript, ClassicA30Transport, ScriptedA30Transport
from .classic_can_fake import wait_until
from .o30_canfd_fake import SensorFinger

# The workbook fixes physical SI order; installed names come from the profile.
_INSTALLED_SLOTS = (0, *range(5, 25))
_SENSOR_NAMES = ("thumb", "index", "middle", "ring", "pinky")
_READS = (
    ("angles", 0x01, False, "angles"),
    ("configured_angles", 0x01, True, "configured_angles"),
    ("speeds", 0x02, False, "measured_speeds"),
    ("configured_speeds", 0x02, True, "configured_speeds"),
    ("configured_accelerations", 0x03, True, "configured_accelerations"),
    ("currents", 0x04, False, "currents"),
    ("current_limits", 0x04, True, "current_limits"),
    ("voltages", 0x05, False, "voltages"),
    ("voltage_limits", 0x05, True, "voltage_limits"),
    ("torques", 0x06, False, "torques"),
    ("torques_limits", 0x06, True, "torques_limits"),
    ("temperatures", 0x07, False, "temperatures"),
    ("temperature_limits", 0x07, True, "temperature_limits"),
    ("motion_times", 0x08, True, "motion_times"),
    ("stall_detection_times", 0x09, True, "stall_detection_times"),
    ("stall_thresholds", 0x0A, True, "stall_thresholds"),
    ("stall_hold_currents", 0x0B, True, "stall_hold_currents"),
    ("faults", 0x0C, False, "fault_statuses"),
)
_COMMANDS = (
    ("angles", "angles", 0x01),
    ("speeds", "configured_speeds", 0x02),
    ("accelerations", "configured_accelerations", 0x03),
    ("current_limits", "current_limits", 0x04),
    ("voltage_limits", "voltage_limits", 0x05),
    ("torques_limits", "torques_limits", 0x06),
    ("temperature_limits", "temperature_limits", 0x07),
    ("motion_times", "motion_times", 0x08),
    ("stall_detection_times", "stall_detection_times", 0x09),
    ("stall_thresholds", "stall_thresholds", 0x0A),
    ("stall_hold_currents", "stall_hold_currents", 0x0B),
)


def make_hand(script=None, *, classic=False, side=HandSide.RIGHT, link=None):
    script = script or A30DeviceScript(reported_side=side)
    peer = ClassicA30Transport(script) if classic else None
    if link is None:
        transport = peer if classic else ScriptedA30Transport(script)
    else:
        transport = link(script, classic_peer=peer)
    hand = HandDevice(
        model="A30",
        side=side,
        transport=transport,
        config=DeviceConfig(
            hop_request_id=script.request_id,
            hop_transport=TransportKind.CAN if classic else TransportKind.CAN_FD,
        ),
    )
    return script, peer if classic else transport, hand


def installed_values(hand, source):
    capabilities = hand._get_profile()
    return tuple(source[slot] for slot in codec.wire_slots(capabilities.joint_names))


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_open_uses_documented_identity_and_fixed_installed_slots(
    native_hand_link, classic, side
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic, side=side)
    assert not script.sent_messages
    try:
        hand.open()
        capabilities = hand._get_profile()
        assert capabilities.identity.verified
        assert hand.joint_names == capabilities.joint_names
        assert len(hand.joint_names) == 21
        assert codec.wire_slots(hand.joint_names) == _INSTALLED_SLOTS
        info = hand.get_snapshot().device_info
        assert info.model == info.product_code == "A30"
        assert info.protocol_name == "HOP" and info.protocol_version == "0.0.4"
        assert info.serial_number == "DEVICE-UID-A30"
        assert info.reported_side is side
        assert info.pcb_version.text == "IFACE V1.2.0"
        assert info.adapter_board_version.text == "ADAPTER V1.1.0"
        assert info.control_board_version.text == "CONTROL V0.9.0"
        assert info.firmware_version.text == script.application_version
        assert info.build_time == "2026-09-03 13:55:02"
        assert len(info.raw_identity) == 0xF9
        assert bytes((0x80, 0x25, 1)) in [
            bytes(message.data) for message in script.sent_messages
        ]
        queried = {message.data[0] & 0x7F for message in script.sent_messages}
        assert queried == {0x00, 0x01, 0x09, 0x0A, 0x0B, 0x0C, 0x41}
        assert not script.command_messages
        assert all(
            message.arbitration_id == script.request_id
            for message in script.sent_messages
        )
        assert hand.get_snapshot().angles.raw == installed_values(
            hand, script.actual[1]
        )
        assert len(hand.get_snapshot().fault_statuses.fault_statuses) == len(
            hand.joint_names
        )
    finally:
        hand.close()


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize("name,main_index,rts,snapshot_name", _READS)
def test_all_queries_select_actual_or_configured_view(
    native_hand_link, classic, name, main_index, rts, snapshot_name
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic)
    with closing(hand.open()):
        before = len(script.sent_messages)
        sample = getattr(hand, f"get_{name}")(timeout=2)
        source = (script.targets if rts else script.actual)[main_index]
        expected = installed_values(hand, source)
        assert native_sample(sample).raw == expected
        if name == "faults":
            assert sample.fault_statuses == ((),) * len(hand.joint_names)
        else:
            assert sample.raw == expected
        assert native_sample(sample).meta.origin is (
            DataOrigin.DEVICE_CONFIG_RESPONSE if rts else DataOrigin.DEVICE_RESPONSE
        )
        assert getattr(hand.get_snapshot(), snapshot_name).meta == sample.meta
        control = main_index | (0x80 if rts else 0)
        expected_requests = [bytes((control, 0, 36))]
        if classic:
            expected_requests = [
                bytes((control, start, min(5, 36 - start))) for start in range(0, 36, 5)
            ]
        assert [
            bytes(message.data) for message in script.sent_messages[before:]
        ] == expected_requests


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_configured_angles_are_independent_of_angle_feedback_and_polling(
    native_hand_link, classic
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic)
    # A captured 81 00 24 target has non-zero values only at SI 6 through 9.
    script.targets[1] = bytes(6) + b"\x90" * 4 + bytes(26)
    with closing(hand.open()):
        initial = hand.get_snapshot()
        assert initial.configured_angles is None
        target = hand.get_configured_angles(timeout=2)
        assert target.raw == (0, 0, 144, 144, 144, 144) + (0,) * 15
        assert target.unit == "count"
        assert hand.get_snapshot().angles == initial.angles

        updated = (*target.raw[:2], 145, *target.raw[3:])
        assert hand.set_angles(updated).wait(timeout=2) is CommandStage.ACKNOWLEDGED
        feedback = hand.get_snapshot()
        assert feedback.angles.raw == initial.angles.raw != updated
        assert feedback.configured_angles == target
        before = script.read_counts[(1, True)]
        hand.start_polling(PollingPlan(angles_hz=10))
        wait_until(lambda: hand.get_snapshot().angles.meta != feedback.angles.meta)
        hand.stop_polling()
        assert script.read_counts[(1, True)] == before
        assert hand.get_snapshot().configured_angles == target
        assert hand.get_configured_angles(timeout=2).raw == updated
        assert hand.get_snapshot().angles.raw == initial.angles.raw


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_temperature_conversion_reuses_reply_and_keeps_limits_and_cache_separate(
    native_hand_link,
    classic,
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic)
    script.actual[7] = bytes((0, 10, 25, 37, 100, 255) * 6)
    script.targets[7] = bytes([80] * 36)
    with closing(hand.open()):
        before = len(script.sent_messages)
        sample = hand.get_temperatures(timeout=2, formats=("raw", "fahrenheit"))
        assert len(script.sent_messages) - before == (8 if classic else 1)
        assert sample.raw == installed_values(hand, script.actual[7])
        assert sample.unit == "degree_celsius"
        assert sample.fahrenheit == pytest.approx(
            tuple(value * 1.8 + 32 for value in sample.raw)
        )
        assert set(sample.to_dict()) == {"raw", "meta", "unit", "fahrenheit"}

        cached = hand.get_snapshot().temperatures
        assert cached.raw is sample.raw and cached.meta == sample.meta
        assert cached.unit == "degree_celsius" and cached.fahrenheit is None
        assert set(cached.to_dict()) == {"raw", "meta", "unit"}

        limits = hand.get_temperature_limits(timeout=2)
        assert limits.raw == (80,) * 21 and limits.unit == "degree_celsius"
        assert set(limits.to_dict()) == {"raw", "meta", "unit"}
        assert hand.get_snapshot().temperatures is cached
        assert hand.get_snapshot().temperature_limits == limits

        default = hand.get_temperatures(timeout=2)
        assert default.raw == sample.raw
        assert default.unit == "degree_celsius" and default.fahrenheit is None
        assert set(default.to_dict()) == {"raw", "meta", "unit"}


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize("name,query,main_index", _COMMANDS)
def test_all_commands_zero_fill_physical_holes_and_preserve_actual_feedback(
    native_hand_link, classic, name, query, main_index
):
    script, transport, hand = make_hand(link=native_hand_link, classic=classic)
    with closing(hand.open()):
        capabilities = hand._get_profile()
        slots = codec.wire_slots(capabilities.joint_names)
        values = tuple((0, 1, 127, 254, 255)[index % 5] for index in range(len(slots)))
        before = hand.get_snapshot()
        actual = script.actual[main_index]
        previous_config = getattr(before, query if query != "angles" else "angles")
        count = len(script.command_messages)
        handle = getattr(hand, f"set_{name}")(values)
        assert handle.wait(timeout=2) is CommandStage.ACKNOWLEDGED
        messages = script.command_messages[count:]
        expected = bytearray(36)
        for slot, value in zip(slots, values):
            expected[slot] = value
        assert script.targets[main_index] == bytes(expected)
        assert script.actual[main_index] == actual
        rts = name != "angles"
        control = main_index | (0x80 if rts else 0)
        size = 5 if classic else 36
        assert [bytes(message.data) for message in messages] == [
            bytes((control, start, len(expected[start : start + size])))
            + expected[start : start + size]
            + (b"" if classic else b"\x00" * 9)
            for start in range(0, 36, size)
        ]
        assert handle.sent_frames == len(messages) == (8 if classic else 1)
        if classic:
            assert all(
                not message.is_fd and len(message.data) <= 8
                for message in transport.requests
            )
        else:
            assert len(messages[0].data) == 48
        cached = hand.get_snapshot()
        if name == "angles":
            assert cached.angles.raw == installed_values(hand, actual)
            assert cached.angles.raw != values
            assert cached.angles.meta.sequence == before.angles.meta.sequence + 1
            assert (
                native_sample(cached.angles).meta.origin
                is DataOrigin.DEVICE_COMMAND_FEEDBACK
            )
        else:
            assert cached.angles.meta == before.angles.meta
            assert getattr(cached, query) == previous_config
        sample = getattr(hand, f"get_{query}")(timeout=2)
        assert sample.raw == (
            installed_values(hand, actual) if name == "angles" else values
        )


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize(
    "raw,codes",
    [
        (0x20, ("actuator_reconnected",)),
        (0x10, ("unknown_fault",)),
        (0x30, ("actuator_reconnected", "unknown_fault")),
        (0x84, ("over_current", "actuator_offline")),
    ],
)
def test_faults_use_a30_bits_and_installed_joint_count(
    native_hand_link, classic, raw, codes
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic)
    with closing(hand.open()):
        # Holes contain unrelated fault bits and must never leak to the API.
        faults = bytearray([0xFF] * 36)
        for slot in codec.wire_slots(hand._get_profile().joint_names):
            faults[slot] = raw
        script.actual[0x0C] = bytes(faults)
        sample = hand.get_faults(timeout=2)
        assert sample.fault_statuses == (codes,) * len(hand.joint_names)
        assert len(native_sample(sample).statuses) == len(hand.joint_names)
        assert (
            hand.get_snapshot().fault_statuses.fault_statuses == sample.fault_statuses
        )
        if raw == 0x20:
            assert all(
                status.actuator_reconnected for status in native_sample(sample).statuses
            )
            assert all("执行器重新上线" in text[0] for text in sample.descriptions)


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_enabled_mapping_blocks_open_before_baseline_or_writes(
    native_hand_link, classic
):
    script = A30DeviceScript(mapping_enabled=True)
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    try:
        with pytest.raises(UnsupportedOperationError, match="mapping disabled"):
            hand.open()
        assert {message.data[0] & 0x7F for message in script.sent_messages} == {0, 0x41}
        assert not script.command_messages
        assert hand.get_snapshot().angles is None
        assert not hand.get_health().connected
    finally:
        hand.close()


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_recovery_rechecks_mapping_without_replaying_targets(classic):
    script, transport, hand = make_hand(classic=classic)
    with closing(hand.open()):
        script.mapping_enabled = True
        transport.current_dispatcher.disconnect()
        wait_until(lambda: not hand.get_health().connected)
        before = len(script.sent_messages)
        with pytest.raises(UnsupportedOperationError, match="mapping disabled"):
            hand.recover(timeout=2)
        assert bytes((0x80, 0x25, 1)) in [
            bytes(message.data) for message in script.sent_messages[before:]
        ]
        assert not script.command_messages
        assert not hand.get_health().connected


def test_native_recovery_cannot_reuse_previous_generation_mapping(native_hand_link):
    # The Classic peer stays on the wire as the SDK recovers its own session.
    script, _, hand = make_hand(link=native_hand_link, classic=True)
    with closing(hand.open()):
        assert hand.set_angles((123,) * len(hand.joint_names)).wait(timeout=2) is (
            CommandStage.ACKNOWLEDGED
        )
        script.mapping_enabled = True
        before = len(script.sent_messages)
        commands = len(script.command_messages)
        with pytest.raises(UnsupportedOperationError, match="mapping disabled"):
            hand.recover(timeout=2)
        assert {
            message.data[0] & 0x7F for message in script.sent_messages[before:]
        } == {0, 0x41}
        assert len(script.command_messages) == commands
        assert not hand.get_health().connected


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_identity_refresh_invalidates_mapping_and_blocks_numeric_reads(
    native_hand_link, classic
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic)
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        script.actual[1] = bytes([77] * codec.WIRE_SLOT_COUNT)
        script.mapping_enabled = True
        identity_start = len(script.sent_messages)
        with pytest.raises(UnsupportedOperationError, match="mapping disabled"):
            hand.get_device_info(timeout=2)
        assert bytes((0x80, 0x25, 1)) in [
            bytes(message.data) for message in script.sent_messages[identity_start:]
        ]
        numeric_start = len(script.sent_messages)
        with pytest.raises(
            UnsupportedOperationError, match="mapping has not been verified"
        ):
            hand.get_angles(timeout=2)
        assert len(script.sent_messages) == numeric_start
        cached = hand.get_snapshot().angles
        assert cached.raw == before.raw and cached.meta == before.meta
        assert not script.command_messages


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize(
    "identity_field,new_value,dropped_object",
    [
        ("device_uid", "REPLACED-A30", (0, 0x25)),
        ("application_version", "9.9.9", (0, 0x25)),
        ("device_uid", "REPLACED-A30", (0x41, 0x59)),
    ],
    ids=["replacement-device", "changed-firmware", "partial-replacement-identity"],
)
def test_changed_identity_and_timeout_block_numeric_io_until_reverified(
    native_hand_link,
    classic,
    identity_field,
    new_value,
    dropped_object,
):
    class DroppedIdentity(A30DeviceScript):
        drop_response = False

        def _read(self, main_index, sub_index, length, *, rts):
            if self.drop_response and (main_index, sub_index) == dropped_object:
                return ()
            return super()._read(main_index, sub_index, length, rts=rts)

    script = DroppedIdentity()
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    with closing(hand.open()):
        before = hand.get_snapshot()
        old_value = getattr(script, identity_field)
        setattr(script, identity_field, new_value)
        script.mapping_enabled = True
        script.drop_response = True
        identity_start = len(script.sent_messages)
        with pytest.raises(TimeoutError):
            hand.get_device_info(timeout=2)
        identity_requests = script.sent_messages[identity_start:]
        assert identity_requests
        assert (
            identity_requests[-1].data[0] & 0x7F,
            identity_requests[-1].data[1],
        ) == dropped_object

        numeric_start = len(script.sent_messages)
        for query in (hand.get_angles, hand.get_temperature_limits):
            with pytest.raises(
                UnsupportedOperationError, match="mapping has not been verified"
            ):
                query(timeout=2)
        for command in (hand.set_angles, hand.set_temperature_limits):
            handle = command((123,) * len(hand.joint_names))
            assert handle.wait(timeout=2) is CommandStage.FAILED
            error = handle.error
            assert error is not None and error.code is ErrorCode.UNSUPPORTED_OPERATION
            assert handle.sent_frames == 0
        assert len(script.sent_messages) == numeric_start
        assert not script.command_messages
        cached = hand.get_snapshot()
        assert cached.angles == before.angles
        assert cached.device_info == before.device_info

        # Return the original identity and verify its mapping before resuming.
        setattr(script, identity_field, old_value)
        script.mapping_enabled = False
        script.drop_response = False
        assert hand.get_device_info(timeout=2).serial_number == script.device_uid
        script.actual[1] = bytes([77] * codec.WIRE_SLOT_COUNT)
        assert hand.get_angles(timeout=2).raw == (77,) * len(hand.joint_names)
        handle = hand.set_angles((123,) * len(hand.joint_names))
        assert handle.wait(timeout=2) is CommandStage.ACKNOWLEDGED


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize(
    "dropped_main_index", [0x41, 0x00], ids=["identity", "mapping"]
)
def test_transient_identity_timeout_preserves_previously_verified_mapping(
    native_hand_link, classic, dropped_main_index
):
    class DroppedIdentity(A30DeviceScript):
        drop_identity = False

        def _read(self, main_index, sub_index, length, *, rts):
            if self.drop_identity and main_index == dropped_main_index:
                return ()
            return super()._read(main_index, sub_index, length, rts=rts)

    script = DroppedIdentity()
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        script.drop_identity = True
        identity_start = len(script.sent_messages)
        with pytest.raises(TimeoutError):
            hand.get_device_info(timeout=2)
        identity_requests = script.sent_messages[identity_start:]
        assert identity_requests
        assert {message.data[0] & 0x7F for message in identity_requests} == (
            {0x41} if dropped_main_index == 0x41 else {0x41, 0x00}
        )
        cached = hand.get_snapshot().angles
        assert cached.raw == before.raw and cached.meta == before.meta
        script.drop_identity = False
        script.actual[1] = bytes([77] * codec.WIRE_SLOT_COUNT)
        numeric_start = len(script.sent_messages)
        sample = hand.get_angles(timeout=2)
        assert sample.raw == installed_values(hand, script.actual[1])
        assert sample.meta.sequence == before.meta.sequence + 1
        handle = hand.set_angles((123,) * len(hand.joint_names))
        assert handle.wait(timeout=2) is CommandStage.ACKNOWLEDGED
        assert hand.get_snapshot().angles.raw == sample.raw
        assert hand.get_snapshot().angles.meta.sequence == sample.meta.sequence + 1
        # Numeric traffic resumes directly, without a second identity/mapping read.
        assert all(
            message.data[0] == 0x01 for message in script.sent_messages[numeric_start:]
        )


def test_late_replacement_identity_faults_the_device_after_the_caller_times_out(
    native_hand_link,
):
    received_field = Event()
    release_field = Event()

    class SlowIdentity(A30DeviceScript):
        hold_field = False

        def _read(self, main_index, sub_index, length, *, rts):
            if self.hold_field and (main_index, sub_index) == (0x41, 0xF1):
                received_field.set()
                assert release_field.wait(1)
            return super()._read(main_index, sub_index, length, rts=rts)

    script = SlowIdentity()
    _, _, hand = make_hand(script, link=native_hand_link)
    with closing(hand.open()), ThreadPoolExecutor(max_workers=1) as callers:
        script.device_uid = "REPLACED-A30"
        script.hold_field = True
        refreshing = callers.submit(hand.get_device_info, timeout=0.08)
        try:
            assert received_field.wait(1)
            with pytest.raises(TimeoutError):
                refreshing.result(1)
            handle = hand.set_angles((123,) * len(hand.joint_names))
        finally:
            release_field.set()
        assert handle.wait(timeout=2) is CommandStage.FAILED
        assert handle.sent_frames == 0
        assert not script.command_messages
        wait_until(lambda: not hand.get_health().connected)
        assert hand.get_health().recent_error.code is ErrorCode.IDENTITY_MISMATCH
        assert hand.get_snapshot().angles is None


class MissingRepliesScript(A30DeviceScript):
    drop_reads = False
    drop_writes = False

    def _read(self, main_index, sub_index, length, *, rts):
        if self.drop_reads and main_index == 1:
            if sub_index >= 18:
                return ()
            return (
                self._response(
                    main_index,
                    sub_index,
                    self.actual[main_index][sub_index : min(sub_index + length, 18)],
                    rts=rts,
                ),
            )
        return super()._read(main_index, sub_index, length, rts=rts)

    def _write(self, main_index, sub_index, length, payload, *, rts=False):
        replies = super()._write(main_index, sub_index, length, payload, rts=rts)
        if self.drop_writes and main_index == 1:
            if sub_index >= 18:
                return ()
            return (
                self._response(
                    main_index,
                    sub_index,
                    self.actual[main_index][sub_index : min(sub_index + length, 18)],
                    rts=rts,
                ),
            )
        return replies


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize("command", [False, True], ids=["read", "command"])
def test_missing_joint_replies_never_replace_a_complete_sample(
    native_hand_link, classic, command
):
    script = MissingRepliesScript()
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        script.actual[1] = bytes([77] * 36)
        if command:
            script.drop_writes = True
            handle = hand.set_angles((123,) * len(hand.joint_names))
            assert handle.wait(timeout=2) is CommandStage.FAILED
            assert handle.error is not None
        else:
            script.drop_reads = True
            with pytest.raises(TimeoutError):
                hand.get_angles(timeout=1)
        cached = hand.get_snapshot().angles
        assert cached.raw == before.raw and cached.meta == before.meta
        script.drop_reads = script.drop_writes = False
        fresh = hand.get_angles(timeout=2)
        assert fresh.raw == (77,) * len(hand.joint_names)
        assert fresh.meta.sequence == before.meta.sequence + 1


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_missing_baseline_reply_never_opens_a_ready_device(native_hand_link, classic):
    script = MissingRepliesScript()
    script.drop_reads = True
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    try:
        with pytest.raises(TimeoutError):
            hand.open()
        assert hand.get_snapshot().angles is None
        assert not hand.get_health().connected
        assert not script.command_messages
    finally:
        hand.close()


@pytest.mark.parametrize(
    "semantic,main_index,rts",
    [
        (TelemetrySemantic.ANGLES, 1, False),
        (TelemetrySemantic.CONFIGURED_ANGLES, 1, True),
        (TelemetrySemantic.CURRENT_LIMITS, 4, True),
        (TelemetrySemantic.VOLTAGE_LIMITS, 5, True),
    ],
)
def test_query_ignores_wrong_rts_and_publishes_only_complete_v36(
    semantic, main_index, rts
):
    capabilities = get_declared_capabilities("A30", side="right")
    backend = A30ProtocolBackend(HandSide.RIGHT, request_id=1)
    script = A30DeviceScript()
    mapping = backend._mapping_transaction()
    mapping_request = mapping.request_messages[0]
    assert isinstance(mapping_request, CANFDMessage)
    response = script.respond(mapping_request)[0]
    progress = mapping.consume(response)
    assert progress.matched and progress.complete
    transaction = backend.read_transaction(semantic, capabilities)
    source = (script.targets if rts else script.actual)[main_index]
    wrong = transaction.consume(script._response(main_index, 0, source, rts=not rts))
    assert not wrong.matched and not wrong.complete
    assert wrong.result is None and not wrong.publications
    first = transaction.consume(script._response(main_index, 0, source[:18], rts=rts))
    assert first.matched and not first.complete
    assert first.result is None and not first.publications
    last = transaction.consume(script._response(main_index, 18, source[18:], rts=rts))
    assert last.matched and last.complete
    assert isinstance(last.result, SamplePayload)
    assert last.result.raw == tuple(
        source[slot] for slot in codec.wire_slots(capabilities.joint_names)
    )
    assert last.result.semantic is semantic
    assert last.result.origin is (
        DataOrigin.DEVICE_CONFIG_RESPONSE if rts else DataOrigin.DEVICE_RESPONSE
    )


def test_late_mapping_response_does_not_authorize_numeric_io():
    capabilities = get_declared_capabilities("A30", side="right")
    backend = A30ProtocolBackend(HandSide.RIGHT, request_id=1)
    script = A30DeviceScript()
    mapping = backend._mapping_transaction()
    late = script.respond(mapping.request_messages[0])[0]
    progress = mapping.late_response_consumer(late)
    assert progress.matched and progress.complete
    with pytest.raises(
        UnsupportedOperationError, match="mapping has not been verified"
    ):
        backend.read_transaction(TelemetrySemantic.ANGLES, capabilities)


class DescriptorScript(A30DeviceScript):
    """Every canonical generic HOP force field, independent of sensor branding."""

    def _sensor_finger(self, selected_sensor):
        descriptor, data = {
            1: (
                "Fn_U8_2;FnS_U16_1;Ft_U8_2;FtS_U16_1",
                struct.pack("<2BH2BH", 10, 11, 500, 12, 13, 600),
            ),
            2: ("Fd_U16_2;FdS_U16_1;Px_U8_2", struct.pack("<3H2B", 90, 91, 92, 1, 2)),
            3: (
                "xyz_I32_1;xS_I32_1;yS_I32_1;zS_I32_1;T_I8_1",
                struct.pack("<6ib", -1, 2, -3, -4, 5, -6, -7),
            ),
            4: (
                "x_I16_2;y_I16_2;z_I16_2",
                struct.pack("<6h", -10, 11, -12, 13, -14, 15),
            ),
            5: ("Fn_U8_1", bytes((selected_sensor,))),
        }[selected_sensor]
        return SensorFinger(
            "A30_GENERIC_SENSOR",
            "N",
            255,
            1,
            2,
            descriptor,
            data,
            rectangle_fill=False,
        )


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_generic_sensor_fields_and_metadata_cache_reuse(native_hand_link, classic):
    script = DescriptorScript()
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    with closing(hand.open()):
        info = hand.get_sensor_info(timeout=3)
        assert tuple(info) == _SENSOR_NAMES
        assert info["thumb"].fields == ("fn", "fns", "ft", "fts")
        assert info["middle"].fields == ("xyz", "xs", "ys", "zs", "t")
        assert info["ring"].fields == ("x", "y", "z")
        assert all(
            sensor.sensor_type == "A30_GENERIC_SENSOR" for sensor in info.values()
        )
        assert hand.get_snapshot().force is None
        assert not any(
            message.data[0] in (0x32, 0x33, 0x34) for message in script.sent_messages
        )
        before = len(script.sent_messages)
        assert hand.get_sensor_info(timeout=3) == info
        assert len(script.sent_messages) == before
        sample = hand.get_force(timeout=3)
        names = (
            "fn",
            "fns",
            "ft",
            "fts",
            "fd",
            "fds",
            "px",
            "xyz",
            "xs",
            "ys",
            "zs",
            "t",
            "x",
            "y",
            "z",
        )
        assert tuple(field.name for field in sample.fields) == names
        assert sample.fn.raw == ((10, 11), None, None, None, (5,))
        assert sample.fns.raw == ((500,), None, None, None, None)
        assert sample.ft.raw == ((12, 13), None, None, None, None)
        assert sample.fts.raw == ((600,), None, None, None, None)
        assert sample.fd.raw == (None, (90, 91), None, None, None)
        assert sample.fds.raw == (None, (92,), None, None, None)
        assert sample.px.raw == (None, (1, 2), None, None, None)
        assert sample.xyz.raw == (None, None, ((-1, 2, -3),), None, None)
        assert sample.xs.raw == (None, None, (-4,), None, None)
        assert sample.ys.raw == (None, None, (5,), None, None)
        assert sample.zs.raw == (None, None, (-6,), None, None)
        assert sample.t.raw == (None, None, (-7,), None, None)
        assert sample.x.raw == (None, None, None, (-10, 11), None)
        assert sample.y.raw == (None, None, None, (-12, 13), None)
        assert sample.z.raw == (None, None, None, (-14, 15), None)
        assert all(field.meta is sample.meta for field in sample.fields)
        assert_force_matches_payloads(
            sample, (script._sensor_finger(i).data for i in range(1, 6))
        )
        # Force sampling may select each finger, but must not rediscover MI31 metadata.
        assert all(
            message.data[0] != 0x31 or message.data[1] == 0x6E
            for message in script.sent_messages[before:]
        )
        hand.get_device_info(timeout=3)
        before = len(script.sent_messages)
        assert hand.get_sensor_info(timeout=3) == info
        assert len(script.sent_messages) == before
        selected = hand.get_force("xyz", "t", timeout=3)
        assert tuple(field.name for field in selected.fields) == ("xyz", "t")
        assert selected.xyz.raw == sample.xyz.raw
        assert selected.t.raw == sample.t.raw
        assert selected.meta.sequence == sample.meta.sequence + 1
        with pytest.raises(UnsupportedOperationError):
            hand.get_normal_force_resultant(timeout=3)


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_fns_compatibility_uses_descriptor_resultant(native_hand_link, classic):
    script = A30DeviceScript(sensor_variant="TSSP_JZG")
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    with closing(hand.open()):
        info = hand.get_sensor_info(timeout=3)
        assert all(
            script._sensor_finger(i).descriptor_text == "FnS_U16_1;Fn_U8_70"
            for i in range(1, 6)
        )
        assert all(sensor.fields == ("fns", "fn") for sensor in info.values())
        script.sent_messages.clear()
        sample = hand.get_force("fn", "fns", timeout=3)
        if not classic:
            assert [msg.data for msg in script.sent_messages] == [
                request
                for finger in range(1, 6)
                for request in (bytes((0x31, 0x6E, 1, finger)), b"\x32\x00\x48")
            ]
        assert sample.fns.raw == tuple((1000 + i,) for i in range(1, 6))
        assert sample.fn.raw == tuple(
            tuple((finger * 10 + index) & 0xFF for index in range(70))
            for finger in range(1, 6)
        )
        compatible = hand.get_normal_force_resultant(timeout=3)
        assert compatible.raw == tuple(1000 + i for i in range(1, 6))


class MissingSensorTail(A30DeviceScript):
    drop = False

    def _read(self, main_index, sub_index, length, *, rts):
        replies = super()._read(main_index, sub_index, length, rts=rts)
        if self.drop and main_index == 0x32 and self.selected_sensor == 3:
            # Drop the same tail on a multi-frame FD read and a classic range.
            return tuple(reply for reply in replies if reply.data[1] < 61)
        return replies


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
def test_missing_sensor_tail_preserves_the_entire_complete_force_sample(
    native_hand_link, classic
):
    script = MissingSensorTail(sensor_variant="TSSP_JZG")
    _, _, hand = make_hand(script, link=native_hand_link, classic=classic)
    with closing(hand.open()):
        first = hand.get_force("fn", "fns", timeout=3)
        script.drop = True
        with pytest.raises(TimeoutError):
            hand.get_force("fn", "fns", timeout=2)
        cached = hand.get_snapshot().force
        assert cached.meta == first.meta
        assert cached.fn.raw == first.fn.raw
        assert cached.fns.raw == first.fns.raw
        assert (
            native_sample(cached).sensor_metadata
            == native_sample(first).sensor_metadata
        )
        script.drop = False
        fresh = hand.get_force("fn", "fns", timeout=3)
        assert fresh.meta.sequence == first.meta.sequence + 1
        assert fresh.fn.raw == first.fn.raw and fresh.fns.raw == first.fns.raw


@pytest.mark.parametrize("classic", [False, True], ids=["fd", "classic"])
@pytest.mark.parametrize(
    "name,args,kwargs",
    [
        ("get_can_configuration", (), {}),
        ("set_can_id", (0x123,), {}),
        ("set_can_brs", (True,), {}),
        ("set_can_mode", ("can",), {}),
        ("set_can_bitrates", (), {"data_bitrate": 2_000_000}),
        ("save_parameters", (), {}),
    ],
)
def test_unsupported_can_configuration_and_save_emit_no_wire(
    native_hand_link, classic, name, args, kwargs
):
    script, _, hand = make_hand(link=native_hand_link, classic=classic)
    with closing(hand.open()):
        before = len(script.sent_messages)
        with pytest.raises(UnsupportedOperationError):
            getattr(hand, name)(*args, **kwargs)
        assert len(script.sent_messages) == before
        assert not script.command_messages
        assert hand.get_angles(timeout=2).raw == installed_values(
            hand, script.actual[1]
        )


def test_backend_rejects_unverified_mapping_before_building_commands():
    from linkerbot_hand import CommandSemantic

    capabilities = get_declared_capabilities("A30", side="right")
    backend = A30ProtocolBackend(HandSide.RIGHT, request_id=1)
    with pytest.raises(
        UnsupportedOperationError, match="mapping has not been verified"
    ):
        backend.command_transaction(
            CommandSemantic.ANGLES, (1,) * len(capabilities.joint_names), capabilities
        )
