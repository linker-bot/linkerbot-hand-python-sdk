"""Project C++ evidence into the existing immutable Python API objects."""

from dataclasses import replace
from functools import lru_cache
from time import time_ns

from linkerbot_transport import _native
from linkerbot_transport._native_tx import python_time

from ..api import _readings as samples
from ..api import errors
from ..api._device_info import DeviceInfo, VersionField
from ..api.commands import (
    AckSupport,
    CommandFamily,
    CommandHandle,
    CommandStage,
    CommandTransition,
    _coerce_timeout,
)
from ..api.enums import DataOrigin, HandSide, ProtocolKind
from ..api.errors import ErrorCode, ErrorInfo
from ..capabilities.types import TelemetrySemantic
from ..discovery import errors as discovery_errors
from ._errors import ResponseTimeoutError
from ._snapshot_samples import _VECTOR_NAMES

_HAND_ERRORS = {
    cls.code: cls
    for cls in (*vars(errors).values(), *vars(discovery_errors).values())
    if isinstance(cls, type) and issubclass(cls, errors.HandError)
}


def error_info(error):
    code = ErrorCode(error["code"])
    kind = _HAND_ERRORS.get(code, errors.HandError)
    return ErrorInfo(
        code,
        error["message"],
        error["error_type"] or kind.__name__,
        error["operation"] or None,
        error["model"] or None,
        error["generation"] or None,
    )


def call(function, *args):
    try:
        return function(*args)
    except RuntimeError as exc:
        if len(exc.args) != 1 or not isinstance(exc.args[0], dict):
            if isinstance(exc, _native.hand_fd.HOPUnsupported):
                raise errors.UnsupportedOperationError(str(exc)) from exc
            if isinstance(exc, _native.hand_fd.IdentityMismatch):
                raise errors.IdentityMismatchError(str(exc)) from exc
            raise
        detail = exc.args[0]
        info = error_info(detail)
        if info.error_type == "ResponseTimeoutError":
            raise ResponseTimeoutError(
                info.operation,
                response_timeout_s=detail["response_timeout_s"],
                late_response_guard_s=detail["late_response_guard_s"],
                message=info.message,
                operation=info.operation,
                model=info.model,
                generation=info.generation,
            ) from exc
        kind = _HAND_ERRORS.get(info.code, errors.HandError)
        raise kind(
            info.message,
            operation=info.operation,
            model=info.model,
            generation=info.generation,
        ) from exc


class NativeCommandHandle(CommandHandle):
    """The public handle observes the C++ receipt; it schedules no work."""

    def __init__(self, native):
        self._native = native
        self.command_id = native.id
        self.family = tuple(CommandFamily)[native.family]
        self.ack_support = (
            AckSupport.SUPPORTED if native.ack else AckSupport.UNSUPPORTED
        )
        self.accepted_at = python_time(native.history[0][1])

    @property
    def stage(self):
        return CommandStage(self._native.stage)

    @property
    def sent_frames(self):
        return self._native.sent_frames

    @property
    def done(self):
        return self._native.done

    @property
    def error(self):
        error = self._native.error
        return None if error is None else error_info(error)

    @property
    def history(self):
        return tuple(
            CommandTransition(CommandStage(stage), python_time(timestamp), count)
            for stage, timestamp, count in self._native.history
        )

    def wait(self, timeout=None):
        return CommandStage(call(self._native.wait, _coerce_timeout(timeout)))


class ClockProjection:
    """Map native acquisition instants without changing the scheduling clock."""

    def __init__(self, generation_offset=0, *, clock=None):
        # C++ samples carry raw steady_clock nanoseconds, not Python monotonic time.
        # Revisions share unchanged samples, notably identity and slow sensors.
        # Reuse their original stamp even when simulation time has advanced.
        self._project = (
            lru_cache(maxsize=128)(clock.project_time_ns) if clock is not None else None
        )
        self._epoch_ns = (
            time_ns() - round(_native.now() * 1_000_000_000)
            if clock is None
            else round(python_time(0.0) * 1_000_000_000)
        )
        self.generation_offset = generation_offset

    def clock_time(self, steady_s):
        if self._project is not None and steady_s is not None:
            stamp = self._project(round(steady_s * 1e9) + self._epoch_ns)
            return None if stamp is None else stamp / 1e9
        return None if steady_s is None else steady_s + self._epoch_ns / 1e9

    def meta(self, value):
        sequence, stamp, generation, origin, valid_range = value
        if stamp is not None:
            stamp += self._epoch_ns
            if self._project is not None:
                stamp = self._project(stamp)
        return samples.SampleMeta(
            sequence,
            stamp,
            generation + self.generation_offset,
            DataOrigin(origin),
            valid_range,
        )


