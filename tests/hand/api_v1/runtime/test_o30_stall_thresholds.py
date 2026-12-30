"""O30 thresholds use the configured V25 view on CAN FD and classic CAN."""

from contextlib import contextmanager

import pytest

from linkerbot_hand import CommandStage, DeviceConfig, HandDevice, TransportKind
from linkerbot_hand.api.errors import TimeoutError, ValidationError
from linkerbot_hand.protocols.o30.codec import MI_STALL_THRESHOLD, encode_v25

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport
from .o30_classic_fake import ClassicO30Transport


@contextmanager
def opened(classic):
    expected = (0, 255, *range(18))
    script = O30DeviceScript(
        actual={MI_STALL_THRESHOLD: encode_v25((77,) * 20)},
        targets={MI_STALL_THRESHOLD: encode_v25(expected)},
    )
    transport = ClassicO30Transport(script) if classic else ScriptedO30Transport(script)
    hand = HandDevice(
        model="O30",
        side="right",
        transport=transport,
        config=DeviceConfig(
            hop_transport=TransportKind.CAN if classic else TransportKind.CAN_FD
        ),
    )
    try:
        hand.open()
        script.sent_messages.clear()
        yield hand, script, expected
    finally:
        hand.close()


@pytest.mark.parametrize("classic", [False, True])
def test_threshold_read_uses_configured_view_and_twenty_joint_order(classic):
    with opened(classic) as (hand, script, expected):
        sample = hand.get_stall_thresholds(timeout=1)
        assert sample.raw == expected
        requests = [bytes(message.data) for message in script.sent_messages]
        assert requests
        assert all(data[0] == 0x8A and len(data) == 3 for data in requests)
        assert hand.get_snapshot().stall_thresholds.raw == expected


@pytest.mark.parametrize("classic", [False, True])
def test_threshold_write_waits_for_ack_and_readback_preserves_gaps(classic):
    with opened(classic) as (hand, script, _):
        values = (255, 0, *range(18))
        command = hand.set_stall_thresholds(values)
        assert command.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        assert script.targets[MI_STALL_THRESHOLD] == encode_v25(values)
        assert script.read_counts[(MI_STALL_THRESHOLD, True)] == 0
        assert hand.get_stall_thresholds(timeout=1).raw == values


@pytest.mark.parametrize("classic", [False, True])
@pytest.mark.parametrize(
    "values", [(1,) * 19, (1,) * 21, (256,) * 20, (-1,) * 20, (1.5,) * 20]
)
def test_invalid_thresholds_never_send_a_partial_write(classic, values):
    with opened(classic) as (hand, script, _):
        with pytest.raises(ValidationError):
            hand.set_stall_thresholds(values)
        assert not script.sent_messages


@pytest.mark.parametrize("classic", [False, True])
def test_missing_threshold_reply_is_an_error_not_a_zero_value(classic, monkeypatch):
    original = O30DeviceScript._read

    def read(self, main_index, *args, **kwargs):
        if main_index == MI_STALL_THRESHOLD:
            return ()
        return original(self, main_index, *args, **kwargs)

    with opened(classic) as (hand, _, _):
        monkeypatch.setattr(O30DeviceScript, "_read", read)
        with pytest.raises(TimeoutError):
            hand.get_stall_thresholds(timeout=0.1)
        assert hand.get_snapshot().stall_thresholds is None
