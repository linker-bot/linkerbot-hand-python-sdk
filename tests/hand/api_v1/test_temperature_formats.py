"""Temperature conversions are explicit, unit-aware and never enter the cache."""

from contextlib import closing
from dataclasses import replace

import pytest

from linkerbot_hand import HandDevice, UnsupportedOperationError, ValidationError
from linkerbot_hand.api import _readings as native
from linkerbot_hand.api._projections import project_sample
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import TelemetrySemantic

from .runtime.factories import make_hand
from .test_minimal_samples import meta


def temperature_source(raw):
    return native._RawVectorSample(
        raw=raw, meta=meta(), sample_name="TemperatureSample"
    )


@pytest.mark.parametrize("model", ["L6", "O6", "L20Lite", "L20", "L30", "A30"])
def test_known_celsius_units_are_present_in_default_samples(model):
    caps = get_declared_capabilities(model, side=None if model == "L30" else "left")
    source = temperature_source((25,) * len(caps.joints))
    sample = project_sample(source, caps)
    assert sample.unit == "degree_celsius"
    assert sample.raw is source.raw
    assert sample.fahrenheit is None
    assert set(sample.to_dict()) == {"raw", "meta", "unit"}


def test_fahrenheit_uses_one_reply_and_preserves_default_raw_cache():
    hand, state, _ = make_hand()
    values = (0, 10, 25, 37, 100, 255)
    state.readings[TelemetrySemantic.TEMPERATURES] = values
    with closing(hand.open()):
        before = len(state.query_log)
        sample = hand.get_temperatures(timeout=1, formats=("fahrenheit", "fahrenheit"))
        assert len(state.query_log) == before + 1
        assert sample.unit == "degree_celsius"
        assert sample.raw == values
        assert sample.fahrenheit == pytest.approx((32, 50, 77, 98.6, 212, 491))
        assert set(sample.to_dict()) == {"raw", "meta", "unit", "fahrenheit"}
        cached = hand.get_snapshot().temperatures
        assert cached.unit == "degree_celsius"
        assert cached.raw is sample.raw and cached.meta == sample.meta
        assert cached.fahrenheit is None
        assert hand.get_snapshot().temperatures is cached
        default = hand.get_temperatures(timeout=1)
        assert default.fahrenheit is None and default.unit == "degree_celsius"


@pytest.mark.parametrize(
    "formats", [("percent",), ("rad",), ("celsius",), "fahrenheit", None, ([],)]
)
def test_invalid_temperature_formats_fail_before_io(formats):
    hand, _, transport = make_hand()
    with pytest.raises(ValidationError):
        hand.get_temperatures(timeout=1, formats=formats)
    assert transport.dispatchers == []


@pytest.mark.parametrize(
    "model,protocol", [("O20", None), ("O30", None), ("O6", "hop"), ("L6", "hop")]
)
def test_unknown_units_remain_unknown_and_reject_fahrenheit_before_io(model, protocol):
    caps = get_declared_capabilities(model, side="left", protocol=protocol)
    channel = caps.telemetry_channel(TelemetrySemantic.TEMPERATURES)
    source = temperature_source((25,) * len(caps.joints))
    sample = project_sample(source, caps)
    assert sample.unit == channel.raw_unit
    assert sample.unit != "degree_celsius"
    assert sample.fahrenheit is None
    hand = HandDevice(model=model, side="left", protocol=protocol, transport=object())
    with pytest.raises(UnsupportedOperationError, match="known Celsius"):
        hand.get_temperatures(timeout=1, formats=("fahrenheit",))


def test_conversion_handles_negative_and_fractional_values_and_overflow():
    caps = get_declared_capabilities("L6", side="left")
    source = temperature_source((-40, -0.5))
    sample = project_sample(source, caps, formats=("fahrenheit",))
    assert sample.fahrenheit == pytest.approx((-40, 31.1))
    with pytest.raises(ValidationError, match="finite"):
        project_sample(replace(source, raw=(1.7e308,)), caps, formats=("fahrenheit",))


@pytest.mark.parametrize(
    "changes",
    [
        {"unit": 1},
        {"unit": ""},
        {"unit": "count"},
        {"fahrenheit": (True,)},
        {"fahrenheit": (float("nan"),)},
        {"fahrenheit": ()},
    ],
)
def test_public_temperature_constructor_validates_units_and_derived_values(changes):
    caps = get_declared_capabilities("L6", side="left")
    source = temperature_source((25,))
    sample = project_sample(source, caps, formats=("fahrenheit",))
    with pytest.raises(ValidationError):
        replace(sample, **changes)
