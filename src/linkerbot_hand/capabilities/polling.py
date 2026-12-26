"""Resolve user rates to deduplicated physical queries for every caller."""

from __future__ import annotations

from linkerbot_transport import _native

from ..api.config import PollingPlan
from ..api.errors import UnsupportedFirmwareError, UnsupportedOperationError
from .force import default_force_fields
from .types import DeviceCapabilities, TelemetrySemantic

POLL_CHANNELS = {
    "angles": TelemetrySemantic.ANGLES,
    "speeds": TelemetrySemantic.MEASURED_SPEEDS,
    "force": TelemetrySemantic.FORCE,
    "temperature": TelemetrySemantic.TEMPERATURES,
    "current": TelemetrySemantic.CURRENTS,
    "faults": TelemetrySemantic.FAULTS,
    "torques": TelemetrySemantic.TORQUES,
    "voltage": TelemetrySemantic.VOLTAGES,
}


def _force_rates(plan: PollingPlan, capabilities: DeviceCapabilities, strict: bool):
    defaults = default_force_fields(capabilities)
    fields = [
        (
            field.name,
            field.query_channel.value if field.query_channel else "",
            field.supported,
            field.query_channel in capabilities.firmware_unsupported_telemetry,
            field.name in defaults,
            getattr(plan, f"force_{field.name}_hz"),
        )
        for field in capabilities.force_fields
    ]
    rates, queries, unsupported, firmware = _native.hand_force_rates(
        plan.force_hz, fields, strict
    )
    if unsupported:
        error = UnsupportedFirmwareError if firmware else UnsupportedOperationError
        raise error(f"{capabilities.model} cannot poll {unsupported}")
    return rates, queries


def requested_force_rates(
    plan: PollingPlan, capabilities: DeviceCapabilities
) -> dict[str, float]:
    """Expose per-field rates in the public field order."""
    rates, _ = _force_rates(plan, capabilities, False)
    return {field.name: rates[field.name] for field in capabilities.force_fields}


def resolve_poll_rates(
    plan: PollingPlan,
    capabilities: DeviceCapabilities,
    *,
    strict: bool = True,
) -> dict[TelemetrySemantic, float]:
    """Validate support and combine shared query rates with max, never sum."""
    result: dict[TelemetrySemantic, float] = {}
    for channel, rate in plan.enabled_rates():
        if channel == "force" or channel.startswith("force_"):
            continue
        semantic = POLL_CHANNELS[channel]
        telemetry = capabilities.telemetry_channel(semantic)
        if semantic in capabilities.firmware_unsupported_telemetry:
            if not strict:
                continue
            raise UnsupportedFirmwareError(
                f"{capabilities.model} firmware does not support polling {channel}"
            )
        if telemetry is None or not telemetry.device_queried:
            raise UnsupportedOperationError(
                f"{capabilities.model} cannot poll {channel}"
            )
        result[semantic] = rate
    _, queries = _force_rates(plan, capabilities, strict)
    for field in capabilities.force_fields:
        if field.query_channel and field.query_channel.value in queries:
            result[field.query_channel] = queries[field.query_channel.value]
    return result
