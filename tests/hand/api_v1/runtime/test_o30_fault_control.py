"""O30 all-joint fault operations through the real runtime and a fake CAN FD bus."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from linkerbot_hand import (
    CommandFamily,
    CommandStage,
    DeviceConfig,
    HandDevice,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.protocols.o30.codec import MI_FAULT, MI_POSITION, encode_v25
from tests.hand.api_v1.sample_contract import native_sample

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport

_CLEAR = bytes.fromhex(
    "0c 00 19  01 00 00 00 00  01 01 01 01 01  01 01 01 01 01"
    "  00 01 01 01 01  01 01 01 01 01"
)


@contextmanager
def _opened(script, **settings):
    transport = ScriptedO30Transport(script)
    hand = HandDevice(
        model="O30", side="right", transport=transport, config=DeviceConfig(**settings)
    )
    try:
        hand.open()
        script.sent_messages.clear()
        yield hand, transport
    finally:
        hand.close()


def test_clear_writes_only_installed_slots_and_does_not_fake_a_fault_read():
    script = O30DeviceScript(actual={MI_FAULT: encode_v25((2,) * 20)})
    with _opened(script) as (hand, _):
        before = hand.get_faults(timeout=1)
        assert all(before.fault_statuses)
        script.sent_messages.clear()
        clear = hand.clear_faults()
        assert clear.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert [m.data for m in script.sent_messages] == [_CLEAR]
        assert hand.get_snapshot().fault_statuses == before
        assert not any(hand.get_faults(timeout=1).fault_statuses)


@pytest.mark.parametrize("percent", [False, True])
def test_force_pose_preserves_normal_angle_encoding_and_writes(percent):
    script = O30DeviceScript()
    with _opened(script) as (hand, _):
        values = tuple(range(20))
        setter = hand.set_percent_angles if percent else hand.set_angles
        assert setter(values).wait(timeout=1) is CommandStage.ACKNOWLEDGED
        before = hand.get_snapshot().angles
        assert before is not None
        forced = hand.force_set_angles(values, percent=percent)
        assert forced.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        normal, clear, target = [m.data for m in script.sent_messages]
        assert normal[0] == MI_POSITION and target == normal
        assert clear == _CLEAR
        assert forced.family is CommandFamily.DISCRETE_OPERATION
        assert forced.sent_frames == 2
        after = hand.get_snapshot().angles
        assert after is not None and after.meta.sequence > before.meta.sequence
        assert after.raw == before.raw


def test_invalid_force_target_cannot_clear_faults():
    script = O30DeviceScript()
    with _opened(script) as (hand, _):
        with pytest.raises(ValidationError):
            hand.force_set_angles([1] * 19 + [256])
        with pytest.raises(ValidationError):
            hand.force_set_angles([101] * 20, percent=True)
        assert not script.sent_messages


@pytest.mark.parametrize("version", ["0.0.3", "9.9.9"])
def test_other_hop_versions_never_write_the_fault_register(version):
    script = O30DeviceScript(protocol_version=version)
    with _opened(script) as (hand, _):
        with pytest.raises(UnsupportedOperationError):
            hand.clear_faults()
        with pytest.raises(UnsupportedOperationError):
            hand.force_set_angles([23] * 20)
        assert not script.sent_messages
        assert hand.set_angles([23] * 20).wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert [m.data[0] for m in script.sent_messages] == [MI_POSITION]


@pytest.mark.parametrize("failure", ["wrong_view", "rejected", "lost_angle_ack"])
def test_failed_stage_stops_without_retrying_or_sending_an_ungated_pose(failure):
    class FailedReply(O30DeviceScript):
        def _write(self, main_index, sub_index, length, payload, *, rts=False):
            if main_index == MI_FAULT:
                if failure == "wrong_view":
                    return (self._response(MI_FAULT, 0, bytes(25), rts=True),)
                if failure == "rejected":
                    return (self._error(0, 0x04),)
            if main_index == MI_POSITION:
                return ()
            return super()._write(main_index, sub_index, length, payload, rts=rts)

    script = FailedReply()
    with _opened(script) as (hand, _):
        handle = hand.force_set_angles([42] * 20)
        assert handle.wait(timeout=1) is CommandStage.FAILED
        expected = [MI_FAULT]
        if failure == "lost_angle_ack":
            expected.append(MI_POSITION)
        assert [m.data[0] for m in script.sent_messages] == expected
        assert handle.sent_frames == len(expected)
        assert handle.error is not None


def test_normal_angle_updates_do_not_replace_or_split_a_force_operation():
    waiting = Event()
    held = []

    class HoldClear(O30DeviceScript):
        def _write(self, main_index, sub_index, length, payload, *, rts=False):
            replies = super()._write(main_index, sub_index, length, payload, rts=rts)
            if main_index == MI_FAULT:
                held.extend(replies)
                waiting.set()
                return ()
            return replies

    script = HoldClear()
    with _opened(script, transaction_timeout_s=2) as (hand, transport):
        forced = hand.force_set_angles([31] * 20)
        assert waiting.wait(1)
        old = hand.set_angles([32] * 20)
        latest = hand.set_angles([33] * 20)
        assert old.wait(timeout=1) is CommandStage.SUPERSEDED
        assert forced.stage is CommandStage.ACCEPTED
        assert [m.data for m in script.sent_messages] == [_CLEAR]
        transport.emit(held[0])
        assert forced.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert latest.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert [m.data for m in script.sent_messages] == [
            _CLEAR,
            b"\x01\x00\x19" + encode_v25((31,) * 20),
            b"\x01\x00\x19" + encode_v25((33,) * 20),
        ]


def test_tactile_read_can_finish_with_a_target_behind_a_force_operation():
    waiting = Event()
    held = []

    class HoldFirstFinger(O30DeviceScript):
        def respond(self, request):
            replies = super().respond(request)
            if request.data[0] == 0x32 and not waiting.is_set():
                held.extend(replies)
                waiting.set()
                return ()
            return replies

    script = HoldFirstFinger(sensor_variant="TSSP_JZG")
    with _opened(script, transaction_timeout_s=2) as (hand, transport):
        # No angle poll can make progress on behalf of the blocked target.
        with ThreadPoolExecutor(max_workers=1) as reader:
            tactile = reader.submit(hand.get_force, timeout=2)
            assert waiting.wait(1)
            forced = hand.force_set_angles([31] * 20)
            normal = hand.set_angles([33] * 20)
            for reply in held:
                transport.emit(reply)
            assert len(native_sample(tactile.result(timeout=3)).sensor_metadata) == 5
        assert forced.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert normal.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert [m.data for m in script.sent_messages[-3:]] == [
            _CLEAR,
            b"\x01\x00\x19" + encode_v25((31,) * 20),
            b"\x01\x00\x19" + encode_v25((33,) * 20),
        ]
