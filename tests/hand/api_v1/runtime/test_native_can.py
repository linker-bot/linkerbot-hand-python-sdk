"""C++ CAN cycles exercised with virtual hand peers."""

import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event

import can
import pytest
from can.interfaces.virtual import VirtualBus

from linkerbot_hand import (
    AngleFeedbackPolicy,
    CommandStage,
    DataOrigin,
    DeviceConfig,
    HandDevice,
    HandSide,
    PollingPlan,
    ProtocolError,
    TransportKind,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.discovery._classic_routes import classic_discovery_route_key
from linkerbot_hand.protocols.o30.codec import MI_POSITION
from linkerbot_hand.runtime._clock import SystemClock
from linkerbot_hand.runtime._transaction_runner import TransactionRunner
from linkerbot_hand.runtime._transport_binding import create_transport_binding
from linkerbot_transport import CANRouteKey
from linkerbot_transport.can import CANTransport
from tests.hand.api_v1.sample_contract import native_sample

from .a30_fake import A30DeviceScript, ClassicA30Transport
from .classic_can_fake import ScriptedClassicCANTransport, make_script, wait_until
from .o30_canfd_fake import O30DeviceScript
from .o30_classic_fake import ClassicO30Transport


@pytest.fixture
def native_channel(monkeypatch, native_cycle_timer):
    monkeypatch.setenv("LINKERBOT_TRANSPORT_BACKEND", "native")
    return f"native-hand-{uuid.uuid4().hex}"


def make_hand(transport):
    return HandDevice(
        model="O30",
        side="right",
        transport=transport,
        config=DeviceConfig(hop_transport=TransportKind.CAN),
    )


def test_native_request_keeps_user_transport_and_rejects_missing_native(monkeypatch):
    monkeypatch.setenv("LINKERBOT_TRANSPORT_BACKEND", "native")
    monkeypatch.setitem(sys.modules, "linkerbot_transport.native", None)
    with closing(make_hand(ClassicO30Transport(O30DeviceScript()))) as hand:
        hand.open()
        command = hand.set_angles([17] * 20)
        assert command.wait(timeout=2) is CommandStage.ACKNOWLEDGED
    with pytest.raises(ValidationError, match="native support"):
        make_hand(CANTransport("test", "virtual")).open()


def test_native_rejects_custom_routing(native_channel):
    descriptor = CANTransport(
        native_channel, "virtual", route_key_of=lambda _: CANRouteKey(1, False)
    )
    with pytest.raises(UnsupportedOperationError, match="routing"):
        make_hand(descriptor).open()


def test_native_missing_extension_maps_to_hand_error(monkeypatch):
    monkeypatch.setenv("LINKERBOT_TRANSPORT_BACKEND", "native")
    monkeypatch.setitem(sys.modules, "linkerbot_transport._native_tx", None)
    with pytest.raises(UnsupportedOperationError, match="extension unavailable"):
        make_hand(CANTransport("test", "virtual")).open()


@pytest.mark.parametrize("model", ("L6", "O6", "L20Lite", "L20"))
@pytest.mark.parametrize("side", (HandSide.LEFT, HandSide.RIGHT))
def test_explicit_read_ignores_local_target(native_channel, monkeypatch, model, side):
    script = make_script(model, side)
    peer = ScriptedClassicCANTransport(script)
    receive = VirtualBus.recv
    pending = None
    active = False
    injected = False

    def receive_with_echo(bus, *args, **kwargs):
        nonlocal pending, injected
        if pending is not None:
            response, pending = pending, None
            return response
        response = receive(bus, *args, **kwargs)
        if response is None or not active or injected:
            return response
        injected = True
        pending = response
        return can.Message(
            arbitration_id=response.arbitration_id,
            is_extended_id=False,
            is_rx=False,
            data=[response.data[0], *([203] * (len(response.data) - 1))],
        )

    monkeypatch.setattr(VirtualBus, "recv", receive_with_echo)
    with (
        _virtual_peer(native_channel, monkeypatch, peer),
        closing(
            HandDevice(
                model=model,
                side=side,
                transport=CANTransport(native_channel, "virtual"),
            ).open()
        ) as hand,
    ):
        expected = hand.get_angles(timeout=1).raw
        active = True
        assert hand.get_angles(timeout=1).raw == expected
        assert injected


@pytest.mark.parametrize("model", ("L6", "L20", "O30"))
def test_standard_explicit_tactile_read_keeps_native_receive_route(
    native_channel, monkeypatch, model
):
    from linkerbot_transport._hand_cycle import HandCycle

    if model == "O30":
        script = O30DeviceScript()
        script.sensor_variant = "TSSP_JZG"
        peer = ClassicO30Transport(script)
        hand = make_hand(CANTransport(native_channel, "virtual"))
    else:
        peer = ScriptedClassicCANTransport(make_script(model, HandSide.RIGHT))
        hand = HandDevice(
            model=model,
            side="right",
            transport=CANTransport(native_channel, "virtual"),
        )
    with _virtual_peer(native_channel, monkeypatch, peer), closing(hand.open()):

        def reject_handoff(self):
            pytest.fail("standard native read parked telemetry")

        monkeypatch.setattr(HandCycle, "pause", reject_handoff)
        hand.start_polling(PollingPlan(angles_hz=20))
        first = hand.get_angles(timeout=2)
        force = hand.get_force("fn", timeout=3).fn
        later = hand.get_angles(timeout=2)
        assert force.raw is not None
        assert later.meta.sequence > first.meta.sequence
        hand.stop_polling()


@pytest.fixture
def o30_peer(native_channel, monkeypatch):
    with _virtual_peer(
        native_channel, monkeypatch, ClassicO30Transport(O30DeviceScript())
    ) as peer:
        yield peer


@contextmanager
def _virtual_peer(native_channel, monkeypatch, script):
    with VirtualBus(channel=native_channel) as peer:
        script.open()
        try:
            peer_send = peer.send
            monkeypatch.setattr(script, "emit", peer_send)
            send = VirtualBus.send

            def answer(bus, message, *args, **kwargs):
                send(bus, message, *args, **kwargs)
                if bus is not peer:
                    script.send(message).result(timeout=1)

            monkeypatch.setattr(VirtualBus, "send", answer)
            yield script
        finally:
            script.close()


def test_native_a30_failed_remap_discards_queued_writes_and_polls(
    native_channel, monkeypatch
):
    script = A30DeviceScript()
    with (
        _virtual_peer(native_channel, monkeypatch, ClassicA30Transport(script)),
        closing(
            HandDevice(
                model="A30",
                side="right",
                transport=CANTransport(native_channel, "virtual"),
                config=DeviceConfig(
                    hop_request_id=script.request_id,
                    hop_transport=TransportKind.CAN,
                    command_rate_hz=2,
                ),
            ).open()
        ) as hand,
    ):
        hand.start_polling(PollingPlan(angles_hz=30))
        target = (100,) * len(hand.joint_names)
        assert hand.set_angles(target).wait(timeout=1) is CommandStage.ACKNOWLEDGED
        pending = hand.set_angles(target)
        wait_until(lambda: hand.get_health().pending_commands == 1)
        script.mapping_enabled = True
        with pytest.raises(UnsupportedOperationError, match="mapping disabled"):
            hand.get_device_info(timeout=2)
        assert pending.wait(timeout=1) is CommandStage.FAILED
        assert pending.sent_frames == 0
        after = len(script.sent_messages)
        time.sleep(0.55)  # Cross the old command deadline and multiple poll ticks.
        assert len(script.sent_messages) == after
        script.mapping_enabled = False
        retry_commands = []
        original_read = script._read

        def submit_before_mapping_reply(main_index, sub_index, length, *, rts):
            if main_index == 0 and sub_index == 0x25:
                retry_commands.append(hand.set_angles(target))
            return original_read(main_index, sub_index, length, rts=rts)

        monkeypatch.setattr(script, "_read", submit_before_mapping_reply)
        hand.get_device_info(timeout=2)
        assert len(retry_commands) == 1
        assert retry_commands[0].wait(timeout=1) is CommandStage.FAILED
        assert retry_commands[0].sent_frames == 0
        sequence = hand.get_snapshot().angles.meta.sequence
        wait_until(lambda: hand.get_snapshot().angles.meta.sequence > sequence)
        hand.stop_polling()
        assert len(script.command_messages) == 8


@pytest.mark.parametrize("route_key_of", [None, classic_discovery_route_key])
def test_native_o30_acknowledges_five_writes(native_channel, o30_peer, route_key_of):
    descriptor = CANTransport(native_channel, "virtual", route_key_of=route_key_of)
    with closing(make_hand(descriptor)) as hand:
        hand.open()
        if route_key_of is None:
            hand.recover(timeout=2)
        command = hand.set_angles([17] * 20)
        assert command.wait(timeout=2) is CommandStage.ACKNOWLEDGED
        assert command.sent_frames == 5
        writes = [
            m.data[1]
            for m in o30_peer.requests
            if len(m.data) > 3 and m.data[0] & 0x7F == 1
        ]
        assert writes == [0, 5, 10, 15, 20]


@pytest.mark.parametrize("failure", ["drop_write_si", "error_write_si"])
def test_native_o30_failed_ack_stops_after_third_write(
    native_channel, o30_peer, failure
):
    setattr(o30_peer, failure, 10)
    with closing(make_hand(CANTransport(native_channel, "virtual"))) as hand:
        hand.open()
        before = hand.get_snapshot().angles.raw
        command = hand.set_angles([17] * 20)
        assert command.wait(timeout=2) is CommandStage.FAILED
        assert command.sent_frames == 3
        assert hand.get_snapshot().angles.raw == before


def right_p7(descriptor):
    from linkerbot_transport.native import NativeDevice

    return NativeDevice(
        descriptor,
        identity="arm:p7:right",
        arm=True,
        send_period_s=0.0003,
        fifo_capacity=2000,
        join_timeout_s=2.0,
        standard_tx_ids=range(0x33, 0x3A),
    )


@pytest.mark.parametrize("model", ["L6", "O6", "O30", "A30"])
def test_native_hop_request_collision_blocks_handshake(native_channel, o30_peer, model):
    descriptor = CANTransport(native_channel, "virtual")
    with closing(right_p7(descriptor)) as arm:
        arm.open()
        hand = HandDevice(
            model=model,
            side="right",
            protocol="hop",
            transport=descriptor,
            config=DeviceConfig(hop_transport=TransportKind.CAN, hop_request_id=0x33),
        )
        with closing(hand), pytest.raises(ValidationError, match="transmit ID 0x33"):
            hand.open()
        assert not o30_peer.requests
        assert arm.get_health().connected


def test_native_arm_blocks_recovery_without_disconnect(
    native_channel, o30_peer, monkeypatch
):
    descriptor = CANTransport(native_channel, "virtual")
    arm = right_p7(descriptor)
    with closing(make_hand(descriptor)) as hand:
        hand.open()
        generation = hand.get_snapshot().connection_generation
        with closing(arm):
            arm.open()
            started, release = Event(), Event()
            send = o30_peer.send

            def hold_write(message):
                if len(message.data) > 3 and message.data[0] & 0x7F == 1:
                    started.set()
                    assert release.wait(timeout=2)
                return send(message)

            monkeypatch.setattr(o30_peer, "send", hold_write)
            pending = hand.set_angles([15] * 20)
            try:
                assert started.wait(timeout=2)
                with pytest.raises(ValidationError, match="channel reset requires"):
                    hand.recover(timeout=2)
            finally:
                release.set()
            assert pending.wait(timeout=2) is CommandStage.ACKNOWLEDGED
            assert pending.sent_frames == 5
            assert hand.get_snapshot().connection_generation == generation
            command = hand.set_angles([17] * 20)
            assert command.wait(timeout=2) is CommandStage.ACKNOWLEDGED
        hand.recover(timeout=2)
        assert hand.get_snapshot().connection_generation == generation + 1


def classic_binding(channel, address):
    return create_transport_binding(
        CANTransport(channel, "virtual"),
        endpoint_id=CANRouteKey(address, False),
        fifo_capacity=DeviceConfig().mailbox_capacity,
        join_timeout_s=2.0,
        clock=SystemClock(),
    )


def test_native_hop_request_cannot_reuse_legacy_hand_id(native_channel, o30_peer):
    with closing(classic_binding(native_channel, 0x27)) as legacy:
        legacy.open()
        hand = HandDevice(
            model="O30",
            side="right",
            transport=CANTransport(native_channel, "virtual"),
            config=DeviceConfig(hop_transport=TransportKind.CAN, hop_request_id=0x27),
        )
        with closing(hand), pytest.raises(ValidationError, match="transmit ID 0x27"):
            hand.open()
        assert not o30_peer.requests


def test_native_binding_validates_endpoint_before_scheduling(native_channel):
    from linkerbot_hand.runtime._native_binding import NativeBinding

    binding = classic_binding(native_channel, 0x27)
    assert isinstance(binding, NativeBinding)
    for submit in (binding.submit, binding.replace_latest_if_pending):
        with pytest.raises(ValidationError, match="endpoint_id"):
            submit((can.Message(),), endpoint_id=CANRouteKey(0x28, False))


def test_native_sibling_reset_remains_visible_after_wake_clear(native_channel):
    from linkerbot_hand.runtime._route_mailbox import RouteMailbox
    from linkerbot_transport.errors import ClosedError

    wake = Event()
    with (
        closing(classic_binding(native_channel, 0x27)) as first,
        closing(classic_binding(native_channel, 0x28)) as second,
    ):
        first.open()
        second.open()
        with closing(
            RouteMailbox(
                binding=first,
                route_keys=(CANRouteKey(0x27, False),),
                route_capacity=4,
                mailbox_capacity=4,
                wake=wake,
            )
        ) as mailbox:
            mailbox.start()
            assert mailbox.pop() is None
            second.recover()
            assert wake.wait(timeout=2)
            # Model the race between the actor's last pop and _wait_for_work.
            wake.clear()
            assert mailbox.has_pending()
            assert mailbox.pop() is None
            assert isinstance(mailbox.error(), ClosedError)


@pytest.mark.usefixtures("compatibility_cycle")
def test_native_polling_advances_while_python_publication_is_blocked(
    native_channel, o30_peer, monkeypatch
):
    """Completing a read in Python must not gate the next wire transaction."""
    blocked = Event()
    release = Event()
    complete = TransactionRunner.complete_native

    def delayed(self, *args, **kwargs):
        blocked.set()
        assert release.wait(2)
        return complete(self, *args, **kwargs)

    monkeypatch.setattr(TransactionRunner, "complete_native", delayed)
    with closing(make_hand(CANTransport(native_channel, "virtual"))) as hand:
        hand.open()
        original = hand.get_snapshot().angles.meta.sequence
        reads = o30_peer.script.read_counts
        key = MI_POSITION, False
        hand.start_polling(PollingPlan(angles_hz=100))
        try:
            assert blocked.wait(1)
            before = reads[key]
            deadline = time.monotonic() + 1
            # One classic O30 position sample needs five successful stages.
            while reads[key] < before + 20 and time.monotonic() < deadline:
                time.sleep(0.001)
            assert reads[key] >= before + 20
            assert hand.get_snapshot().angles.meta.sequence == original
        finally:
            release.set()
        command = hand.set_angles([23] * 20)
        assert command.wait(timeout=2) is CommandStage.ACKNOWLEDGED
        assert hand.get_snapshot().angles.meta.sequence > original
        hand.stop_polling()
        after = reads[key]
        time.sleep(0.04)
        assert reads[key] == after
        assert hand.get_angles(timeout=1).raw == (23,) * 20


def test_native_command_rate_latest_and_command_only_feedback(native_channel, o30_peer):
    with closing(
        HandDevice(
            model="O30",
            side="right",
            transport=CANTransport(native_channel, "virtual"),
            config=DeviceConfig(hop_transport=TransportKind.CAN, command_rate_hz=5),
        )
    ) as hand:
        hand.open()
        reads = o30_peer.script.read_counts
        key = MI_POSITION, False
        before = reads[key]
        hand.start_polling(
            PollingPlan(
                angles_hz=100, angle_feedback=AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
            )
        )
        first = hand.set_angles([17] * 20)
        assert first.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        replaced = hand.set_angles([21] * 20)
        time.sleep(0.02)
        latest = hand.set_angles([23] * 20)
        assert replaced.wait(timeout=1) is CommandStage.SUPERSEDED
        assert latest.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        hand.stop_polling()
        assert reads[key] == before
        assert hand.get_snapshot().angles.raw == (23,) * 20


@pytest.mark.parametrize(
    "policy", [AngleFeedbackPolicy.QUERY_ONLY, AngleFeedbackPolicy.ADAPTIVE]
)
def test_native_position_read_policy_during_motion(native_channel, o30_peer, policy):
    with closing(make_hand(CANTransport(native_channel, "virtual"))) as hand:
        hand.open()
        reads = o30_peer.script.read_counts
        key = MI_POSITION, False
        before = reads[key]
        hand.start_polling(PollingPlan(angles_hz=20, angle_feedback=policy))
        deadline = time.monotonic() + 0.24
        while time.monotonic() < deadline:
            assert hand.set_angles([21] * 20).wait(1) is CommandStage.ACKNOWLEDGED
            time.sleep(0.005)
        if policy is AngleFeedbackPolicy.QUERY_ONLY:
            assert reads[key] - before >= 3 * 5
        else:
            assert reads[key] - before <= 2 * 5
            last = reads[key]
            wait_until(lambda: reads[key] > last)


def test_native_timeout_pause_and_rearm(native_channel, o30_peer, monkeypatch):
    with closing(
        HandDevice(
            model="O30",
            side="right",
            transport=CANTransport(native_channel, "virtual"),
            config=DeviceConfig(
                hop_transport=TransportKind.CAN, transaction_timeout_s=0.03
            ),
        )
    ) as hand:
        hand.open()
        plan = PollingPlan(angles_hz=100)
        original = hand.get_snapshot().angles.meta.sequence
        o30_peer.requests.clear()
        with monkeypatch.context() as patch:
            patch.setattr(o30_peer, "emit", lambda message: None)
            hand.start_polling(plan)
            wait_until(
                lambda: any(channel.paused for channel in hand.get_health().channels)
            )
            time.sleep(0.05)
            assert len(o30_peer.requests) == 3
        hand.start_polling(plan)
        wait_until(lambda: hand.get_snapshot().angles.meta.sequence > original)
        assert hand.get_health().polling_active


def test_native_l30_z_explicit_and_periodic_reads_share_counter():
    from unittest.mock import Mock

    from linkerbot_hand import TelemetrySemantic
    from linkerbot_hand.capabilities.registry import get_declared_capabilities
    from linkerbot_hand.protocols.l30_z import L30ZProtocolBackend
    from linkerbot_hand.runtime._native_cycle import NativeCycles, poll_transaction
    from linkerbot_hand.runtime.poll_scheduler import PollScheduler

    backend = L30ZProtocolBackend(HandSide.NOT_APPLICABLE, node_id=6)
    caps = get_declared_capabilities("L30", protocol="l30_z")
    semantic = TelemetrySemantic.ANGLES
    assert backend.read_transaction(semantic, caps).request_messages[0].data[1] == 0
    polling = PollScheduler(caps)
    polling.replace(PollingPlan(angles_hz=20), now=1)
    wire = Mock()
    cycle = NativeCycles(wire, None)
    cycle.configure(polling, backend, caps)
    cycle.configure(polling, backend, caps)
    wire.set_poll.assert_called_once()
    stages = wire.set_poll.call_args.args[2]
    [(_, _, _, matches, _, counter, _)] = stages
    assert matches == [(0x04601000, True, b"", b"")]
    assert next(counter) == 1
    poll_transaction(backend, semantic, caps)
    assert backend.read_transaction(semantic, caps).request_messages[0].data[1] == 0x20
    assert next(counter) == 3


@contextmanager
def _block_after_native_submit(monkeypatch):
    from linkerbot_hand.runtime._native_cycle import NativeCycles

    blocked = Event()
    release = Event()
    submit = NativeCycles.command

    def delay_actor(self, *args, **kwargs):
        result = submit(self, *args, **kwargs)
        blocked.set()
        assert release.wait(2)
        return result

    monkeypatch.setattr(NativeCycles, "command", delay_actor)
    try:
        yield blocked
    finally:
        release.set()


@pytest.mark.usefixtures("compatibility_cycle")
def test_native_queued_command_dispatches_while_actor_is_blocked(
    native_channel, o30_peer, monkeypatch
):
    with closing(
        HandDevice(
            model="O30",
            side="right",
            transport=CANTransport(native_channel, "virtual"),
            config=DeviceConfig(hop_transport=TransportKind.CAN, command_rate_hz=10),
        )
    ) as hand:
        hand.open()
        assert hand.set_angles([17] * 20).wait(1) is CommandStage.ACKNOWLEDGED
        o30_peer.requests.clear()
        with _block_after_native_submit(monkeypatch) as blocked:
            command = hand.set_angles([20] * 20)
            assert blocked.wait(1)
            wait_until(lambda: len(o30_peer.requests) == 5)
            assert [message.data[1] for message in o30_peer.requests] == [
                0,
                5,
                10,
                15,
                20,
            ]
            assert not command.done
        assert command.wait(1) is CommandStage.ACKNOWLEDGED
        assert hand.get_snapshot().angles.raw == (20,) * 20


@pytest.mark.parametrize(("drop_si", "sent"), [(None, 5), (10, 3)])
@pytest.mark.usefixtures("compatibility_cycle")
def test_native_close_preserves_unconsumed_send_receipts(
    native_channel, o30_peer, monkeypatch, drop_si, sent
):
    with closing(make_hand(CANTransport(native_channel, "virtual"))) as hand:
        hand.open()
        actor = hand._runtime._actor
        o30_peer.requests.clear()
        o30_peer.drop_write_si = drop_si
        with ThreadPoolExecutor(1) as pool:
            with _block_after_native_submit(monkeypatch) as blocked:
                command = hand.set_angles([20] * 20)
                assert blocked.wait(1)
                wait_until(lambda: len(o30_peer.requests) == sent)
                closing_now = pool.submit(hand.close)
                wait_until(actor._stop.is_set)
            closing_now.result(timeout=2)
        assert command.wait(1) is CommandStage.FAILED
        assert command.sent_frames == sent


def test_native_reconfigure_dispatches_only_the_exclusive_write(
    native_channel, o30_peer
):
    with closing(
        HandDevice(
            model="O30",
            side="right",
            transport=CANTransport(native_channel, "virtual"),
            config=DeviceConfig(hop_transport=TransportKind.CAN, command_rate_hz=1),
        )
    ) as hand:
        hand.open()
        assert hand.set_angles([17] * 20).wait(1) is CommandStage.ACKNOWLEDGED
        o30_peer.requests.clear()
        pending = hand.set_angles([21] * 20)
        wait_until(lambda: hand.get_health().pending_commands == 1)
        hand.set_can_id(0x123, timeout=0.5)
        assert [bytes(m.data) for m in o30_peer.requests] == [b"\xb5\x00\x02\x23\x01"]
        assert pending.wait(1) is CommandStage.FAILED
        assert pending.sent_frames == 0
        assert hand.get_snapshot().angles is None


def test_native_close_rejects_pending_command_without_sending(native_channel, o30_peer):
    with closing(
        HandDevice(
            model="O30",
            side="right",
            transport=CANTransport(native_channel, "virtual"),
            config=DeviceConfig(hop_transport=TransportKind.CAN, command_rate_hz=1),
        )
    ) as hand:
        hand.open()
        assert hand.set_angles([17] * 20).wait(1) is CommandStage.ACKNOWLEDGED
        o30_peer.requests.clear()
        pending = hand.set_angles([21] * 20)
        time.sleep(0.02)
    assert pending.wait(1) is CommandStage.FAILED
    assert not o30_peer.requests


def test_native_l30_write_filter_tracks_ack_counter_across_wrap():
    from linkerbot_hand.capabilities.registry import get_declared_capabilities
    from linkerbot_hand.capabilities.types import CommandSemantic
    from linkerbot_hand.protocols.l30_z import L30ZProtocolBackend
    from linkerbot_hand.runtime._native_cycle import wire_stages

    backend = L30ZProtocolBackend(HandSide.NOT_APPLICABLE, node_id=6)
    caps = get_declared_capabilities("L30", protocol="l30_z")
    for counter in (*range(16), 0):
        tx = backend.command_transaction(CommandSemantic.TORQUES, (1,) * 17, caps)
        [stage] = wire_stages(tx, None)
        [(reply_id, extended, mask, expected)] = stage[3]
        assert (reply_id, extended) == (0x06602000, True)
        # A stale ACK on the right route must not consume the current stage.
        assert mask == b"\x00\xf0"
        assert expected == bytes((0, counter << 4))


@pytest.mark.parametrize("answer", ["ok", "fault", "stale", "cancel"])
def test_native_l30_enable_waits_for_verified_ack_and_delay(native_channel, answer):
    from linkerbot_hand.capabilities.registry import get_declared_capabilities
    from linkerbot_hand.protocols.l30_z import L30ZProtocolBackend
    from linkerbot_hand.runtime._native_cycle import wire_stages
    from linkerbot_transport.canfd import CANFDMessage, PythonCANFDTransport
    from linkerbot_transport.errors import TimeoutError as RouteTimeout
    from linkerbot_transport.native import NativeDevice

    node = 6
    req_id, reply_id = 0x02608000, 0x06608000
    caps = get_declared_capabilities("L30", protocol="l30_z")
    backend = L30ZProtocolBackend(HandSide.NOT_APPLICABLE, node_id=node)
    transaction = backend.operation_transaction("enable", caps)
    plans = wire_stages(transaction, 0.15, delays=True)
    assert len(plans) == 2  # No Python transaction runner owns wire timing.

    def station(identity):
        return NativeDevice(
            PythonCANFDTransport(native_channel, "fake"),
            identity=identity,
            arm=False,
            send_period_s=0,
            fifo_capacity=16,
            join_timeout_s=2,
        )

    with closing(station("hand")) as device, closing(station("peer")) as peer:
        device.open()
        peer.open()
        route = device.subscribe_routes([CANRouteKey(reply_id, True)])
        requests = peer.subscribe_routes([CANRouteKey(req_id, True)])
        wire = device.hand_cycle(0.004, route)

        def reply(counter, status=0):
            message = CANFDMessage(
                arbitration_id=reply_id,
                is_extended_id=True,
                data=bytes([1, counter, status]),
            )
            return peer.submit([message], endpoint_id="peer").result(timeout=1)

        try:
            assert wire.command(1, plans, False)
            wire.resume()
            first = requests.receive(timeout_s=1).message
            assert first.data[:2] == bytes([17, 0])
            assert first.data[2:19] == bytes(17)
            if answer == "stale":
                reply(0xF0)
                with pytest.raises(RouteTimeout):
                    requests.receive(timeout_s=0.03)
            ack = reply(first.data[1], 0x20 if answer == "fault" else 0)
            if answer == "fault":
                wire.wait(1)
                event = wire.take()
                assert event[2:4] == ("failed", 1)
                assert event[6][0][0].data == bytes([1, 0, 0x20])
                assert requests.try_receive() is None
            elif answer == "cancel":
                # Stop while the second stage still has a minimum quiet interval.
                wire.stop()
                assert requests.try_receive() is None
            else:
                second = requests.receive(timeout_s=1)
                assert second.received_at_s - ack.completed_at_s >= 0.198
                assert second.message.data[:19] == bytes([17, 16] + [1] * 17)
                reply(second.message.data[1])
                while True:
                    wire.wait(1)
                    event = wire.take()
                    assert event is not None
                    if event[1] and event[2] == "ok":
                        assert event[3] == 2
                        break
        finally:
            wire.stop()


def test_native_fixed_canfd_tactile_plans():
    from linkerbot_hand import TelemetrySemantic
    from linkerbot_hand.capabilities.registry import get_declared_capabilities
    from linkerbot_hand.protocols.l30 import L30ProtocolBackend
    from linkerbot_hand.protocols.l30_z import L30ZProtocolBackend
    from linkerbot_hand.runtime._native_cycle import poll_transaction, wire_stages

    for backend, caps, expected in (
        (
            L30ProtocolBackend(HandSide.NOT_APPLICABLE),
            get_declared_capabilities("L30"),
            False,
        ),
        (
            L30ZProtocolBackend(HandSide.NOT_APPLICABLE),
            get_declared_capabilities("L30", protocol="l30_z"),
            True,
        ),
    ):
        query = poll_transaction(backend, TelemetrySemantic.FORCE, caps)
        stages = wire_stages(query, None)
        assert len(stages) == 5
        assert all(
            stage[3] == (stage[0][0].arbitration_id, expected, "l30_tactile")
            for stage in stages
        )


@pytest.fixture
def native_force_events(monkeypatch, compatibility_cycle):
    """Observe wire completions without bypassing the public sample decoder."""
    events = []
    complete = TransactionRunner.complete_native

    def observe(self, transaction, event, **kwargs):
        if event.key == "force" and not event.token:
            events.append(event)
        return complete(self, transaction, event, **kwargs)

    monkeypatch.setattr(TransactionRunner, "complete_native", observe)
    return events


@pytest.mark.parametrize("model", ("O6", "L6", "L20Lite", "L20"))
def test_native_five_finger_poll(
    native_channel, monkeypatch, native_force_events, model
):
    script = make_script(model, HandSide.RIGHT)
    with (
        _virtual_peer(native_channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model=model,
                side="right",
                transport=CANTransport(native_channel, "virtual"),
            ).open()
        ) as hand,
    ):
        hand.start_polling(PollingPlan(force_fn_hz=10))
        wait_until(lambda: len(native_force_events) >= 2)
        hand.stop_polling()
        event = native_force_events[0]
        assert event.status == "ok"
        if model == "L20" and hasattr(
            hand._runtime._actor._cycle.wire, "set_l20_probe_poll"
        ):
            assert (
                event.sent_frames == 6
            )  # A verified B0 is part of this cold native cycle.
            assert (
                len(event.replies[0]) == 1 and event.replies[0][0].data[:1] == b"\xb0"
            )
            assert native_force_events[1].sent_frames == 5
            event = native_force_events[1]
        else:
            assert event.sent_frames == 5
        rows, columns = script.tactile_shape
        if event.l6 is not None:
            assert model == "L6" and not event.replies
            assert len(event.l6[0]) == 360
        else:
            assert [len(group) for group in event.replies] == [
                rows + (model == "L20")
            ] * 5
        force = hand.get_snapshot().force
        assert len(force.fn.raw) == 5 and len(force.fn.raw[0]) == rows * columns
        assert force.fn.raw[0][:columns] == tuple(range(columns))
        if model == "L20":
            assert script.read_counts[0xB0] == 1
            assert force.fns.raw == tuple((value,) for value in script.l20_fns)


