"""L30 discovery must select a verified wire endpoint, not just a model."""

from contextlib import closing
from dataclasses import replace
from time import monotonic

import pytest

from linkerbot_hand import (
    AmbiguousHandError,
    DeviceConfig,
    DiscoveryStatus,
    HandSide,
    IdentityMismatchError,
    IncompleteIdentityError,
    ProtocolKind,
    TransportError,
    TransportKind,
    discover_hands,
)
from linkerbot_hand import TimeoutError as HandTimeoutError
from linkerbot_hand.discovery import _budget
from linkerbot_hand.discovery._engine import select_l30_endpoint
from linkerbot_transport import RouteSubscription, SendReceipt, TransportState
from linkerbot_transport.canfd import CANFDMessage
from linkerbot_transport.errors import TransportError as BusError
from linkerbot_transport.testing import FakeTransport
from tests.hand.api_v1.runtime.l30_canfd_fake import L30DeviceScript

from .test_discovery import _FAST, _empty_transport, _fd_channel, _route_key, _Source


class _L30Bus(FakeTransport[CANFDMessage]):
    """Right hand with torque control and an optional current-limit peer."""

    def __init__(self, node=3, *, current_limit=None, duplicate=None, clock=monotonic):
        super().__init__(route_key_of=_route_key, monotonic=clock)
        self.node = node
        self.current_limit = current_limit
        self.duplicate = duplicate
        self.payloads = {
            0xC3: bytes((node, 1)),
            0xC1: bytes(range(1, 10)),
            0xC0: b"FACTORY-17",
            0x01: bytes(34),
            0x35: bytes(17),
        }
        self.requests = []

    def send(self, message):
        receipt = super().send(message)
        if receipt.exception() is not None or not message.is_extended_id:
            return receipt
        self.requests.append(message)
        if self.current_limit is not None:
            for reply in self.current_limit.respond(message):
                self.emit(reply)
        command = (message.arbitration_id >> 12) & 0xFF
        if message.arbitration_id != (self.node << 20) | (command << 12):
            return receipt
        payload = self.payloads.get(command)
        if payload is not None:
            reply = CANFDMessage(
                arbitration_id=message.arbitration_id | 0x04000000,
                data=bytes((1 + len(payload), message.data[1], 0)) + payload,
                is_extended_id=True,
            )
            self.emit(reply)
            if self.duplicate == command:
                self.emit(reply)
        return receipt


def _discover(bus, nodes=(1, 3)):
    source = _Source(
        _fd_channel(),
        {TransportKind.CAN: _empty_transport, TransportKind.CAN_FD: lambda: bus},
    )
    return discover_hands(replace(_FAST, l30_node_ids=nodes), source=source)


class _CurrentLimit16:
    def respond(self, request):
        # DeviceInfo and product replies for J16, independent of the Z2 script.
        payload = {
            0x00605000: bytes.fromhex(
                "13 00 00 00 01 01 00 06 00 00 03 01 00 02 10 00 42 41"
            ),
            0x00607000: b"LHT30-06-001-L-B-3-A",
            0x00A03000: bytes(34),
            0x00A0B000: bytes(17),
        }.get(request.arbitration_id)
        if payload is None:
            return ()
        return (
            CANFDMessage(
                arbitration_id=request.arbitration_id - 0x1000 + 0x80,
                data=bytes((len(payload), 0, 0)) + payload,
                is_extended_id=True,
            ),
        )


@pytest.mark.parametrize("nodes", [(16, 2), (2,), (16,)])
def test_shared_l30_write_address_never_produces_a_controllable_candidate(nodes):
    bus = _L30Bus(2, current_limit=_CurrentLimit16())
    report = _discover(bus, nodes)
    assert {c.address.node_id for c in report.candidates} == set(nodes)
    for candidate in report.candidates:
        assert candidate.status is DiscoveryStatus.PARTIAL
        assert candidate.problems[0].code == "address_collision"
        with pytest.raises(IncompleteIdentityError):
            candidate.create_hand_device()
    assert all(not request.arbitration_id & (1 << 25) for request in bus.requests)


