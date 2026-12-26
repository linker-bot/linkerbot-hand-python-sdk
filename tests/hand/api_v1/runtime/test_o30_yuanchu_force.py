"""YuanChu fields share the HOP force API without changing legacy semantics."""

import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from time import monotonic, sleep

import pytest

from linkerbot_hand import (
    CommandStage,
    DeviceConfig,
    HandDevice,
    HandSide,
    PollingPlan,
    TelemetrySemantic,
    TransportKind,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.api.errors import ProtocolError
from linkerbot_hand.capabilities.polling import resolve_poll_rates
from linkerbot_hand.protocols.hop.sensors import parse_tactile_descriptor
from tests.hand.api_v1.sample_contract import native_sample

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport, SensorFinger
from .o30_classic_fake import ClassicO30Transport

DESCRIPTOR = "xyz_I32_19;xS_I32_1;yS_I32_1;zS_I32_1;T_I8_1"
SELECTORS = ("xyz", "xs", "ys", "zs", "t")


class YuanChuScript(O30DeviceScript):
    def _sensor_finger(self, selected_sensor):
        return SensorFinger(
            sensor_type="TSSP_YC",
            data_unit="0.01N",
            data_range=255,
            maximum_rows=5,
            maximum_columns=7,
            descriptor_text=DESCRIPTOR,
            # Negative axes, I32 endpoints and signed temperature verify both
            # offsets and signedness. Valid points need not fill the rectangle.
            data=struct.pack(
                "<60ib",
                *range(-28, 29),
                -(2**31),
                2**31 - 1,
                -100 * selected_sensor,
                -selected_sensor,
            ),
        )


def test_projection_preserves_duplicate_descriptor_fields_in_source_order(
    native_o30_hand,
):
    class RepeatedFieldsScript(YuanChuScript):
        def _sensor_finger(self, selected_sensor):
            return replace(
                super()._sensor_finger(selected_sensor),
                descriptor_text="Fn_U8_1;Fn_U8_2;Rsv_U8_1;FnS_U16_1",
                data=struct.pack("<4BH", selected_sensor, 2, 3, 99, 4097),
            )

    with closing(native_o30_hand(RepeatedFieldsScript()).open()) as hand:
        sample = hand.get_force("fn", "fns", timeout=3)
        assert sample.fn.raw == tuple((i, 2, 3) for i in range(1, 6))
        assert sample.fns.raw == ((4097,),) * 5
        assert tuple(field.name for field in sample.fields) == ("fn", "fns")
        assert all(
            tuple(field.semantic for field in info.field_descriptors)
            == ("Fn", "Fn", "Rsv", "FnS")
            for info in native_sample(sample).sensor_metadata
        )


def make_hand(script, classic=False, side=HandSide.RIGHT):
    return HandDevice(
        model="O30",
        side=side,
        transport=ClassicO30Transport(script)
        if classic
        else ScriptedO30Transport(script),
        config=DeviceConfig(
            hop_transport=TransportKind.CAN if classic else TransportKind.CAN_FD
        ),
    )


@pytest.mark.parametrize("classic", [False, True])
@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_yuanchu_fields_repeated_reads_and_control(native_o30_hand, classic, side):
    request_id = 2 if side is HandSide.LEFT else 1
    script = YuanChuScript(
        reported_side=side, request_id=request_id, response_id=request_id | 0x400
    )
    hand = native_o30_hand(script, classic, side)
    with closing(hand.open()):
        sample = hand.get_force(*SELECTORS, timeout=3)
        assert tuple(f.name for f in sample.fields) == SELECTORS
        assert sample.requested_fields == SELECTORS
        assert sample.fn is sample.fns is None
        for index, info in enumerate(native_sample(sample).sensor_metadata, 1):
            assert info.sensor_type == "TSSP_YC"
            assert info.total_data_length == 241
            assert tuple(f.byte_offset for f in info.field_descriptors) == (
                0,
                228,
                232,
                236,
                240,
            )
            assert sample.xyz.raw[index - 1] == tuple(
                tuple(range(start, start + 3)) for start in range(-28, 29, 3)
            )
            assert sample.xs.raw[index - 1] == (-(2**31),)
            assert sample.ys.raw[index - 1] == (2**31 - 1,)
            assert sample.zs.raw[index - 1] == (-100 * index,)
            assert sample.t.raw[index - 1] == (-index,)
        assert sample.xyz.valid_values is None
        assert (
            native_sample(sample.xyz).units
            == native_sample(sample.xs).units
            == ("0.01N",) * 5
        )
        assert native_sample(sample.t).units == ("degC",) * 5
        assert native_sample(sample.xyz).encodings == ("I32",) * 5
        assert native_sample(sample.t).encodings == ("I8",) * 5
        assert all(
            native_sample(sample).status(name) == "available" for name in SELECTORS
        )
        assert (
            tuple(
                field.name
                for field in hand._get_profile().force_fields
                if field.supported
            )
            == SELECTORS
        )
        second = hand.get_force("t", timeout=3)
        assert second.meta.sequence > sample.meta.sequence
        assert second.xyz is None  # public result contains only selected temperature
        assert hand.get_snapshot().force.xyz.raw == sample.xyz.raw
        automatic = hand.get_force(timeout=3)
        assert automatic.requested_fields == SELECTORS
        assert automatic.xyz.raw == sample.xyz.raw
        for fields in [("fn",), ("fns",)]:
            with pytest.raises(UnsupportedOperationError):
                hand.get_force(*fields, timeout=1)
        with pytest.raises(UnsupportedOperationError, match="FnS"):
            hand.get_normal_force_resultant(timeout=3)
        hand.start_polling(PollingPlan(angles_hz=20, force_xyz_hz=10, force_t_hz=5))
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                tactile = pool.submit(hand.get_force, "xyz", timeout=3)
                angles = pool.submit(hand.get_angles, timeout=3)
                assert tactile.result().xyz.raw == sample.xyz.raw
                assert angles.result() is not None
            assert (
                hand.set_angles((30,) * 20).wait(timeout=3) is CommandStage.ACKNOWLEDGED
            )
            deadline = monotonic() + 2
            while (
                hand.get_snapshot().force.meta.sequence <= second.meta.sequence
                and monotonic() < deadline
            ):
                sleep(0.01)
            assert hand.get_snapshot().force.meta.sequence > second.meta.sequence
        finally:
            hand.stop_polling()
        hand.close()
        hand.open()
        assert hand.get_force("xyz", timeout=3).xyz.raw == sample.xyz.raw


@pytest.mark.parametrize("variant", ["TASHAN_GATHER", "TSSP_JZG"])
@pytest.mark.parametrize("classic", [False, True])
def test_legacy_force_fields_and_defaults_are_unchanged(
    native_o30_hand, variant, classic
):
    script = O30DeviceScript(sensor_variant=variant)
    with closing(native_o30_hand(script, classic).open()) as hand:
        sample = hand.get_force(timeout=3)
        expected = (
            ("fn", "ft", "fd", "px") if variant == "TASHAN_GATHER" else ("fn", "fns")
        )
        assert sample.requested_fields == expected
        assert tuple(field.name for field in sample.fields) == expected
        assert native_sample(sample.fn).units == (
            ("N",) * 5 if variant == "TASHAN_GATHER" else ("g",) * 5
        )
        assert sample.fn.raw[1] == (
            (6.18657112121582,) if variant == "TASHAN_GATHER" else tuple(range(20, 90))
        )
        with pytest.raises(UnsupportedOperationError):
            hand.get_force("xyz", timeout=1)
        assert hand.get_force(timeout=3).fn.raw == sample.fn.raw


def test_mixed_sensors_preserve_absence_and_per_sensor_units(native_o30_hand):
    class Mixed(YuanChuScript):
        def _sensor_finger(self, selected_sensor):
            if selected_sensor == 2:
                return O30DeviceScript(sensor_variant="TSSP_JZG")._sensor_finger(2)
            if selected_sensor == 3:
                return O30DeviceScript()._sensor_finger(3)
            return super()._sensor_finger(selected_sensor)

    with closing(native_o30_hand(Mixed()).open()) as hand:
        sample = hand.get_force("xyz", "fn", "t", timeout=3)
        assert sample.xyz.raw[1:3] == (None, None)
        assert sample.xyz.valid_values is None
        assert native_sample(sample.t).units == ("degC", None, None, "degC", "degC")
        assert sample.fn.raw[0] is None
        assert native_sample(sample.fn).units[1] == "g"


def test_length_error_does_not_publish_partial_sample(native_o30_hand):
    class BadLength(YuanChuScript):
        def _sensor_finger(self, selected_sensor):
            finger = super()._sensor_finger(selected_sensor)
            return replace(finger, data=finger.data[:-1])

    with closing(native_o30_hand(BadLength()).open()) as hand:
        with pytest.raises(ProtocolError, match="device reports"):
            hand.get_force("xyz", timeout=1)
        assert hand.get_snapshot().force is None
        assert hand.get_angles(timeout=1) is not None


def test_no_sensor_is_still_unsupported(native_o30_hand):
    with (
        closing(native_o30_hand(O30DeviceScript()).open()) as hand,
        pytest.raises(UnsupportedFirmwareError),
    ):
        hand.get_force("xyz", timeout=1)


def test_rates_share_one_physical_query_including_automatic_force_rate(native_o30_hand):
    with closing(native_o30_hand(YuanChuScript()).open()) as hand:
        hand.get_force("xyz", timeout=1)
        caps = hand._get_profile()
        plan = PollingPlan(force_xyz_hz=10, force_xs_hz=20, force_t_hz=5)
        assert resolve_poll_rates(plan, caps) == {TelemetrySemantic.FORCE: 20}
        assert resolve_poll_rates(PollingPlan(force_hz=10), caps) == {
            TelemetrySemantic.FORCE: 10
        }


@pytest.mark.parametrize("name", SELECTORS)
def test_new_fields_are_not_enabled_on_non_descriptor_models(name):
    hand = HandDevice(model="L30", transport=object())
    with pytest.raises(UnsupportedOperationError):
        hand.get_force(name)


def test_descriptor_validation_remains_strict():
    with pytest.raises(ProtocolError, match="unsupported"):
        parse_tactile_descriptor("unknown_I32_1")
    with pytest.raises(ProtocolError, match="device reports"):
        parse_tactile_descriptor(DESCRIPTOR, total_data_length=240)
    with pytest.raises(ValidationError):
        make_hand(YuanChuScript()).get_force("xS")  # public selectors stay lowercase


def test_captured_left_hand_press_decodes_through_public_api(native_o30_hand):
    # Actual index-finger stream captured on 2026-11-17, not a live-test dependency.
    captured = bytes.fromhex(
        "0000000000000000000000000000000000000000f8ffffff00000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000340000000000000000000000"
        "26"
    )

    class Captured(YuanChuScript):
        def _sensor_finger(self, selected_sensor):
            return replace(super()._sensor_finger(selected_sensor), data=captured)

    with closing(native_o30_hand(Captured()).open()) as hand:
        sample = hand.get_force(*SELECTORS, timeout=1)
        assert sample.xyz.raw[0][1] == (0, 0, -8)
        assert sample.xs.raw[0] == (52,)
        assert sample.ys.raw[0] == sample.zs.raw[0] == (0,)
        assert sample.t.raw[0] == (38,)


@pytest.mark.parametrize("classic", [False, True])
def test_independent_xyz_axes_keep_native_fields_and_share_the_query(
    native_o30_hand, classic
):
    class SeparateAxes(YuanChuScript):
        def _sensor_finger(self, selected_sensor):
            return replace(
                super()._sensor_finger(selected_sensor),
                descriptor_text="x_I16_19;y_I16_19;z_I16_19",
                data=struct.pack("<57h", *range(-28, 29)),
            )

    with closing(native_o30_hand(SeparateAxes(), classic).open()) as hand:
        info = hand.get_sensor_info()["thumb"]
        assert info.fields == ("x", "y", "z")
        assert info.units == ("0.01N",) * 3
        assert sum(map(sum, info.layout)) == 19
        sample = hand.get_force(timeout=3)
        assert tuple(field.name for field in sample.fields) == ("x", "y", "z")
        assert sample.xyz is None and sample.fn is None
        for name, start in zip(("x", "y", "z"), (-28, -9, 10), strict=True):
            field = getattr(sample, name)
            assert field.raw == (tuple(range(start, start + 19)),) * 5
            assert field.units == ("0.01N",) * 5
        selected = hand.get_force("y", timeout=3)
        assert selected.y.raw == sample.y.raw and selected.x is None
        caps = hand._get_profile()
        assert resolve_poll_rates(PollingPlan(force_hz=30), caps) == {
            TelemetrySemantic.FORCE: 30
        }
        assert resolve_poll_rates(
            PollingPlan(force_x_hz=10, force_y_hz=20, force_z_hz=30), caps
        ) == {TelemetrySemantic.FORCE: 30}