def test_native_l6_raw_feedback_and_whole_hand_without_python_frames(
    native_channel, monkeypatch, native_force_events
):
    from linkerbot_hand.protocols.l6 import L6ProtocolBackend
    from linkerbot_transport import _native

    if not hasattr(_native.HandCycle, "l6_command"):
        pytest.skip("transport was built without the L6 SDK")
    script = make_script("L6", HandSide.LEFT)
    peer = ScriptedClassicCANTransport(script)
    with (
        _virtual_peer(native_channel, monkeypatch, peer),
        closing(
            HandDevice(
                model="L6",
                side="left",
                transport=CANTransport(native_channel, "virtual"),
            ).open()
        ) as hand,
    ):
        baseline = hand.get_force("fn").fn
        emit = peer.emit

        def high_nibble_rows(frame):
            if 0xB1 <= frame.data[0] <= 0xB5:
                frame.data[1] <<= 4
                if frame.data[1] == 0x30:
                    emit(frame)  # identical duplicate
            emit(frame)

        def unexpected(*args, **kwargs):
            raise AssertionError("L6 cycles must not build Python frame transactions")

        monkeypatch.setattr(peer, "emit", high_nibble_rows)
        monkeypatch.setattr(L6ProtocolBackend, "command_transaction", unexpected)
        monkeypatch.setattr(L6ProtocolBackend, "read_transaction", unexpected)
        target = (0, 255, 1, 128, 127, 254)
        feedback = (12, 17, 30, 39, 49, 68)
        script.bad_command_echoes[1] = feedback
        before = script.read_counts[1]
        hand.start_polling(PollingPlan(angles_hz=10, force_fn_hz=20))
        deadline = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            assert hand.set_angles(target).wait(1) is CommandStage.DISPATCHED
            time.sleep(0.005)
        sample = hand.get_snapshot().angles
        assert sample is not None and sample.raw == feedback
        assert native_sample(sample).meta.origin is DataOrigin.DEVICE_COMMAND_FEEDBACK
        assert script.command_payloads[-1] == bytes((1, *target))
        assert script.read_counts[1] - before <= 1
        wait_until(
            lambda: (
                native_sample(hand.get_snapshot().angles).meta.origin
                is DataOrigin.DEVICE_RESPONSE
            )
        )
        hand.stop_polling()
        snapshot = hand.get_snapshot()
        assert snapshot.angles is not None and snapshot.angles.raw == target
        assert snapshot.force is not None
        assert snapshot.force.fn.raw == baseline.raw
        assert snapshot.force.fn.meta.sequence >= baseline.meta.sequence + 2
        assert native_force_events
        assert all(e.l6 is not None and not e.replies for e in native_force_events)


