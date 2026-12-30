"""Minimal consumer payloads retain sampling and protocol correctness."""

from contextlib import closing
from dataclasses import asdict, fields, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from linkerbot_hand import (
    CommandStage,
    Confidence,
    DataOrigin,
    FaultSample,
    HandDevice,
    SampleMeta,
    SampleTimestamp,
    UnsupportedOperationError,
    ValidationError,
    describe_fault,
)
from linkerbot_hand.api import _readings as native
from linkerbot_hand.api._initial_state import make_initial_snapshot
from linkerbot_hand.api._projections import (
    project_angles,
    project_faults,
    project_force,
    project_meta,
    project_sample,
    project_snapshot,
)
from linkerbot_hand.capabilities.ranges import PhysicalAngleMapping
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import TelemetrySemantic
from linkerbot_hand.protocols.base import SamplePayload
from linkerbot_hand.protocols.hop.sensors import (
    decode_tactile_fields,
    parse_tactile_descriptor,
)
from linkerbot_hand.runtime._clock import collection_time
from linkerbot_hand.runtime.snapshot_store import SnapshotStore

from .runtime.factories import make_hand
from .runtime.test_production_profiles import _make_l30_hand


def meta(*, sequence=1, ns=1_796_000_000_123_456_789):
    return native.SampleMeta(
        sequence=sequence,
        collected_at_ns=ns,
        origin=DataOrigin.DEVICE_RESPONSE,
        connection_generation=1,
        within_declared_range=True,
    )


@pytest.mark.parametrize("ns", [0, 1, -1, -1_000_000_001, 1_796_000_000_123_456_789])
def test_timestamp_round_trip_is_ros_compatible_and_exact(ns):
    stamp = SampleTimestamp.from_nanoseconds(ns)
    assert stamp.sec * 1_000_000_000 + stamp.nanosec == ns
    assert 0 <= stamp.nanosec < 1_000_000_000
    assert project_meta(meta(ns=ns)).collected_at == stamp
    assert set(asdict(SampleMeta(1, stamp))) == {"sequence", "collected_at"}


@pytest.mark.parametrize("args", [(True, 0), (2**31, 0), (0, -1), (0, 10**9)])
def test_timestamp_rejects_values_ros_cannot_represent(args):
    with pytest.raises(ValidationError):
        SampleTimestamp(*args)


def test_collection_clock_uses_one_integer_read_and_supports_old_clocks():
    ns = 1_796_000_000_123_456_789
    clock = SimpleNamespace(time_ns=Mock(return_value=ns), time=Mock())
    _, exact = collection_time(clock)
    assert exact == ns
    clock.time_ns.assert_called_once_with()
    clock.time.assert_not_called()
    assert collection_time(SimpleNamespace(time=lambda: 1.25)) == (1.25, 1_250_000_000)


def test_nanoseconds_survive_publication_aging_and_projection():
    caps = get_declared_capabilities("O30", side="left")
    store = SnapshotStore(caps, make_initial_snapshot(caps))
    ns = 1_796_000_000_123_456_789
    store.publish(
        SamplePayload(TelemetrySemantic.ANGLES, raw=(0,) * 20),
        generation=0,
        collected_at=ns / 1e9,
        collected_at_ns=ns,
        collected_monotonic=1,
    )
    first = project_snapshot(store.view(captured_at=2, monotonic_now=2), caps)
    second = project_snapshot(
        store.view(captured_at=10, monotonic_now=10), caps, previous=first
    )
    assert second.angles is first.angles
    assert first.angles.meta.collected_at == SampleTimestamp.from_nanoseconds(ns)


