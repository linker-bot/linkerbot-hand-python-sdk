"""Limit API contracts through generic scheduling, caching, and projections."""

from contextlib import closing
from dataclasses import FrozenInstanceError, fields, replace
from typing import get_type_hints

import pytest

import linkerbot_hand as sdk
import linkerbot_hand.api as hand_api
from linkerbot_hand import (
    AckSupport,
    CommandFamily,
    CommandStage,
    DataOrigin,
    DeviceConfig,
    HandDevice,
    HandSnapshot,
    PollingPlan,
    QueueFullError,
    ReadMode,
    SampleMeta,
    SampleTimestamp,
    UnsupportedOperationError,
    ValidationError,
    describe_fault,
)
from linkerbot_hand.api._readings import JointFaultStatus
from linkerbot_hand.api.readings import (
    TemperatureLimitSample,
    TemperatureSample,
    VoltageLimitSample,
    VoltageSample,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import CommandSemantic, TelemetrySemantic
from linkerbot_hand.protocols import SamplePayload
from linkerbot_hand.runtime.command_scheduler import CommandIngress

from .factories import make_hand
from .fakes import (
    FakeProtocolBackend,
    FakeProtocolState,
    ScriptedFakeTransport,
    wait_until,
)

LIMITS = (
    (
        CommandSemantic.VOLTAGE_LIMITS,
        TelemetrySemantic.VOLTAGE_LIMITS,
        CommandFamily.VOLTAGE_LIMIT,
        VoltageLimitSample,
        TelemetrySemantic.VOLTAGES,
        VoltageSample,
    ),
    (
        CommandSemantic.TEMPERATURE_LIMITS,
        TelemetrySemantic.TEMPERATURE_LIMITS,
        CommandFamily.TEMPERATURE_LIMIT,
        TemperatureLimitSample,
        TelemetrySemantic.TEMPERATURES,
        TemperatureSample,
    ),
)


def limit_capabilities(read_mode=None):
    """Extend only a fake's profile; installed model support remains unchanged."""
    caps = get_declared_capabilities("l6", side="left")
    command = caps.command(CommandSemantic.CURRENT_LIMITS)
    telemetry = caps.telemetry_channel(TelemetrySemantic.CURRENT_LIMITS)
    measured = caps.telemetry_channel(TelemetrySemantic.ANGLES)
    assert command is not None and telemetry is not None and measured is not None
    added_commands = []
    added_telemetry = []
    for command_semantic, semantic, _, _, measured_semantic, _ in LIMITS:
        added_commands.append(
            replace(
                command,
                semantic=command_semantic,
                ack_support=AckSupport.SUPPORTED,
                percent_mappings=None,
                raw_unit="count",
            )
        )
        added_telemetry.append(
            replace(
                telemetry,
                semantic=semantic,
                read_mode=measured.read_mode if read_mode is None else read_mode,
                device_measured=False,
                device_queried=read_mode is None,
                raw_unit="count",
            )
        )
        added_telemetry.append(
            replace(
                measured,
                semantic=measured_semantic,
                raw_unit=(
                    "degree_celsius"
                    if measured_semantic is TelemetrySemantic.TEMPERATURES
                    else "millivolt"
                ),
            )
        )
    replaced = {channel.semantic for channel in added_telemetry}
    return replace(
        caps,
        commands=caps.commands + tuple(added_commands),
        telemetry=tuple(c for c in caps.telemetry if c.semantic not in replaced)
        + tuple(added_telemetry),
    )


class LimitBackend(FakeProtocolBackend):
    def command_transaction(self, semantic, values, capabilities):
        transaction = super().command_transaction(semantic, values, capabilities)
        if semantic not in {case[0] for case in LIMITS}:
            return transaction
        telemetry_semantic = TelemetrySemantic(semantic.value)
        telemetry = capabilities.telemetry_channel(telemetry_semantic)
        if telemetry.device_queried:
            return transaction
        is_echo = telemetry.read_mode is ReadMode.COMMAND_RESPONSE
        payload = SamplePayload(
            telemetry_semantic,
            raw=self.state.readings[telemetry_semantic] if is_echo else values,
            origin=(
                DataOrigin.DEVICE_CONFIG_RESPONSE
                if is_echo
                else DataOrigin.COMMAND_CACHE
            ),
        )
        if not is_echo:
            return replace(transaction, dispatch_publications=(payload,))
        consume = transaction.response_consumer
        assert consume is not None

        def consume_echo(message):
            progress = consume(message)
            return replace(progress, result=payload) if progress.complete else progress

        return replace(transaction, response_consumer=consume_echo)


def make_limit_hand(read_mode=None):
    caps = limit_capabilities(read_mode)
    state = FakeProtocolState(caps)
    for _, semantic, _, _, measured, _ in LIMITS:
        state.readings[semantic] = (80,) * 6
        state.readings[measured] = (20,) * 6
    backend = LimitBackend(state)
    transport = ScriptedFakeTransport(backend)
    return HandDevice(
        model="l6", side="left", transport=transport, protocol_backend=backend
    ), state


@pytest.mark.parametrize("case", LIMITS)
def test_limit_methods_and_types_match_the_semantic_names(case):
    command, semantic, _, sample_type, _, _ = case
    for module in (sdk, hand_api):
        assert getattr(module, sample_type.__name__) is sample_type
        assert sample_type.__name__ in module.__all__
    assert command.value == semantic.value
    assert callable(getattr(HandDevice, f"set_{command.value}"))
    getter = getattr(HandDevice, f"get_{semantic.value}")
    assert get_type_hints(getter)["return"] is sample_type
    assert get_type_hints(HandSnapshot)[semantic.value] == sample_type | None
    assert {field.name for field in fields(sample_type)} == {"raw", "meta", "unit"}
    sample = sample_type((30,), SampleMeta(1, SampleTimestamp(1, 0)))
    assert set(sample.to_dict()) == {"raw", "meta"}
    assert not hasattr(sample, "fahrenheit")
    with pytest.raises(FrozenInstanceError):
        sample.raw = (1,)
    with pytest.raises(ValidationError):
        sample_type((True,), sample.meta)
    with pytest.raises(TypeError):
        sample_type((30,), sample.meta, "count")
    for unit in (False, 1, ""):
        with pytest.raises(ValidationError):
            sample_type((30,), sample.meta, unit=unit)


@pytest.mark.parametrize("case", LIMITS)
def test_limits_and_measurements_have_independent_reads_snapshots_and_health(case):
    command, semantic, family, sample_type, measured, measured_type = case
    hand, state = make_limit_hand()
    with closing(hand.open()):
        assert getattr(hand.get_snapshot(), semantic.value) is None
        handle = getattr(hand, f"set_{command.value}")((50,) * 6)
        assert handle.family is family
        assert handle.wait(1) is CommandStage.ACKNOWLEDGED
        assert state.command_log[-1] == (command, (50,) * 6)
        before = len(state.query_log)
        limit = getattr(hand, f"get_{semantic.value}")(timeout=1)
        actual = getattr(hand, f"get_{measured.value}")(timeout=1)
        assert state.query_log[before:] == [semantic, measured]
        assert isinstance(limit, sample_type) and limit.raw == (80,) * 6
        assert limit.unit == "count"
        assert not hasattr(limit._source, "unit")
        assert isinstance(actual, measured_type) and actual.raw == (20,) * 6
        snapshot = hand.get_snapshot()
        assert getattr(snapshot, semantic.value).raw is limit.raw
        assert getattr(snapshot, semantic.value).unit == "count"
        assert getattr(snapshot, measured.value).raw is actual.raw
        assert snapshot.to_dict()[semantic.value]["raw"] == [80] * 6
        channels = {channel.channel: channel for channel in hand.get_health().channels}
        assert channels[semantic.value].data_age.valid
        assert channels[measured.value].data_age.valid
        assert channels[semantic.value].data_age.sequence == limit.meta.sequence
        assert channels[measured.value].data_age.sequence == actual.meta.sequence
    assert getattr(hand.get_snapshot(), semantic.value) is None


@pytest.mark.parametrize("case", LIMITS)
@pytest.mark.parametrize("mode", [ReadMode.COMMAND_CACHE, ReadMode.COMMAND_RESPONSE])
def test_command_derived_limit_samples_are_read_without_querying(case, mode):
    command, semantic, _, sample_type, measured, _ = case
    hand, state = make_limit_hand(mode)
    with closing(hand.open()):
        getter = getattr(hand, f"get_{semantic.value}")
        with pytest.raises(UnsupportedOperationError):
            getter(timeout=1)
        assert getattr(hand, f"set_{command.value}")((50,) * 6).wait(1) is (
            CommandStage.ACKNOWLEDGED
        )
        before = len(state.query_log)
        sample = getter(timeout=1)
        assert isinstance(sample, sample_type)
        assert sample.raw == (50 if mode is ReadMode.COMMAND_CACHE else 80,) * 6
        assert len(state.query_log) == before
        assert getattr(hand.get_snapshot(), measured.value) is None
        channel = next(
            c for c in hand.get_health().channels if c.channel == semantic.value
        )
        assert channel.data_age.origin is (
            DataOrigin.COMMAND_CACHE
            if mode is ReadMode.COMMAND_CACHE
            else DataOrigin.DEVICE_CONFIG_RESPONSE
        )


def test_limit_settings_use_bounded_fifo_without_superseding_any_setting():
    ingress = CommandIngress(
        discrete_capacity=4, monotonic=lambda: 1.0, wake=lambda: None
    )
    ingress.activate(generation=1)
    handles = [
        ingress.submit(semantic, (1,), ack_support=AckSupport.UNSUPPORTED)
        for semantic in (
            CommandSemantic.CURRENT_LIMITS,
            CommandSemantic.TORQUES_LIMITS,
        )
    ]
    for value in (1, 2):
        for command, _, _, _, _, _ in LIMITS:
            handles.append(
                ingress.submit(command, (value,), ack_support=AckSupport.UNSUPPORTED)
            )
    assert all(handle.stage is CommandStage.ACCEPTED for handle in handles)
    assert ingress.pending_count == 6
    assert ingress.discrete_depth == 4
    with pytest.raises(QueueFullError):
        ingress.submit(
            CommandSemantic.VOLTAGE_LIMITS, (3,), ack_support=AckSupport.UNSUPPORTED
        )
    claimed = tuple(ingress.take_next() for _ in range(6))
    assert all(command is not None for command in claimed)
    assert [command.handle for command in claimed if command is not None] == handles


@pytest.mark.parametrize("case", LIMITS)
@pytest.mark.parametrize("values", [(), (True,) * 6, (256,) * 6])
def test_invalid_limit_commands_fail_before_submission(case, values):
    hand, state = make_limit_hand()
    with closing(hand.open()):
        with pytest.raises(ValidationError):
            getattr(hand, f"set_{case[0].value}")(values)
        assert state.command_log == []


@pytest.mark.parametrize("model", ["L6", "O6", "L20Lite", "L20", "O20", "L30", "O30"])
def test_existing_models_do_not_gain_limit_support(model):
    caps = get_declared_capabilities(model, side=None if model == "L30" else "left")
    hand, _, transport = make_hand(capabilities=caps)
    for command, semantic, _, _, _, _ in LIMITS:
        assert caps.command(command) is None
        assert caps.telemetry_channel(semantic) is None
        with pytest.raises(UnsupportedOperationError):
            getattr(hand, f"set_{command.value}")((1,))
        with pytest.raises(UnsupportedOperationError):
            getattr(hand, f"get_{semantic.value}")(timeout=1)
    assert not hasattr(hand, "set_target_currents")
    assert not hasattr(hand, "get_target_currents")
    assert transport.dispatchers == []


def test_optional_limits_are_never_enabled_by_default_or_measured_polling():
    assert PollingPlan().enabled_rates() == ()
    hand, state = make_limit_hand()
    with closing(hand.open()):
        hand.start_polling(PollingPlan())
        assert not hand.get_health().polling_active
        assert state.query_log == [TelemetrySemantic.ANGLES]
        hand.start_polling(PollingPlan(temperature_hz=100, voltage_hz=100))
        wait_until(
            lambda: (
                TelemetrySemantic.TEMPERATURES in state.query_log
                and TelemetrySemantic.VOLTAGES in state.query_log
            )
        )
        hand.stop_polling()
        for _, semantic, _, _, _, _ in LIMITS:
            assert semantic not in state.query_log
            assert getattr(hand.get_snapshot(), semantic.value) is None
            channel = next(
                c for c in hand.get_health().channels if c.channel == semantic.value
            )
            assert channel.requested_hz == 0


@pytest.mark.parametrize("side", ["left", "right"])
def test_a30_declares_celsius_temperatures_without_guessing_other_physical_units(side):
    hand = HandDevice(
        model="A30",
        side=side,
        transport=object(),
        config=DeviceConfig(hop_request_id=0x123),
    )
    caps = hand._get_profile()
    for _, semantic, _, _, measured, _ in LIMITS:
        configured = caps.telemetry_channel(semantic)
        actual = caps.telemetry_channel(measured)
        assert configured is not None and actual is not None
        unit = (
            "degree_celsius" if measured is TelemetrySemantic.TEMPERATURES else "count"
        )
        assert configured.raw_unit == actual.raw_unit == unit
    assert (
        next(
            item.raw_unit
            for item in caps.commands
            if item.semantic is CommandSemantic.TEMPERATURE_LIMITS
        )
        == "degree_celsius"
    )
    with pytest.raises(UnsupportedOperationError):
        hand.get_angles(timeout=1, formats=("rad",))


def test_reconnection_identifier_preserves_other_hop_reserved_bits():
    assert describe_fault("actuator_reconnected") == "执行器重新上线（通信不稳定）"
    assert JointFaultStatus(0x20).codes == ("unknown_fault",)
    from linkerbot_hand.protocols.a30.codec import A30FaultStatus

    assert A30FaultStatus(0x20).codes == ("actuator_reconnected",)
    assert A30FaultStatus(0x10).codes == ("unknown_fault",)
