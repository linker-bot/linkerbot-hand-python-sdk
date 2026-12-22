"""L30 discovery must distinguish late frames from delayed consumers."""

from dataclasses import replace

import pytest

from linkerbot_hand import TransportKind, discover_hands
from linkerbot_hand.protocols.l30.codec import SUB_DEVICE_INFO, SUB_PRODUCT_CODE
from linkerbot_hand.protocols.l30.framing import parse_can_id
from linkerbot_transport import RouteSubscription
from tests.hand.api_v1.runtime.l30_canfd_fake import (
    L30DeviceScript,
    ScriptedL30Transport,
)

from .test_discovery import _FAST, _empty_transport, _fd_channel, _Source


@pytest.mark.parametrize("command", [SUB_DEVICE_INFO, SUB_PRODUCT_CODE])
@pytest.mark.parametrize("case", ["late_frame", "delayed_reader", "queued_duplicate"])
def test_current_limit_reply_window(command, case, monkeypatch, discovery_clock):
    bus = ScriptedL30Transport(L30DeviceScript())
    source = _Source(
        _fd_channel(),
        {TransportKind.CAN: _empty_transport, TransportKind.CAN_FD: lambda: bus},
    )
    receive = RouteSubscription.receive
    injected = False

    def receive_reply(subscription, *, timeout_s=None):
        nonlocal injected
        routed = receive(subscription, timeout_s=timeout_s)
        if (
            injected
            or parse_can_id(routed.message.arbitration_id).subcommand != command
        ):
            return routed
        injected = True
        if case == "late_frame":
            return replace(routed, received_at_s=routed.received_at_s + 1)
        if case == "queued_duplicate":
            bus.emit(routed.message)
        # Only the reader is delayed. All frames in the inbox arrived in time.
        discovery_clock.sleep(2 * _FAST.response_timeout_s)
        return routed

    monkeypatch.setattr(RouteSubscription, "receive", receive_reply)
    report = discover_hands(_FAST, source=source)
    assert injected
    if case == "delayed_reader":
        assert report.require_one().model == "L30"
    else:
        assert not report.verified_candidates
