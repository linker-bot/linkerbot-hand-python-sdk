"""L30 wire examples: distinguish torque and current-limit commands."""

from __future__ import annotations

import pytest

from linkerbot_hand.api import (
    DataOrigin,
    DeviceFaultError,
    HandSide,
    IdentityMismatchError,
    ProtocolError,
    UnsupportedOperationError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import CommandSemantic, TelemetrySemantic
from linkerbot_hand.protocols import IdentityResult
from linkerbot_hand.protocols.l30_z import L30ZProtocolBackend
from linkerbot_transport.canfd import CANFDMessage


@pytest.fixture
def backend():
    return L30ZProtocolBackend(HandSide.NOT_APPLICABLE, node_id=6)


@pytest.fixture
def caps():
    return get_declared_capabilities("L30", protocol="l30_z")


def _frame(arbitration_id: int, data: bytes) -> CANFDMessage:
    return CANFDMessage(arbitration_id=arbitration_id, data=data, is_extended_id=True)


@pytest.mark.parametrize("code,expected", [(0, HandSide.LEFT), (1, HandSide.RIGHT)])
def test_identity_requires_three_reads_in_order(backend, caps, code, expected):
    tx = backend.identity_transaction(caps)
    assert tx.request_messages == (_frame(0x006C3000, b"\x00\x00"),)
    assert not tx.consume(_frame(0x046C1000, b"\x01\x10\x00")).matched
    p = tx.consume(_frame(0x046C3000, bytes([3, 0x10, 0, 6, code])))
    assert p.complete and p.result is None
    tx = tx.next_transaction
    assert tx.request_messages == (_frame(0x006C1000, b"\x00\x10"),)
    p = tx.consume(
        _frame(0x046C1000, bytes.fromhex("0A 10 00 01 05 00 02 07 08 03 02 00"))
    )
    assert p.complete and p.result is None
    tx = tx.next_transaction
    assert tx.request_messages == (_frame(0x006C0000, b"\x00\x20"),)
    assert tx.next_transaction is None
    with pytest.raises(ProtocolError):
        tx.consume(_frame(0x046C0000, b"\x04\x20\x00\x00\x00\x00"))
    result = tx.consume(_frame(0x046C0000, b"\x07\x20\x00Z-123\x00")).result
    assert isinstance(result, IdentityResult) and result.capabilities.identity.verified
    info = result.device_info
    assert info.model == "L30" and info.side is HandSide.NOT_APPLICABLE
    assert info.reported_side is result.capabilities.identity.reported_side is expected
    assert info.product_code == "Z-123" and info.serial_number is None
    assert info.pcb_version.text == "V1.5.0"
    assert info.firmware_version.text == "V2.7.8"
    assert info.mechanical_version.text == "V3.2.0"


def test_identity_rejects_mismatched_origin_and_incomplete_versions(backend, caps):
    tx = backend.identity_transaction(caps)
    with pytest.raises(IdentityMismatchError):
        tx.consume(_frame(0x046C3000, b"\x03\x00\x00\x07\x01"))
    with pytest.raises(ProtocolError):
        tx.consume(_frame(0x046C3000, b"\x03\x00\x00\x06\x02"))
    tx.consume(_frame(0x046C3000, b"\x03\x00\x00\x06\x01"))
    with pytest.raises(ProtocolError):
        tx.next_transaction.consume(_frame(0x046C1000, b"\x04\x00\x00\x01\x05\x00"))


def test_legacy_profile_keeps_joint_order_but_uses_distinct_raw_limits(backend, caps):
    old = get_declared_capabilities("L30")
    assert old.joint_names == caps.joint_names
    assert old.joints[0].raw_angle_range.maximum == 900
    assert [j.raw_angle_range.maximum for j in caps.joints[:4]] == [
        1000,
        1500,
        1000,
        900,
    ]
    assert caps.joints[0].percent_mapping.raw_at_hundred == 0
    assert caps.joints[4].percent_mapping.raw_at_zero == -200
    assert caps.command(CommandSemantic.CURRENT_LIMITS) is None
    with pytest.raises(UnsupportedOperationError):
        backend.operation_transaction("calibrate", caps)
    with pytest.raises(ProtocolError):
        backend.read_transaction(TelemetrySemantic.ANGLES, old)


def test_position_ignores_echo_unrelated_frames_and_write_ack(backend, caps):
    tx = backend.read_transaction(TelemetrySemantic.ANGLES, caps)
    assert tx.request_messages == (_frame(0x00601000, b"\x00\x00"),)
    assert not tx.consume(tx.request_messages[0]).matched
    assert not tx.consume(_frame(0x06601000, b"\x01\x00\x00")).matched
    assert not tx.consume(_frame(0x04701000, b"\x01\x00\x00")).matched
    # The protocol example reads 1200, outside the Legacy SDK's command range.
    data = b"\x23\x10\x00\x04\xb0" + bytes(32) + b"\xff" * 11
    sample = tx.consume(_frame(0x04601000, data)).result
    assert sample.raw == (1200,) + (0,) * 16 and not sample.within_declared_range


@pytest.mark.parametrize(
    "data",
    [
        b"\x23\x00\x00",
        b"\x22\x00\x00" + bytes(34),  # current-limit version length excludes status
        b"\x23\x01\x00" + bytes(34),
        b"\x23\xb4\x00" + bytes(34),  # Fragment flags are tactile-only.
        b"\x23\xc5\x00" + bytes(34),
    ],
)
def test_invalid_length_and_fragment_flags_fail_closed(backend, caps, data):
    tx = backend.read_transaction(TelemetrySemantic.ANGLES, caps)
    with pytest.raises(ProtocolError):
        tx.consume(_frame(0x04601000, data))


@pytest.mark.parametrize(
    "semantic,can_id",
    [
        (TelemetrySemantic.MEASURED_SPEEDS, 0x00605000),
        (TelemetrySemantic.CURRENTS, 0x00636000),
    ],
)
def test_signed_measurements_preserve_negative_values(backend, caps, semantic, can_id):
    tx = backend.read_transaction(semantic, caps)
    assert tx.request_messages == (_frame(can_id, b"\x00\x00"),)
    sample = tx.consume(
        _frame(can_id | 0x04000000, b"\x23\x00\x00\xff\x9c" + bytes(32))
    ).result
    assert sample.raw == (-100,) + (0,) * 16
    data = b"\x23\x00\x00\x80\x00" + bytes(32)
    sample = tx.consume(_frame(can_id | 0x04000000, data)).result
    assert sample.raw[0] == -32768
    assert sample.within_declared_range is (semantic is TelemetrySemantic.CURRENTS)


def test_temperature_and_faults_do_not_parse_status_as_motor_data(backend, caps):
    tx = backend.read_transaction(TelemetrySemantic.TEMPERATURES, caps)
    data = b"\x12\x10\x00\x1e" + bytes(16)
    assert tx.consume(_frame(0x04633000, data)).result.raw == (30,) + (0,) * 16
    tx = backend.read_transaction(TelemetrySemantic.FAULTS, caps)
    with pytest.raises(DeviceFaultError, match="0xF0"):
        tx.consume(_frame(0x04635000, b"\x01\x10\xf0"))
    sample = tx.consume(_frame(0x04635000, b"\x12\x10\x00\x05\x2a" + bytes(15))).result
    first, second = sample.fault_statuses[:2]
    assert first.over_temperature and first.voltage_abnormal
    assert (
        second.over_current
        and second.load_overload
        and second.magnetic_encoder_abnormal
    )


@pytest.mark.parametrize(
    "semantic,request_id,value,encoded,cached",
    [
        (CommandSemantic.ANGLES, 0x02601000, 1000, b"\x03\xe8", None),
        (
            CommandSemantic.SPEEDS,
            0x02605000,
            150,
            b"\x00\x96",
            TelemetrySemantic.CONFIGURED_SPEEDS,
        ),
        (
            CommandSemantic.TORQUES,
            0x02602000,
            -2047,
            b"\xf8\x01",
            TelemetrySemantic.CONFIGURED_TORQUES,
        ),
    ],
)
def test_writes_publish_only_on_matching_success_ack(
    backend, caps, semantic, request_id, value, encoded, cached
):
    values = (value,) + (0,) * 16
    tx = backend.command_transaction(semantic, values, caps)
    assert tx.request_messages == (
        _frame(request_id, b"\x22\x00" + encoded + bytes(32)),
    )
    assert tx.request_messages[0].dlc == 14
    reply_id = request_id | 0x04000000
    assert not tx.consume(_frame(reply_id, b"\x01\xf0\x00")).matched
    with pytest.raises(DeviceFaultError, match="motor disabled"):
        tx.consume(_frame(reply_id, b"\x01\x00\x02"))
    p = tx.consume(_frame(reply_id, b"\x01\x00\x00"))
    assert p.complete and p.acknowledged
    if cached is None:
        assert p.publications == ()
    else:
        (sample,) = p.publications
        assert sample.origin is DataOrigin.COMMAND_CACHE
        assert sample.semantic is cached and sample.raw == values
        with pytest.raises(UnsupportedOperationError):
            backend.read_transaction(cached, caps)


@pytest.mark.parametrize(
    "semantic,invalid",
    [
        (CommandSemantic.ANGLES, 1001),
        (CommandSemantic.SPEEDS, 151),
        (CommandSemantic.SPEEDS, -1),
        (CommandSemantic.TORQUES, 2048),
        (CommandSemantic.TORQUES, 1.5),
    ],
)
def test_out_of_range_writes_are_never_clamped(backend, caps, semantic, invalid):
    with pytest.raises(ProtocolError):
        backend.command_transaction(semantic, (invalid,) + (0,) * 16, caps)


def test_disable_and_delayed_enable_do_not_share_ack(backend, caps):
    tx = backend.operation_transaction("enable", caps)
    assert tx.request_messages == (_frame(0x02608000, b"\x11\x00" + bytes(17)),)
    disabled = _frame(0x06608000, b"\x01\x00\x00")
    assert tx.consume(disabled).acknowledged
    tx = tx.next_transaction
    assert tx.pre_dispatch_delay_s == 0.2
    assert tx.request_messages == (_frame(0x02608000, b"\x11\x10" + bytes([1]) * 17),)
    assert not tx.consume(disabled).matched
    assert tx.consume(_frame(0x06608000, b"\x01\x10\x00")).acknowledged
    assert backend.operation_transaction("disable", caps).next_transaction is None


def test_polling_and_other_writes_cannot_reuse_the_previous_speed_ack(backend, caps):
    first = backend.command_transaction(CommandSemantic.SPEEDS, (10,) * 17, caps)
    old_ack = _frame(0x06605000, bytes((1, first.request_messages[0].data[1], 0)))
    assert first.consume(old_ack).acknowledged
    # A shared four-bit counter would wrap before the next speed command.
    for _ in range(14):
        backend.read_transaction(TelemetrySemantic.MEASURED_SPEEDS, caps)
    backend.command_transaction(CommandSemantic.ANGLES, (0,) * 17, caps)
    second = backend.command_transaction(CommandSemantic.SPEEDS, (140,) * 17, caps)
    assert not second.consume(old_ack).matched
    fresh_ack = _frame(0x06605000, bytes((1, second.request_messages[0].data[1], 0)))
    progress = second.consume(fresh_ack)
    assert progress.acknowledged and progress.publications[0].raw == (140,) * 17


@pytest.mark.parametrize(
    "controls",
    [
        [(0x18, 0x29)] * 5,
        # Node 6, V6.1.5: B1 through B5, including counter wrap on B3.
        [(0xB4, 0xC5), (0xD4, 0xE5), (0xF4, 0x05), (0x14, 0x25), (0x34, 0x45)],
    ],
)
def test_tactile_waits_for_five_complete_fragment_pairs(backend, caps, controls):
    tx = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    for index, (head, tail) in enumerate(controls):
        request_id = 0x006B1000 + (index << 12)
        assert tx.request_messages[0].arbitration_id == request_id
        reply_id = request_id | 0x04000000
        points = bytes(range(index, index + 72))
        first = _frame(reply_id, bytes((62, head, 0)) + points[:61])
        assert not tx.consume(first).complete
        p = tx.consume(_frame(reply_id, bytes((12, tail, 0)) + points[61:] + bytes(2)))
        assert p.complete
        if index < 4:
            assert p.result is None
        tx = tx.next_transaction
    assert tx is None
    assert len(p.result.tactile) == 5
    assert p.result.tactile[0].raw[0] == (0, 1, 2, 3, 4, 5)
    assert p.result.tactile[2].raw[10] == (62, 63, 64, 65, 66, 67)
    assert p.result.tactile[-1].raw[-1] == (70, 71, 72, 73, 74, 75)


def test_tactile_rejects_conflicting_duplicate(backend, caps):
    tx = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    with pytest.raises(DeviceFaultError, match="0xF0"):
        tx.consume(_frame(0x046B1000, b"\x01\x10\xf0"))
    tx.consume(_frame(0x046B1000, b"\x3e\x18\x00" + bytes(61)))
    with pytest.raises(ProtocolError, match="conflicting"):
        tx.consume(_frame(0x046B1000, b"\x3e\x18\x00" + bytes([1]) * 61))


def test_tactile_accepts_counter_wrap_and_identical_first_frame_repeat(backend, caps):
    tx = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    first = _frame(0x046B1000, b"\x3e\xf8\x00" + bytes(61))
    assert not tx.consume(first).complete
    assert not tx.consume(first).complete
    assert tx.consume(_frame(0x046B1000, b"\x0c\x09\x00" + bytes(11))).complete


@pytest.mark.parametrize(
    "head,other",
    [
        (None, 0x29),
        (0x28, 0xA9),
        (0x18, 0x19),
        (0x18, 0x28),
        (None, 0xC5),
        (0xB4, 0xD5),
        (0xB4, 0xB8),  # Same data and counter, different first-fragment flag.
        (0xB4, 0xC9),
        (0xB8, 0xC5),
    ],
)
def test_tactile_rejects_orphan_or_mixed_scan_fragments(backend, caps, head, other):
    tx = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    if head is not None:
        first = _frame(0x046B1000, bytes((62, head, 0)) + bytes(61))
        assert not tx.consume(first).complete
    size = 11 if other & 1 else 61
    with pytest.raises(ProtocolError):
        tx.consume(_frame(0x046B1000, bytes((size + 1, other, 0)) + bytes(size)))


@pytest.mark.parametrize("head,tail", [(0xB4, 0xC5), (0x18, 0x29)])
def test_tactile_checks_unpadded_fragment_lengths(backend, caps, head, tail):
    tx = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    with pytest.raises(ProtocolError, match="fragment length"):
        tx.consume(_frame(0x046B1000, bytes((61, head, 0)) + bytes(61)))
    tx.consume(_frame(0x046B1000, bytes((62, head, 0)) + bytes(61)))
    with pytest.raises(ProtocolError, match="fragment length"):
        tx.consume(_frame(0x046B1000, bytes((11, tail, 0)) + bytes(13)))
