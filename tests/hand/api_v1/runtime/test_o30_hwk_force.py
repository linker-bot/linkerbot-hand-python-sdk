"""HWK descriptor acquisition through the public SDK, with nonzero wire data."""

from contextlib import closing
from dataclasses import replace
from time import monotonic, sleep

import pytest

from linkerbot_hand import (
    DeviceConfig,
    HandDevice,
    PollingPlan,
    TelemetrySemantic,
    TimeoutError,
    UnsupportedOperationError,
)
from linkerbot_hand.api.errors import ProtocolError
from linkerbot_hand.capabilities.polling import resolve_poll_rates
from tests.hand.api_v1.sample_contract import native_sample

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport
from .test_o30_yuanchu_batch_reads import make_hand as make_wire_hand

FIELDS = ("fn", "fns", "fts", "fds")


def make_hand(script, *, batch=True):
    return HandDevice(
        model="O30",
        side="right",
        transport=ScriptedO30Transport(script),
        config=DeviceConfig(o30_tactile_batch_reads=batch),
    )


class PaddedHWKScript(O30DeviceScript):
    def _response(self, main_index, sub_index, payload, *, rts=False):
        response = super()._response(main_index, sub_index, payload, rts=rts)
        if main_index == 0x32:
            # The 17-byte tail plus HOP header occupies a 20-byte CAN FD frame.
            # Use nonzero padding to catch accidental inclusion in the payload.
            size = next(
                n for n in (8, 12, 16, 20, 24, 32, 48, 64) if n >= len(response.data)
            )
            response = replace(response, data=response.data.ljust(size, b"\xa5"))
        return response


@pytest.mark.parametrize("selectors", [(), ("fn",), ("fts",), FIELDS])
@pytest.mark.parametrize("batch", [True, False])
def test_hwk_decodes_five_fingers_and_shares_one_native_read(selectors, batch):
    script = PaddedHWKScript(sensor_variant="TSSP_HWK")
    with closing(make_hand(script, batch=batch).open()) as hand:
        selected = hand.get_force(*selectors, timeout=2)
        assert {f.name for f in selected.fields} == set(selectors or FIELDS)
        first = hand.get_force(*FIELDS, timeout=2)
        assert tuple(f.name for f in first.fields) == FIELDS
        for index, sensor in enumerate(first.sensors, 1):
            assert sensor.metadata.sensor_type == "TSSP_HWK"
            assert (sensor.metadata.maximum_rows, sensor.metadata.maximum_columns) == (
                12,
                6,
            )
            assert sensor.metadata.total_data_length == len(sensor.raw_data) == 78
            assert sensor.raw_data == script._sensor_finger(index).data
            assert tuple(f.byte_offset for f in sensor.fields) == (0, 2, 4, 6)
            assert first.fn.raw[index - 1] == tuple(
                (index * 40 + i) % 256 for i in range(72)
            )
            assert first.fns.raw[index - 1] == (1000 + index,)
            assert first.fts.raw[index - 1] == (256 + index,)
            assert first.fds.raw[index - 1] == (65535,)
        assert native_sample(first.fn).encodings == ("U8",) * 5
        for field in (first.fns, first.fts, first.fds):
            assert native_sample(field).encodings == ("U16",) * 5
        assert first.fn.valid_values is None
        assert (
            native_sample(first.fn).units
            == native_sample(first.fns).units
            == native_sample(first.fts).units
            == ("N",) * 5
        )
        assert (
            native_sample(first.fds).units == (None,) * 5
        )  # Do not guess degrees or force units.
        assert first.xyz is None
        assert all(f.meta is first.meta for f in first.fields)
        assert (
            tuple(
                field.name
                for field in hand._get_profile().force_fields
                if field.supported
            )
            == FIELDS
        )

        script.sent_messages.clear()
        second = hand.get_force(*selectors, timeout=2)
        assert second.meta.sequence > first.meta.sequence
        assert [bytes(m.data) for m in script.sent_messages] == [
            request
            for finger in range(1, 6)
            for request in (bytes((0x31, 0x6E, 1, finger)),)
            + ((b"\x32\x00\x4e",) if batch else (b"\x32\x00\x3d", b"\x32\x3d\x11"))
        ]
        sent = len(script.sent_messages)
        with pytest.raises(UnsupportedOperationError):
            hand.get_force("xyz", timeout=1)
        assert len(script.sent_messages) == sent


