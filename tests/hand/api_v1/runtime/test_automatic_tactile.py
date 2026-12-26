"""Default tactile reads discover fields instead of assuming normal force."""

from contextlib import closing
from time import monotonic

import pytest

from linkerbot_hand import (
    PollingPlan,
    TelemetrySemantic,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
)
from linkerbot_hand.capabilities.polling import resolve_poll_rates
from tests.hand.api_v1.sample_contract import (
    assert_force_matches_payloads,
    native_sample,
)

from .o30_canfd_fake import O30DeviceScript
from .test_o30_yuanchu_force import YuanChuScript, make_hand

CASES = [
    ("TASHAN_GATHER", ("fn", "ft", "fd", "px")),
    ("TSSP_JZG", ("fn", "fns")),
    ("TSSP_HWK", ("fn", "fns", "fts", "fds")),
    ("TSSP_YC", ("xyz", "xs", "ys", "zs", "t")),
]


def sensor_script(variant):
    if variant == "TSSP_YC":
        return YuanChuScript()
    return O30DeviceScript(sensor_variant=variant)


@pytest.mark.parametrize("variant,expected", CASES)
@pytest.mark.parametrize("classic", [False, True])
def test_default_read_discovers_all_fields_on_first_and_cached_queries(
    variant, expected, classic
):
    script = sensor_script(variant)
    with closing(make_hand(script, classic=classic).open()) as hand:
        for sequence in (1, 2):
            sample = hand.get_force(timeout=3)
            assert sample.meta.sequence == sequence
            assert sample.requested_fields == expected
            assert tuple(f.name for f in sample.fields) == expected
            assert_force_matches_payloads(
                sample, (script._sensor_finger(i).data for i in range(1, 6))
            )


@pytest.mark.parametrize("variant,expected", CASES)
@pytest.mark.parametrize("classic", [False, True])
def test_default_poll_survives_descriptor_discovery_and_restart(
    variant, expected, classic
):
    with closing(make_hand(sensor_script(variant), classic=classic).open()) as hand:
        plan = PollingPlan(force_hz=20)
        for _ in range(2):
            first = (
                0
                if hand.get_snapshot().force is None
                else hand.get_snapshot().force.fields[0].meta.sequence
            )
            hand.start_polling(plan)
            deadline = monotonic() + 3
            while (
                hand.get_snapshot().force is None
                or hand.get_snapshot().force.fields[0].meta.sequence < first + 2
            ):
                assert monotonic() < deadline
                hand.wait_for_snapshot(hand.get_snapshot(), timeout=0.01)
            sample = hand.get_snapshot().force
            assert tuple(f.name for f in sample.fields) == expected
            assert hand.get_health().polling_active
            metrics = {f.field: f for f in hand.get_health().force_fields}
            for name in expected:
                assert metrics[name].requested_hz == metrics[name].query_hz == 20
            assert all(
                f.requested_hz == 0 for n, f in metrics.items() if n not in expected
            )
            assert resolve_poll_rates(plan, hand._get_profile()) == {
                TelemetrySemantic.FORCE: 20
            }
            hand.stop_polling()


def test_default_mixed_fingers_keep_actual_fields_and_absence():
    class Mixed(YuanChuScript):
        def _sensor_finger(self, index):
            if index == 2:
                return O30DeviceScript(sensor_variant="TSSP_JZG")._sensor_finger(index)
            if index == 3:
                return O30DeviceScript()._sensor_finger(index)
            return super()._sensor_finger(index)

    with closing(make_hand(Mixed()).open()) as hand:
        for _ in range(2):
            sample = hand.get_force(timeout=2)
            assert sample.requested_fields == (
                "fn",
                "fns",
                "xyz",
                "xs",
                "ys",
                "zs",
                "t",
            )
            assert sample.fn.raw[0] is None
            assert sample.fn.raw[1] is not None
            assert sample.xyz.raw[1:3] == (None, None)
            assert native_sample(sample.t).units == ("degC", None, None, "degC", "degC")


def test_explicit_missing_fields_still_fail_and_shared_rates_use_maximum():
    with closing(make_hand(YuanChuScript()).open()) as hand:
        hand.get_force(timeout=2)
        with pytest.raises(UnsupportedOperationError):
            hand.get_force("fn", timeout=1)
        caps = hand._get_profile()
        assert resolve_poll_rates(PollingPlan(force_hz=10, force_xyz_hz=25), caps) == {
            TelemetrySemantic.FORCE: 25
        }
        with pytest.raises(UnsupportedOperationError):
            resolve_poll_rates(PollingPlan(force_hz=10, force_px_hz=5), caps)


def test_no_sensor_cannot_be_polled_after_discovery():
    with closing(make_hand(O30DeviceScript()).open()) as hand:
        with pytest.raises(UnsupportedFirmwareError):
            hand.get_force(timeout=2)
        with pytest.raises(UnsupportedFirmwareError):
            hand.start_polling(PollingPlan(force_hz=10))
