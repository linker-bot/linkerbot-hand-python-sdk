"""Exercise real multiframe assembly and the legacy opt-out through the SDK."""

from contextlib import closing

import pytest

from linkerbot_hand import DeviceConfig, HandDevice, TimeoutError, TransportKind
from linkerbot_hand.api.errors import ProtocolError, ValidationError
from linkerbot_hand.protocols.hop.sensors import sensor_data_chunks
from tests.hand.api_v1.sample_contract import (
    assert_force_matches_payloads,
    native_sample,
)

from .o30_canfd_fake import ScriptedO30Transport
from .o30_classic_fake import ClassicO30Transport
from .test_o30_yuanchu_force import YuanChuScript


def make_hand(script, *, batch=True, classic=False):
    return HandDevice(
        model="O30",
        side="right",
        transport=ClassicO30Transport(script)
        if classic
        else ScriptedO30Transport(script),
        config=DeviceConfig(
            o30_tactile_batch_reads=batch,
            hop_transport=TransportKind.CAN if classic else TransportKind.CAN_FD,
        ),
    )


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("classic", [True, False])
def test_first_and_cached_reads_preserve_data_with_expected_wire_requests(
    native_o30_hand, batch, classic
):
    script = YuanChuScript()
    with closing(native_o30_hand(script, batch=batch, classic=classic).open()) as hand:
        previous_sequence = 0
        for _ in range(2):
            script.sent_messages.clear()
            sample = hand.get_force("xyz", timeout=2)
            assert sample.meta.sequence > previous_sequence
            previous_sequence = sample.meta.sequence
            assert_force_matches_payloads(
                sample, (script._sensor_finger(i).data for i in range(1, 6))
            )
            reads = [tuple(m.data) for m in script.sent_messages if m.data[0] == 0x32]
            if classic:
                # Preserve the old 61-byte outer blocks, serialized into <=5
                # data bytes per classic CAN request (51 reads per finger).
                expected = [
                    (0x32, start + offset, min(5, size - offset))
                    for start, size in [(0, 61), (61, 61), (122, 61), (183, 58)]
                    for offset in range(0, size, 5)
                ]
            elif batch:
                expected = [(0x32, 0, 241)]
            else:
                expected = [
                    (0x32, 0, 61),
                    (0x32, 61, 61),
                    (0x32, 122, 61),
                    (0x32, 183, 58),
                ]
            assert reads == expected * 5
            if _ == 1:
                selects = [
                    m for m in script.sent_messages if m.data[:3] == b"\x31\x6e\x01"
                ]
                assert [len(m.data) for m in selects] == [4, 3] * 5
                assert len(script.sent_messages) == 10 + len(expected) * 5


def test_selector_change_after_data_forces_new_discovery(native_o30_hand):
    class ChangedSelector(YuanChuScript):
        drift = False

        def respond(self, request):
            replies = super().respond(request)
            if self.drift and bytes(request.data) == b"\x31\x6e\x01":
                return (self._response(0x31, 0x6E, b"\x02"),)
            return replies

    script = ChangedSelector()
    with closing(native_o30_hand(script).open()) as hand:
        good = hand.get_force(timeout=2)
        script.drift = True
        with pytest.raises(ProtocolError, match="identity changed"):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == good.meta.sequence
        script.drift = False
        script.sent_messages.clear()
        assert hand.get_force(timeout=2).meta.sequence == good.meta.sequence + 1
        assert any(m.data == b"\x31\x00\x2c" for m in script.sent_messages)


class FragmentScript(YuanChuScript):
    mode = "normal"

    def respond(self, request):
        replies = super().respond(request)
        if self.mode == "late" and bytes(request.data) == b"\x01\x00\x19":
            return (self.late_fragment, *replies)
        if bytes(request.data) != b"\x32\x00\xf1":
            return replies
        assert [r.data[2] for r in replies] == [61, 61, 61, 58]
        assert all(len(r.data) <= 64 for r in replies)
        if self.mode == "reordered":
            return (replies[2], replies[0], replies[0], replies[3], replies[1])
        if self.selected_sensor != 3:
            return replies
        if self.mode == "missing":
            self.late_fragment = replies[-1]
            return replies[:-1]
        if self.mode == "conflict":
            changed = bytearray(replies[0].data[3:])
            changed[0] ^= 1
            return (replies[0], self._response(0x32, 0, bytes(changed)), *replies[1:])
        return replies