def test_default_receive_and_snapshot_do_not_run_angle_conversions(monkeypatch):
    from linkerbot_hand.conversion import percent

    monkeypatch.setattr(
        percent, "raw_angles_to_percent", Mock(side_effect=AssertionError)
    )
    monkeypatch.setattr(
        percent, "raw_angles_to_physical_rad", Mock(side_effect=AssertionError)
    )
    hand, state, _ = make_hand()
    assert hand.get_snapshot().angles is None
    with closing(hand.open()):
        sample = hand.get_angles(timeout=1)
        assert set(sample.to_dict()) == {"raw", "meta", "unit"}
        assert sample.percent is sample.rad is None
        assert sample.raw == state.readings[TelemetrySemantic.ANGLES]
        assert "joints" not in hand.get_snapshot().to_dict()
    assert hand.get_snapshot().angles is None


def test_formats_reuses_one_reply_and_does_not_change_raw_control():
    hand, state, _ = make_hand()
    with closing(hand.open()):
        before = len(state.query_log)
        sample = hand.get_angles(timeout=1, formats=("percent", "percent"))
        assert len(state.query_log) == before + 1
        assert sample.percent is not None and len(sample.percent) == len(sample.raw)
        assert sample.rad is None
        cached = hand.get_snapshot().angles
        assert cached.raw is sample.raw and cached.meta == sample.meta
        assert cached.percent is None
        assert hand.set_angles((10,) * 6).wait(1) is CommandStage.DISPATCHED


@pytest.mark.parametrize(
    "formats", [("rad",), ("physical_rad",), ("degrees",), "raw", None, ([],)]
)
def test_unavailable_or_invalid_formats_fail_before_device_io(formats):
    hand, _, transport = make_hand()
    with pytest.raises((ValidationError, UnsupportedOperationError)):
        hand.get_angles(timeout=1, formats=formats)
    assert transport.dispatchers == []


def test_complete_calibration_is_required_once_for_the_whole_vector():
    caps = get_declared_capabilities("O30", side="left")
    mapping = PhysicalAngleMapping(
        raw_at_first=0,
        raw_at_second=255,
        radians_at_first=0,
        radians_at_second=1,
        confidence=Confidence.MEASURED,
    )
    caps = replace(
        caps,
        joints=tuple(replace(j, physical_angle_mapping=mapping) for j in caps.joints),
    )
    source = native.AngleSample(raw=(255,) * 20, meta=meta())
    sample = project_angles(source, caps, ("percent", "rad"))
    assert sample.raw is source.raw and sample.rad == (1.0,) * 20
    assert sample.meta.collected_at == SampleTimestamp.from_nanoseconds(
        source.meta.collected_at_ns
    )
    partial = replace(
        caps,
        joints=(replace(caps.joints[0], physical_angle_mapping=None), *caps.joints[1:]),
    )
    with pytest.raises(UnsupportedOperationError, match="rad mapping unavailable"):
        project_angles(source, partial, ("rad",))


L30_FLAGS = {
    0: "voltage_abnormal",
    1: "magnetic_encoder_abnormal",
    2: "over_temperature",
    3: "over_current",
    5: "load_overload",
}
L20_FLAGS = {
    7: "motor_communication_abnormal",
    6: "soft_rotor_lock",
    5: "over_temperature",
    4: "motor_self_test_abnormal",
    3: "voltage_abnormal",
    2: "motor_stall",
    1: "over_current",
    0: "motor_rotor_lock",
}


@pytest.mark.parametrize("raw", range(256))
@pytest.mark.parametrize(
    "status_type,flags,reserved",
    [(native.L30FaultStatus, L30_FLAGS, 0xD0), (native.L20FaultStatus, L20_FLAGS, 0)],
)
def test_l30_and_l20_every_bit_combination_decodes_without_raw_output(
    raw, status_type, flags, reserved
):
    source = native.FaultSample(raw=(raw,), meta=meta(), statuses=(status_type(raw),))
    sample = project_faults(source)
    expected = {name for bit, name in flags.items() if raw & (1 << bit)}
    if raw & reserved:
        expected.add("unknown_fault")
    assert set(sample.fault_statuses[0]) == expected
    assert set(sample.to_dict()) == {"fault_statuses", "meta"}
    assert not hasattr(sample, "raw") and not hasattr(sample, "statuses")
    assert all(isinstance(text, str) and text for text in sample.descriptions[0])


