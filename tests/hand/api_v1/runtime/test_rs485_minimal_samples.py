"""RS485 uses the same minimal public data contract as CAN/HOP."""

import runpy
import sys
from contextlib import closing
from dataclasses import asdict
from itertools import count
from pathlib import Path

import pytest

from linkerbot_hand import UnsupportedOperationError
from linkerbot_hand.conversion import raw_angles_to_percent
from linkerbot_hand.runtime._clock import SystemClock
from tests.hand.api_v1.sample_contract import native_sample

from .test_l6_modbus import make_hand as l6_hand
from .test_l20_modbus import make_hand as l20_hand
from .test_o6_modbus import make_hand as o6_hand

FACTORIES = (l20_hand, l6_hand, o6_hand)


def requests(slave):
    return slave.writes if hasattr(slave, "writes") else slave.requests


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_raw_default_and_explicit_percent_share_one_reply(factory, monkeypatch):
    hand, slave, _ = factory()
    assert hand.get_snapshot().to_dict() == {}
    assert hand.get_snapshot().angles is None
    with closing(hand.open()):
        ns = 1_796_000_000_123_456_789
        monkeypatch.setattr(SystemClock, "time_ns", staticmethod(lambda: ns))
        sample = hand.get_angles(timeout=1)
        assert set(sample.to_dict()) == {"raw", "meta", "unit"}
        assert sample.unit == "count"
        assert sample.percent is sample.rad is None
        assert asdict(sample.meta) == {
            "sequence": sample.meta.sequence,
            "collected_at": {"sec": ns // 10**9, "nanosec": ns % 10**9},
        }
        before = len(requests(slave))
        converted = hand.get_angles(timeout=1, formats=("percent",))
        assert requests(slave)[before:] == [
            (hand._config.modbus_slave_id, 4, 0, 30 if factory is l20_hand else 6)
        ]
        assert converted.percent == raw_angles_to_percent(
            converted.raw, hand._get_profile()
        )
        cached = hand.get_snapshot().angles
        assert cached.raw is converted.raw and cached.meta == converted.meta
        assert cached.percent is None
        assert "joints" not in hand.get_snapshot().to_dict()
        before = len(requests(slave))
        with pytest.raises(UnsupportedOperationError, match="rad mapping unavailable"):
            hand.get_angles(timeout=1, formats=("rad",))
        assert len(requests(slave)) == before
        assert any(
            channel.channel == "angles" and channel.data_age.valid
            for channel in hand.get_health().channels
        )
    assert hand.get_snapshot().to_dict() == {}
    assert cached.raw == converted.raw  # retained values stay immutable after close


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_identity_serializes_readable_values_and_keeps_native_evidence(factory):
    hand, _, _ = factory()
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        payload = info.to_dict()
        assert (
            not {
                "raw_identity",
                "serial_number_parts",
                "degrees_of_freedom",
                "identification_method",
            }
            & payload.keys()
        )
        assert info.raw_identity == native_sample(info).raw_identity
        if factory is l20_hand:
            assert (
                not {"pcb_version", "firmware_version", "mechanical_version"}
                & payload.keys()
            )
            assert native_sample(info).firmware_version.raw
        else:
            assert payload["firmware_version"] == {"text": info.firmware_version.text}
            assert info.firmware_version.raw == native_sample(info).firmware_version.raw
            assert info.serial_number_parts == native_sample(info).serial_number_parts
            assert info.degrees_of_freedom == 6
            assert info.identification_method.endswith(
                ":159" if factory is l6_hand else ":35"
            )


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_faults_expose_only_reliable_decoded_identifiers(factory):
    hand, slave, _ = factory()
    endpoint = hand._config.modbus_slave_id
    if factory is l20_hand:
        slave.inputs[endpoint][90:120] = [0x42] * 30
        expected = ("over_current", "soft_rotor_lock")
        raw = (0x42,) * 16
    else:
        slave.inputs[endpoint][24:30] = [0x8001, 0, 1, 2, 3, 4]
        expected = ("unknown_status",)
        raw = (0x8001, 0, 1, 2, 3, 4)
    with closing(hand.open()):
        sample = hand.get_faults(timeout=1)
        assert set(sample.to_dict()) == {"fault_statuses", "meta"}
        assert not hasattr(sample, "raw") and not hasattr(sample, "statuses")
        assert sample.fault_statuses == (expected,) * len(hand._get_profile().joints)
        assert native_sample(sample).raw == raw
        snapshot = hand.get_snapshot()
        assert snapshot.fault_statuses == sample
        assert snapshot.joints[0].fault_statuses == expected


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_selected_tactile_payload_omits_duplicate_matrices_and_valid_masks(factory):
    hand, _, _ = factory()
    with closing(hand.open()):
        sample = hand.get_force("fn", timeout=2)
        payload = sample.to_dict()
        assert set(payload) == {"fields"}
        assert len(payload["fields"]) == 1
        assert set(payload["fields"][0]) == {"name", "raw", "meta", "units"}
        assert payload["fields"][0]["units"] == ["count"] * 5
        assert sample.fn.valid_values is None
        for values, matrix in zip(sample.fn.raw, sample.tactile, strict=True):
            assert values == sum(matrix.raw, ())
            assert len(values) == matrix.rows * matrix.columns
            assert set(asdict(matrix)) == {"name", "rows", "columns", "raw"}
        assert sample.fn.units == native_sample(sample).fn.units
        before = hand.get_snapshot()
        hand.get_angles(timeout=1)
        assert hand.get_snapshot().force is before.force
        payload["fields"][0]["raw"][0][0] = -999
        assert sample.fn.raw[0][0] != -999


def test_l20_independent_scalar_queries_keep_distinct_collection_times(monkeypatch):
    hand, _, _ = l20_hand()
    with closing(hand.open()):
        timestamps = count(1_796_000_000_123_456_789)
        monkeypatch.setattr(
            SystemClock, "time_ns", staticmethod(lambda: next(timestamps))
        )
        sample = hand.get_force("fns", "fds", timeout=1)
        assert sample.fns.meta.sequence == sample.fds.meta.sequence == 1
        assert sample.fns.meta.collected_at != sample.fds.meta.collected_at
        assert set(sample.to_dict()["fields"][0]) == {"name", "raw", "meta", "units"}


@pytest.mark.parametrize(
    "factory,method",
    [
        (l20_hand, "get_configured_angles"),
        (l20_hand, "get_configured_torques"),
        (l20_hand, "get_temperature_limits"),
        (l6_hand, "get_stall_hold_torques"),
    ],
)
def test_rs485_specific_configured_channels_keep_the_minimal_shape(factory, method):
    hand, _, _ = factory()
    with closing(hand.open()):
        sample = getattr(hand, method)(timeout=1)
        assert set(sample.to_dict()) == {"raw", "meta", "unit"}
        assert sample.unit == "count"
        channel = next(c for c in hand.get_health().channels if c.channel == method[4:])
        assert channel.data_age.origin.value == "device_config_response"


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_read_only_examples_use_public_minimal_samples(factory, monkeypatch):
    hand, slave, transport = factory()
    caps = hand._get_profile()
    path = (
        Path(__file__).resolve().parents[4]
        / "examples"
        / f"{caps.model.lower()}_rs485.py"
    )
    entrypoint = runpy.run_path(str(path))["main"]
    monkeypatch.setitem(
        entrypoint.__globals__, "ModbusRTUTransport", lambda _: transport
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [str(path), "--port", "emulated", "--side", caps.side.value, "--force"],
    )
    entrypoint()
    selector = 198 if factory is l20_hand else 36 if factory is l6_hand else 18
    assert all(
        fc in (3, 4) or address == selector for _, fc, address, _ in requests(slave)
    )
    assert slave.closed and not transport.get_health().connected


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_sensor_info_caches_reported_geometry_without_force_io(factory):
    hand, slave, _ = factory()
    with closing(hand.open()):
        before = len(requests(slave))
        info = hand.get_sensor_info(timeout=1)
        assert len(requests(slave)) == before
        assert all(item.layout is None for item in info.values())
        assert all(
            item.units == ("count",) * len(item.fields) for item in info.values()
        )
        sample = hand.get_force("fn", timeout=2)
        before = len(requests(slave))
        info = hand.get_sensor_info(timeout=1)
        assert len(requests(slave)) == before
        for matrix in sample.tactile:
            assert info[matrix.name].sensor_type is None
            assert info[matrix.name].layout == ((1,) * matrix.columns,) * matrix.rows
            assert (
                info[matrix.name].units[info[matrix.name].fields.index("fn")] == "count"
            )
    with closing(hand.open()):
        assert all(item.layout is None for item in hand.get_sensor_info().values())


def test_l6_reports_structure_version_without_inventing_a_mechanical_version():
    hand, _, _ = l6_hand()
    with closing(hand.open()):
        info = hand.get_device_info(timeout=1)
        assert info.hand_version.text == "3"
        assert info.mechanical_version is None


@pytest.mark.parametrize("factory", FACTORIES, ids=("L20", "L6", "O6"))
def test_rs485_temperature_units_do_not_infer_celsius_or_issue_conversion_io(factory):
    hand, slave, _ = factory()
    with closing(hand.open()):
        sample = hand.get_temperatures(timeout=1)
        assert sample.unit == "count" and sample.fahrenheit is None
        cached = hand.get_snapshot().temperatures
        assert cached.unit == sample.unit and cached.raw == sample.raw
        before = len(requests(slave))
        with pytest.raises(UnsupportedOperationError, match="known Celsius"):
            hand.get_temperatures(timeout=1, formats=("fahrenheit",))
        assert len(requests(slave)) == before
        assert hand.get_snapshot().temperatures is cached