@pytest.mark.parametrize("mode", ["missing", "wrong"])
def test_selector_failure_never_sends_data_or_publishes_partial_sample(
    native_o30_hand, mode
):
    class EchoScript(YuanChuScript):
        enabled = False

        def respond(self, request):
            replies = super().respond(request)
            if self.enabled and bytes(request.data) == b"\x31\x6e\x01\x05":
                return (
                    () if mode == "missing" else (self._response(0x31, 0x6E, b"\x04"),)
                )
            return replies

    script = EchoScript()
    with closing(native_o30_hand(script).open()) as hand:
        good = hand.get_force(timeout=2)
        script.sent_messages.clear()
        script.enabled = True
        with pytest.raises(TimeoutError if mode == "missing" else ProtocolError):
            hand.get_force(timeout=2)
        assert hand.get_snapshot().force.meta.sequence == good.meta.sequence
        reads = [m for m in script.sent_messages if m.data[0] == 0x32]
        assert len(reads) == 4
        script.enabled = False
        assert hand.get_angles(timeout=2) is not None
        assert hand.get_force(timeout=2).meta.sequence == good.meta.sequence + 1


def test_reordered_and_identical_duplicate_fragments_assemble_exact_sensor_data(
    native_o30_hand,
):
    script = FragmentScript()
    script.mode = "reordered"
    with closing(native_o30_hand(script).open()) as hand:
        sample = hand.get_force("xyz", timeout=2)
        assert_force_matches_payloads(
            sample, (script._sensor_finger(i).data for i in range(1, 6))
        )


@pytest.mark.parametrize(
    "mode,error", [("missing", TimeoutError), ("conflict", ProtocolError)]
)
def test_incomplete_or_conflicting_round_never_publishes_partial_five_finger_data(
    native_o30_hand, mode, error
):
    script = FragmentScript()
    with closing(native_o30_hand(script).open()) as hand:
        good = hand.get_force("xyz", timeout=2)
        script.mode = mode
        with pytest.raises(error):
            hand.get_force("xyz", timeout=2)
        cached = hand.get_snapshot().force
        assert cached.meta.sequence == good.meta.sequence
        assert cached.xyz.raw == good.xyz.raw
        # Deliver a missing fragment after the failed round. It must not turn
        # the old partial transaction into a newly published sample.
        if mode == "missing":
            script.mode = "late"
            hand.get_angles(timeout=1)
            assert hand.get_snapshot().force.meta.sequence == good.meta.sequence
        script.mode = "normal"
        recovered = hand.get_force("xyz", timeout=2)
        assert recovered.meta.sequence == good.meta.sequence + 1
        assert recovered.xyz.raw == good.xyz.raw


def test_large_requests_still_respect_object_page_boundaries():
    assert sensor_data_chunks(241, max_request_length=255) == ((0x32, 0, 241),)
    assert sensor_data_chunks(256, max_request_length=255) == (
        (0x32, 0, 255),
        (0x33, 0, 1),
    )
    assert sensor_data_chunks(765, max_request_length=255) == (
        (0x32, 0, 255),
        (0x33, 0, 255),
        (0x34, 0, 255),
    )


@pytest.mark.parametrize("invalid", [0, 1, "false", None])
def test_batch_config_requires_an_actual_boolean(invalid):
    with pytest.raises(ValidationError, match="o30_tactile_batch_reads"):
        DeviceConfig(o30_tactile_batch_reads=invalid)


def test_angle_reservations_are_bounded_per_complete_tactile_read(monkeypatch):
    with closing(make_hand(YuanChuScript()).open()) as hand:
        # A warm full sample supplies the stage timings for this runner.
        hand.get_force(timeout=2)
        actor = hand._runtime._actor
        reservations = []
        monkeypatch.setattr(
            actor, "_dispatch_interstage_angle_work", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            actor, "_wait_for_interstage_angle_poll", lambda *a, **kw: True
        )

        def dispatch(_runner):
            reservations.append(True)
            return False

        monkeypatch.setattr(
            actor, "_dispatch_one_interstage_angle_transaction", dispatch
        )
        for _ in range(2):
            reservations.clear()
            sample = hand.get_force(timeout=2)
            assert len(reservations) == 2
            assert all(
                info.total_data_length == 241
                for info in native_sample(sample).sensor_metadata
            )


def test_ack_handoffs_share_the_complete_tactile_reads_reservation_budget(monkeypatch):
    with closing(make_hand(YuanChuScript()).open()) as hand:
        hand.get_force(timeout=2)
        actor = hand._runtime._actor
        permitted = []
        query_considerations = []

        def dispatch(_runner, *, allow_handoff, **kwargs):
            permitted.append(allow_handoff)
            return allow_handoff  # Model one reservation used by an ACK handoff.

        def query_reservation(*args, **kwargs):
            query_considerations.append(True)
            return False

        monkeypatch.setattr(actor, "_dispatch_interstage_angle_work", dispatch)
        # The query reservation can still be considered after the first handoff.
        # It must not be considered after the shared second reservation is spent.
        monkeypatch.setattr(actor, "_wait_for_interstage_angle_poll", query_reservation)
        for _ in range(2):
            permitted.clear()
            query_considerations.clear()
            assert len(native_sample(hand.get_force(timeout=2)).sensor_metadata) == 5
            assert permitted[:2] == [True, True]
            assert permitted[2:] and not any(permitted[2:])
            assert len(query_considerations) == 1
