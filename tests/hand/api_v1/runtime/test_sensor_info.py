"""Static information and live samples share discovery, never sampling state."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from threading import Barrier

import pytest

from linkerbot_hand import HandDevice, HandSide, SensorInfo, TimeoutError
from linkerbot_hand.api.sensor_info import sensor_info_from_profile, sensor_layout
from linkerbot_hand.capabilities.registry import get_declared_capabilities

from .classic_can_fake import ScriptedClassicCANTransport, make_script
from .test_o30_yuanchu_force import YuanChuScript, make_hand


@pytest.mark.parametrize("classic", [False, True])
@pytest.mark.parametrize("info_first", [False, True])
def test_hop_info_never_reads_data_and_force_reuses_the_same_discovery(
    classic, info_first
):
    script = YuanChuScript()
    with closing(make_hand(script, classic).open()) as hand:
        if not info_first:
            hand.get_force(timeout=3)
        before = len(script.sent_messages)
        info = hand.get_sensor_info(timeout=3)
        frames = script.sent_messages[before:]
        assert all(frame.data[0] == 0x31 for frame in frames)
        assert bool(frames) == info_first
        assert list(info) == ["thumb", "index", "middle", "ring", "pinky"]
        assert asdict(info["thumb"]) == {
            "sensor_type": "TSSP_YC",
            "layout": tuple(
                tuple(map(int, row))
                for row in ("0010100", "0101010", "0010100", "1110111", "1110111")
            ),
            "fields": ("xyz", "xs", "ys", "zs", "t"),
            "units": ("0.01N", "0.01N", "0.01N", "0.01N", "degC"),
        }
        cached = hand.get_snapshot().force
        assert (cached is None) == info_first
        before = len(script.sent_messages)
        assert hand.get_sensor_info(timeout=3) == info
        assert len(script.sent_messages) == before
        force = hand.get_force(timeout=3)
        for name in info["thumb"].fields:
            field = force.field(name)
            assert (
                field.units[0] == info["thumb"].units[info["thumb"].fields.index(name)]
            )
        assert len(force.xyz.raw[0]) == 19
        assert all(
            frame.data[0] != 0x31 or frame.data[1] == 0x6E
            for frame in script.sent_messages[before:]
        )
        hand.get_device_info(timeout=3)
        before = len(script.sent_messages)
        assert hand.get_sensor_info(timeout=3) == info
        assert len(script.sent_messages) == before


@pytest.mark.parametrize("model", ["L6", "O6", "L20Lite", "L30", "O20"])
def test_fixed_classic_info_uses_documented_shape_without_inventing_sensor_type(model):
    profile = get_declared_capabilities(model, side=None if model == "L30" else "left")
    info = sensor_info_from_profile(profile)
    for sensor in info.values():
        assert sensor.sensor_type is None
        assert all(value == 1 for row in sensor.layout for value in row)
        assert sensor.fields == (
            ("fn", "fns", "fts", "fds", "px") if model == "L20Lite" else ("fn",)
        )


@pytest.mark.parametrize("info_first", [False, True])
def test_l20_info_only_reads_b0_once_and_identity_refresh_keeps_cache(info_first):
    script = make_script("L20", HandSide.LEFT)
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        if not info_first:
            hand.get_force(timeout=1)
        before = len(script.sent_payloads)
        info = hand.get_sensor_info()
        assert script.sent_payloads[before:] == ([b"\xb0"] if info_first else [])
        assert info["thumb"] == SensorInfo(
            "HWK", ((1,) * 6,) * 12, ("fn", "fns"), units=("count", "count")
        )
        hand.get_force(timeout=1)
        hand.get_device_info(timeout=1)
        assert hand.get_sensor_info() == info
        assert script.read_counts[0xB0] == 1
        hand.recover(timeout=2)
        hand.get_sensor_info()
        assert script.read_counts[0xB0] == 2


def test_failed_discovery_can_retry_without_leaving_partial_information():
    script = make_script("L20", HandSide.LEFT)
    script.unsupported_queries.add(0xB0)
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        with pytest.raises(TimeoutError):
            hand.get_sensor_info()
        assert not hand._get_profile().tactile_sensors
        script.unsupported_queries.clear()
        assert hand.get_sensor_info()["thumb"].sensor_type == "HWK"


@pytest.mark.parametrize(
    "sensor_type,type_name", [(0, "NO_SENSOR"), (5, "TSSP_JZG"), (7, "TSSP_HWK")]
)
def test_l20_unverified_data_framing_does_not_prevent_reading_type(
    sensor_type, type_name
):
    script = make_script("L20", HandSide.LEFT)
    script.sensor_type = sensor_type
    with closing(
        HandDevice(
            model="L20", side="left", transport=ScriptedClassicCANTransport(script)
        ).open()
    ) as hand:
        assert hand.get_sensor_info()["thumb"] == SensorInfo(type_name, None, ())
        assert script.read_counts[0xB0] == 1
        assert not any(
            payload[0] in range(0xB1, 0xB7) for payload in script.sent_payloads
        )


def test_concurrent_force_and_info_discover_only_once():
    script = YuanChuScript()
    barrier = Barrier(3)
    with closing(make_hand(script).open()) as hand, ThreadPoolExecutor(3) as pool:

        def read(force):
            barrier.wait()
            return (
                hand.get_force(timeout=3) if force else hand.get_sensor_info(timeout=3)
            )

        results = list(pool.map(read, (True, False, False)))
        assert results[0].xyz is not None
        assert results[1] == results[2]
        metadata_prefix_reads = [
            m for m in script.sent_messages if bytes(m.data) == b"\x31\x00\x2c"
        ]
        assert len(metadata_prefix_reads) == 5


def test_unknown_19_point_sensor_does_not_borrow_yuanchu_layout():
    with closing(make_hand(YuanChuScript()).open()) as hand:
        hand.get_sensor_info()
        native = hand._get_profile().tactile_sensors[0]
        assert sensor_layout(replace(native, sensor_type="OTHER")) is None


def test_regular_layout_can_include_an_independent_sensor_wide_scalar():
    from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport

    class MatrixWithProximity(O30DeviceScript):
        def _sensor_finger(self, selected_sensor):
            return replace(
                super()._sensor_finger(selected_sensor),
                descriptor_text="Fn_U8_72;Px_U8_1",
                data=bytes(73),
            )

    script = MatrixWithProximity(sensor_variant="TSSP_HWK")
    with closing(
        HandDevice(
            model="O30", side="right", transport=ScriptedO30Transport(script)
        ).open()
    ) as hand:
        info = hand.get_sensor_info()["thumb"]
        assert info.layout == ((1,) * 6,) * 12
        assert info.fields == ("fn", "px")
        assert not any(
            frame.data[0] in (0x32, 0x33, 0x34) for frame in script.sent_messages
        )


@pytest.mark.parametrize("model,known", [("O6", True), ("L6", False)])
def test_hop_hwk_full_pad_uses_verified_model_geometry(model, known):
    from .hop_six_fake import HOPSixScript
    from .o30_canfd_fake import ScriptedO30Transport

    class FullPad(HOPSixScript):
        def _sensor_finger(self, selected_sensor):
            return replace(
                super()._sensor_finger(selected_sensor), rectangle_fill=False
            )

    with closing(
        HandDevice(
            model=model,
            side="right",
            protocol="hop",
            transport=ScriptedO30Transport(
                FullPad(model=model, sensor_variant="TSSP_HWK")
            ),
        ).open()
    ) as hand:
        info = hand.get_sensor_info()["thumb"]
        assert info.layout == (((1,) * 6,) * 12 if known else None)
        sensor = hand._get_profile().tactile_sensors[0]
        assert sensor_layout(replace(sensor, requested_rows=11), model=model) is None


@pytest.mark.parametrize(
    "descriptor,known",
    [
        ("xyz_I16_19;Px_U8_1", True),
        ("Fn_U8_19;Px_U8_1", True),
        ("xyz_I16_19;Fn_U8_18;Px_U8_1", False),
    ],
)
def test_yuanchu_geometry_distinguishes_scalar_proximity_from_conflicting_arrays(
    descriptor, known
):
    from linkerbot_hand.protocols.hop.sensors import parse_tactile_descriptor

    with closing(make_hand(YuanChuScript()).open()) as hand:
        hand.get_sensor_info()
        fields = parse_tactile_descriptor(descriptor)
        sensor = replace(
            hand._get_profile().tactile_sensors[0],
            descriptor_text=descriptor,
            field_descriptors=fields,
            total_data_length=sum(field.byte_length for field in fields),
        )
        layout = sensor_layout(sensor)
        assert bool(layout) is known
        if known:
            assert len(layout) == 5 and len(layout[0]) == 7
            assert sum(map(sum, layout)) == 19
