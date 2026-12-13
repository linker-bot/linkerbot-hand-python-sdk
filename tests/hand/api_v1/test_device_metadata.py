"""Ordinary clients use the hand directly, without a public capability tree."""

import pytest

import linkerbot_hand as sdk
from linkerbot_hand.conversion import percent_to_raw_angles, raw_angles_to_percent


@pytest.mark.parametrize("model", sdk.SUPPORTED_MODELS)
def test_joint_order_and_percent_conversion_need_no_public_profile_or_io(model):
    hand = sdk.HandDevice(
        model=model,
        transport=object(),
        **({} if model == "L30" else {"side": "left"}),
    )
    assert isinstance(hand.joint_names, tuple) and hand.joint_names
    assert len(set(hand.joint_names)) == len(hand.joint_names)
    for endpoint in (0, 100):
        raw = percent_to_raw_angles((endpoint,) * len(hand.joint_names), hand)
        assert raw_angles_to_percent(raw, hand) == pytest.approx(
            (endpoint,) * len(hand.joint_names)
        )
    assert not hasattr(hand, "get_capabilities")


def test_sdk_root_does_not_export_an_internal_profile_catalog():
    for name in (
        "get_declared_capabilities",
        "DeviceCapabilities",
        "CommandCapability",
        "TelemetryCapability",
        "IdentityCapability",
    ):
        assert not hasattr(sdk, name)
        assert name not in sdk.__all__
