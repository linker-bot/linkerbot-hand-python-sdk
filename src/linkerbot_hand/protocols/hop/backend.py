"""Shared HOP endpoint state, identity, baseline and sensor handling."""

from __future__ import annotations

from linkerbot_transport import CANRouteKey

from ...api._readings import TactileSensorMetadata
from ...api.enums import HandSide
from ...api.errors import ProtocolError, ValidationError
from ...capabilities.types import (
    DeviceCapabilities,
    TelemetrySemantic,
)
from .._native import baseline
from ..base import IdentityResult, ProtocolTransaction, SamplePayload, SensorInfoResult
from .framing import HOPAddressing, response_route
from .identity import identity_transaction
from .sensors import sensor_info_transaction, sensor_poll_sample, tactile_transaction


class HOPBackend:
    """Model-independent HOP mechanics; subclasses define joint object layout."""

    def __init__(
        self,
        side: HandSide,
        *,
        request_id: int,
        brs: bool = False,
        can_fd: bool = True,
        tactile_batch_reads: bool = False,
    ) -> None:
        if side not in {HandSide.LEFT, HandSide.RIGHT}:
            raise ProtocolError("HOP protocol requires a left or right side")
        self._side = side
        if type(tactile_batch_reads) is not bool:
            raise ValidationError("tactile_batch_reads must be bool")
        self._tactile_batch_reads = tactile_batch_reads
        if type(request_id) is not int:
            raise ValidationError("HOP request_id must be int")
        self._addressing = HOPAddressing(request_id, request_id | 0x400, brs, can_fd)
        # Retain the original O30 arbitration tag for compatibility; every
        # HOP model uses this same physical address key.
        self._endpoint_id = (
            "o30",
            self._addressing.request_id,
            self._addressing.response_id,
        )
        self._route_keys = (response_route(self._addressing.response_id),)
        self._sensor_metadata: dict[int, TactileSensorMetadata] = {}
        self._identity_fingerprint: object | None = None

    @property
    def endpoint_id(self) -> tuple[str, int, int]:
        """Return the physical HOP endpoint used for TX arbitration."""

        return self._endpoint_id

    @property
    def route_keys(self) -> tuple[CANRouteKey, ...]:
        """Return the exact standard response-ID route."""

        return self._route_keys

    def identity_transaction(
        self,
        capabilities: DeviceCapabilities,
    ) -> ProtocolTransaction:
        """Build the response-gated field-wise identity read."""

        if capabilities.side is not self._side:
            raise ProtocolError("HOP capability side changed after backend creation")
        # Initialization always supplies the unverified declared profile;
        # same-generation get_device_info() supplies the verified profile.
        if not capabilities.identity.verified:
            self._sensor_metadata.clear()
            self._identity_fingerprint = None
        return identity_transaction(
            capabilities, self._addressing, on_identity=self._observe_identity
        )

    def _observe_identity(self, identity: IdentityResult) -> None:
        if identity.fingerprint != self._identity_fingerprint:
            self._sensor_metadata.clear()
        self._identity_fingerprint = identity.fingerprint

    def baseline_semantics(
        self,
        capabilities: DeviceCapabilities,
    ) -> tuple[TelemetrySemantic, ...]:
        """Return motion, fault, and safety configuration required before ready."""

        stall = capabilities.stall_protection
        channels = baseline(
            capabilities.model,
            hop=True,
            thresholds=stall is not None and stall.threshold is not None,
        )
        for semantic in channels:
            telemetry = capabilities.telemetry_channel(semantic)
            if telemetry is None or not telemetry.device_queried:
                raise ProtocolError(
                    f"HOP baseline semantic {semantic.value} is not queryable"
                )
        return channels

    def sensor_info_transaction(
        self, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction | SensorInfoResult:
        return sensor_info_transaction(
            capabilities, self._addressing, metadata_cache=self._sensor_metadata
        )

    @property
    def sensor_metadata_ready(self) -> bool:
        return len(self._sensor_metadata) == 5

    def invalidate_sensor_metadata(self) -> None:
        self._sensor_metadata.clear()

    def sensor_poll_sample(self, ranges: list[bytes]) -> SamplePayload:
        if not self.sensor_metadata_ready:
            raise ProtocolError("HOP sensor profile needs discovery")
        return sensor_poll_sample(
            tuple(self._sensor_metadata.values()),
            self._tactile_batch_reads and self._addressing.can_fd,
            ranges,
        )

    def sensor_poll_options(self, capabilities: DeviceCapabilities):
        address = self._addressing
        return (
            address.request_id,
            address.can_fd,
            address.brs,
            capabilities.identity.firmware == "1.0.0",
            self._tactile_batch_reads,
        )

    def sensor_transaction(
        self, capabilities: DeviceCapabilities, *, replay_discovery: bool = False
    ) -> ProtocolTransaction:
        """Read descriptor-based force data with endpoint-scoped metadata."""
        return tactile_transaction(
            capabilities,
            self._addressing,
            metadata_cache=self._sensor_metadata,
            batch_reads=self._tactile_batch_reads,
            replay_discovery=replay_discovery,
        )

    def decode_report(
        self,
        message: object,
        capabilities: DeviceCapabilities,
    ) -> tuple[SamplePayload, ...]:
        """Ignore unsolicited traffic; the profile uses explicit HOP queries."""

        del message, capabilities
        return ()


__all__ = ["HOPBackend"]
