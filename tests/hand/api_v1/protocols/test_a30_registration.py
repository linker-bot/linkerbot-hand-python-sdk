"""A30 registration requires HOP and an explicit standard request ID."""

import pytest

from linkerbot_hand import (
    DeviceConfig,
    HandDevice,
    HandSide,
    ProtocolKind,
    TransportKind,
    ValidationError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.protocols.a30 import A30ProtocolBackend
from linkerbot_hand.protocols.registry import create_protocol_backend
from linkerbot_transport import CANRouteKey


@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
@pytest.mark.parametrize("wire", [TransportKind.CAN, TransportKind.CAN_FD])
def test_a30_defaults_to_hop_for_both_wire_modes(side, wire):
    capabilities = get_declared_capabilities("a30", side=side, transport_kind=wire)

    assert capabilities.model == "A30"
    assert capabilities.protocol is ProtocolKind.HOP
    assert capabilities.side is side
    assert capabilities.transport.kind is wire
    assert not capabilities.operations.read_can_configuration
    assert not capabilities.operations.write_can_configuration
    assert not capabilities.operations.save_parameters


@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
@pytest.mark.parametrize("wire", [TransportKind.CAN, TransportKind.CAN_FD])
@pytest.mark.parametrize("request_id", [0, 0x123, 0x3FE])
def test_a30_backend_preserves_explicit_endpoint_without_side_defaults(
    side, wire, request_id
):
    capabilities = get_declared_capabilities("A30", side=side, transport_kind=wire)

    backend = create_protocol_backend(capabilities, hop_request_id=request_id)

    assert isinstance(backend, A30ProtocolBackend)
    assert backend.route_keys == (CANRouteKey(request_id | 0x400, False),)
    message = backend.identity_transaction(capabilities).request_messages[0]
    assert message.arbitration_id == request_id
    assert not message.is_extended_id


@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_a30_backend_requires_explicit_hop_request_id(side):
    capabilities = get_declared_capabilities("A30", side=side)

    with pytest.raises(ValidationError, match="explicit hop_request_id"):
        create_protocol_backend(capabilities)
    with pytest.raises(ValidationError, match="explicit hop_request_id"):
        create_protocol_backend(capabilities, o30_request_id=1)


def test_a30_backend_rejects_o30_alias_even_with_explicit_hop_request_id():
    capabilities = get_declared_capabilities("A30", side="left")

    with pytest.raises(ValidationError, match="only valid for O30"):
        create_protocol_backend(
            capabilities, hop_request_id=0x123, o30_request_id=0x123
        )


def test_a30_rejects_legacy_protocol():
    with pytest.raises(ValidationError, match="does not support legacy"):
        get_declared_capabilities("A30", side="left", protocol="legacy")


@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_a30_classic_hand_construction_accepts_explicit_endpoint_without_io(side):
    hand = HandDevice(
        model="A30",
        side=side,
        transport=object(),
        config=DeviceConfig(hop_transport=TransportKind.CAN, hop_request_id=0x123),
    )

    assert hand._get_profile().protocol is ProtocolKind.HOP
    assert hand._get_profile().transport.kind is TransportKind.CAN
    hand.close()
