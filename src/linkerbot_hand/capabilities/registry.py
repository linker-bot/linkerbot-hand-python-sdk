"""Pure profile selection for Hand SDK capability declarations."""

from __future__ import annotations

from functools import lru_cache

from linkerbot_transport import _native

from ..api.commands import AckSupport
from ..api.enums import (
    Confidence,
    HandSide,
    JointMotionType,
    ProtocolKind,
    Quantization,
    ReadMode,
    SampleProjection,
    TransportKind,
)
from ..api.errors import ValidationError
from .types import (
    CommandCapability,
    CommandSemantic,
    DeviceCapabilities,
    IdentityCapability,
    JointCapability,
    NumericRange,
    OperationCapabilities,
    PercentMapping,
    PhysicalAngleMapping,
    StallFieldCapability,
    StallProtectionCapability,
    TelemetryCapability,
    TelemetrySemantic,
    TransportCapability,
)

try:
    _PROFILES = _native.hand_profiles
    _inspect = _native.hand_declared_capabilities
    if any(
        not {"families", "hop_l6"} <= profile.keys() for profile in _PROFILES.values()
    ):
        raise AttributeError("missing native Hand protocol families")
except AttributeError as exc:
    raise ImportError(
        "Install a matching full linkerbot-transport[all]>=2.0.0,<3 wheel "
        "before importing linkerbot-hand."
    ) from exc

SUPPORTED_MODELS = tuple(_PROFILES)
_ALIASES = {name.lower(): name for name in SUPPORTED_MODELS}
_ALIASES["l20-lite"] = "L20Lite"


def get_declared_capabilities(
    model: str,
    *,
    side: HandSide | str | None = None,
    protocol: ProtocolKind | str | None = None,
    transport_kind: TransportKind | str | None = None,
) -> DeviceCapabilities:
    """Return zero-I/O capability metadata for a configured model.

    Args:
        model: Case-insensitive public model name, or ``l20-lite`` for L20Lite.
            Historical product-code prefixes are not configuration aliases.
        side: ``left`` or ``right`` for sided models. L30 requires omission.
        protocol: Application protocol. Offline L30 metadata keeps the existing
            legacy profile; HandDevice resolves the connected variant on open.
        transport_kind: Optional wire mode; HOP L6/O6/O30/A30 support ``can`` and ``can_fd``.

    Returns:
        An immutable, unverified declared profile.

    Raises:
        ValidationError: If model or side does not identify a valid endpoint.
    """

    canonical = _canonical_model(model)
    profile = _PROFILES[canonical]
    if not profile["sided"]:
        if side is not None:
            raise ValidationError("L30 must not specify side")
        resolved_side = HandSide.NOT_APPLICABLE
    else:
        if side is None:
            raise ValidationError(f"side is required for {canonical}")
        if isinstance(side, str):
            try:
                side = HandSide(side.lower())
            except ValueError as error:
                raise ValidationError("side must be left or right") from error
        if side not in {HandSide.LEFT, HandSide.RIGHT}:
            raise ValidationError("side must be left or right")
        resolved_side = side
    default = ProtocolKind(profile["default"])
    try:
        selected = ProtocolKind(protocol) if protocol is not None else default
    except (ValueError, TypeError) as error:
        raise ValidationError(
            "protocol must be legacy, hop, modbus_rtu or l30_z"
        ) from error
    family = profile["families"].get(selected.value)
    if family is None:
        support = (
            "does not yet support"
            if selected is ProtocolKind.MODBUS_RTU
            else "does not support"
        )
        raise ValidationError(f"{canonical} {support} {selected.value}")
    default_wire = {
        ProtocolKind.MODBUS_RTU: TransportKind.RS485,
        ProtocolKind.HOP: TransportKind.CAN_FD,
    }.get(selected, TransportKind(profile["transport"]))
    try:
        kind = default_wire if transport_kind is None else TransportKind(transport_kind)
    except (ValueError, TypeError) as error:
        raise ValidationError("transport_kind must be can, can_fd or rs485") from error
    if kind is not default_wire and not (
        selected is ProtocolKind.HOP and kind is TransportKind.CAN
    ):
        raise ValidationError(f"{canonical} does not support {kind.value}")
    return _declared(canonical, resolved_side, selected, kind)


@lru_cache(maxsize=128)
def _declared(model, side, protocol, wire):
    data = _inspect(model, side.value, protocol.value, wire is TransportKind.CAN_FD)
    return project_capabilities(data, model, side, protocol)