def _version(text, raw, classic):
    if raw:
        triplet = tuple(raw)
        if classic:
            text = ".".join(map(str, triplet))
        return VersionField(triplet, text, *triplet)
    if not text:
        return None
    parts = text.lstrip("VvMm").split(".")
    if len(parts) == 3 and all(part.isdecimal() for part in parts):
        return VersionField(text, text, *map(int, parts))
    return VersionField(text, text)


def project_identity(value, profile, clock):
    meta = clock.meta(value["meta"])
    raw, fields = value["raw"], value["hop_fields"]
    if profile.protocol is ProtocolKind.MODBUS_RTU:
        from linkerbot_transport.modbus import ModbusRouteKey

        from ..protocols.modbus.identity import identity_from_bytes

        # The hex fingerprint used to pin the native endpoint is not a
        # microcontroller UID. Reuse the Modbus API's typed identity projection.
        result = identity_from_bytes(
            profile.model, raw, ModbusRouteKey(value["address"]), profile
        )
        if result is None:
            raise errors.ProtocolError("missing Modbus identity evidence")
        return replace(result.device_info, meta=meta), result.capabilities

    if fields and profile.protocol is ProtocolKind.HOP:
        # The assembler already decoded and verified identity in C++.
        from ..protocols.hop.identity import _identity_result

        result = _identity_result(
            profile,
            {name: field[0] for name, field in fields.items()},
            {name: field[1] for name, field in fields.items()},
            value["reported_side"],
            raw,
            product_code=value["product_code"],
        )
        return replace(result.device_info, meta=meta), result.capabilities

    reported = value["reported_side"]
    if (
        reported is None
        and profile.side is HandSide.NOT_APPLICABLE
        and value["side"] in ("left", "right")
    ):
        reported = value["side"]
    reported_side = HandSide(reported) if reported else None
    versions = value["versions"]
    classic = (
        profile.protocol is ProtocolKind.LEGACY
        and profile.side is not HandSide.NOT_APPLICABLE
    )
    info = DeviceInfo(
        model=profile.model,
        serial_number=value["serial_number"],
        pcb_version=_version(
            value["hardware_version"], versions.get("hardware"), classic
        ),
        firmware_version=_version(
            value["firmware_version"], versions.get("firmware"), classic
        ),
        mechanical_version=_version(
            value["mechanical_version"], versions.get("mechanical"), classic
        ),
        product_code=value["product_code"],
        sensor_variant=value.get("sensor_variant"),
        side=profile.side,
        reported_side=reported_side,
        raw_identity=raw or None,
        meta=meta,
        protocol_name=value["protocol_name"],
        protocol_version=value["protocol_version"],
        microcontroller_uid=value["device_uid"],
    )
    capability = replace(
        profile.identity,
        verified=meta.origin is not DataOrigin.DEVICE_CONFIG_RESPONSE,
        firmware=info.firmware_version.text if info.firmware_version else None,
        hardware_revision=info.pcb_version.text if info.pcb_version else None,
        mechanical_revision=info.mechanical_version.text
        if info.mechanical_version
        else None,
        product_code=value["product_code"],
        serial_number=value["serial_number"],
        reported_side=reported_side,
        sensor_variant=info.sensor_variant,
    )
    return info, replace(profile, identity=capability)


@lru_cache(maxsize=64)
def _descriptor_fields(descriptor, length):
    from ..protocols.hop.sensors import parse_tactile_descriptor

    return parse_tactile_descriptor(descriptor, total_data_length=length)


