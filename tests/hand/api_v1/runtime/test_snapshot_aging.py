"""Freshness has one owner; immutable business samples are never aged copies."""

from dataclasses import FrozenInstanceError, fields, replace

import pytest

from linkerbot_hand.api import readings, stall
from linkerbot_hand.api._initial_state import make_initial_snapshot
from linkerbot_hand.api._projections import project_snapshot
from linkerbot_hand.api.enums import DataOrigin
from linkerbot_hand.api.errors import ValidationError
from linkerbot_hand.api.readings import AngleSample, SampleMeta
from linkerbot_hand.api.time import SampleTimestamp
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import TelemetrySemantic
from linkerbot_hand.protocols.base import SamplePayload
from linkerbot_hand.runtime._snapshot_samples import _VECTOR_NAMES
from linkerbot_hand.runtime.snapshot_store import SnapshotStore


@pytest.mark.parametrize("semantic,name", _VECTOR_NAMES.items())
@pytest.mark.parametrize("age", [0, 10])
def test_all_vector_semantics_keep_their_public_class_and_share_raw(
    semantic, name, age
):
    # L6 covers most vectors; L20Lite adds acceleration and stall settings.
    profiles = tuple(
        get_declared_capabilities(model, side=None if model == "l30" else "left")
        for model in ("l6", "l20lite", "l30", "l20", "o30")
    )
    caps = next(
        (caps for caps in profiles if caps.telemetry_channel(semantic) is not None),
        None,
    )
    if caps is None:
        # Some public vector types are reserved for profiles not enabled by default.
        # Exercise their cache representation with an explicit synthetic declaration.
        base = profiles[0]
        channel = replace(
            base.telemetry_channel(TelemetrySemantic.ANGLES), semantic=semantic
        )
        caps = replace(base, telemetry=(*base.telemetry, channel))
    store = SnapshotStore(caps, make_initial_snapshot(caps))
    telemetry = caps.telemetry_channel(semantic)
    raw = (1,) * telemetry.shape[0]
    sample = store.publish(
        SamplePayload(semantic, raw=raw),
        generation=0,
        collected_at=100,
        collected_monotonic=10,
    )
    snapshot = store.view(captured_at=100, monotonic_now=10)
    first = project_snapshot(snapshot, caps)
    later = project_snapshot(
        store.view(captured_at=100 + age, monotonic_now=10 + age), caps, previous=first
    )
    attribute = (
        "fault_statuses" if semantic is TelemetrySemantic.FAULTS else semantic.value
    )
    value = getattr(first, attribute)
    expected = getattr(readings, name, None) or getattr(stall, name)
    assert type(value) is expected
    assert getattr(later, attribute) is value
    assert sample.meta.origin is DataOrigin.DEVICE_RESPONSE
    if semantic is not TelemetrySemantic.FAULTS:
        assert value.raw is raw
    health = store.data_ages(captured_at=100 + age, monotonic_now=10 + age)[semantic]
    assert health.valid and health.age_s == age and health.sequence == 1
    assert health.stale == (age > telemetry.stale_after_s)
    assert {field.name for field in fields(value.meta)} == {"sequence", "collected_at"}
    assert not hasattr(sample.meta, "age_s") and not hasattr(sample.meta, "stale")
    with pytest.raises(FrozenInstanceError):
        value.meta = None


def test_unavailable_channels_are_none_and_have_unavailable_health():
    caps = get_declared_capabilities("l6", side="left")
    store = SnapshotStore(caps, make_initial_snapshot(caps))
    assert not project_snapshot(
        store.view(captured_at=100, monotonic_now=10), caps
    ).to_dict()
    ages = store.data_ages(captured_at=100, monotonic_now=10)
    for telemetry in caps.telemetry:
        age = ages[telemetry.semantic]
        assert not age.valid and age.stale and age.age_s is None and age.sequence == 0


def test_public_constructors_and_replace_still_reject_invalid_data():
    meta = SampleMeta(1, SampleTimestamp(100, 123))
    sample = AngleSample(raw=(1,), percent=(1.0,), meta=meta)
    with pytest.raises(ValidationError):
        replace(sample, raw=(float("nan"),))
    with pytest.raises(ValidationError):
        replace(sample, percent=(1.0, 2.0))
    with pytest.raises(ValidationError):
        replace(meta, sequence=0)


@pytest.mark.parametrize("raw", [(True,), (float("nan"),), (float("inf"),)])
def test_untrusted_protocol_payloads_still_validate_numeric_data(raw):
    with pytest.raises(ValidationError):
        SamplePayload(TelemetrySemantic.ANGLES, raw=raw)