def test_fault_chinese_explanations_match_protocol_terms():
    assert describe_fault("soft_rotor_lock") == "软件判断过流"
    assert describe_fault("motor_stall") == "电机异常（失速）"
    assert describe_fault("motor_rotor_lock") == "电机受力停止"
    assert describe_fault("hand_layer_stall") == "手层受力停止"
    assert describe_fault("actuator_layer_stall") == "执行器层受力停止"
    unknown = project_faults(native.FaultSample(raw=(0,), meta=meta()))
    assert unknown.fault_statuses == (("unknown_status",),)
    assert FaultSample(((),), SampleMeta(1, SampleTimestamp(0, 0))).fault_statuses == (
        (),
    )


def test_l30_read_transaction_uses_documented_servo_bits_end_to_end():
    hand, transport = _make_l30_hand()
    with closing(hand.open()):
        from linkerbot_hand.protocols.l30.codec import SUB_FAULT

        transport.script.readings[(5, SUB_FAULT)] = bytes((0x2F, 0xD0, 0) + (0,) * 14)
        result = hand.get_faults(timeout=1)
        assert set(result.fault_statuses[0]) == set(L30_FLAGS.values())
        assert result.fault_statuses[1:3] == (("unknown_fault",), ())
        assert hand.get_snapshot().fault_statuses == result


def test_tactile_selected_fields_omit_duplicate_static_and_native_payloads():
    first_meta, second_meta = meta(), meta(sequence=2, ns=1_796_000_001_000_000_001)
    a = native.ForceFieldSample(
        name="fn",
        raw=((0, 1), None),
        sensor_names=("thumb", "index"),
        units=("N", None),
        encodings=("U8", None),
        valid_values=((True, True), None),
        meta=first_meta,
    )
    b = replace(a, name="fns", raw=((5,), None), valid_values=((True,), None))
    c = replace(b, name="px", meta=second_meta, query_channel="force_px")
    source = native.ForceSample(meta=second_meta, fields=(a, b, c))
    result = project_force(source)
    assert result.fn.meta is result.fns.meta
    assert result.px.meta != result.fn.meta
    assert result.fn.raw == ((0, 1), None) and result.fn.valid_values is None
    assert set(result.to_dict()) == {"fields"}
    assert set(result.to_dict()["fields"][0]) == {"name", "raw", "meta", "units"}
    assert result.to_dict()["fields"][0]["units"] == ["N", None]
    selected = project_force(source, selected=("px",))
    assert selected.requested_fields == ("px",) and selected.fn is None
    assert selected.px.meta.collected_at == project_meta(second_meta).collected_at
    partial = replace(a, valid_values=((True, False), None))
    masked = project_force(replace(source, fields=(partial,)))
    assert masked.fn.valid_values == ((True, False), None)


def test_native_tactile_fields_reference_the_static_descriptor():
    descriptors = parse_tactile_descriptor("Fn_U8_2")
    sample = decode_tactile_fields(descriptors, b"\x00\xff")[0]
    assert sample.descriptor is descriptors[0]
    assert sample.values == (0, 255)
    assert {f.name for f in fields(sample)} == {"descriptor", "values"}


def test_unavailable_projection_uses_none_and_no_zero_placeholder():
    unavailable = native._RawVectorSample(
        raw=(0,), meta=native.SampleMeta.unavailable(), sample_name="CurrentSample"
    )
    assert project_sample(unavailable, None) is None
    hand = HandDevice(model="O30", side="left", transport=object())
    assert hand.get_snapshot().to_dict() == {}


