"""Descriptor-driven HOP HOP 0.0.4 tactile sensor transactions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache

from ...api._readings import (
    TactileFieldDescriptor,
    TactileFieldSample,
    TactileSensorMetadata,
    TactileSensorSample,
)
from ...api.enums import DataOrigin
from ...api.errors import (
    ProtocolError,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
)
from ...capabilities.types import DeviceCapabilities, TelemetrySemantic
from .._native import fd
from ..base import (
    ProtocolTransaction,
    ResponseProgress,
    SamplePayload,
    SensorInfoResult,
)
from .framing import (
    MAX_FRAGMENT_LENGTH,
    HOPAddressing,
    build_read_message,
    build_write_message,
    matching_response_data,
)
from .response import HOPRangeAssembler

SENSOR_NAMES = ("thumb", "index", "middle", "ring", "pinky")

_MAX_SENSOR_DATA_LENGTH = 765
_CLASSIC_STAGE_ESTIMATE_S = 0.003
# SocketCAN measurements on O30 0062, BRS off: selector ACK 1.82 ms,
# two-fragment read 2.75 ms. These scheduling hints do not set RX timeouts.
_FD_SINGLE_FRAGMENT_ESTIMATE_S = 0.0018
_FD_ADDITIONAL_FRAGMENT_ESTIMATE_S = 0.0009
_RESPONSE_TIMEOUT_S = 0.1
_LATE_RESPONSE_GUARD_S = 0.01

_NextFactory = Callable[[], ProtocolTransaction | None]


def parse_tactile_descriptor(
    descriptor_text: str,
    *,
    total_data_length: int | None = None,
) -> tuple[TactileFieldDescriptor, ...]:
    """Parse one 0.0.4 descriptor and calculate every byte range."""

    if not isinstance(descriptor_text, str) or not descriptor_text:
        raise ProtocolError("HOP tactile descriptor must be a non-empty string")
    if total_data_length is not None and (
        type(total_data_length) is not int or total_data_length < 0
    ):
        raise ProtocolError("HOP tactile total data length must be non-negative")

    try:
        layout = fd.HOPTactile(descriptor_text)
    except ValueError as error:
        raise ProtocolError(str(error)) from error
    parsed = tuple(TactileFieldDescriptor(*item) for item in layout.fields())
    byte_length = parsed[-1].byte_offset + parsed[-1].byte_length
    if total_data_length is not None and byte_length != total_data_length:
        raise ProtocolError(
            f"HOP tactile descriptor defines {byte_length} bytes but device reports {total_data_length}"
        )
    return parsed


@lru_cache(maxsize=64)
def _native_layout(descriptors: tuple[TactileFieldDescriptor, ...]):
    """Compile each sensor layout once, retaining explicit hand-built offsets."""
    text = ";".join(
        f"{item.semantic}_{item.data_type}_{item.element_count}" for item in descriptors
    )
    try:
        layout = fd.HOPTactile(text)
    except ValueError:
        return None
    if (
        tuple(TactileFieldDescriptor(*field) for field in layout.fields())
        != descriptors
    ):
        return None
    return layout


def decode_tactile_fields(
    descriptors: tuple[TactileFieldDescriptor, ...],
    raw_data: bytes,
) -> tuple[TactileFieldSample, ...]:
    """Decode exact little-endian values while preserving the source bytes."""

    if not isinstance(descriptors, tuple) or not descriptors:
        raise ProtocolError("HOP tactile field descriptors are empty")
    if any(not isinstance(value, TactileFieldDescriptor) for value in descriptors):
        raise ProtocolError("HOP tactile descriptors contain an invalid field")
    if not isinstance(raw_data, bytes):
        raise ProtocolError("HOP tactile data must be bytes")
    expected_length = sum(value.byte_length for value in descriptors)
    if len(raw_data) != expected_length:
        raise ProtocolError(
            f"HOP tactile data contains {len(raw_data)} bytes; "
            f"descriptor requires {expected_length}"
        )

    try:
        layout = _native_layout(descriptors)
        if layout is not None and expected_length <= _MAX_SENSOR_DATA_LENGTH:
            decoded = layout.decode(raw_data)
        else:
            # A caller may provide reordered fields or an offline sample larger
            # than the device page limit. Decode the specified spans with the
            # same native numeric codec, retaining the caller's field objects.
            decoded = tuple(_decode_span(field, raw_data) for field in descriptors)
    except (ValueError, RuntimeError) as error:
        raise ProtocolError(str(error)) from error
    return tuple(
        TactileFieldSample(descriptor, values)
        for descriptor, values in zip(descriptors, decoded, strict=True)
    )


def _decode_span(field: TactileFieldDescriptor, data: bytes) -> tuple:
    semantic = "xyz" if field.semantic == "xyz" else "Px"
    offset = field.byte_offset
    values = []
    for first in range(0, field.element_count, 255):
        count = min(255, field.element_count - first)
        layout = fd.HOPTactile(f"{semantic}_{field.data_type}_{count}")
        end = offset + layout.fields()[0][-1]
        values.extend(layout.decode(data[offset:end])[0])
        offset = end
    return tuple(values)


def sensor_data_chunks(
    total_data_length: int, *, max_request_length: int = MAX_FRAGMENT_LENGTH
) -> tuple[tuple[int, int, int], ...]:
    """Split read requests at 255-byte object pages, not response boundaries.

    Keep the legacy 61-byte requests by default. A verified FD sensor can use
    a larger request; its response still arrives in at most 61-byte fragments.
    """

    if type(total_data_length) is not int or not (
        1 <= total_data_length <= _MAX_SENSOR_DATA_LENGTH
    ):
        raise ProtocolError(
            f"HOP tactile data length must be in 1..{_MAX_SENSOR_DATA_LENGTH}"
        )
    if type(max_request_length) is not int or not 1 <= max_request_length <= 255:
        raise ProtocolError("HOP sensor request length must be within 1..255")
    return fd.sensor_chunks(total_data_length, max_request_length)


def sensor_info_transaction(
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
    *,
    metadata_cache: dict[int, TactileSensorMetadata],
) -> ProtocolTransaction | SensorInfoResult:
    """Read only 0x31 metadata; force acquisition reuses this exact cache."""
    if set(metadata_cache) == set(range(1, len(SENSOR_NAMES) + 1)):
        return SensorInfoResult(tuple(metadata_cache.values()))
    return tactile_transaction(
        capabilities, addressing, metadata_cache=metadata_cache, metadata_only=True
    )


def tactile_transaction(
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
    *,
    metadata_cache: dict[int, TactileSensorMetadata],
    batch_reads: bool = False,
    metadata_only: bool = False,
    replay_discovery: bool = False,
) -> ProtocolTransaction:
    """Read all five HOP fingertip sensors as one atomic force sample."""

    telemetry = capabilities.telemetry_channel(TelemetrySemantic.FORCE)
    if telemetry is None or not telemetry.device_queried:
        raise UnsupportedOperationError("HOP has no active tactile query")
    if len(metadata_cache) == len(SENSOR_NAMES) and not replay_discovery:
        first = _data_transaction(metadata_cache, addressing, batch_reads)
    else:
        reader = fd.HOPSensorDiscovery(
            addressing.can_fd, capabilities.identity.firmware == "1.0.0"
        )
        first = _discover(
            reader, metadata_cache, addressing, batch_reads, metadata_only
        )
    return replace(first, firmware_optional=True)


def _metadata(index, sensor_type, unit, *fields):
    *shape, descriptor, length = fields
    return TactileSensorMetadata(
        index,
        SENSOR_NAMES[index - 1],
        sensor_type,
        unit or None,
        *shape,
        descriptor or None,
        parse_tactile_descriptor(descriptor) if descriptor else (),
        length,
    )


def _discover(reader, cache, addressing, batch_reads, metadata_only):
    request, last, repeated_type = reader.stage()

    def offer(data):
        records = reader.offer(data)
        if records is not None:
            # Do not expose a partial cache after a timeout or malformed field.
            sensors = tuple(_metadata(*record) for record in records)
            cache.clear()
            cache.update(enumerate(sensors, start=1))
            if metadata_only:
                return SensorInfoResult(sensors)
        return None

    def following():
        if last:
            return _data_transaction(cache, addressing, batch_reads)
        return _discover(reader, cache, addressing, batch_reads, metadata_only)

    return _sensor_stage(
        request,
        addressing,
        offer,
        None if last and metadata_only else following,
        alternate=reader.offer_repeated_type if repeated_type else None,
    )


def _round(sensors, batch_fd):
    if any(s.valid_data_position_mode for s in sensors):
        raise ProtocolError("HOP sensor is in validity-mask mode, not measurement mode")
    return fd.HOPSensorRound(
        tuple(
            (s.sensor_type, s.total_data_length if s.available else 0) for s in sensors
        ),
        batch_fd,
    )


def _sample(sensors, payloads):
    return SamplePayload(
        semantic=TelemetrySemantic.FORCE,
        sensors=tuple(
            TactileSensorSample(
                sensor,
                decode_tactile_fields(sensor.field_descriptors, raw) if raw else (),
            )
            for sensor, raw in zip(sensors, payloads, strict=True)
        ),
        origin=DataOrigin.DEVICE_RESPONSE,
    )


@lru_cache(maxsize=16)
def _poll_round(sensors, batch_fd):
    # Only collect() uses this immutable plan. Explicit transactions need
    # their own offer() state and are never shared across readers.
    return _round(sensors, batch_fd)


def sensor_poll_sample(sensors, batch_fd, ranges):
    try:
        return _sample(sensors, _poll_round(sensors, batch_fd).collect(ranges))
    except (ValueError, RuntimeError) as error:
        raise ProtocolError(str(error)) from error


def _data_transaction(metadata, addressing, batch_reads):
    sensors = tuple(metadata[i] for i in range(1, 6))
    reader = _round(sensors, batch_reads and addressing.can_fd)
    requests = reader.requests()
    if not requests:
        raise UnsupportedFirmwareError("HOP reports no available fingertip sensors")
    following = None
    for index in reversed(range(len(requests))):

        def offer(data, index=index):
            payloads = reader.offer(index, data)
            return None if payloads is None else _sample(sensors, payloads)

        following = _sensor_stage(requests[index], addressing, offer, following)
    return following


def _sensor_stage(
    request,
    addressing: HOPAddressing,
    offer: Callable[[bytes], SamplePayload | SensorInfoResult | None],
    following: _NextFactory | ProtocolTransaction | None,
    *,
    alternate: Callable[[bytes], bool] | None = None,
) -> ProtocolTransaction:
    name, finger, chunk, mi, si, length, payload = request
    key = ("read", TelemetrySemantic.FORCE, name)
    if finger:
        key += (finger,)
    if name == "data":
        key += (chunk,)
    assembler = HOPRangeAssembler(
        mi,
        sub_index=si,
        length=length,
        rts=False,
        response_id=addressing.response_id,
        object_unavailable_is_unsupported=True,
    )

    def consume(message: object) -> ResponseProgress:
        if alternate is not None:
            data = matching_response_data(message, addressing.response_id)
            try:
                if data is not None and alternate(data):
                    return ResponseProgress(matched=True)
            except fd.HOPUnsupported as error:
                raise UnsupportedFirmwareError(str(error)) from error
            except ValueError as error:
                raise ProtocolError(str(error)) from error
        matched, complete = assembler.consume(message)
        if complete is None:
            return ResponseProgress(matched=matched)
        try:
            result = offer(complete)
        except (ValueError, RuntimeError) as error:
            raise ProtocolError(str(error)) from error
        return ResponseProgress(matched=True, complete=True, result=result)

    if payload:
        message = build_write_message(
            mi,
            sub_index=si,
            payload=payload,
            request_id=addressing.request_id,
            brs=addressing.brs,
            can_fd=addressing.can_fd,
        )
    else:
        message = build_read_message(
            mi,
            sub_index=si,
            length=length,
            request_id=addressing.request_id,
            brs=addressing.brs,
            can_fd=addressing.can_fd,
        )
    transaction = ProtocolTransaction(
        key=key,
        correlation_key=("hop", addressing.response_id),
        request_messages=(message,),
        response_timeout_s=_RESPONSE_TIMEOUT_S,
        estimated_duration_s=(
            _FD_SINGLE_FRAGMENT_ESTIMATE_S
            + ((length - 1) // MAX_FRAGMENT_LENGTH) * _FD_ADDITIONAL_FRAGMENT_ESTIMATE_S
            if addressing.can_fd
            else _CLASSIC_STAGE_ESTIMATE_S
        ),
        response_consumer=consume,
        late_response_consumer=assembler.discard,
        late_response_guard_s=_LATE_RESPONSE_GUARD_S,
        next_transaction=following
        if isinstance(following, ProtocolTransaction)
        else None,
        next_transaction_factory=following if callable(following) else None,
        yield_after_response=following is not None,
    )
    return transaction if payload else assembler.serialize(transaction, addressing)


__all__ = [
    "SENSOR_NAMES",
    "decode_tactile_fields",
    "parse_tactile_descriptor",
    "sensor_data_chunks",
    "tactile_transaction",
]
