"""Run public L30 connections against a bus, including protocol selection."""

from __future__ import annotations

from struct import pack
from threading import Event

import pytest

from linkerbot_hand import HandDevice
from linkerbot_hand.api import (
    CommandStage,
    HandSide,
    IdentityMismatchError,
    ProtocolError,
    TimeoutError,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.protocols.l30 import codec
from linkerbot_hand.runtime._transaction_runner import TransactionRunner
from linkerbot_transport.canfd import CANFDMessage

from .classic_can_fake import wait_until
from .l30_canfd_fake import L30DeviceScript, ScriptedL30Transport


class MixedBus(L30DeviceScript):
    """Optional L30 hands with current limits at 1 and torque control at 6."""

    current_limit = False
    torque_control = True
    code = b"Z-ABC123"
    positions = (60,) * 17

    def respond(self, request: CANFDMessage) -> tuple[CANFDMessage, ...]:
        if self.torque_control and request.is_extended_id:
            key = request.arbitration_id
            payload = {
                0x006C3000: b"\x06\x01",
                0x006C1000: bytes(range(9)),
                0x006C0000: self.code,
                0x00601000: pack(">17h", *self.positions),
                0x00635000: bytes(17),
                0x02601000: b"",
                0x02602000: b"",
                0x02605000: b"",
            }.get(key)
            if payload is not None:
                return (
                    CANFDMessage(
                        arbitration_id=key | 0x04000000,
                        data=bytes((len(payload) + 1, request.data[1], 0)) + payload,
                        is_extended_id=True,
                    ),
                )
        return super().respond(request) if self.current_limit else ()


def test_l30_z_auto_uses_a_single_channel_and_verified_limits() -> None:
    bus = ScriptedL30Transport(MixedBus())
    hand = HandDevice(model="L30", transport=bus)
    assert not bus.dispatchers
    hand.open()
    try:
        assert len(bus.dispatchers) == 1
        info = hand.get_device_info(timeout=1)
        assert info.model == "L30" and info.reported_side is HandSide.RIGHT
        assert info.product_code == "Z-ABC123"
        assert hand.get_angles(timeout=1).raw == (60,) * 17
        with pytest.raises(UnsupportedOperationError):
            hand.calibrate()
        assert all(not msg.arbitration_id & (1 << 25) for msg in bus.sent)
        assert hand.set_angles([1000] + [0] * 16).wait(1) is CommandStage.ACKNOWLEDGED
        assert bus.sent[-1].arbitration_id == 0x02601000
        assert bus.sent[-1].data[2:4] == b"\x03\xe8"
        assert hand.set_torques([-50] * 17).wait(1) is CommandStage.ACKNOWLEDGED
        assert hand.get_configured_torques(timeout=1).raw == (-50,) * 17
        assert hand.set_speeds([150] * 17).wait(1) is CommandStage.ACKNOWLEDGED
        assert hand.get_configured_speeds(timeout=1).raw == (150,) * 17
    finally:
        hand.close()


@pytest.mark.parametrize(
    "wrist,expected",
    [
        (-1101, -1101),
        (-1100, -1000),
        (-1001, -1000),
        (-1000, -1000),
        (999, 999),
        (1000, 1000),
        (1011, 1000),
        (1100, 1000),
        (1101, 1101),
    ],
)
def test_l30_z_wrist_tolerance_is_feedback_only(wrist, expected) -> None:
    script = MixedBus()
    script.positions = (60,) * 16 + (wrist,)
    bus = ScriptedL30Transport(script)
    hand = HandDevice(model="L30", transport=bus)
    hand.open()
    try:
        sample = hand.get_angles(timeout=1, formats=("percent",))
        snapshot = hand.get_snapshot()
        assert snapshot.angles is not None
        assert sample.raw == snapshot.angles.raw == (60,) * 16 + (expected,)
        assert sample.device_raw == snapshot.angles.device_raw == script.positions
        assert "device_raw" not in sample.to_dict()
        assert sample.percent is not None
        assert sample.percent[-1] == (expected + 1000) / 20
        assert snapshot.joints[-1].angle_raw == expected
        assert snapshot.joints[-1].angle_percent == sample.percent[-1]
        channel = next(c for c in hand.get_health().channels if c.channel == "angles")
        assert channel.data_age.within_declared_range is (abs(wrist) <= 1000)
        if abs(wrist) > 1000:
            with pytest.raises(ValidationError):
                hand.set_angles(sample.device_raw)
        assert all(not msg.arbitration_id & (1 << 25) for msg in bus.sent)
        if abs(wrist) <= 1100:
            assert hand.set_angles(sample.raw).wait(1) is CommandStage.ACKNOWLEDGED
            assert bus.sent[-1].data[34:36] == pack(">h", expected)
    finally:
        hand.close()


@pytest.mark.parametrize("current_limit", [False, True])
def test_l30_wrist_tolerance_excludes_other_axes_and_current_limit(
    current_limit,
) -> None:
    script = MixedBus()
    script.current_limit, script.torque_control = current_limit, not current_limit
    script.positions = (1011,) + (60,) * 15 + (1011,)
    script.readings[codec.PARENT_QUERY, codec.SUB_POSITION] = codec.encode_i16_vector(
        script.positions
    )
    hand = HandDevice(model="L30", transport=ScriptedL30Transport(script))
    hand.open()
    try:
        sample = hand.get_angles(timeout=1)
        assert sample.raw[0] == 1011
        assert sample.raw[-1] == (1011 if current_limit else 1000)
        with pytest.raises(ValidationError):
            hand.set_angles(sample.raw)
    finally:
        hand.close()


@pytest.mark.parametrize("scenario", ["late_ack", "fresh_ack", "writer_claimed"])
def test_l30_z_pending_speed_replacements_count_only_sent_frames(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked, release, sent = Event(), Event(), Event()
    counters: list[int] = []

    class BusyBus(MixedBus):
        first_ack: tuple[CANFDMessage, ...] = ()

        def respond(self, request: CANFDMessage) -> tuple[CANFDMessage, ...]:
            if (
                request.arbitration_id == 0x02202100
            ):  # current-limit version holds the writer
                blocked.set()
                release.wait(timeout=3)
            if request.arbitration_id == 0x02605000:
                counters.append(request.data[1] >> 4)
                if not self.first_ack:
                    self.first_ack = super().respond(request)
                    return self.first_ack
                sent.set()
                if scenario == "late_ack":
                    return self.first_ack  # Delayed ACK, no fresh response.
            return super().respond(request)

    if scenario == "writer_claimed":
        replace = TransactionRunner.replace_pending

        def claim_before_replace(self, *args, **kwargs):
            release.set()
            assert sent.wait(timeout=1)
            return replace(self, *args, **kwargs)

        monkeypatch.setattr(TransactionRunner, "replace_pending", claim_before_replace)

    script = BusyBus()
    bus = ScriptedL30Transport(script)
    hand = HandDevice(model="L30", transport=bus)
    peer = HandDevice(model="L30", transport=bus, protocol="legacy")
    try:
        hand.open()
        script.current_limit = True
        peer.open()
        assert hand.set_speeds((10,) * 17).wait(1) is CommandStage.ACKNOWLEDGED
        peer.set_angles((10,) * 17)
        assert blocked.wait(timeout=1)
        pending = hand.set_speeds((11,) * 17)
        wait_until(lambda: hand.get_health().transport.pending_tx >= 2)
        if scenario == "writer_claimed":
            latest = hand.set_speeds((12,) * 17)
            assert pending.wait(1) is CommandStage.ACKNOWLEDGED
            assert latest.wait(1) is CommandStage.ACKNOWLEDGED
            assert counters == [0, 1, 2]
            assert hand.get_configured_speeds(timeout=1).raw == (12,) * 17
        else:
            for speed in range(12, 27):
                latest = hand.set_speeds((speed,) * 17)
                assert pending.wait(1) is CommandStage.SUPERSEDED
                pending = latest
            release.set()
            if scenario == "late_ack":
                assert pending.wait(1) is CommandStage.FAILED
                assert hand.get_configured_speeds(timeout=1).raw == (10,) * 17
            else:
                assert pending.wait(1) is CommandStage.ACKNOWLEDGED
                assert hand.get_configured_speeds(timeout=1).raw == (26,) * 17
            assert counters == [0, 1]
    finally:
        release.set()
        peer.close()
        hand.close()


@pytest.mark.parametrize("current_limit", [False, True])
def test_l30_rejects_replacement_between_selection_and_open(
    current_limit: bool,
) -> None:
    class ReplacedHand(MixedBus):
        address_reads = 0

        def respond(self, request: CANFDMessage) -> tuple[CANFDMessage, ...]:
            if request.arbitration_id == (0x00604100 if current_limit else 0x006C3000):
                self.address_reads += 1
                if self.address_reads == 2:
                    self.code = b"Z-OTHER"
                    self.serial_number = 2
            return super().respond(request)

    script = ReplacedHand()
    script.current_limit, script.torque_control = current_limit, not current_limit
    bus = ScriptedL30Transport(script)
    hand = HandDevice(model="L30", transport=bus)
    try:
        with pytest.raises(IdentityMismatchError):
            hand.open()
        assert not hand.get_health().connected
        assert all(not msg.arbitration_id & (1 << 25) for msg in bus.sent)
    finally:
        hand.close()


def test_l30_recover_rejects_a_different_torque_control_on_the_same_address() -> None:
    script = MixedBus()
    bus = ScriptedL30Transport(script)
    hand = HandDevice(model="L30", transport=bus)
    hand.open()
    try:
        bus.current_dispatcher.disconnect()
        wait_until(lambda: not hand.get_health().connected)
        script.code = b"Z-OTHER"
        with pytest.raises(IdentityMismatchError, match="fingerprint changed"):
            hand.recover(timeout=1)
        assert not hand.get_health().connected
    finally:
        hand.close()


@pytest.mark.parametrize(
    ("current_limit", "torque_control", "failure"),
    [
        (True, True, IdentityMismatchError),
        (False, False, TimeoutError),
        (False, True, ProtocolError),
    ],
)
def test_l30_failed_open_can_retry_without_pinning_the_wrong_backend(
    current_limit: bool, torque_control: bool, failure: type[Exception]
) -> None:
    script = MixedBus()
    script.current_limit, script.torque_control = current_limit, torque_control
    script.code = b"\xff"
    bus = ScriptedL30Transport(script)
    hand = HandDevice(model="l30", transport=bus)
    with pytest.raises(failure):
        hand.open()
    assert not hand.get_health().connected
    assert not script.command_messages
    script.current_limit, script.torque_control = True, False
    hand.open()
    try:
        assert hand.get_device_info(timeout=1).product_code == script.product_code
        assert hand.set_angles([0] * 17).wait(1) is CommandStage.DISPATCHED
    finally:
        hand.close()


def test_l30_pinned_legacy_config_keeps_current_limit_on_a_mixed_bus() -> None:
    script = MixedBus()
    script.current_limit = True
    bus = ScriptedL30Transport(script)
    hand = HandDevice(model="L30", transport=bus, protocol="legacy")
    hand.open()
    try:
        assert hand.get_device_info(timeout=1).product_code == script.product_code
        assert all(msg.arbitration_id != 0x006C3000 for msg in bus.sent)
    finally:
        hand.close()
