from contextlib import closing
from dataclasses import replace

import can
import pytest

from linkerbot_hand import (
    DeviceConfig,
    HandDevice,
    HandSide,
    ProtocolKind,
    TelemetrySemantic,
    TimeoutError,
    TransportKind,
    discover_hands,
)
from linkerbot_hand.api.commands import CommandStage
from linkerbot_transport import CANRouteKey
from linkerbot_transport.canfd import CANFDMessage
from linkerbot_transport.testing import FakeTransport
from tests.hand.api_v1.discovery.test_discovery import _FAST, _classic_channel, _Source
from tests.hand.api_v1.runtime.hop_six_fake import HOPSixScript


class ClassicSixTransport(FakeTransport):
    def __init__(self, script):
        super().__init__(
            route_key_of=lambda message: CANRouteKey(
                message.arbitration_id, message.is_extended_id
            )
        )
        self.script = script
        self.requests = []

    def send(self, message):
        assert isinstance(message, can.Message)
        assert not message.is_fd and not message.bitrate_switch
        assert len(message.data) <= 8
        receipt = super().send(message)
        if receipt.exception() is not None:
            return receipt
        self.requests.append(message)
        for reply in self.script.respond(
            CANFDMessage(
                arbitration_id=message.arbitration_id,
                data=bytes(message.data),
                is_extended_id=False,
                frame_type=4,
            )
        ):
            control, start, size = reply.data[:3]
            payload = reply.data[3 : 3 + size]
            for offset in range(0, len(payload), 5):
                chunk = payload[offset : offset + 5]
                self.emit(
                    can.Message(
                        arbitration_id=reply.arbitration_id,
                        data=bytes((control, start + offset, len(chunk))) + chunk,
                        is_extended_id=False,
                    )
                )
        return receipt


def make_hand(
    side=HandSide.LEFT, request_id=1, sensor_variant="NO_SENSOR", *, model="O6"
):
    script = HOPSixScript(model, side, request_id, sensor_variant)
    script.configuration[6] = 1
    transport = ClassicSixTransport(script)
    hand = HandDevice(
        model=model,
        side=side,
        protocol="hop",
        transport=transport,
        config=DeviceConfig(hop_transport=TransportKind.CAN, hop_request_id=request_id),
    )
    return script, transport, hand


@pytest.mark.parametrize("model", ["L6", "O6"])
@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
@pytest.mark.parametrize("request_id", [1, 0x123])
def test_classic_identity_control_and_reopen(model, side, request_id):
    script, transport, hand = make_hand(side, request_id, model=model)
    with closing(hand.open()):
        assert hand.get_device_info(timeout=1).reported_side is side
        assert hand._get_profile().protocol is ProtocolKind.HOP
        assert hand._get_profile().transport.kind is TransportKind.CAN
        assert hand._get_profile().transport.data_bitrate is None
        angles = hand._get_profile().telemetry_channel(TelemetrySemantic.ANGLES)
        assert angles is not None and angles.estimated_transaction_s == 0.008
        before = script.targets[1]
        count = len(transport.requests)
        command = hand.set_angles([100] * 6)
        command.wait(1)
        assert command.stage is CommandStage.ACKNOWLEDGED
        assert command.sent_frames == 2
        assert [bytes(message.data[1:3]) for message in transport.requests[count:]] == [
            b"\x05\x01",
            b"\x0a\x05",
        ]
        count = len(transport.requests)
        assert hand.get_angles(timeout=1).raw == (100,) * 6
        assert [bytes(message.data) for message in transport.requests[count:]] == [
            b"\x01\x05\x01",
            b"\x01\x0a\x05",
        ]
        assert script.targets[1][6:10] == before[6:10]
        assert hand.get_can_configuration().interface_type == 1
        assert all(
            message.arbitration_id == request_id for message in transport.requests
        )
    with closing(hand.open()):
        assert hand.get_angles(timeout=1).raw == (100,) * 6


@pytest.mark.parametrize("model", ["L6", "O6"])
def test_classic_tactile_long_reads(model):
    _, transport, hand = make_hand(sensor_variant="TSSP_JZG", model=model)
    with closing(hand.open()):
        sample = hand.get_normal_force_resultant(timeout=2)
        assert sample.raw == tuple(1000 + index for index in range(1, 6))
        assert all(message.data[2] <= 5 for message in transport.requests)


