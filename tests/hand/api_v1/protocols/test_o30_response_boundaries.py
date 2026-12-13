"""Protocol-derived HOP ranges and communication flags, independent of fakes."""

import pytest

from linkerbot_hand import ProtocolError, UnsupportedFirmwareError
from linkerbot_hand.protocols.o30.response import HOPRangeAssembler
from linkerbot_transport.canfd import CANFDMessage


def response(mi, si, payload):
    return CANFDMessage(
        arbitration_id=0x401,
        is_extended_id=False,
        frame_type=4,
        data=bytes((mi, si, len(payload))) + payload,
    )


def assembler(*, optional=False):
    return HOPRangeAssembler(
        0x32,
        sub_index=10,
        length=10,
        rts=False,
        response_id=0x401,
        object_unavailable_is_unsupported=optional,
    )


@pytest.mark.parametrize(
    ("code", "texts"),
    [
        (0x03, ("main index", "sub-index")),
        (0x1C, ("not writable", "length mismatch", "permission denied")),
        (0x20, ("zero padding",)),
        (0xC4, ("not writable", "unknown flags 0xC0")),
    ],
)
def test_communication_flags_are_combined_without_mechanical_faults(code, texts):
    with pytest.raises(ProtocolError) as exc:
        assembler().consume(response(0x4F, 1, bytes((code,))))
    assert f"0x{code:02X}" in str(exc.value)
    assert all(text in str(exc.value) for text in texts)


@pytest.mark.parametrize("code", (0x01, 0x02, 0x03, 0x21, 0x23))
def test_only_explicit_missing_optional_objects_disable_the_channel(code):
    with pytest.raises(UnsupportedFirmwareError):
        assembler(optional=True).consume(response(0x4F, 1, bytes((code,))))
    with pytest.raises(ProtocolError):
        assembler(optional=True).consume(response(0x4F, 1, bytes((code | 8,))))


def test_zero_error_history_does_not_complete_a_data_request():
    assert assembler().consume(response(0x4F, 1, b"\x00")) == (False, None)


@pytest.mark.parametrize(("si", "length"), [(8, 3), (19, 2), (0, 21)])
def test_overlapping_out_of_bounds_range_is_rejected(si, length):
    with pytest.raises(ProtocolError, match="overlaps"):
        assembler().consume(response(0x32, si, bytes(length)))


def test_unrelated_ranges_remain_ignored_and_cannot_complete_request():
    value = assembler()
    assert value.consume(response(0x32, 0, bytes(10))) == (False, None)
    assert value.consume(response(0x32, 20, bytes(10))) == (False, None)
    assert value.consume(response(0x32, 10, bytes(10))) == (True, bytes(10))


def test_duplicate_and_partial_overlap_do_not_fill_an_unreceived_hole():
    value = assembler()
    data = bytes(range(10))
    tail = response(0x32, 14, data[4:])
    assert value.consume(tail) == (True, None)
    assert value.consume(tail) == (True, None)
    assert value.consume(response(0x32, 12, data[2:6])) == (True, None)
    assert value.consume(response(0x32, 10, data[:2])) == (True, data)


def test_conflicting_overlap_cannot_complete_or_corrupt_the_original_range():
    value = assembler()
    assert value.consume(response(0x32, 10, b"abcd")) == (True, None)
    with pytest.raises(ProtocolError, match="conflicts"):
        value.consume(response(0x32, 12, b"cXef"))
    assert value.consume(response(0x32, 14, b"efghij")) == (True, b"abcdefghij")


@pytest.mark.parametrize("fragment_size", [5, 61])
def test_full_page_out_of_order_with_repeated_fragments_keeps_exact_bytes(
    fragment_size,
):
    data = bytes(range(255))
    value = HOPRangeAssembler(
        0x32, sub_index=0, length=255, rts=False, response_id=0x401
    )
    offsets = list(range(0, 255, fragment_size))
    for offset in reversed(offsets[1:]):
        frame = response(0x32, offset, data[offset : offset + fragment_size])
        assert value.consume(frame) == (True, None)
        assert value.consume(frame) == (True, None)
    assert value.consume(response(0x32, 0, data[:fragment_size])) == (True, data)