def test_native_l6_validation_explicit_read_and_policy_switch(native_hand_link):
    script = make_script("L6", HandSide.LEFT)
    transport = native_hand_link(
        script, classic_peer=ScriptedClassicCANTransport(script)
    )
    with closing(
        HandDevice(model="L6", side="left", transport=transport).open()
    ) as hand:
        for invalid in ([1] * 5, [True] * 6, [1.0] * 6, [-1] * 6, [256] * 6):
            with pytest.raises(ValidationError):
                hand.set_angles(invalid)
        with pytest.raises(ValidationError):
            hand.set_percent_angles([101] * 6)
        assert not script.command_payloads
        before = script.read_counts[1]
        hand.start_polling(
            PollingPlan(
                angles_hz=50,
                angle_feedback=AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY,
                force_fn_hz=10,
            )
        )
        target = (0, 50, 100, 25, 75, 100)
        assert hand.set_percent_angles(target).wait(1) is CommandStage.DISPATCHED
        baseline_force = hand.get_snapshot().force
        wait_until(
            lambda: (
                hand.get_snapshot().force is not None
                and (
                    baseline_force is None
                    or hand.get_snapshot().force.meta.sequence
                    > baseline_force.meta.sequence
                )
            )
        )
        assert script.command_payloads == [bytes((1, 0, 128, 255, 64, 191, 255))]
        assert script.read_counts[1] == before
        raw = hand.get_angles(timeout=1).raw
        assert raw == (0, 128, 255, 64, 191, 255)
        assert tuple(map(type, raw)) == (int,) * 6
        assert script.read_counts[1] == before + 1
        hand.start_polling(
            PollingPlan(angles_hz=30, angle_feedback=AngleFeedbackPolicy.QUERY_ONLY)
        )
        wait_until(lambda: script.read_counts[1] >= before + 3)
        hand.stop_polling()
        assert script.identity_queries == 1
        assert hand.get_force("fn").fn.raw[0][:6] == (0, 1, 2, 3, 4, 5)


