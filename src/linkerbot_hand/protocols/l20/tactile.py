"""L20V10 sensor type discovery and matrix/resultant reads (2026-05-28)."""

from __future__ import annotations

from dataclasses import replace

from linkerbot_transport import CANRouteKey

from ...api._readings import (
    TactileFieldDescriptor,
    TactileFieldSample,
    TactileSensorMetadata,
    TactileSensorSample,
)
from ...api.errors import ProtocolError, UnsupportedOperationError
from ...capabilities.types import DeviceCapabilities, TelemetrySemantic
from .._native import classic, fd
from ..base import (
    ProtocolTransaction,
    ResponseProgress,
    SamplePayload,
    SensorInfoResult,
)
from ..common.classic_can import build_classic_message, matching_data
from ..common.tactile import MATRIX_12X6_GUARD_S, MATRIX_12X6_TIMEOUT_S


class L20TactileReader:
    """Cache only static sensor metadata; every read owns its assembly state."""

    def __init__(self, route: CANRouteKey) -> None:
        self._route = route
        self._profile = None
        self._metadata: tuple[TactileSensorMetadata, ...] = ()

    def reset(self) -> None:
        """Re-discover the sensor after every identity/connection handshake."""
        self._profile = None
        self._metadata = ()

    @property
    def profile_known(self) -> bool:
        return self._profile is not None

    def transaction(
        self, capabilities: DeviceCapabilities, *, replay_probe: bool = False
    ) -> ProtocolTransaction:
        info = (
            self._probe(capabilities)
            if replay_probe
            else self.sensor_info_transaction(capabilities)
        )
        if isinstance(info, SensorInfoResult):
            return self._matrix_transaction(capabilities)
        return replace(
            info,
            next_transaction_factory=lambda: self._matrix_transaction(capabilities),
        )

    def sensor_info_transaction(
        self, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction | SensorInfoResult:
        telemetry = capabilities.telemetry_channel(TelemetrySemantic.FORCE)
        if telemetry is None or not telemetry.device_queried:
            raise UnsupportedOperationError(
                "L20 profile does not support tactile queries"
            )
        if self._profile is not None:
            return self._sensor_info(capabilities)
        firmware = capabilities.identity.firmware
        version = None if firmware is None else tuple(map(int, firmware.split(".")))
        if not classic.L20Tactile.needs_probe(version):
            self._profile = classic.L20Tactile()
            return self._sensor_info(capabilities)
        return self._probe(capabilities)

    def _probe(self, capabilities: DeviceCapabilities) -> ProtocolTransaction:
        def consume(message: object) -> ResponseProgress:
            data = matching_data(message, self._route)
            try:
                profile = classic.L20Tactile.decode(data or b"")
            except ValueError as error:
                raise ProtocolError(str(error)) from error
            if profile is None:
                return ResponseProgress(matched=False)
            self._profile = profile
            return ResponseProgress(
                matched=True, complete=True, result=self._sensor_info(capabilities)
            )

        return ProtocolTransaction(
            key=("read", TelemetrySemantic.FORCE),
            correlation_key=("l20_sensor_type", self._route),
            request_messages=(build_classic_message(self._route, classic.l20_probe),),
            response_timeout_s=MATRIX_12X6_TIMEOUT_S,
            estimated_duration_s=0.002,
            response_consumer=consume,
            late_response_guard_s=MATRIX_12X6_GUARD_S,
            firmware_optional=True,
        )

    def _sensor_info(self, capabilities: DeviceCapabilities) -> SensorInfoResult:
        if not self._metadata:
            telemetry = capabilities.telemetry_channel(TelemetrySemantic.FORCE)
            assert telemetry is not None
            profile = self._profile
            self._metadata = tuple(
                _metadata(index, name, profile.name, profile.resultant)
                if profile.available
                else TactileSensorMetadata(
                    index,
                    name,
                    profile.name,
                    None,
                    0,
                    0,
                    0,
                    0,
                    0,
                    False,
                    False,
                    None,
                    (),
                    0,
                )
                for index, name in enumerate(telemetry.channels, start=1)
            )
        return SensorInfoResult(self._metadata)

    def _matrix_transaction(
        self, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction:
        profile = self._profile
        try:
            requests = profile.requests()
        except RuntimeError as error:
            raise UnsupportedOperationError(str(error)) from error
        telemetry = capabilities.telemetry_channel(TelemetrySemantic.FORCE)
        assert telemetry is not None
        metadata = self._metadata
        with_resultant = profile.resultant
        # Share the native Matrix parser with periodic CAN cycles. Only turn
        # complete payloads into Python samples after the final finger.
        fingers = tuple(
            classic.Matrix(
                data[0], item.requested_rows, item.requested_columns, with_resultant
            )
            for data, item in zip(requests, metadata, strict=True)
        )
        next_transaction = None
        for payload, finger in reversed(tuple(zip(requests, fingers, strict=True))):
            final = next_transaction is None

            def consume(
                message: object, *, matrix=finger, publish: bool = final
            ) -> ResponseProgress:
                data = matching_data(message, self._route)
                if not data:
                    return ResponseProgress(matched=False)
                try:
                    complete = matrix.offer(data)
                    if complete is None:
                        return ResponseProgress(matched=False)
                    if not complete or not publish:
                        return ResponseProgress(matched=True, complete=complete)
                    sensors = tuple(
                        _sample(sensor, reader.raw())
                        for sensor, reader in zip(metadata, fingers, strict=True)
                    )
                except ValueError as error:
                    raise ProtocolError(str(error)) from error
                return ResponseProgress(
                    matched=True,
                    complete=True,
                    result=SamplePayload(
                        semantic=TelemetrySemantic.FORCE, sensors=sensors
                    ),
                )

            next_transaction = ProtocolTransaction(
                key=("read", TelemetrySemantic.FORCE),
                correlation_key=(
                    "l20_tactile",
                    self._route,
                    payload[0],
                    with_resultant,
                ),
                request_messages=(build_classic_message(self._route, payload),),
                response_timeout_s=MATRIX_12X6_TIMEOUT_S,
                estimated_duration_s=telemetry.estimated_transaction_s / len(requests),
                response_consumer=consume,
                next_transaction=next_transaction,
                yield_after_response=not final,
                late_response_guard_s=MATRIX_12X6_GUARD_S,
                firmware_optional=True,
            )
        assert next_transaction is not None
        return next_transaction


def _sample(metadata: TactileSensorMetadata, data: bytes) -> TactileSensorSample:
    fields = metadata.field_descriptors
    cells = metadata.requested_rows * metadata.requested_columns
    values = (TactileFieldSample(fields[0], tuple(data[:cells])),)
    if len(fields) > 1:
        values += (TactileFieldSample(fields[1], (fd.hop_u16(data[cells:]),)),)
    return TactileSensorSample(metadata, values)


def _metadata(
    selector: int, name: str, sensor_type: str, with_resultant: bool
) -> TactileSensorMetadata:
    fields = (TactileFieldDescriptor("fn", "uint8", 72, 0, 72),)
    if with_resultant:
        fields += (TactileFieldDescriptor("fns", "uint16", 1, 72, 2),)
    return TactileSensorMetadata(
        selected_sensor=selector,
        sensor_name=name,
        sensor_type=sensor_type,
        data_unit="count",
        data_range=255,
        maximum_rows=12,
        maximum_columns=6,
        requested_rows=12,
        requested_columns=6,
        valid_data_position_mode=False,
        rectangle_fill=True,
        descriptor_text="fn:uint8[72]" + (";fns:uint16[1]" if with_resultant else ""),
        field_descriptors=fields,
        total_data_length=74 if with_resultant else 72,
    )
