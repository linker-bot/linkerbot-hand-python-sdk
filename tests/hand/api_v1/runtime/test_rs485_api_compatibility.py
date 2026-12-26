from linkerbot_hand.capabilities.registry import get_declared_capabilities

"""RS485 uses the existing facade, samples and command lifecycle on all models."""

from contextlib import ExitStack, closing

import pytest

from linkerbot_hand import (
    AngleSample,
    CommandHandle,
    CommandStage,
    DataOrigin,
    FaultSample,
    ForceSample,
    MeasuredSpeedSample,
    PollingPlan,
    TemperatureSample,
    UnsupportedOperationError,
)
from tests.hand.api_v1.sample_contract import native_sample

from .test_l6_modbus import make_hand as l6_hand
from .test_l20_modbus import make_hand as l20_hand
from .test_o6_modbus import make_hand as o6_hand


@pytest.mark.parametrize(
    "factory", (l6_hand, l20_hand, o6_hand), ids=("L6", "L20", "O6")
)
def test_same_facade_calls_keep_joint_order_sample_types_and_command_handles(factory):
    hand, slave, transport = factory()
    declared = hand._get_profile()
    can = get_declared_capabilities(declared.model, side=declared.side)
    assert declared.joint_names == can.joint_names
    with closing(hand.open()):
        before = hand.get_snapshot().angles
        values = tuple(100 + i for i in range(len(declared.joints)))
        for submit in (hand.set_angles, hand.set_speeds):
            handle = submit(values)
            assert isinstance(handle, CommandHandle)
            assert handle.wait(timeout=1) is CommandStage.ACKNOWLEDGED
        # A write ACK is not a measured state sample.
        assert hand.get_snapshot().angles.meta.sequence == before.meta.sequence
        for read, sample_type in (
            (hand.get_angles, AngleSample),
            (hand.get_speeds, MeasuredSpeedSample),
            (hand.get_temperatures, TemperatureSample),
            (hand.get_faults, FaultSample),
        ):
            sample = read(timeout=1)
            assert isinstance(sample, sample_type)
            assert len(native_sample(sample).raw) == len(declared.joints)
            assert (
                sample.meta.sequence > 0
                and native_sample(sample).meta.origin is DataOrigin.DEVICE_RESPONSE
            )
        assert hand.get_angles(timeout=1).raw == before.raw
        force = hand.get_force(timeout=2)
        assert isinstance(force, ForceSample) and force.meta.sequence > 0
        assert len(force.fn.raw) == 5
        assert native_sample(force.fn).sensor_names == (
            "thumb",
            "index",
            "middle",
            "ring",
            "pinky",
        )
        if factory is l20_hand:
            resultant = hand.get_normal_force_resultant(timeout=1)
            assert resultant.raw == tuple(values[0] for values in force.fns.raw)
            assert resultant.sensor_names == (
                "thumb",
                "index",
                "middle",
                "ring",
                "pinky",
            )
            assert resultant.units == force.fns.units
        else:
            assert force.fns is None
            with pytest.raises(UnsupportedOperationError):
                hand.get_normal_force_resultant(timeout=1)
    assert slave.closed and not transport.get_health().connected


def test_three_ports_keep_device_lifecycles_and_polling_isolated():
    devices = [factory() for factory in (l6_hand, l20_hand, o6_hand)]
    with ExitStack() as stack:
        for hand, _, _ in devices:
            stack.enter_context(closing(hand.open()))
            hand.start_polling(PollingPlan(angles_hz=10))
        for hand, _, _ in devices:
            sample = hand.get_angles(timeout=2)
            assert sample.meta.sequence > 0
            assert len(sample.raw) == len(hand._get_profile().joints)
        devices[0][0].close()
        for hand, _, _ in devices[1:]:
            hand.stop_polling()
            assert hand.get_angles(timeout=2).meta.sequence > 0
            generation = hand.get_health().connection_generation
            hand.recover(timeout=2)
            assert hand.get_health().connection_generation == generation + 1
            assert hand.get_angles(timeout=2).meta.sequence > 0
    assert all(
        slave.closed and not transport.get_health().connected
        for _, slave, transport in devices
    )