@pytest.mark.parametrize("nodes", [(16,), (2,), (16, 3)])
def test_l30_shared_write_address_does_not_block_nonconflicting_hands(nodes):
    bus = _L30Bus(
        2 if nodes == (2,) else 3,
        current_limit=None if nodes == (2,) else _CurrentLimit16(),
    )
    report = _discover(bus, nodes)
    assert {c.address.node_id for c in report.candidates} == set(nodes)
    assert all(c.status is DiscoveryStatus.VERIFIED for c in report.candidates)


@pytest.mark.parametrize("node", [2, 16])
@pytest.mark.parametrize("stage", ["first_open", "reopen", "recover"])
def test_l30_rechecks_shared_write_address_before_admitting_commands(node, stage):
    bus = _L30Bus(2, current_limit=_CurrentLimit16() if node == 16 else None)
    if node == 16:
        del bus.payloads[0xC3]
    candidate = _discover(bus, (node,)).require_one()
    config = DeviceConfig(identity_timeout_s=0.03)
    hand = candidate.create_hand_device(config=config)
    with closing(hand):
        if stage != "first_open":
            hand.open()
            if stage == "reopen":
                hand.close()
        # Another controller powers up after discovery. The selected hand
        # still answers with its original fingerprint and valid baseline.
        bus.current_limit = _CurrentLimit16()
        bus.payloads[0xC3] = b"\x02\x01"
        bus.requests.clear()
        with pytest.raises(IdentityMismatchError, match="0x02205000"):
            if stage == "recover":
                hand.recover(timeout=1)
            else:
                hand.open()
        assert not hand.get_health().connected
        assert all(not frame.arbitration_id & (1 << 25) for frame in bus.requests)


def test_l30_failed_peer_probe_is_not_silence(monkeypatch):
    bus = _L30Bus(2)
    candidate = _discover(bus, (2,)).require_one()
    send = bus.send

    def fail_peer(message):
        if message.arbitration_id == 0x00605000:
            return SendReceipt.failed(BusError("peer probe offline"))
        return send(message)

    with closing(
        candidate.create_hand_device(config=DeviceConfig(identity_timeout_s=0.03))
    ) as hand:
        with monkeypatch.context() as patch:
            patch.setattr(bus, "send", fail_peer)
            with pytest.raises(TransportError):
                hand.open()
            assert not hand.get_health().connected
        hand.open()
        assert hand.get_health().connected


def test_l30_interrupted_peer_window_cannot_confirm_recovery():
    bus = _L30Bus(2)
    candidate = _discover(bus, (2,)).require_one()
    config = DeviceConfig(identity_timeout_s=0.1, recovery_timeout_s=0.04)
    with closing(candidate.create_hand_device(config=config)) as hand:
        hand.open()
        bus.requests.clear()
        with pytest.raises(HandTimeoutError, match="recovery execution budget expired"):
            hand.recover(timeout=1)
        assert not hand.get_health().connected
        assert any(frame.arbitration_id == 0x00605000 for frame in bus.requests)


def test_l30_z_discovery_pins_nondefault_address_and_device_on_reopen():
    bus = _L30Bus()
    report = _discover(bus)
    candidate = report.require_one()
    assert candidate.model == "L30"
    assert candidate.side is HandSide.NOT_APPLICABLE
    assert candidate.reported_side is HandSide.RIGHT
    assert candidate.address.scheme == "l30_z_node_id"
    assert candidate.address.node_id == 3
    assert candidate.address.request_id == 0x003C3000
    assert candidate.address.response_id == 0x043C3000
    assert candidate.identity.product_code == "FACTORY-17"
    assert candidate.identity.firmware_version.text == "V4.5.6"
    assert bus.get_health().state is TransportState.CLOSED
    assert [m.arbitration_id for m in bus.requests[-3:]] == [
        0x003C3000,
        0x003C1000,
        0x003C0000,
    ]
    assert all(not m.arbitration_id & (1 << 25) for m in bus.requests)
    bus.requests.clear()
    hand = report.create_hand_devices()["l30r"]
    assert hand._get_profile().protocol is ProtocolKind.L30_Z
    assert not bus.requests
    with closing(hand.open()):
        assert hand.get_snapshot().device_info.product_code == "FACTORY-17"
        assert hand.get_angles(timeout=1).raw == (0,) * 17
    # A bound device must not re-scan the channel when opened.
    assert all(m.arbitration_id >> 20 == 3 for m in bus.requests)
    bus.requests.clear()
    bus.payloads[0xC0] = b"OTHER"
    with closing(hand), pytest.raises(IdentityMismatchError):
        hand.open()
    assert [m.arbitration_id for m in bus.requests] == [
        0x003C3000,
        0x003C1000,
        0x003C0000,
    ]