@pytest.mark.usefixtures("compatibility_cycle")
def test_native_l6_rejects_mismatched_cycle_route(native_channel, monkeypatch):
    from linkerbot_transport._hand_cycle import HandCycle

    script = make_script("L6", HandSide.LEFT)
    monkeypatch.setattr(HandCycle, "l6_route", CANRouteKey(0x27, False), raising=False)
    with (
        _virtual_peer(native_channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6",
                side="left",
                transport=CANTransport(native_channel, "virtual"),
            )
        ) as hand,
        pytest.raises(ProtocolError, match="route"),
    ):
        hand.open()
    assert not script.command_payloads


@pytest.mark.parametrize("fail_tail", [False, True])
def test_native_hop_whole_range_and_error_replay(native_channel, fail_tail):
    """A complete 255-byte object cannot be represented by a CAN FD message."""
    from linkerbot_hand.protocols.hop.framing import _AssembledRange
    from linkerbot_hand.protocols.hop.response import HOPRangeAssembler
    from linkerbot_hand.runtime._native_cycle import NativeCycles
    from linkerbot_transport import _native
    from linkerbot_transport.native import NativeDevice

    if not getattr(_native, "_hop_ranges", False):
        pytest.skip("transport lacks assembled HOP delivery")
    device = NativeDevice(
        CANTransport(native_channel, "virtual"),
        identity="hop-range",
        arm=False,
        send_period_s=0,
        fifo_capacity=16,
        join_timeout_s=2,
    )

    def stage(mi, size):
        query = can.Message(arbitration_id=2, is_extended_id=False, data=[mi, 0, size])
        return ([query], 0, 1.0, (0x402, mi, 0, size), 0.01, None, False)

    def response(data):
        return can.Message(arbitration_id=0x402, is_extended_id=False, data=data)

    with VirtualBus(channel=native_channel) as peer, closing(device):
        device.open()
        route = device.subscribe_routes([CANRouteKey(0x402, False)])
        cycle = NativeCycles(device.hand_cycle(0.004, route), None)
        try:
            cycle.wire.set_poll("force", 2.0, [stage(0x32, 255), stage(0x33, 1)])
            cycle.resume()
            assert peer.recv(1).data == b"\x32\x00\xff"
            payload = bytes(range(255))
            # Reversed fragments and a duplicate that must not fill a hole.
            for start in (250, *reversed(range(0, 255, 5))):
                peer.send(
                    response(bytes([0x32, start, 5]) + payload[start : start + 5])
                )
            assert peer.recv(1).data == b"\x33\x00\x01"
            peer.send(
                response(b"\x4f\x01\x01\x10" if fail_tail else b"\x33\x00\x01\x42")
            )
            cycle.wire.wait(1)
            event = cycle.take()
            assert event is not None
            first, tail = event.replies
            if fail_tail:
                assert event.status == "failed"
                assert len(first) == 52 and isinstance(first[0], can.Message)
                assert tail[0].data == b"\x4f\x01\x01\x10"
            else:
                assert event.status == "ok"
                assert len(first) == 1 and isinstance(first[0], _AssembledRange)
                assembler = HOPRangeAssembler(
                    0x32, sub_index=0, length=255, rts=False, response_id=0x402
                )
                assert assembler.consume(first[0]) == (True, payload)
                assert tail[0].data == b"\x33\x00\x01\x42"
        finally:
            cycle.stop()


