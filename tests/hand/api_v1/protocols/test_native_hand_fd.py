"""Wire-level parity for deployed HOP and L30 profiles via the shared C++ runtime."""

import struct

import can
import pytest

from linkerbot_hand.api import DataOrigin, DeviceFaultError, HandSide, ProtocolError
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import TelemetrySemantic
from linkerbot_hand.protocols.hop import response, sensors, six_axis
from linkerbot_hand.protocols.l30 import codec
from linkerbot_hand.protocols.l30_z import framing as z
from linkerbot_transport.canfd import CANFDMessage


def test_l6_classic_gain_words_do_not_straddle_can_frames():
    caps = get_declared_capabilities("L6", side=HandSide.LEFT, protocol="hop")
    backend = six_axis.HOPSixAxisBackend(
        "L6", HandSide.LEFT, request_id=2, can_fd=False
    )
    tx = backend.read_transaction(TelemetrySemantic.POSITION_KP, caps)
    replies = (
        "A1 0A 02 FE 00",
        "A1 14 04 01 00 03 00",
        "A1 18 04 05 00 07 00",
        "A1 1C 02 09 00",
    )
    for index, reply in enumerate(replies):
        payload = bytes.fromhex(reply)
        (request,) = tx.request_messages
        assert request.arbitration_id == 2 and bytes(request.data) == payload[:3]
        progress = tx.consume(
            can.Message(arbitration_id=0x402, data=payload, is_extended_id=False)
        )
        assert progress.complete
        if index < 3:
            assert progress.result is None
            tx = tx.build_next_transaction()
    assert progress.result.raw == (1, 254, 3, 5, 7, 9)
    assert progress.result.origin is DataOrigin.DEVICE_CONFIG_RESPONSE

    # A native cycle returns compact ranges, with no callback per fragment.
    ranges = [bytes.fromhex(reply) for reply in replies]
    collected = backend.read_transaction(
        TelemetrySemantic.POSITION_KP, caps, ranges=ranges
    )
    assert collected == progress.result
    with pytest.raises(ValueError, match="incomplete"):
        backend.read_transaction(
            TelemetrySemantic.POSITION_KP, caps, ranges=ranges[:-1]
        )


def test_mixed_tactile_scalars_keep_types_and_reserved_values():
    descriptors = sensors.parse_tactile_descriptor(
        "FNS_U32_1;Rsv_F32_1;xS_I8_1;yS_I16_1;zS_I32_1;T_F32_1;xyz_U16_1"
    )
    payload = struct.pack(
        "<IfbhifHHH", 0xFFFFFFFF, -0.5, -128, -32768, -2147483648, 1.0, 1, 2, 65535
    )
    fields = sensors.decode_tactile_fields(descriptors, payload)
    assert fields[0].semantic == "FnS" and type(fields[0].values[0]) is int
    assert fields[1].semantic == "Rsv" and type(fields[5].values[0]) is float
    assert tuple(field.values[0] for field in fields) == (
        0xFFFFFFFF,
        -0.5,
        -128,
        -32768,
        -2147483648,
        1.0,
        (1, 2, 65535),
    )
    with pytest.raises(ProtocolError, match="finite"):
        sensors.decode_tactile_fields(
            descriptors, payload[:4] + struct.pack("<f", float("inf")) + payload[8:]
        )


def test_hop_empty_and_overflow_fragments_only_fail_the_matching_object():
    state = response.HOPRangeAssembler(
        0x32, sub_index=254, length=2, rts=False, response_id=0x402
    )

    def receive(data):
        return state.consume(
            CANFDMessage(0x402, bytes.fromhex(data), is_extended_id=False)
        )

    assert receive("B2 FE 00") == (False, None)
    assert receive("33 FF 02 01 02") == (False, None)
    with pytest.raises(ProtocolError, match="empty"):
        receive("32 FE 00")
    with pytest.raises(ProtocolError, match="overlaps"):
        receive("32 FF 02 01 02")
    assert receive("32 FE 02 01 02 FF FF FF") == (True, b"\x01\x02")


def test_l30_vector_and_z_ack_preserve_distinct_length_rules():
    values = (-32768, -1, 0, 32767) + (0,) * 13
    payload = bytes.fromhex("80 00 FF FF 00 00 7F FF") + bytes(26)
    assert codec.encode_i16_vector(values) == payload
    assert codec.decode_i16_response(b"\x22\x00\x00" + payload + bytes(11)) == values
    request = z.build_request(6, z.POSITION, counter=15, write=True, payload=payload)
    assert request.data == b"\x22\xf0" + payload
    assert z.response_data(CANFDMessage(0x06601000, b"\x01\xe0\x02"), request) is None
    with pytest.raises(DeviceFaultError, match="motor disabled"):
        z.response_data(CANFDMessage(0x06601000, b"\x01\xf0\x02"), request)
    assert z.response_data(CANFDMessage(0x06601000, b"\x01\xf0\x00"), request) == (
        0xF0,
        b"",
    )
    with pytest.raises(ProtocolError):
        z.response_data(CANFDMessage(0x06601000, b"\x00\xf0\x00"), request)
    codec.decode_ack(b"\x00\x00\x00")


def test_custom_tactile_offsets_and_offline_samples_use_the_same_numeric_codec():
    from dataclasses import replace

    first, second = sensors.parse_tactile_descriptor("Fn_U16_1;Ft_I16_1")
    reordered = (replace(first, byte_offset=2), replace(second, byte_offset=0))
    values = sensors.decode_tactile_fields(reordered, bytes.fromhex("fe ff 01 02"))
    assert tuple(v.values for v in values) == ((513,), (-2,))
    fields = sensors.parse_tactile_descriptor("Fn_U8_768")
    raw = bytes(range(256)) * 3
    assert sensors.decode_tactile_fields(fields, raw)[0].values == tuple(raw)
