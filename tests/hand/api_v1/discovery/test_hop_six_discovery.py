"""Product-selected HOP discovery restores protocol, addresses, BRS and identity."""

from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import can
import pytest

from linkerbot_hand import (
    DeviceConfig,
    DiscoveryConfig,
    DiscoveryStatus,
    HandSide,
    IdentityMismatchError,
    ProtocolKind,
    TransportKind,
    ValidationError,
    discover_hands,
)
from linkerbot_transport.canfd import CANFDMessage
from tests.hand.api_v1.runtime.hop_six_fake import HOPSixScript
from tests.hand.api_v1.runtime.o30_canfd_fake import ScriptedO30Transport
from tests.hand.api_v1.runtime.o30_classic_fake import ClassicO30Transport

from .test_discovery import (
    _FAST,
    _classic_channel,
    _empty_transport,
    _fd_channel,
    _Source,
)


@pytest.mark.parametrize("fd", [False, True])
@pytest.mark.parametrize(
    "model,short_name,uid,side",
    [
        ("O6", "LHO6", "LHO6-03.3-632-R-B-1-D", HandSide.RIGHT),
        ("O6B", "O6", "LHO6B 01.4-00P6-R-B-3-A", None),
    ],
)
def test_o6_discovery_reads_uid_from_hop_payload(fd, model, short_name, uid, side):
    product = uid if model == "O6B" else short_name
    script = HOPSixScript(short_name, side=side, request_id=0x123)
    script.device_uid = uid
    wire = TransportKind.CAN_FD if fd else TransportKind.CAN
    transport_class = ScriptedO30Transport if fd else ClassicO30Transport
    source = _Source(
        _fd_channel() if fd else _classic_channel(),
        {TransportKind.CAN: _empty_transport, wire: lambda: transport_class(script)},
    )
    report = discover_hands(replace(_FAST, hop_request_ids=(0x123,)), source=source)
    candidate = report.require_one()
    assert candidate.model == model
    assert candidate.side is HandSide.RIGHT
    assert candidate.wire_protocol is wire
    assert candidate.identity.product_code == product
    assert candidate.identity.serial_number == uid
    assert candidate.identity.raw_identity[0x39:0x59] == uid.encode().ljust(32, b"\0")
    identity_request = b"\x41\x39\x20" if fd else b"\x41\x39\x05"
    assert any(message.data == identity_request for message in script.sent_messages)
    assert script.identity_queries == 1
    assert not script.command_messages
    with patch.object(
        type(candidate.transport),
        "create_transport",
        return_value=transport_class(script),
    ):
        hand = report.create_hand_devices()[f"{model.lower()}r"]
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        assert (info.product_code, info.serial_number) == (product, uid)
        assert hand.get_angles(timeout=1).raw == (10, 5, 11, 12, 13, 14)


@pytest.mark.parametrize(
    "short_name,uid,drop,model,code",
    [
        ("L6", "LHO6B 01.4-00P6-R-B-3-A", None, "L6", "identity_mismatch"),
        ("O6", "LHL6-03.3-632-R-B-1-D", None, "O6", "identity_mismatch"),
        ("O6", "LHO6B-truncated", None, "O6", "protocol_error"),
        ("O6", "LHO6B 01.4-00P6-LEFT-B-3-A", None, "O6B", "identity_mismatch"),
        ("O6", "LHO6B 01.4-00P6-R-B-3-A", 0x59, "O6B", "identity_timeout"),
        ("O6", "LHO6B 01.4-00P6-R-B-3-A", 0xF1, "O6B", "identity_timeout"),
    ],
)
def test_hop_partial_keeps_last_validated_model(short_name, uid, drop, model, code):
    script = HOPSixScript(short_name)
    script.device_uid = uid
    if drop is not None:
        script.drop_range = (0x41, drop)
    source = _Source(
        _fd_channel(),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
        },
    )
    report = discover_hands(replace(_FAST, hop_request_ids=(1,)), source=source)
    candidate = report.require_one(allow_partial=True)
    assert candidate.status is DiscoveryStatus.PARTIAL
    assert candidate.model == model
    assert candidate.problems[0].code == code
    assert report.create_hand_devices() == {}
    assert not script.command_messages