@pytest.mark.parametrize("rows,columns", [(4, 6), (8, 8)])
def test_hwk_point_count_is_read_from_descriptor(rows, columns):
    count = rows * columns

    class SmallerHWK(PaddedHWKScript):
        def _sensor_finger(self, selected_sensor):
            original = super()._sensor_finger(selected_sensor)
            return replace(
                original,
                maximum_rows=rows,
                maximum_columns=columns,
                descriptor_text=original.descriptor_text.replace("72", str(count)),
                data=original.data[: 6 + count],
            )

    script = SmallerHWK(sensor_variant="TSSP_HWK")
    with closing(make_hand(script).open()) as hand:
        sample = hand.get_force(*FIELDS, timeout=2)
        assert all(len(values) == count for values in sample.fn.raw)
        assert all(len(sensor.raw_data) == 6 + count for sensor in sample.sensors)
        # Unverified HWK layouts retain the old <=61-byte request sequence.
        reads = [tuple(m.data) for m in script.sent_messages if m.data[0] == 0x32]
        expected = [
            (0x32, offset, min(61, 6 + count - offset))
            for offset in range(0, 6 + count, 61)
        ]
        assert reads == expected * 5


def test_hwk_polling_combines_fields_and_updates_snapshot():
    with closing(make_hand(O30DeviceScript(sensor_variant="TSSP_HWK")).open()) as hand:
        first = hand.get_force(*FIELDS, timeout=2)
        plan = PollingPlan(
            force_fn_hz=20, force_fns_hz=10, force_fts_hz=15, force_fds_hz=5
        )
        assert resolve_poll_rates(plan, hand._get_profile()) == {
            TelemetrySemantic.FORCE: 20
        }
        hand.start_polling(plan)
        try:
            deadline = monotonic() + 2
            while monotonic() < deadline:
                current = hand.get_snapshot().force
                if current.meta.sequence > first.meta.sequence:
                    break
                sleep(0.01)
            assert current.meta.sequence > first.meta.sequence
            assert all((current.field(name) is not None) for name in FIELDS)
        finally:
            hand.stop_polling()


@pytest.mark.parametrize("batch", [True, False])
def test_hwk_missing_tail_does_not_publish_partial_sample_and_recovers(batch):
    class MissingTail(PaddedHWKScript):
        drop = False

        def respond(self, request):
            replies = super().respond(request)
            if (
                self.drop
                and self.selected_sensor == 3
                and bytes(request.data) in (b"\x32\x3d\x11", b"\x32\x00\x4e")
            ):
                return replies[:-1]
            return replies

    script = MissingTail(sensor_variant="TSSP_HWK")
    with closing(make_hand(script, batch=batch).open()) as hand:
        first = hand.get_force(*FIELDS, timeout=2)
        script.drop = True
        with pytest.raises(TimeoutError):
            hand.get_force(*FIELDS, timeout=2)
        cached = hand.get_snapshot().force
        assert cached.meta.sequence == first.meta.sequence
        assert cached.fn.raw == first.fn.raw
        script.drop = False
        recovered = hand.get_force(*FIELDS, timeout=2)
        assert recovered.meta.sequence == first.meta.sequence + 1
        assert recovered.fn.raw == first.fn.raw


@pytest.mark.parametrize("batch", [True, False])
def test_hwk_classic_can_keeps_segmented_requests(batch):
    script = O30DeviceScript(sensor_variant="TSSP_HWK")
    with closing(make_wire_hand(script, batch=batch, classic=True).open()) as hand:
        hand.get_force(*FIELDS, timeout=2)
        script.sent_messages.clear()
        sample = hand.get_force(*FIELDS, timeout=2)
        assert tuple(s.raw_data for s in sample.sensors) == tuple(
            script._sensor_finger(i).data for i in range(1, 6)
        )
        reads = [tuple(m.data) for m in script.sent_messages if m.data[0] == 0x32]
        expected = [
            (0x32, start + offset, min(5, size - offset))
            for start, size in ((0, 61), (61, 17))
            for offset in range(0, size, 5)
        ]
        assert reads == expected * 5


@pytest.mark.parametrize("conflict", [False, True])
def test_hwk_batch_handles_reordering_duplicates_and_conflicts(conflict):
    class Fragments(PaddedHWKScript):
        alter = False

        def respond(self, request):
            replies = super().respond(request)
            if not self.alter or bytes(request.data) != b"\x32\x00\x4e":
                return replies
            assert [r.data[2] for r in replies] == [61, 17]
            if conflict:
                changed = bytearray(replies[0].data[3:])
                changed[0] ^= 1
                return (replies[0], self._response(0x32, 0, bytes(changed)), replies[1])
            return (replies[1], replies[1], replies[0])

    script = Fragments(sensor_variant="TSSP_HWK")
    with closing(make_hand(script).open()) as hand:
        first = hand.get_force(*FIELDS, timeout=2)
        script.alter = True
        if conflict:
            with pytest.raises(ProtocolError):
                hand.get_force(*FIELDS, timeout=2)
            assert hand.get_snapshot().force.meta.sequence == first.meta.sequence
            script.alter = False
        sample = hand.get_force(*FIELDS, timeout=2)
        assert sample.meta.sequence == first.meta.sequence + 1
        assert tuple(s.raw_data for s in sample.sensors) == tuple(
            script._sensor_finger(i).data for i in range(1, 6)
        )
