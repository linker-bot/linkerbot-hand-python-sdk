"""A30 byte objects with separate actual-state and set-point views."""

from dataclasses import replace

from ...api._readings import RawNumber
from ...api.enums import HandSide
from ...api.errors import ProtocolError, UnsupportedOperationError, ValidationError
from ...capabilities.types import CommandSemantic, DeviceCapabilities, TelemetrySemantic
from .._native import fd
from ..base import IdentityResult, ProtocolTransaction, ResponseProgress, SamplePayload
from ..hop.backend import HOPBackend
from ..hop.framing import build_read_message
from ..hop.response import HOPRangeAssembler, byte_vector
from .codec import (
    COMMANDS,
    MAPPING,
    READS,
    WIRE_SLOT_COUNT,
    decode_fault_statuses,
    wire_slots,
)


class A30ProtocolBackend(HOPBackend):
    """Use documented 36-slot objects, never the deployed O30 compact layout."""

    def __init__(
        self,
        side: HandSide,
        *,
        request_id: int | None = None,
        brs: bool = False,
        can_fd: bool = True,
    ) -> None:
        if request_id is None:
            raise ValidationError("A30 preview requires an explicit hop_request_id")
        super().__init__(side, request_id=request_id, brs=brs, can_fd=can_fd)
        self._mapping_verified = False

    def identity_transaction(
        self, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction:
        # Mapping is mutable device configuration. Verify it on every identity
        # read and connection; unsupported remapping must never move wrong joints.
        if not capabilities.identity.verified:
            self._mapping_verified = False
        return self._append_mapping_check(super().identity_transaction(capabilities))

    def _observe_identity(self, identity: IdentityResult) -> None:
        # A different device or firmware cannot inherit the previous mapping check.
        if identity.fingerprint != self._identity_fingerprint:
            self._mapping_verified = False
        super()._observe_identity(identity)

    def _append_mapping_check(
        self, transaction: ProtocolTransaction
    ) -> ProtocolTransaction:
        def next_stage() -> ProtocolTransaction:
            following = transaction.build_next_transaction()
            return (
                self._mapping_transaction()
                if following is None
                else self._append_mapping_check(following)
            )

        return replace(
            transaction, next_transaction=None, next_transaction_factory=next_stage
        )

    def _mapping_transaction(self) -> ProtocolTransaction:
        assembler = HOPRangeAssembler(
            0,
            sub_index=MAPPING,
            length=1,
            rts=True,
            response_id=self._addressing.response_id,
        )

        def consume(message: object) -> ResponseProgress:
            matched, complete = assembler.consume(message)
            if complete is None:
                return ResponseProgress(matched=matched)
            self._mapping_verified = False
            try:
                fd.a30_check_mapping(complete)
            except ValueError as exc:
                raise UnsupportedOperationError(str(exc)) from exc
            self._mapping_verified = True
            return ResponseProgress(matched=True, complete=True)

        return ProtocolTransaction(
            key=("identity", "A30", "mapping"),
            correlation_key=("hop", self._addressing.response_id),
            request_messages=(
                build_read_message(
                    0,
                    sub_index=MAPPING,
                    length=1,
                    rts=True,
                    request_id=self._addressing.request_id,
                    brs=self._addressing.brs,
                    can_fd=self._addressing.can_fd,
                ),
            ),
            response_timeout_s=0.1,
            estimated_duration_s=0.003,
            response_consumer=consume,
            late_response_consumer=assembler.discard,
            late_response_guard_s=0.01,
        )

    def read_transaction(
        self,
        semantic: TelemetrySemantic,
        capabilities: DeviceCapabilities,
        *,
        ranges: list[bytes] | None = None,
    ) -> ProtocolTransaction | SamplePayload:
        if semantic is TelemetrySemantic.FORCE:
            return self.sensor_transaction(capabilities)
        channel = capabilities.telemetry_channel(semantic)
        if channel is None or not channel.device_queried or semantic not in READS:
            raise UnsupportedOperationError(f"A30 has no query for {semantic.value}")
        self._require_physical_mapping()
        mi, rts = READS[semantic]
        slots = wire_slots(channel.channels)
        return byte_vector(
            ("read", semantic),
            self._addressing,
            capabilities,
            mi,
            rts,
            WIRE_SLOT_COUNT,
            lambda data: fd.decode_v36(data, slots),
            decode_statuses=decode_fault_statuses
            if semantic is TelemetrySemantic.FAULTS
            else None,
            ranges=ranges,
        )

    def command_transaction(
        self,
        semantic: CommandSemantic,
        values: tuple[RawNumber, ...],
        capabilities: DeviceCapabilities,
    ) -> ProtocolTransaction:
        channel = capabilities.command(semantic)
        if channel is None or semantic not in COMMANDS:
            raise UnsupportedOperationError(f"A30 has no command for {semantic.value}")
        self._require_physical_mapping()
        if len(values) != len(channel.channels) or any(
            type(value) is not int or not channel.range_for(index).contains(value)
            for index, value in enumerate(values)
        ):
            raise ProtocolError(
                "A30 vector requires one unsigned byte per installed joint"
            )
        slots = wire_slots(channel.channels)
        payload = fd.encode_v36(slots, values)
        mi, rts = COMMANDS[semantic]
        return byte_vector(
            ("command", semantic),
            self._addressing,
            capabilities,
            mi,
            rts,
            WIRE_SLOT_COUNT,
            lambda data: fd.decode_v36(data, slots),
            payload=payload,
        )

    def operation_transaction(
        self, operation: str, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction:
        raise UnsupportedOperationError(f"A30 preview does not declare {operation}")

    @property
    def mapping_verified(self) -> bool:
        return self._mapping_verified

    def _require_physical_mapping(self) -> None:
        if not self._mapping_verified:
            raise UnsupportedOperationError(
                "A30 joint mapping has not been verified as disabled; "
                "retry get_device_info() or reopen the device"
            )