def sensor_metadata(data):
    (
        index,
        kind,
        unit,
        range_,
        max_r,
        max_c,
        rows,
        columns,
        flags,
        descriptor,
        length,
    ) = data
    fields = _descriptor_fields(descriptor, length) if descriptor else ()
    if kind in {
        "UNKNOWN",
        "TS_GATHER",
        "HWK",
        "FL",
        "TS",
        "TS_UART",
        "TSSP_JZG",
        "TSSP_HWK",
    } and (
        unit == "count"
        and rows == 12
        and columns == 6
        and descriptor in {"Fn_U8_72", "Fn_U8_72;FnS_U16_1"}
    ):
        fields = (samples.TactileFieldDescriptor("fn", "uint8", 72, 0, 72),)
        descriptor = "fn:uint8[72]"
        if length == 74:
            fields += (samples.TactileFieldDescriptor("fns", "uint16", 1, 72, 2),)
            descriptor += ";fns:uint16[1]"
    return samples.TactileSensorMetadata(
        index,
        ("thumb", "index", "middle", "ring", "pinky")[index - 1],
        kind,
        unit or None,
        range_,
        max_r,
        max_c,
        rows,
        columns,
        bool(flags & 1),
        bool(flags & 0x100),
        descriptor or None,
        fields,
        length,
    )


def _force(value, meta, clock):
    fields = []
    for item in value["fields"]:
        name, channels, raw, units, encodings, valid, evidence, note, query = item
        xyz = name == "xyz"
        fields.append(
            samples.ForceFieldSample(
                name,
                tuple(channels),
                tuple(
                    None
                    if part is None
                    else tuple(map(tuple, part))
                    if xyz
                    else tuple(part)
                    for part in raw
                ),
                tuple(units),
                tuple(encodings),
                tuple(None if bits is None else tuple(bits) for bits in valid)
                if valid and any(bits is not None and not all(bits) for bits in valid)
                else None,
                clock.meta(evidence),
                query,
                note,
            )
        )
    return samples.ForceSample(
        meta=meta,
        fields=tuple(fields),
        sensor_metadata=tuple(
            sensor_metadata(tuple(item)) for item in value["sensor_info"]
        ),
        matrix_shapes=tuple(map(tuple, value["matrix_shapes"])),
        unsupported_fields=tuple(value["unsupported"]),
        query_channel=value.get("query", "force"),
    )


def project_sample(semantic, value, profile, fault_profile, clock, meta):
    if semantic.value.startswith("force"):
        return _force(value, meta, clock)
    raw = tuple(value["raw"])
    if semantic is TelemetrySemantic.FAULTS:
        channel = profile.telemetry_channel(semantic)
        if (
            profile.protocol is ProtocolKind.MODBUS_RTU
            and channel is not None
            and not channel.decoded_statuses
        ):
            return samples.FaultSample(tuple(value["registers"]), meta, "FaultSample")
        kind = {
            "L6": samples.L6FaultStatus,
            "L20Lite": samples.L20LiteFaultStatus,
            "L20": samples.L20FaultStatus,
            "O6": samples.O6FaultStatus,
            "L30": samples.L30FaultStatus,
            "L20Modbus": samples.L20ModbusFaultStatus,
        }.get(fault_profile, samples.JointFaultStatus)
        if fault_profile == "A30":
            from ..protocols.a30.codec import A30FaultStatus

            kind = A30FaultStatus
        return samples.FaultSample(raw, meta, "FaultSample", tuple(map(kind, raw)))
    # The native vector stores numbers as doubles even for integer registers.
    channel = profile.telemetry_channel(semantic)
    integer_only = (
        all(joint.raw_angle_range.integer_only for joint in profile.joints)
        if semantic is TelemetrySemantic.ANGLES
        else channel is not None
        and channel.raw_range is not None
        and channel.raw_range.integer_only
    )
    if integer_only:
        raw = tuple(
            int(x) if isinstance(x, float) and x.is_integer() else x for x in raw
        )
    return samples._RawVectorSample(
        raw, meta, _VECTOR_NAMES.get(semantic, "AngleSample")
    )
