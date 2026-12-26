"""L20V10 B0 discovery and FnS are independent of reserved force opcodes."""

from contextlib import closing

import pytest

from linkerbot_hand import (
    HandDevice,
    HandSide,
    ProtocolError,
    TimeoutError,
    UnsupportedOperationError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import TelemetrySemantic
from linkerbot_hand.protocols.l20 import L20ProtocolBackend

from .classic_can_fake import (
    ClassicCANDeviceScript,
    ScriptedClassicCANTransport,
    make_script,
)


def test_discovery_is_cached_and_fn_fns_share_a_complete_physical_read():
    script = make_script("L20", HandSide.LEFT)
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        for _ in range(2):
            before = len(script.sent_payloads)
            force = hand.get_force("fn", "fns", timeout=1)
            assert force.fn is not None and force.fns is not None
            assert force.fn.meta is force.fns.meta
            assert len(force.fn.raw) == len(force.fns.raw) == 5
            assert all(len(points) == 72 for points in force.fn.raw)
            assert force.fns.raw == tuple((value,) for value in script.l20_fns)
            info = hand.get_sensor_info(timeout=1)
            assert all(
                s.sensor_type == "HWK" and s.layout == ((1,) * 6,) * 12
                for s in info.values()
            )
            assert force.fns.units == ("count",) * 5
            assert [p for p in script.sent_payloads[before:] if p[0] != 0xB0] == [
                bytes((op, 0xC6)) for op in range(0xB1, 0xB6)
            ]
        assert script.read_counts[0xB0] == 1
        assert hand._get_profile().force_field("fns").supported is True
        assert hand._get_profile().force_field("ft").supported is False
        selected = hand.get_force("fn", timeout=1)
        assert selected.requested_fields == ("fn",)
        assert len(selected.fn.raw) == 5
        assert hand.get_normal_force_resultant(timeout=1).raw == script.l20_fns


@pytest.mark.parametrize("failure", ("missing", "short", "conflict", "missing_row"))
def test_incomplete_or_malformed_resultants_preserve_previous_sample(
    monkeypatch, failure
):
    script = make_script("L20", HandSide.LEFT)
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        previous = hand.get_force(timeout=1)
        original = ClassicCANDeviceScript._tactile_frames

        def broken(self, opcode):
            frames = original(self, opcode)
            if opcode != 0xB3:
                return frames
            if failure == "missing":
                return tuple(f for f in frames if f.data[1] != 0xFF)
            if failure == "missing_row":
                return tuple(f for f in frames if f.data[1] != 5)
            if failure == "short":
                return (*frames[:-1], self.frame(bytes((opcode, 0xFF, 1))))
            # Trailer can arrive before rows, but conflicting copies cannot
            # silently select one result or contaminate a later request.
            return (
                frames[-1],
                self.frame(bytes((opcode, 0xFF, 0xFF, 0xFF))),
                *frames[:-1],
            )

        monkeypatch.setattr(ClassicCANDeviceScript, "_tactile_frames", broken)
        with pytest.raises(
            TimeoutError if failure in ("missing", "missing_row") else ProtocolError
        ):
            hand.get_force(timeout=1)
        cached = hand.get_snapshot().force
        assert cached.fn.raw == previous.fn.raw
        assert cached.fns.raw == previous.fns.raw
        assert cached.meta.sequence == previous.meta.sequence
        assert hand.get_angles(timeout=1).raw
        monkeypatch.setattr(ClassicCANDeviceScript, "_tactile_frames", original)
        assert hand.get_force("fns", timeout=1).fns is not None


def test_sensor_type_failure_is_retryable_and_does_not_block_angles():
    script = make_script("L20", HandSide.LEFT)
    script.unsupported_queries.add(0xB0)
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        with pytest.raises(TimeoutError):
            hand.get_force(timeout=1)
        assert hand.get_angles(timeout=1).raw
        script.unsupported_queries.clear()
        assert hand.get_force(timeout=1).fns is not None
        assert script.read_counts[0xB0] == 2


def test_v10_retries_an_invalid_probe_without_guessing_a_finger_layout():
    script = make_script("L20", HandSide.LEFT)
    script.firmware = (1, 0, 10)
    script.sensor_type = 255
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        with pytest.raises(ProtocolError, match="B0"):
            hand.get_force(timeout=1)
        assert not any(0xB1 <= p[0] <= 0xB5 for p in script.sent_payloads)
        script.sensor_type = 3
        force = hand.get_force(timeout=1)
        assert script.read_counts[0xB0] == 2
        assert force.fn is not None and force.fns is None
        assert len(force.fn.raw) == 5
        assert all(s.sensor_type == "FL" for s in hand.get_sensor_info().values())


def test_pre_v10_firmware_keeps_its_matrix_only_path_without_b0_or_trailers(
    monkeypatch,
):
    script = make_script("L20", HandSide.LEFT)
    script.firmware = (1, 0, 9)
    script.unsupported_queries.add(0xB0)
    original = ClassicCANDeviceScript._tactile_frames

    def rows_only(self, opcode):
        return tuple(f for f in original(self, opcode) if f.data[1] != 0xFF)

    monkeypatch.setattr(ClassicCANDeviceScript, "_tactile_frames", rows_only)
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        force = hand.get_force(timeout=1)
        assert force.fn is not None and force.fns is None
        assert len(force.fn.raw) == 5
        assert all(s.sensor_type is None for s in hand.get_sensor_info().values())
        assert script.read_counts[0xB0] == 0
        with pytest.raises(UnsupportedOperationError):
            hand.get_force("fns", timeout=1)
        with pytest.raises(UnsupportedOperationError):
            hand.get_normal_force_resultant(timeout=1)


@pytest.mark.parametrize("nibble_markers", (False, True))
@pytest.mark.parametrize("side", (HandSide.LEFT, HandSide.RIGHT))
def test_complete_rows_alone_do_not_finish_hwk_and_little_endian_is_preserved(
    side, nibble_markers
):
    caps = get_declared_capabilities("L20", side=side)
    backend = L20ProtocolBackend(side)
    script = make_script("L20", side)
    stage = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    assert bytes(stage.request_messages[0].data) == b"\xb0"
    assert not stage.consume(script.frame(b"\x41\0\0\0\0\0\0")).matched
    assert stage.consume(script.frame(b"\xb0\x02")).complete
    stage = stage.build_next_transaction()
    # Clearing discovery state for a future handshake must not mutate the
    # immutable metadata already captured by an in-flight transaction.
    backend.identity_transaction(caps)
    for opcode in range(0xB1, 0xB6):
        assert bytes(stage.request_messages[0].data) == bytes((opcode, 0xC6))
        assert not stage.consume(
            script.frame(bytes((0xB1 if opcode != 0xB1 else 0xB2, 0xFF, 0, 0)))
        ).matched
        for row in reversed(range(12)):
            progress = stage.consume(
                script.frame(
                    bytes((opcode, row << 4 if nibble_markers else row))
                    + bytes((row,)) * 6
                )
            )
            assert not progress.complete
        progress = stage.consume(script.frame(bytes((opcode, 0xFF, 0x34, 0x12))))
        assert progress.complete
        assert (progress.result is not None) is (opcode == 0xB5)
        stage = stage.build_next_transaction()
    assert stage is None
    assert all(s.fields[1].values == (0x1234,) for s in progress.result.sensors)
    # A new identity handshake must discard all prior static sensor evidence.
    backend.identity_transaction(caps)
    cold = backend.read_transaction(TelemetrySemantic.FORCE, caps)
    assert bytes(cold.request_messages[0].data) == b"\xb0"


@pytest.mark.parametrize("sensor_type", (0, 5, 7))
def test_no_sensor_and_unimplemented_large_layout_are_not_misread_as_12x6(sensor_type):
    script = make_script("L20", HandSide.LEFT)
    script.sensor_type = sensor_type
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        with pytest.raises(UnsupportedOperationError):
            hand.get_force(timeout=1)
        assert not any(p[0] in range(0xB1, 0xB7) for p in script.sent_payloads)
        assert hand.get_angles(timeout=1).raw