def _range(data):
    if data is None:
        return None
    lo, hi, integer, step = data
    if integer:
        lo, hi = int(lo), int(hi)
        if step is not None and step.is_integer():
            step = int(step)
    return NumericRange(lo, hi, integer, step)


def _joint(i, data):
    name, motion, bounds, percent, physical, coupled = data
    limits = _range(bounds)
    if percent is not None:
        low, high, zero, hundred, confidence, quantization = percent
        if limits.integer_only:
            low, high = int(low), int(high)
        percent = PercentMapping(
            low, high, zero, hundred, Confidence(confidence), Quantization(quantization)
        )
    if physical is not None:
        physical = PhysicalAngleMapping(*physical[:4], Confidence(physical[4]))
    return JointCapability(
        i, name, JointMotionType(motion), limits, percent, physical, tuple(coupled)
    )


def _command(data, joints):
    name, channels, ranges, encoding, unit, note, confidence, ack, current = data
    return CommandCapability(
        CommandSemantic(name),
        tuple(channels),
        tuple(map(_range, ranges)),
        encoding,
        unit,
        note,
        Confidence(confidence),
        AckSupport.SUPPORTED if ack else AckSupport.UNSUPPORTED,
        current,
        tuple(j.percent_mapping for j in joints) if name == "angles" else None,
    )


def _telemetry(data):
    (
        name,
        channels,
        mode,
        encoding,
        shape,
        bounds,
        unit,
        note,
        confidence,
        measured,
        queried,
        stale_ms,
        hz,
        duration,
        decoded,
        projection,
        fields,
        cells,
    ) = data
    return TelemetryCapability(
        TelemetrySemantic(name),
        tuple(channels),
        ReadMode(mode),
        encoding,
        tuple(shape),
        _range(bounds),
        unit,
        note,
        Confidence(confidence),
        hz,
        stale_ms / 1000,
        duration,
        device_measured=measured,
        device_queried=queried,
        decoded_statuses=decoded,
        payload_projection=SampleProjection(projection),
        force_fields=tuple(fields),
        max_matrix_cells=cells,
    )


def _stall(data):
    if data is None:
        return None
    bounds, encoding, unit, note, confidence = data
    return StallFieldCapability(
        _range(bounds), encoding, unit, note, Confidence(confidence)
    )


def project_capabilities(data, model, side, protocol):
    """Convert a C++ profile into immutable public records, without new model rules."""
    joints = tuple(_joint(i, item) for i, item in enumerate(data["joints"]))
    wire, nominal, bitrate, note = data["transport"]
    ops = data["operations"]
    operations = OperationCapabilities(*ops[:8], tuple(ops[8]), *ops[9:])
    detection, threshold, hold, confidence = data["stall"]
    stall = None
    if detection is not None:
        stall = StallProtectionCapability(
            tuple(j.name for j in joints),
            _stall(detection),
            _stall(threshold),
            _stall(hold),
            Confidence(confidence),
            False,
            operations.read_stall_protection,
            operations.write_stall_protection,
        )
    return DeviceCapabilities(
        identity=IdentityCapability(
            model,
            side,
            False,
            supported_fields=tuple(data["fields"]),
            protocol_name=protocol.value
            if protocol is ProtocolKind.MODBUS_RTU
            else None,
        ),
        joints=joints,
        commands=tuple(_command(row, joints) for row in data["commands"]),
        telemetry=tuple(map(_telemetry, data["telemetry"])),
        stall_protection=stall,
        transport=TransportCapability(TransportKind(wire), nominal, bitrate, note),
        operations=operations,
        firmware_unsupported_telemetry=tuple(
            map(TelemetrySemantic, data["unsupported"])
        ),
        protocol=protocol,
    )


def validate_modbus_matrix_size(model: str, size: tuple[int, int] | None) -> None:
    if size is None:
        return
    # A variable input geometry does not imply a writable size register.
    matrix = _native.hand_modbus.profile(model)[5]
    if matrix[3] is None:
        raise ValidationError(
            f"{model} Modbus does not support configuring matrix size"
        )


def _canonical_model(model: object) -> str:
    if not isinstance(model, str):
        raise ValidationError("model must be str")
    canonical = _ALIASES.get(model.lower())
    if canonical is None:
        raise ValidationError(f"unsupported hand model {model!r}")
    return canonical


__all__ = [
    "SUPPORTED_MODELS",
    "get_declared_capabilities",
]
