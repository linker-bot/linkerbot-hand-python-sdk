"""Public tactile fields preserve native semantics and physical query sharing."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from threading import Barrier

import pytest

from linkerbot_hand import (
    HandDevice,
    PollingPlan,
    TelemetrySemantic,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.api._initial_state import make_initial_snapshot
from linkerbot_hand.api.readings import TactileMatrix
from linkerbot_hand.capabilities.polling import resolve_poll_rates
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.protocols.base import SamplePayload
from linkerbot_hand.runtime.snapshot_store import SnapshotStore
from tests.hand.api_v1.sample_contract import native_sample

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport
from .test_o30_tactile_availability import MixedSensors


def test_force_capabilities_keep_only_field_identity_and_support():
    caps = get_declared_capabilities("O30", side="right")
    fields = caps.force_fields
    assert caps.force_fields is fields
    fn = caps.force_field("fn")
    assert asdict(fn) == {
        "name": "fn",
        "supported": None,
        "query_channel": TelemetrySemantic.FORCE,
        "sensor_names": ("thumb", "index", "middle", "ring", "pinky"),
    }
    # Query metadata changes in one place and is not copied into field records.
    changed = replace(
        caps,
        telemetry=tuple(
            replace(channel, raw_scale_note="updated query metadata")
            if channel.semantic is TelemetrySemantic.FORCE
            else channel
            for channel in caps.telemetry
        ),
    )
    assert changed.force_fields == fields
    assert fn.query_channel is not None
    channel = changed.telemetry_channel(fn.query_channel)
    assert channel is not None
    assert channel.raw_scale_note == "updated query metadata"


def test_reads_and_polling_use_the_same_firmware_rejection_source(monkeypatch):
    caps = get_declared_capabilities("L20Lite", side="right")
    disabled = replace(
        caps, firmware_unsupported_telemetry=(TelemetrySemantic.FORCE_FNS,)
    )
    hand = HandDevice(model="L20Lite", side="right", transport=object())
    monkeypatch.setattr(hand, "_get_profile", lambda: disabled)
    assert disabled.force_field("fn").supported is True
    assert disabled.force_field("fns").supported is False
    assert caps.force_field("fns").supported is True
    with pytest.raises(UnsupportedFirmwareError):
        hand.get_force("fns")
    with pytest.raises(UnsupportedFirmwareError):
        resolve_poll_rates(PollingPlan(force_fns_hz=20), disabled)


@pytest.mark.parametrize("model", ["L6", "O6", "L20Lite", "L30"])
def test_matrix_models_expose_normal_points_with_existing_shape(model):
    caps = get_declared_capabilities(model, side=None if model == "L30" else "left")
    expected = ("fn", "fns", "fts", "fds", "px") if model == "L20Lite" else ("fn",)
    assert (
        tuple(field.name for field in caps.force_fields if field.supported) == expected
    )
    force = caps.telemetry_channel(TelemetrySemantic.FORCE)
    assert force is not None
    rows, columns = force.shape[1:]
    matrices = tuple(
        TactileMatrix(
            name=name,
            rows=rows,
            columns=columns,
            raw=tuple(
                tuple(row * columns + col for col in range(columns))
                for row in range(rows)
            ),
        )
        for name in force.channels
    )
    assert all("online" not in asdict(matrix) for matrix in matrices)
    store = SnapshotStore(caps, make_initial_snapshot(caps))
    sample = store.publish(
        SamplePayload(TelemetrySemantic.FORCE, tactile=matrices),
        generation=0,
        collected_at=100,
        collected_monotonic=10,
    )
    assert sample.fn.raw[0] == tuple(range(rows * columns))
    assert native_sample(sample.fn).units == (force.raw_unit,) * 5
    assert native_sample(sample.fn).sensor_names == force.channels
    assert sample.matrix_shapes == ((rows, columns),) * 5
    assert native_sample(sample).status("fns") == (
        "not_read" if model == "L20Lite" else "unsupported"
    )
    assert sample.px is None
    assert sample.fn.valid_values is None
    old = store.view(captured_at=105, monotonic_now=15)
    assert (
        store.data_ages(captured_at=105, monotonic_now=15)[
            TelemetrySemantic.FORCE
        ].age_s
        == 5
    )
    store.invalidate(generation=0, captured_at=106)
    invalid = store.view(captured_at=107, monotonic_now=17)
    assert invalid.force is None
    assert old.force.fn is not None


def test_o30_queries_both_normal_fields_and_learns_descriptors():
    script = O30DeviceScript(sensor_variant="TSSP_JZG")
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    assert hand._get_profile().force_field("fn").supported is None
    hand.open()
    try:
        first = hand.get_force("fn", "fns", timeout=1)
        assert first.fn.raw[0] == tuple(range(10, 80))
        assert first.fns.raw[0] == (1001,)
        assert first.fn.meta is first.fns.meta
        assert native_sample(first.fn).units == ("g",) * 5
        assert native_sample(first.fns).encodings == ("U16",) * 5
        assert hand._get_profile().force_field("fn").supported is True
        assert hand._get_profile().force_field("ft").supported is False
        count = len(script.sent_messages)
        second = hand.get_force("fn", "fns", timeout=1)
        requests = script.sent_messages[count:]
        assert second.fn is not None and second.fns is not None
        # Metadata is cached; each selection is checked again after its data.
        assert [m.data for m in requests if m.data[0] == 0x31] == [
            msg
            for finger in range(1, 6)
            for msg in (bytes((0x31, 0x6E, 1, finger)), b"\x31\x6e\x01")
        ]
        count = len(script.sent_messages)
        for _ in range(10):
            assert second.fn.raw
            assert hand.get_snapshot().force.fns is not None
            assert hand._get_profile().force_fields
        assert len(script.sent_messages) == count
        with pytest.raises(UnsupportedOperationError, match="ft"):
            hand.get_force("ft", timeout=1)
        assert len(script.sent_messages) == count
    finally:
        hand.close()


def test_o30_partial_sensors_multiple_resultants_and_repeated_fields():
    script = MixedSensors(sensor_variant="TSSP_JZG")
    script.descriptor = "FnS_U16_2;Fn_U8_2;Fn_U8_1;Px_U8_1"
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    with closing(hand.open()):
        sample = hand.get_force("fn", "fns", "px")
        assert sample.fn.raw[0] == (4, 5, 6)
        assert sample.fns.raw[0] == (256, 770)
        assert sample.px.raw[0] == (7,)
        assert sample.fn.raw[1] is None
        assert sample.fn.valid_values is None
        assert native_sample(sample.px).units == (None,) * 5
        assert hand._get_profile().force_field("px").sensor_names == (
            "thumb",
            "middle",
            "pinky",
        )


@pytest.mark.parametrize("selector", ["FN", "normal", "", 1, True, None])
def test_invalid_selector_is_rejected_before_io(selector):
    hand = HandDevice(model="L6", side="left", transport=object())
    with pytest.raises(ValidationError):
        hand.get_force(selector)


def test_o30_concurrent_selectors_never_corrupt_sensor_selection():
    script = O30DeviceScript(sensor_variant="TSSP_JZG")
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    with closing(hand.open()):
        initial = hand.get_force()
        # Immediate replies can finish before another caller joins. Overlapping
        # request coalescing is checked deterministically in test_transactions.
        barrier = Barrier(8)

        def read(index):
            barrier.wait()
            return hand.get_force("fn" if index % 2 else "fns")

        with ThreadPoolExecutor(max_workers=8) as pool:
            samples = list(pool.map(read, range(8)))
        for selected in samples:
            assert len(selected.fields) == 1
            sample = native_sample(selected)
            assert sample.fn.raw == tuple(
                tuple(range(finger * 10, finger * 10 + 70)) for finger in range(1, 6)
            )
            assert sample.fns.raw == tuple((1000 + index,) for index in range(1, 6))
            assert sample.fn.meta is sample.fns.meta is sample.meta
            assert sample is not None
            assert sample.meta.sequence > initial.meta.sequence
            assert (
                native_sample(sample).meta.connection_generation
                == native_sample(initial).meta.connection_generation
            )
