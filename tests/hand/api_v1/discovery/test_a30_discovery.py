"""A30 discovery selects a HOP profile from product identity, never its ID."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from linkerbot_hand import (
    DeviceConfig,
    DiscoveryStatus,
    HandSide,
    ProtocolKind,
    TransportKind,
    ValidationError,
    discover_hands,
)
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


def _discover_a30(script, wire=TransportKind.CAN_FD):
    if wire is TransportKind.CAN:
        source = _Source(
            _classic_channel(),
            {TransportKind.CAN: lambda: ClassicO30Transport(script)},
        )
    else:
        source = _Source(
            _fd_channel(),
            {
                TransportKind.CAN: _empty_transport,
                TransportKind.CAN_FD: lambda: ScriptedO30Transport(script),
            },
        )
    return discover_hands(
        config=replace(_FAST, hop_request_ids=(script.request_id,)), source=source
    )


@pytest.mark.parametrize("product", ["A30", "A30-30-001", "a30", "A30_Ind."])
@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
@pytest.mark.parametrize("wire", [TransportKind.CAN, TransportKind.CAN_FD])
def test_a30_discovery_recognizes_product_and_preserves_endpoint(product, side, wire):
    script = HOPSixScript(product, side, request_id=0x123)

    report = _discover_a30(script, wire)

    assert not report.failures
    candidate = report.require_one()
    assert candidate.model == "A30"
    assert candidate.identity.product_code == product
    assert candidate.side is side
    assert candidate.status is DiscoveryStatus.VERIFIED
    assert candidate.address.scheme == "hop_endpoint"
    assert candidate.address.request_id == 0x123
    assert candidate.address.response_id == 0x523
    assert candidate.wire_protocol is wire
    assert candidate.device_info.protocol_name == "HOP"
    assert not script.command_messages


@pytest.mark.parametrize("request_id", [1, 2])
def test_a30_discovery_does_not_guess_missing_side_from_default_probe_ids(request_id):
    script = HOPSixScript("A30", side=None, request_id=request_id)

    report = _discover_a30(script)

    candidate = report.require_one(allow_partial=True)
    assert candidate.model == "A30"
    assert candidate.side is None
    assert candidate.status is DiscoveryStatus.PARTIAL
    assert candidate.problems[0].code == "missing_side"
    assert report.create_hand_devices() == {}


def test_a30_discovery_preserves_explicit_id_when_constructing_classic_hand():
    script = HOPSixScript("A30", HandSide.LEFT, request_id=0x123)
    candidate = _discover_a30(script, TransportKind.CAN).require_one()

    with patch.object(
        type(candidate.transport),
        "create_transport",
        return_value=ClassicO30Transport(script),
    ):
        hand = candidate.create_hand_device()

    assert hand._config.hop_request_id == 0x123
    assert hand._config.hop_transport is TransportKind.CAN
    assert hand._get_profile().protocol is ProtocolKind.HOP
    with pytest.raises(ValidationError, match="disagrees"):
        candidate.create_hand_device(
            config=DeviceConfig(hop_request_id=2, hop_transport=TransportKind.CAN)
        )
    hand.close()


def test_a30_discovery_accepts_product_side_without_reported_side_field():
    script = HOPSixScript("A30-30-001-R", side=None, request_id=2)

    candidate = _discover_a30(script).require_one()

    assert candidate.model == "A30"
    assert candidate.side is HandSide.RIGHT


def test_a30_discovery_preserves_product_and_reported_side_mismatch():
    script = HOPSixScript("A30-30-001-L", HandSide.RIGHT, request_id=0x123)

    candidate = _discover_a30(script).require_one(allow_partial=True)

    assert candidate.model == "A30"
    assert candidate.status is DiscoveryStatus.PARTIAL
    assert candidate.problems[0].code == "identity_mismatch"
