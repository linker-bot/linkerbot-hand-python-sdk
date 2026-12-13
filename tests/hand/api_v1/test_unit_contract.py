"""Units are SDK metadata; values, positional arguments and query counts stay stable."""

from contextlib import closing
from dataclasses import replace

import pytest

from linkerbot_hand import (
    AngleSample,
    CurrentSample,
    ForceFieldSample,
    SensorInfo,
    TelemetrySemantic,
    ValidationError,
)
from linkerbot_hand.api._projections import project_meta

from .runtime.factories import make_hand
from .test_minimal_samples import meta as native_meta


def metadata():
    return project_meta(native_meta())


def test_new_unit_is_keyword_only_and_preserves_existing_angle_arguments():
    sample = AngleSample((0,), metadata(), (50.0,))
    assert sample.percent == (50.0,) and sample.unit is None
    assert "unit" not in sample.to_dict()
    assert replace(sample, unit="count").unit == "count"


@pytest.mark.parametrize("unit", [False, 1, ""])
def test_vector_units_reject_non_string_and_empty_placeholders(unit):
    with pytest.raises(ValidationError):
        CurrentSample((1,), metadata(), unit=unit)


def test_reads_and_snapshots_use_existing_sdk_units_without_new_io_or_cache_fields():
    hand, state, _ = make_hand()
    state.readings[TelemetrySemantic.CURRENTS] = (1,) * 6
    with closing(hand.open()):
        before = len(state.query_log)
        sample = hand.get_currents(timeout=1)
        assert len(state.query_log) == before + 1
        assert sample.unit == "count" and sample.raw == (1,) * 6
        cached = hand.get_snapshot().currents
        assert cached.raw is sample.raw and cached.unit == sample.unit
        assert cached.meta == sample.meta
        assert len(state.query_log) == before + 1
        assert not hasattr(sample._source, "unit")


def test_force_units_match_sensor_slots_and_are_in_serialized_values():
    sample = ForceFieldSample("fn", ((0,), None), metadata(), units=("N", None))
    assert sample.to_dict()["units"] == ["N", None]
    assert ForceFieldSample("fn", ((0,), None), metadata()).units == (None, None)
    with pytest.raises(ValidationError):
        replace(sample, units=("N",))


def test_sensor_information_units_match_field_order_and_default_to_unknown():
    info = SensorInfo(None, None, ("fn", "fns"))
    assert info.units == (None, None)
    known = replace(info, units=("count", None))
    assert dict(zip(known.fields, known.units)) == {"fn": "count", "fns": None}
    with pytest.raises(ValidationError):
        replace(info, units=("count",))


def test_normal_force_resultant_serializes_units_on_both_public_paths():
    from linkerbot_hand import HandDevice, NormalForceResultantSample

    from .runtime.o30_canfd_fake import O30DeviceScript, ScriptedO30Transport

    script = O30DeviceScript(sensor_variant="TSSP_HWK")
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    with closing(hand.open()):
        force = hand.get_force("fns", timeout=1)
        sent = len(script.sent_messages)
        extracted = NormalForceResultantSample.from_force_sample(force)
        assert len(script.sent_messages) == sent
        queried = hand.get_normal_force_resultant(timeout=1)
        for sample in (extracted, queried):
            assert sample.raw == (1001, 1002, 1003, 1004, 1005)
            assert sample.units == ("N",) * 5
            assert sample.to_dict()["units"] == ["N"] * 5
            assert sample.units is sample._source.units


def test_normal_force_resultant_preserves_per_sensor_unknown_and_mixed_units():
    from linkerbot_hand import NormalForceResultantSample
    from linkerbot_hand.api._projections import project_sample
    from linkerbot_hand.api._readings import NormalForceResultantSample as Native

    units = ("N", None, "g", "count", None)
    source = Native(("a", "b", "c", "d", "e"), (1, 2, 3, 4, 5), units, native_meta())
    sample = project_sample(source, None)
    assert sample.to_dict()["units"] == list(units)
    assert sample.units is units
    assert NormalForceResultantSample((1,), metadata()).units == (None,)
    with pytest.raises(ValidationError, match="per sensor"):
        NormalForceResultantSample((1,), metadata(), units=("N", "N"))