def test_angle_update_reuses_unchanged_tactile_and_preserves_new_identical_reply(
    monkeypatch,
):
    from linkerbot_hand.api import _projections

    caps = get_declared_capabilities("O30", side="left")
    force_meta = meta()
    force_field = native.ForceFieldSample(
        name="fn",
        raw=((0,),),
        sensor_names=("thumb",),
        units=("N",),
        encodings=("U8",),
        valid_values=((True,),),
        meta=force_meta,
    )
    force = native.ForceSample(meta=force_meta, fields=(force_field,))
    angle = native.AngleSample(raw=(0,) * 20, meta=meta())
    source = replace(make_initial_snapshot(caps), force=force, angles=angle)
    first = project_snapshot(source, caps)
    # A different angle reply must share the unchanged canonical tactile object.
    aged_force = force
    second_angle = replace(angle, meta=meta(sequence=2, ns=1_796_000_001_123_456_789))
    monkeypatch.setattr(_projections, "project_force", Mock(side_effect=AssertionError))
    second = project_snapshot(
        replace(source, force=aged_force, angles=second_angle), caps, previous=first
    )
    assert second.force is first.force
    assert second.angles.raw is first.angles.raw
    assert second.angles.meta.sequence == first.angles.meta.sequence + 1
    assert second.angles.meta.collected_at != first.angles.meta.collected_at


@pytest.mark.parametrize("ns", [0, 1_796_000_000_123_456_789])
def test_runtime_receive_preserves_integer_clock_timestamp(monkeypatch, ns):
    from linkerbot_hand.runtime._clock import SystemClock

    monkeypatch.setattr(SystemClock, "time_ns", staticmethod(lambda: ns))
    hand, _, _ = make_hand()
    with closing(hand.open()):
        first = hand.get_snapshot().angles
        sample = hand.get_angles(timeout=1)
        assert sample.meta.collected_at == SampleTimestamp.from_nanoseconds(ns)
        assert sample.meta.sequence > first.meta.sequence


def test_explicit_derived_formats_still_reject_arithmetic_overflow():
    caps = get_declared_capabilities("O30", side="left")
    source = native.AngleSample(raw=(1e308,) * 20, meta=meta())
    assert project_angles(source, caps).raw is source.raw
    with pytest.raises(ValidationError, match="percent"):
        project_angles(source, caps, ("percent",))


def test_fault_payload_validates_raw_integer_type_at_the_protocol_boundary():
    with pytest.raises(ValidationError, match="integers"):
        SamplePayload(TelemetrySemantic.FAULTS, raw=(1.0,))


_ANGLE_CONVERTER_PROFILES = (
    ("L6", "legacy"),
    ("O6", "legacy"),
    ("L20Lite", "legacy"),
    ("L20", "legacy"),
    ("L30", "legacy"),
    ("O30", "hop"),
    ("L6", "hop"),
    ("O6", "hop"),
)
_ANGLE_CONVERTER_CASES = tuple(
    pytest.param(model, protocol, side, id=f"{model}-{protocol}-{side or 'unsided'}")
    for model, protocol in _ANGLE_CONVERTER_PROFILES
    for side in ((None,) if model == "L30" else ("left", "right"))
)


@pytest.mark.parametrize("model,protocol,side", _ANGLE_CONVERTER_CASES)
def test_each_hand_has_complete_percent_conversion_with_round_trip(
    model, protocol, side
):
    from linkerbot_hand.conversion import percent_to_raw_angles, raw_angles_to_percent

    caps = get_declared_capabilities(model, protocol=protocol, side=side)
    assert all(joint.percent_mapping is not None for joint in caps.joints)
    count = len(caps.joints)
    for value in (0, 100):
        percentages = (value,) * count
        raw = percent_to_raw_angles(percentages, caps)
        assert raw_angles_to_percent(raw, caps) == percentages
    percentages = tuple((index * 17.3) % 100 for index in range(count))
    converted = raw_angles_to_percent(percent_to_raw_angles(percentages, caps), caps)
    for original, actual, joint in zip(
        percentages, converted, caps.joints, strict=True
    ):
        mapping = joint.percent_mapping
        # Raw commands round to integral protocol steps; allow half a raw unit.
        tolerance = 50 / abs(mapping.raw_at_hundred - mapping.raw_at_zero)
        assert actual == pytest.approx(original, abs=tolerance + 1e-9)