@pytest.mark.parametrize("model", ["L6", "O6"])
def test_incomplete_second_range_is_not_acknowledged(model):
    script, transport, hand = make_hand(model=model)
    with closing(hand.open()):
        previous = hand.get_angles(timeout=1)
        script.drop_range = (1, 10)
        command = hand.set_angles([100] * 6)
        command.wait(1)
        assert command.stage is not CommandStage.ACKNOWLEDGED
        assert hand.get_snapshot().angles.raw == previous.raw
        writes = [message for message in transport.requests if len(message.data) > 3]
        assert len(writes) == 2
        with pytest.raises(TimeoutError):
            hand.get_angles(timeout=0.2)


@pytest.mark.parametrize("model", ["L6", "O6"])
@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_classic_discovery_preserves_mode_and_endpoint(model, side):
    script = HOPSixScript(model, side, 0x123)
    script.configuration[6] = 1
    source = _Source(
        _classic_channel(),
        {TransportKind.CAN: lambda: ClassicSixTransport(script)},
    )
    # This checks discovery metadata, not a sub-tick response deadline.
    config = replace(_FAST, hop_request_ids=(0x123,), response_timeout_s=0.05)
    report = discover_hands(config, source=source)
    candidate = report.require_one()
    assert candidate.model == model and candidate.side is side
    assert candidate.wire_protocol is TransportKind.CAN
    with closing(candidate.create_hand_device().open()) as hand:
        assert hand.get_angles(timeout=1).raw == (10, 5, 11, 12, 13, 14)


@pytest.mark.parametrize("name,mi", [("position_kp", 0x21), ("position_kd", 0x23)])
def test_l6_classic_pid_preserves_u16_alignment_and_installed_slots(name, mi):
    script, transport, hand = make_hand(model="L6")
    with closing(hand.open()):
        count = len(transport.requests)
        before = script.targets[mi]
        values = [0, 1, 2, 3, 254, 255]
        command = getattr(hand, f"set_{name}")(values)
        assert command.wait(1) is CommandStage.ACKNOWLEDGED
        assert command.sent_frames == 4
        requests = transport.requests[count:]
        assert [bytes(m.data[1:3]) for m in requests] == [
            b"\x0a\x02",
            b"\x14\x04",
            b"\x18\x04",
            b"\x1c\x02",
        ]
        assert [bytes(m.data[3:]) for m in requests] == [
            b"\x01\x00",
            b"\x00\x00\x02\x00",
            b"\x03\x00\xfe\x00",
            b"\xff\x00",
        ]
        assert script.targets[mi][12:20] == before[12:20]
        assert getattr(hand, f"get_{name}")(timeout=1).raw == tuple(values)
        channel = hand._get_profile().telemetry_channel(TelemetrySemantic(name))
        assert channel.estimated_transaction_s == 0.016


def test_l6_classic_partial_pid_reply_cannot_acknowledge_command():
    script, _transport, hand = make_hand(model="L6")
    with closing(hand.open()):
        script.drop_range = (0x21, 28)
        command = hand.set_position_kp([100] * 6)
        assert command.wait(1) is not CommandStage.ACKNOWLEDGED
        assert command.sent_frames == 4
        with pytest.raises(TimeoutError):
            hand.get_position_kp(timeout=0.5)


@pytest.mark.parametrize("model", ["L6", "O6"])
def test_classic_can_switches_to_fd_and_saves_with_model_ack(model):
    script, _transport, hand = make_hand(model=model)
    with closing(hand.open()):
        hand.set_can_mode("can_fd")
        assert bytes(script.command_messages[-1].data) == b"\x35\x06\x01\x02"
        assert not hand.get_health().connected
    from tests.hand.api_v1.runtime.o30_canfd_fake import ScriptedO30Transport

    with closing(
        HandDevice(
            model=model,
            side="left",
            protocol="hop",
            transport=ScriptedO30Transport(script),
        ).open()
    ) as restored:
        assert restored.get_can_configuration().interface_type == 2
        assert restored.save_parameters().wait(1) is CommandStage.ACKNOWLEDGED
        assert bytes(script.command_messages[-1].data) == bytes(
            (0xB5 if model == "L6" else 0x35, 0x1E, 1, 1)
        )