def test_distinct_l30_nodes_are_discoverable_but_not_auto_selected():
    bus = _L30Bus(current_limit=L30DeviceScript())
    report = _discover(bus)
    with pytest.raises(AmbiguousHandError):
        report.require_one()
    named = report.named_candidates()
    assert named["l30l"].address.scheme == "l30_node_id"
    assert named["l30r"].address.scheme == "l30_z_node_id"
    bus.open()
    with closing(bus), pytest.raises(IdentityMismatchError):
        select_l30_endpoint(bus, replace(_FAST, l30_node_ids=(1, 3)))


def test_l30_z_reply_before_its_own_request_does_not_claim_the_node():
    class StaleBus(_L30Bus):
        def send(self, message):
            receipt = super().send(message)
            if message.arbitration_id == 0x00604100:
                # A stale C3 arrives during the current-limit version DeviceInfo exchange.
                self.emit(
                    CANFDMessage(
                        arbitration_id=0x05FC3000,
                        data=b"\x03\x00\x00\x1f\x00",
                        is_extended_id=True,
                    )
                )
            return receipt

    bus = StaleBus(31)
    bus.open()
    with closing(bus):
        config = replace(_FAST, l30_node_ids=(1, 31))
        protocol, node, fingerprint = select_l30_endpoint(bus, config)
        assert (protocol, node) == (ProtocolKind.L30_Z, 31)
        assert fingerprint == ("l30_z", 31, "right", "FACTORY-17")


@pytest.mark.parametrize("dual_protocol", [True, False])
def test_same_node_conflicts_stop_before_any_product_queries(dual_protocol):
    bus = (
        _L30Bus(1, current_limit=L30DeviceScript())
        if dual_protocol
        else _L30Bus(1, duplicate=0xC3)
    )
    candidate = _discover(bus).require_one(allow_partial=True)
    assert candidate.problems[0].code == "address_collision"
    with pytest.raises(IncompleteIdentityError):
        candidate.create_hand_device()
    bus.open()
    with closing(bus), pytest.raises(IdentityMismatchError):
        select_l30_endpoint(bus, _FAST)
    # Neither the torque-control version C1 stage nor the current-limit version product code may be sent.
    assert not any(m.arbitration_id in {0x001C1000, 0x00606100} for m in bus.requests)


@pytest.mark.parametrize("command", (0xC3, 0xC1, 0xC0))
def test_l30_pause_after_first_reply_does_not_hide_queued_duplicates(
    command, monkeypatch, discovery_clock
):
    receive = RouteSubscription.receive

    def pause_after_receive(subscription, *, timeout_s=None):
        routed = receive(subscription, timeout_s=timeout_s)
        if routed.message.arbitration_id == 0x04300000 | (command << 12):
            # Both replies arrived in time. Only the consumer was descheduled.
            discovery_clock.sleep(2 * _FAST.response_timeout_s)
        return routed

    monkeypatch.setattr(RouteSubscription, "receive", pause_after_receive)
    report = _discover(_L30Bus(duplicate=command))
    assert not report.verified_candidates
    candidate = report.require_one(allow_partial=True)
    assert candidate.problems[0].code == (
        "address_collision" if command == 0xC3 else "malformed_identity"
    )


