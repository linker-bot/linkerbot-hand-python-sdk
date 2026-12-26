"""Avoid repeated hot-path work without discarding validation or native views."""

from contextlib import closing
from dataclasses import fields, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from linkerbot_hand import (
    DeviceNotReadyError,
    HandDevice,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.api import _projections, device
from linkerbot_hand.api._force import merge_force_samples
from linkerbot_hand.api._initial_state import make_initial_snapshot
from linkerbot_hand.api._readings import AngleSample, SampleMeta
from linkerbot_hand.api.enums import DataOrigin
from linkerbot_hand.capabilities import types as capability_types
from linkerbot_hand.capabilities.ranges import NumericRange
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import CommandSemantic, TelemetrySemantic
from linkerbot_hand.protocols.base import SamplePayload, sample_within_range
from linkerbot_hand.runtime._force_samples import ForceSampleBuilder
from linkerbot_hand.runtime.snapshot_store import SnapshotStore

from .factories import make_hand
from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport


def with_joints(caps, joints):
    return replace(
        caps,
        joints=joints,
        commands=tuple(
            replace(
                command,
                raw_ranges=tuple(j.raw_angle_range for j in joints),
                percent_mappings=tuple(j.percent_mapping for j in joints),
            )
            if command.semantic is CommandSemantic.ANGLES
            else command
            for command in caps.commands
        ),
    )


def test_force_getter_projects_once_and_reuses_single_descriptor_values(monkeypatch):
    hand = HandDevice(
        model="O30",
        side="right",
        transport=ScriptedO30Transport(O30DeviceScript(sensor_variant="TSSP_JZG")),
    )
    with closing(hand.open()):
        first = hand.get_force(timeout=1)
        caps = hand._get_profile()
        layouts = caps.force_fields
        rebuild = Mock(wraps=capability_types.force_field_capabilities)
        direct_projection = Mock(wraps=device.project_force)
        monkeypatch.setattr(capability_types, "force_field_capabilities", rebuild)
        monkeypatch.setattr(device, "project_force", direct_projection)
        monkeypatch.setattr(hand, "get_snapshot", Mock(side_effect=AssertionError))
        sample = hand.get_force(timeout=1)
        direct_projection.assert_called_once()
        rebuild.assert_not_called()
        assert caps.force_fields is layouts
        assert sample.to_dict().keys() == first.to_dict().keys()
        native = sample._source
        for field in native.fields:
            assert field.valid_values is None
            assert sample.field(field.name).raw is field.raw
        assert merge_force_samples(first._source, native) is native


def test_force_layouts_are_bounded_and_follow_capability_and_descriptor_changes():
    caps = get_declared_capabilities("O30", side="right")
    layouts = caps.force_fields
    changed = replace(caps, firmware_unsupported_telemetry=(TelemetrySemantic.FORCE,))
    assert changed.force_fields is not layouts
    assert changed.force_field("fn").supported is False
    assert "_force_fields" not in {field.name for field in fields(caps)}

    script = O30DeviceScript(sensor_variant="TSSP_JZG")
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    with closing(hand.open()):
        sample = hand.get_force(timeout=1)._source
        from linkerbot_hand.api._readings import TactileSensorSample
        from linkerbot_hand.protocols.hop.sensors import decode_tactile_fields

        sensors = tuple(
            TactileSensorSample(
                info, decode_tactile_fields(info.field_descriptors, raw)
            )
            for index, info in enumerate(sample.sensor_metadata, 1)
            for raw in (script._sensor_finger(index).data,)
        )
        payload = SamplePayload(TelemetrySemantic.FORCE, sensors=sensors)
        builder = ForceSampleBuilder()
        first = builder.build(payload, sample.meta, caps)
        second = builder.build(payload, sample.meta, caps)
        assert second.fn.units is first.fn.units
        assert second.fn.encodings is first.fn.encodings
        assert second.fn.sensor_names is first.fn.sensor_names
        sensors = tuple(
            replace(sensor, metadata=replace(sensor.metadata, data_unit="mN"))
            for sensor in sensors
        )
        updated = builder.build(replace(payload, sensors=sensors), sample.meta, caps)
        assert updated.fn.units == ("mN",) * 5
        assert first.fn.units != updated.fn.units
        assert updated.fn.raw[0] is next(
            field.values for field in sensors[0].fields if field.semantic == "Fn"
        )
        runtime = hand._runtime
        original_builder = runtime._snapshot_store._current.force_builder
        hand.recover(1)
        assert runtime._snapshot_store._current.force_builder is not original_builder


def test_range_evidence_removes_second_scan_and_unmarked_payloads_still_check(
    monkeypatch,
):
    caps = get_declared_capabilities("L6", side="left")
    calls = []
    contains = NumericRange.contains

    def counted(self, value):
        calls.append(value)
        return contains(self, value)

    monkeypatch.setattr(NumericRange, "contains", counted)
    payload = SamplePayload(TelemetrySemantic.ANGLES, raw=(1,) * 6)._with_checked_range(
        caps
    )
    assert len(calls) == 6
    store = SnapshotStore(caps, make_initial_snapshot(caps))
    store.publish(payload, generation=0, collected_at=1, collected_monotonic=1)
    assert len(calls) == 6
    unchecked = replace(payload, raw=(300,) * 6)
    sample = store.publish(
        unchecked, generation=0, collected_at=2, collected_monotonic=2
    )
    assert not sample.meta.within_declared_range
    assert len(calls) > 6
    changed = with_joints(
        caps,
        (
            replace(
                caps.joints[0], raw_angle_range=NumericRange(0, 0), percent_mapping=None
            ),
            *caps.joints[1:],
        ),
    )
    assert not sample_within_range(payload, changed)
    assert not sample_within_range(replace(payload, within_declared_range=False), caps)


def test_o30_angle_ranges_are_checked_once_per_joint(monkeypatch):
    hand = HandDevice(
        model="O30", side="right", transport=ScriptedO30Transport(O30DeviceScript())
    )
    with closing(hand.open()):
        contains = NumericRange.contains
        calls = []

        def counted(self, value):
            calls.append(value)
            return contains(self, value)

        monkeypatch.setattr(NumericRange, "contains", counted)
        sample = hand.get_angles(1)
        assert len(calls) == len(sample.raw) == 20


def test_formats_validate_once_and_follow_changed_joint_mappings(monkeypatch):
    hand, _state, _transport = make_hand()
    with closing(hand.open()):
        validate = Mock(wraps=device.validate_formats)
        monkeypatch.setattr(device, "validate_formats", validate)
        monkeypatch.setattr(
            _projections, "validate_formats", Mock(side_effect=AssertionError)
        )
        assert hand.get_angles(1, formats=("percent",)).percent is not None
        assert validate.call_count == 1

    caps = get_declared_capabilities("L6", side="left")
    current = caps
    source = AngleSample(
        raw=(1,) * 6,
        meta=SampleMeta(
            sequence=1,
            collected_at_ns=1,
            connection_generation=1,
            origin=DataOrigin.DEVICE_RESPONSE,
        ),
    )

    def read(*_args):
        nonlocal current
        current = with_joints(
            caps,
            tuple(replace(joint, percent_mapping=None) for joint in caps.joints),
        )
        return source

    hand = HandDevice(model="L6", side="left", transport=object())
    hand._runtime = SimpleNamespace(read=read, _get_profile=lambda: current)
    with pytest.raises(UnsupportedOperationError, match="mapping unavailable"):
        hand.get_angles(1, formats=("percent",))

    current = caps

    def changed_mapping(*_args):
        nonlocal current
        current = with_joints(
            caps,
            tuple(
                replace(
                    joint,
                    percent_mapping=replace(
                        joint.percent_mapping,
                        raw_at_zero=joint.percent_mapping.raw_at_hundred,
                        raw_at_hundred=joint.percent_mapping.raw_at_zero,
                    ),
                )
                for joint in caps.joints
            ),
        )
        return source

    hand._runtime.read = changed_mapping
    with pytest.raises(DeviceNotReadyError, match="mappings changed"):
        hand.get_angles(1, formats=("percent",))
    current = caps
    assert hand.get_angles(1).raw is source.raw


def test_derived_overflow_remains_rejected_and_snapshot_identity_view_is_reused():
    caps = get_declared_capabilities("L6", side="left")
    source = AngleSample(
        raw=(1e308,) * 6,
        meta=SampleMeta(
            sequence=1,
            collected_at_ns=1,
            connection_generation=1,
            origin=DataOrigin.DEVICE_RESPONSE,
        ),
    )
    with pytest.raises(ValidationError, match="finite"):
        _projections.project_angles(source, caps, ("percent",))
    hand, _state, _transport = make_hand()
    with closing(hand.open()):
        first = hand.get_snapshot()
        info = first.device_info
        assert info is not None and first.device_info is info
        hand.get_angles(1)
        assert first.device_info is info
        assert hand.get_snapshot().device_info.to_dict() == info.to_dict()