@pytest.mark.parametrize("model,protocol,side", _ANGLE_CONVERTER_CASES)
def test_each_hand_converts_only_when_formats_requests_percent(
    monkeypatch, model, protocol, side
):
    from linkerbot_hand.conversion import percent

    caps = get_declared_capabilities(model, protocol=protocol, side=side)
    raw = percent.percent_to_raw_angles((50,) * len(caps.joints), caps)
    source = native.AngleSample(raw=raw, meta=meta())
    hand = HandDevice(model=model, side=side, protocol=protocol, transport=object())
    read = Mock(return_value=source)
    hand._runtime = SimpleNamespace(read=read, _get_profile=lambda: caps)
    converter = Mock(wraps=percent._raw_angles_to_percent)
    monkeypatch.setattr(percent, "_raw_angles_to_percent", converter)
    monkeypatch.setattr(
        percent, "_raw_angles_to_physical_rad", Mock(side_effect=AssertionError)
    )

    default = hand.get_angles(timeout=1)
    assert default.raw is raw and default.percent is default.rad is None
    assert set(default.to_dict()) == {"raw", "meta", "unit"}
    converter.assert_not_called()
    read.assert_called_once_with(TelemetrySemantic.ANGLES, 1)

    read.reset_mock()
    selected = hand.get_angles(timeout=1, formats=("percent",))
    converter.assert_called_once_with(raw, caps)
    read.assert_called_once_with(TelemetrySemantic.ANGLES, 1)
    assert selected.raw is raw and selected.percent is not None and selected.rad is None
    assert set(selected.to_dict()) == {"raw", "percent", "meta", "unit"}
    assert not hasattr(source, "percent") and not hasattr(source, "physical_rad")
    assert default.percent is None


@pytest.mark.parametrize("model,protocol,side", _ANGLE_CONVERTER_CASES)
def test_each_default_hand_rejects_rad_without_a_device_query(model, protocol, side):
    caps = get_declared_capabilities(model, protocol=protocol, side=side)
    assert all(joint.physical_angle_mapping is None for joint in caps.joints)
    hand = HandDevice(model=model, side=side, protocol=protocol, transport=object())
    read = Mock(side_effect=AssertionError("unsupported rad must not start I/O"))
    hand._runtime = SimpleNamespace(read=read, _get_profile=lambda: caps)
    for formats in (("rad",), ("percent", "rad")):
        with pytest.raises(
            UnsupportedOperationError, match="no calibrated radians converter"
        ) as error:
            hand.get_angles(timeout=1, formats=formats)
        assert error.value.model == model
        assert error.value.operation == "get_angles"
    read.assert_not_called()


@pytest.mark.parametrize("wall_time", [0.0, 123.25, -1.5])
def test_system_clock_subclass_can_still_override_only_wall_time(wall_time):
    from linkerbot_hand.runtime._clock import SystemClock

    class LegacyClock(SystemClock):
        def time(self):
            return wall_time

    assert collection_time(LegacyClock()) == (wall_time, round(wall_time * 1e9))


def test_explicit_nanosecond_override_wins_over_legacy_float_method():
    from linkerbot_hand.runtime._clock import SystemClock

    ns = 1_796_000_000_123_456_789

    class PreciseClock(SystemClock):
        def time(self):
            raise AssertionError("integer clock must be read exactly once")

        def time_ns(self):
            return ns

    assert collection_time(PreciseClock()) == (ns / 1e9, ns)


def test_instance_wall_time_override_is_not_bypassed_by_inherited_time_ns():
    from linkerbot_hand.runtime._clock import SystemClock

    clock = SystemClock()
    clock.time = lambda: 12.5
    assert collection_time(clock) == (12.5, 12_500_000_000)