@pytest.mark.parametrize("command", [0xC3, 0xC1, 0xC0])
def test_l30_late_identity_reply_is_not_an_on_time_queued_reply(command, monkeypatch):
    receive = RouteSubscription.receive

    def receive_late(subscription, *, timeout_s=None):
        routed = receive(subscription, timeout_s=timeout_s)
        if routed.message.arbitration_id == 0x04300000 | (command << 12):
            return replace(routed, received_at_s=routed.received_at_s + 1)
        return routed

    monkeypatch.setattr(RouteSubscription, "receive", receive_late)
    assert not _discover(_L30Bus(), (3,)).verified_candidates


def test_l30_overflow_during_last_queued_reply_invalidates_identity(
    discovery_clock, monkeypatch
):
    class BusyBus(_L30Bus):
        def send(self, message):
            if message.arbitration_id == 0x003C0000:
                # An unrelated frame is queued immediately before C0.
                self.emit(stale)
            return super().send(message)

    bus = BusyBus()
    stale = CANFDMessage(arbitration_id=0x043C3000, data=b"", is_extended_id=True)
    receive = RouteSubscription.receive

    def receive_busy(subscription, *, timeout_s=None):
        routed = receive(subscription, timeout_s=timeout_s)
        if routed.message is stale:
            discovery_clock.sleep(_FAST.response_timeout_s * 2)
        if routed.message.arbitration_id == 0x043C0000:
            # The reader was delayed. New traffic overflowed the inbox just
            # as the final item in the bounded snapshot was being consumed.
            for _ in range(subscription.get_health().capacity + 1):
                bus.emit(routed.message)
        return routed

    monkeypatch.setattr(RouteSubscription, "receive", receive_busy)
    report = _discover(bus, (3,))
    assert not report.verified_candidates
    assert any(f.operation == "verify_l30_identity" for f in report.failures)


def test_l30_truncated_last_reply_window_does_not_verify_identity(discovery_clock):
    class SlowBus(_L30Bus):
        def send(self, message):
            if message.arbitration_id == 0x003C0000:
                # The C0 reply is valid, but there is no time left to exclude
                # another controller answering at that address.
                discovery_clock.sleep(
                    _budget.deadline.get()
                    - discovery_clock.monotonic()
                    - _FAST.response_timeout_s / 2
                )
            return super().send(message)

    # Timestamp the synchronous reply on the scan clock. A host scheduling
    # pause must not turn a truncated observation window into a late frame.
    report = _discover(SlowBus(clock=discovery_clock.monotonic))
    assert any(f.code == "scan_timeout" for f in report.failures)
    assert not report.verified_candidates
    assert report.require_one(allow_partial=True).problems[0].code == "identity_timeout"


@pytest.mark.parametrize(
    "command,payload,duplicate,problem",
    [
        (0xC3, b"\x02\x01", None, "identity_mismatch"),
        (0xC3, b"\x03\x02", None, "malformed_identity"),
        (0xC1, None, None, "identity_timeout"),
        (0xC0, b"A", 0xC0, "malformed_identity"),
    ],
)
def test_inconsistent_or_incomplete_l30_z_identity_stays_partial(
    command, payload, duplicate, problem
):
    bus = _L30Bus(duplicate=duplicate)
    bus.payloads[command] = payload
    candidate = _discover(bus).require_one(allow_partial=True)
    assert candidate.status is DiscoveryStatus.PARTIAL
    assert candidate.problems[0].code == problem
    with pytest.raises(IncompleteIdentityError):
        candidate.create_hand_device()


def test_auto_selection_does_not_accept_a_truncated_scan_or_hide_link_errors():
    bus = _L30Bus(1)
    bus.open()
    with closing(bus):
        with pytest.raises(HandTimeoutError):
            select_l30_endpoint(bus, replace(_FAST, total_timeout_s=0.021))
        with pytest.raises(HandTimeoutError):
            select_l30_endpoint(bus, replace(_FAST, l30_node_ids=(2,)))
        bus.payloads[0xC3] = b"\x02\x01"
        with pytest.raises(IdentityMismatchError):
            select_l30_endpoint(bus, _FAST)
        bus.send = lambda _: SendReceipt.failed(OSError("CAN disconnected"))
        with pytest.raises(TransportError, match="CAN disconnected"):
            select_l30_endpoint(bus, _FAST)