def test_native_hop_force_upgrades_after_sensor_discovery(
    native_channel, o30_peer, native_force_events
):
    o30_peer.script.sensor_variant = "TSSP_JZG"
    with closing(make_hand(CANTransport(native_channel, "virtual")).open()) as hand:
        hand.start_polling(PollingPlan(force_fn_hz=5))
        wait_until(lambda: len(native_force_events) >= 2, timeout_s=3)
        hand.stop_polling()
        event = native_force_events[0]
        assert event.status == "ok"
        assert event.expanded
        assert not native_force_events[1].expanded
        assert [
            group[0].data[3]
            for group in event.replies
            if group[0].data[:3] == b"\x31\x6e\x01"
        ] == [1, 2, 3, 4, 5] * 2

        force = hand.get_snapshot().force
        assert len(force.fn.raw[0]) == 70
        assert force.fn.meta.sequence >= 2


@pytest.mark.parametrize("corrupt_metadata", [False, True])
def test_native_hop_fd_cold_round_never_reads_an_unverified_layout(
    native_channel, native_force_events, corrupt_metadata
):
    from linkerbot_transport.canfd import CANFDMessage, PythonCANFDTransport
    from linkerbot_transport.errors import TimeoutError as RouteTimeout
    from linkerbot_transport.native import NativeDevice

    def transport():
        return PythonCANFDTransport(native_channel, "fake")

    script = O30DeviceScript()
    script.sensor_variant = "TSSP_JZG"
    stop = Event()
    wire_frames = []
    with closing(
        NativeDevice(
            transport(),
            identity="peer",
            arm=False,
            send_period_s=0,
            fifo_capacity=256,
            join_timeout_s=2,
        )
    ) as peer:
        peer.open()
        requests = peer.subscribe_routes([CANRouteKey(script.request_id, False)])

        def serve():
            while not stop.is_set():
                try:
                    request = requests.receive(timeout_s=0.02).message
                except RouteTimeout:
                    continue
                wire_frames.append(request.data[:3])
                for reply in script.respond(request):
                    if corrupt_metadata and request.data[:3] == b"\x31\x00\x2c":
                        # Descriptor length exceeds the HOP layout limit.
                        data = bytearray(reply.data)
                        data[3 + 43] = 65
                        reply = CANFDMessage(
                            arbitration_id=reply.arbitration_id,
                            data=data,
                            is_extended_id=False,
                            frame_type=4,
                        )
                    peer.submit([reply], endpoint_id="peer").result(timeout=1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            server = pool.submit(serve)
            try:
                with closing(
                    HandDevice(model="O30", side="right", transport=transport()).open()
                ) as hand:
                    hand.start_polling(PollingPlan(force_fn_hz=5))
                    wait_until(lambda: len(native_force_events) >= 1, timeout_s=2)
                    assert native_force_events[0].expanded
                    if corrupt_metadata:
                        hand.stop_polling()
                        assert native_force_events[0].status == "failed"
                        assert not any(frame[0] == 0x32 for frame in wire_frames)
                    else:
                        wait_until(lambda: len(native_force_events) >= 2, timeout_s=2)
                        hand.stop_polling()
                        assert native_force_events[0].status == "ok"
                        assert not native_force_events[1].expanded
                        # Cold discovery and the cached plan both request a
                        # complete page for each of the five JZG sensors.
                        reads = [frame for frame in wire_frames if frame[0] == 0x32]
                        assert reads[:10] == [bytes((0x32, 0, 72))] * 10
                        assert hand.get_snapshot().force.fn.meta.sequence >= 2
            finally:
                stop.set()
                server.result(timeout=2)


@pytest.mark.parametrize(
    "model,failure",
    [
        ("L20", "missing_resultant"),
        ("L20", "row_conflict"),
        ("L6", "missing_row"),
        ("L6", "row_conflict"),
    ],
)
def test_native_matrix_error_stops_mid_sample(
    native_channel, monkeypatch, native_force_events, model, failure
):
    script = make_script(model, HandSide.RIGHT)
    peer = ScriptedClassicCANTransport(script)
    with (
        _virtual_peer(native_channel, monkeypatch, peer),
        closing(
            HandDevice(
                model=model,
                side="right",
                transport=CANTransport(native_channel, "virtual"),
                config=DeviceConfig(transaction_timeout_s=0.05),
            ).open()
        ) as hand,
    ):
        previous = hand.get_force("fn").fn.meta.sequence
        script.sent_payloads.clear()
        emit = peer.emit

        def corrupt(message):
            data = message.data
            if data[0] == 0xB2:
                if failure == "missing_resultant" and data[1] == 0xFF:
                    return
                if failure == "missing_row" and data[1] == 1:
                    return
                if failure == "row_conflict" and data[1] == 11:
                    emit(script.frame(bytes([data[0], data[1] << 4]) + bytes(6)))
            emit(message)

        monkeypatch.setattr(peer, "emit", corrupt)
        hand.start_polling(PollingPlan(force_hz=2))
        wait_until(lambda: bool(native_force_events))
        hand.stop_polling()
        event = native_force_events[0]
        if failure.startswith("missing"):
            assert event.status == "timeout"
        else:
            assert event.status == ("invalid" if event.l6 is not None else "failed")
        if event.l6 is not None:
            assert event.l6[0] == b"" and not event.replies
        assert event.sent_frames == 2
        assert script.sent_payloads == [b"\xb1\xc6", b"\xb2\xc6"]
        assert hand.get_snapshot().force.fn.meta.sequence == previous


def test_native_l6_second_finger_send_failure_disconnects(
    native_channel, monkeypatch, native_force_events
):
    from linkerbot_transport import _native

    if not hasattr(_native.HandCycle, "l6_command"):
        pytest.skip("transport was built without the L6 SDK")
    script = make_script("L6", HandSide.LEFT)
    with (
        _virtual_peer(native_channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6",
                side="left",
                transport=CANTransport(native_channel, "virtual"),
                config=DeviceConfig(auto_reconnect=False),
            ).open()
        ) as hand,
    ):
        send = VirtualBus.send

        def fail_second(bus, message, *args, **kwargs):
            if bytes(message.data) == bytes((0xB2, 0xC6)):
                raise can.CanOperationError("second finger send failed")
            return send(bus, message, *args, **kwargs)

        monkeypatch.setattr(VirtualBus, "send", fail_second)
        hand.start_polling(PollingPlan(force_fn_hz=2))
        wait_until(lambda: bool(native_force_events))
        event = native_force_events[0]
        assert event.status == "failed" and event.sent_frames == 1
        assert event.l6 == (b"", False, True)
        wait_until(lambda: not hand.get_health().connected)


def test_native_hop_wrong_selector_echo_prevents_data_read(
    native_channel, o30_peer, monkeypatch, native_force_events
):
    o30_peer.script.sensor_variant = "TSSP_JZG"
    with closing(make_hand(CANTransport(native_channel, "virtual")).open()) as hand:
        hand.get_sensor_info(timeout=3)
        o30_peer.requests.clear()
        emit = o30_peer.emit

        def wrong_sensor(message):
            if message.data[:3] == b"\x31\x6e\x01":
                message.data[3] = 5
            emit(message)

        monkeypatch.setattr(o30_peer, "emit", wrong_sensor)
        hand.start_polling(PollingPlan(force_fn_hz=2))
        wait_until(lambda: bool(native_force_events))
        hand.stop_polling()
        assert native_force_events[0].status == "failed"
        assert [bytes(m.data) for m in o30_peer.requests] == [b"\x31\x6e\x01\x01"]
        assert hand.get_snapshot().force is None