@pytest.mark.parametrize("model", ["L6", "O6"])
@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
@pytest.mark.parametrize(
    "request_id,brs", [(1, False), (0x123, True), (0, False), (0x3FE, False)]
)
def test_discovery_preserves_hop_protocol_and_endpoint(model, side, request_id, brs):
    script = HOPSixScript(model, side, request_id)
    source = _Source(
        _fd_channel(data_bitrate=2_000_000),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
        },
    )
    report = discover_hands(
        config=replace(_FAST, hop_request_ids=(request_id,), hop_brs=brs),
        source=source,
    )
    candidate = report.require_one()
    assert candidate.model == model
    assert candidate.side is side
    assert candidate.address.scheme == "hop_endpoint"
    assert not hasattr(candidate, "capabilities")
    assert candidate.hop_brs is brs
    assert not script.command_messages
    with patch.object(
        type(candidate.transport),
        "create_transport",
        return_value=ScriptedO30Transport(script),
    ):
        named = report.create_hand_devices()
    hand = named[f"{model.lower()}{'l' if side is HandSide.LEFT else 'r'}"]
    count = len(script.sent_messages)
    assert hand._get_profile().protocol is ProtocolKind.HOP
    assert len(script.sent_messages) == count
    with closing(hand.open()):
        assert hand.get_angles(timeout=1).raw == (10, 5, 11, 12, 13, 14)
        assert all(m.arbitration_id == request_id for m in script.sent_messages)
        assert all(
            m.frame_type == (0x0C if brs else 0x04) for m in script.sent_messages
        )
    script.device_uid = "DIFFERENT-DEVICE"
    with pytest.raises(IdentityMismatchError):
        hand.open()
    assert hand.get_snapshot().angles is None


@pytest.mark.parametrize("model", ["L6", "O6"])
def test_missing_reported_side_is_partial_not_guessed_from_id(model):
    script = HOPSixScript(model, side=None)
    source = _Source(
        _fd_channel(),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
        },
    )
    report = discover_hands(config=replace(_FAST, hop_request_ids=(1,)), source=source)
    assert report.create_hand_devices() == {}
    candidate = report.require_one(allow_partial=True)
    assert candidate.status is DiscoveryStatus.PARTIAL
    assert candidate.side is None
    assert candidate.problems[0].code == "missing_side"
    # Explicit side remains the documented manual override for missing-side candidates.
    with patch.object(
        type(candidate.transport),
        "create_transport",
        return_value=ScriptedO30Transport(script),
    ):
        hand = candidate.create_hand_device(side="left")
    with closing(hand.open()):
        assert hand.get_device_info(timeout=1).reported_side is None


@pytest.mark.parametrize("ids", [(), (1, 1), (0x3FF,), (True,), [1]])
def test_invalid_hop_discovery_options(ids):
    with pytest.raises(ValidationError):
        DiscoveryConfig(hop_request_ids=ids)


def test_hop_options_reject_conflicting_discovered_id():
    script = HOPSixScript()
    source = _Source(
        _fd_channel(),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
        },
    )
    candidate = discover_hands(
        config=replace(_FAST, hop_request_ids=(1,)), source=source
    ).require_one()
    with pytest.raises(ValidationError, match="disagrees"):
        candidate.create_hand_device(config=DeviceConfig(hop_request_id=0x123))


def test_configured_nominal_bitrate_is_discoverable_without_retuning():
    script = HOPSixScript()
    script.configuration[8] = 3
    source = _Source(
        replace(_fd_channel(), nominal_bitrate=500_000),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
        },
    )
    report = discover_hands(replace(_FAST, hop_request_ids=(1,)), source=source)
    candidate = report.require_one()
    assert candidate.transport.nominal_bitrate == 500_000
    with patch.object(
        type(candidate.transport),
        "create_transport",
        return_value=ScriptedO30Transport(script),
    ):
        hand = candidate.create_hand_device()
    with closing(hand.open()):
        assert hand.get_can_configuration().nominal_bitrate == 500_000


