"""Small synchronized identity and generation state for ``DeviceRuntime``."""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable
from dataclasses import replace
from typing import TypeVar

from ..api._readings import ForceSample, TactileSensorMetadata
from ..api.errors import (
    ClosedError,
    DeviceNotReadyError,
    IdentityMismatchError,
    ProtocolError,
    ValidationError,
)
from ..capabilities.types import DeviceCapabilities, TelemetrySemantic
from ..protocols._native import schedule
from ..protocols.base import IdentityResult

_ResultT = TypeVar("_ResultT")


class RuntimeState:
    """Protect verified capabilities, fingerprint, and connection generation."""

    def __init__(
        self,
        declared: DeviceCapabilities,
        *,
        expected_fingerprint: Hashable | None = None,
        identity_context: str | None = None,
    ) -> None:
        if not isinstance(declared, DeviceCapabilities):
            raise ValidationError("declared must be DeviceCapabilities")
        if expected_fingerprint is not None:
            try:
                hash(expected_fingerprint)
            except TypeError as error:
                raise ValidationError(
                    "expected_fingerprint must be hashable"
                ) from error
        if identity_context is not None and (
            not isinstance(identity_context, str) or not identity_context
        ):
            raise ValidationError("identity_context must be a non-empty str or None")
        self._lock = threading.Lock()
        self._declared = declared
        self._capabilities = declared
        # Discovery can pin identity before the first connection. This does not
        # verify capabilities or admit work until open completes its baseline.
        self._fingerprint: Hashable | None = expected_fingerprint
        self._identity_context = identity_context
        self._connection = schedule.ConnectionAdmission()

    @property
    def declared(self) -> DeviceCapabilities:
        return self._declared

    def capabilities(self) -> DeviceCapabilities:
        with self._lock:
            return self._capabilities

    def generation(self) -> int:
        with self._lock:
            return self._connection.generation

    def next_generation(self) -> int:
        with self._lock:
            return self._connection.next_generation

    def ready(self) -> bool:
        with self._lock:
            return self._connection.ready

    def admitting(self) -> bool:
        with self._lock:
            return self._connection.admitting

    def run_if_admitting(
        self,
        action: Callable[[], _ResultT],
        *,
        error: DeviceNotReadyError,
    ) -> _ResultT:
        """Run one admission-sensitive action under the lifecycle lock."""

        with self._lock:
            if not self._connection.admitting:
                raise error
            return action()

    def stop_admission(self, expected_generation: int | None = None) -> None:
        """Synchronously prevent new work before the actor ends a generation."""

        with self._lock:
            if expected_generation is not None and (
                not self._connection.admitting
                or expected_generation != self._connection.generation
            ):
                raise DeviceNotReadyError(
                    "configuration belongs to an inactive connection"
                )
            self._connection.stop_admission()

    def begin_open(self) -> None:
        """Allow initialization only after the previous close has completed."""
        with self._lock:
            self._connection.begin_open()

    def begin_close(self) -> None:
        """Prevent a concurrent initializer from reopening admission."""
        with self._lock:
            self._connection.begin_close()

    def validate_identity(self, identity: IdentityResult, *, recovery: bool) -> None:
        """Reject a wrong model, side, or replacement physical device."""

        if not isinstance(identity, IdentityResult):
            raise ProtocolError("identity transaction returned an invalid result")
        capabilities = identity.capabilities
        if capabilities.model != self._declared.model:
            raise IdentityMismatchError(
                f"expected {self._declared.model}, got {capabilities.model}",
                operation="open" if not recovery else "recover",
                model=self._declared.model,
                generation=self.generation(),
            )
        if capabilities.protocol is not self._declared.protocol:
            raise IdentityMismatchError(
                "connected device protocol does not match configuration",
                operation="open" if not recovery else "recover",
                model=self._declared.model,
                generation=self.generation(),
            )
        if capabilities.side is not self._declared.side:
            raise IdentityMismatchError(
                "connected device side does not match configuration",
                operation="open" if not recovery else "recover",
                model=self._declared.model,
                generation=self.generation(),
            )
        if (
            identity.device_info.model != capabilities.model
            or identity.device_info.side is not capabilities.side
        ):
            raise ProtocolError("identity profile and device info disagree")
        with self._lock:
            if (
                self._fingerprint is not None
                and self._fingerprint != identity.fingerprint
            ):
                raise IdentityMismatchError(
                    "connected physical device fingerprint changed"
                    + (
                        f" on {self._identity_context}"
                        if self._identity_context is not None
                        else ""
                    )
                    + f": expected {self._fingerprint!r}, got {identity.fingerprint!r}",
                    operation="recover" if recovery else "open",
                    model=self._declared.model,
                    generation=self._connection.generation,
                )

    def commit_identity(
        self,
        identity: IdentityResult,
        *,
        generation: int,
        activate: Callable[[], None],
    ) -> None:
        """Atomically expose a verified profile only after baseline completion."""

        if type(generation) is not int or generation <= 0:
            raise ValidationError("generation must be a positive int")
        with self._lock:
            if self._connection.closing:
                raise ClosedError("device runtime is closing")
            if generation != self._connection.next_generation:
                raise ProtocolError("stale connection initialization")
            # No I/O or worker joins here. Close takes this same short lock
            # before shutting down queues, so activation cannot overtake it.
            activate()
            self._capabilities = identity.capabilities
            if self._fingerprint is None:
                self._fingerprint = identity.fingerprint
            self._connection.commit()

    def mark_not_ready(self) -> None:
        with self._lock:
            self._connection.invalidate()

    def observe_force_sample(self, sample: ForceSample) -> DeviceCapabilities:
        """Publish descriptor evidence only for the active generation."""
        if sample.matrix_shapes:
            with self._lock:
                if not self._connection.active(sample.meta.connection_generation):
                    raise DeviceNotReadyError(
                        "tactile sample belongs to an inactive generation"
                    )
                force = self._capabilities.telemetry_channel(TelemetrySemantic.FORCE)
                shapes = sample.matrix_shapes
                if (
                    force is not None
                    and force.max_matrix_cells is not None
                    and force.matrix_shapes != shapes
                ):
                    self._capabilities = replace(
                        self._capabilities,
                        telemetry=tuple(
                            replace(channel, matrix_shapes=shapes)
                            if channel is force
                            else channel
                            for channel in self._capabilities.telemetry
                        ),
                    )
                return self._capabilities
        return self.observe_sensor_metadata(
            sample.sensor_metadata,
            generation=sample.meta.connection_generation,
        )

    def observe_sensor_metadata(
        self, metadata: tuple[TactileSensorMetadata, ...], *, generation: int
    ) -> DeviceCapabilities:
        """Share one immutable descriptor snapshot with force and info readers."""
        with self._lock:
            if not self._connection.active(generation):
                raise DeviceNotReadyError(
                    "sensor information belongs to an inactive generation"
                )
            if metadata and metadata != self._capabilities.tactile_sensors:
                self._capabilities = replace(
                    self._capabilities, tactile_sensors=metadata
                )
            return self._capabilities

    def mark_firmware_unsupported_telemetry(
        self,
        semantic: TelemetrySemantic,
    ) -> DeviceCapabilities:
        """Record one runtime-discovered firmware limitation atomically."""

        if not isinstance(semantic, TelemetrySemantic):
            raise ValidationError("semantic must be TelemetrySemantic")
        with self._lock:
            if not self._connection.ready:
                raise DeviceNotReadyError(
                    "cannot update capabilities for an inactive connection",
                    model=self._declared.model,
                    generation=self._connection.generation,
                )
            if self._capabilities.telemetry_channel(semantic) is None:
                raise ProtocolError(
                    f"cannot disable undeclared telemetry {semantic.value}"
                )
            if semantic in self._capabilities.firmware_unsupported_telemetry:
                return self._capabilities
            self._capabilities = replace(
                self._capabilities,
                firmware_unsupported_telemetry=(
                    *self._capabilities.firmware_unsupported_telemetry,
                    semantic,
                ),
            )
            return self._capabilities


__all__ = ["RuntimeState"]