def test_unknown_hop_product_is_partial_with_unknown_model():
    script = HOPSixScript()
    script.product_model = "UNKNOWN"
    source = _Source(
        _fd_channel(),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
        },
    )
    report = discover_hands(replace(_FAST, hop_request_ids=(1,)), source=source)
    candidate = report.require_one(allow_partial=True)
    assert candidate.model is None
    assert candidate.status is DiscoveryStatus.PARTIAL
    assert candidate.problems[0].code == "unsupported_product"
    assert report.create_hand_devices() == {}


@pytest.mark.parametrize("fd", (False, True))
@pytest.mark.parametrize(
    "broadcast,primary_model",
    [
        ("silent", "O6"),
        ("silent", "O6B"),
        ("two_hands", "O6"),
        ("two_hands", "O6B"),
        ("collision", "O6"),
    ],
)
def test_shared_discovery_broadcast_and_fallback(fd, broadcast, primary_model):
    wire = TransportKind.CAN_FD if fd else TransportKind.CAN
    transport_class = ScriptedO30Transport if fd else ClassicO30Transport
    uses_fallback = broadcast == "silent"
    primary = HOPSixScript("O6", HandSide.RIGHT, 0x028 if uses_fallback else 0x173)
    if primary_model == "O6B":
        primary.device_uid = "LHO6B 01.4-00P6-R-B-3-A"
    secondary = HOPSixScript("L6", HandSide.LEFT, 0x174)
    requests = []

    class Bus(transport_class):
        def send(self, message):
            data = bytes(message.data)
            addr = message.arbitration_id
            if addr == 0x7FF or data[0] == 0x41 and data[1] == 0:
                requests.append(addr)
            if addr == secondary.request_id:
                self.script = secondary
            else:
                self.script = primary
            receipt = super().send(message)
            if addr == 0x7FF and not uses_fallback:
                assert data == bytes((0x41, 0x59, 8 if fd else 3))
                endpoints = (
                    (primary, secondary)
                    if broadcast == "two_hands"
                    else (primary, primary)
                )
                for endpoint in endpoints:
                    reply = data + b"HOP".ljust(data[2], b"\0")
                    if fd:
                        self.emit(
                            CANFDMessage(
                                endpoint.request_id | 0x400,
                                reply,
                                is_extended_id=False,
                                frame_type=4,
                            )
                        )
                    else:
                        self.emit(
                            can.Message(
                                arbitration_id=endpoint.request_id | 0x400,
                                is_extended_id=False,
                                data=reply,
                            )
                        )
            return receipt

    channel = (
        replace(
            _fd_channel(),
            provider="socketcan",
            probe_protocols=(TransportKind.CAN_FD, TransportKind.CAN),
        )
        if fd
        else _classic_channel()
    )
    source = _Source(
        channel, {TransportKind.CAN: _empty_transport, wire: lambda: Bus(primary)}
    )
    report = discover_hands(replace(_FAST, response_timeout_s=0.015), source=source)
    assert [opened for opened, _ in source.created] == [wire]
    assert not [failure for failure in report.failures if failure.code != "no_response"]
    if broadcast == "silent":
        assert requests == [0x7FF, 0x027, 0x028, 0x001, 0x002]
        candidate = report.require_one()
        assert (candidate.model, candidate.side) == (primary_model, HandSide.RIGHT)
    elif broadcast == "collision":
        assert requests == [0x7FF]
        candidate = report.require_one(allow_partial=True)
        assert candidate.problems[0].code == "address_collision"
        assert not report.verified_candidates
    else:
        assert requests == [0x7FF, 0x173, 0x174]
        assert [
            (c.model, c.address.request_id) for c in report.verified_candidates
        ] == [(primary_model, 0x173), ("L6", 0x174)]
