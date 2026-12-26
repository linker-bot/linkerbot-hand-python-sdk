"""Six-axis HOP backend with one FD range or bounded classic CAN ranges."""

from __future__ import annotations

from linkerbot_transport import _native

from ...api._readings import RawNumber
from ...api.enums import DataOrigin, HandSide
from ...api.errors import ProtocolError, UnsupportedOperationError
from ...capabilities.types import CommandSemantic, DeviceCapabilities, TelemetrySemantic
from .._native import fd
from ..base import ProtocolTransaction, ResponseProgress, SamplePayload
from .backend import HOPBackend
from .framing import (
    HOPAddressing,
    build_read_message,
    build_write_message,
)
from .identity import identity_transaction
from .objects import decode_fault_statuses
from .response import HOPRangeAssembler

# The order here is public API order, independent of logical wire position.
POSITIONS = fd.hop_six_positions
_COMMANDS, _READS = fd.hop_six_profile()


def vector_transaction(
    main_index: int,
    rts: bool,
    addressing: HOPAddressing,
    capabilities: DeviceCapabilities,
    *,
    semantic: TelemetrySemantic | None = None,
    values: tuple[RawNumber, ...] | None = None,
    ranges: list[bytes] | None = None,
) -> ProtocolTransaction | SamplePayload:
    """Use one FD range, or classic ranges fitting whole values in five bytes."""

    def sample(raw: tuple[int, ...]) -> SamplePayload:
        return SamplePayload(
            semantic=semantic,
            raw=raw,
            origin=DataOrigin.DEVICE_COMMAND_FEEDBACK
            if values is not None
            else DataOrigin.DEVICE_CONFIG_RESPONSE
            if rts
            else DataOrigin.DEVICE_RESPONSE,
            fault_statuses=decode_fault_statuses(raw)
            if semantic is TelemetrySemantic.FAULTS
            else (),
        )._with_checked_range(capabilities)

    if ranges is not None:
        return sample(fd.hop_six_collect(main_index, rts, addressing.can_fd, ranges))
    width = fd.hop_six_width(main_index)
    received = bytearray(10 * width)
    encoded = b""
    if values is not None:
        encoded = fd.hop_six_encode(values, width)
    spans = fd.hop_six_spans(width, addressing.can_fd)

    def stage(index: int) -> ProtocolTransaction:
        start, count = spans[index]
        offset = (start - 5) * width
        assembler = HOPRangeAssembler(
            main_index,
            sub_index=start * width,
            length=count * width,
            rts=rts,
            response_id=addressing.response_id,
        )
        if values is None:
            message = build_read_message(
                main_index,
                sub_index=start * width,
                length=count * width,
                rts=rts,
                request_id=addressing.request_id,
                brs=addressing.brs,
                can_fd=addressing.can_fd,
            )
        else:
            payload = encoded[offset : offset + count * width]
            message = build_write_message(
                main_index,
                sub_index=start * width,
                payload=payload,
                rts=rts,
                request_id=addressing.request_id,
                brs=addressing.brs,
                can_fd=addressing.can_fd,
            )

        def consume(message: object) -> ResponseProgress:
            matched, complete = assembler.consume(message)
            if complete is None:
                return ResponseProgress(matched=matched)
            received[offset : offset + count * width] = complete
            result = None
            if index == len(spans) - 1 and semantic is not None:
                result = sample(fd.hop_six_decode(bytes(received), width))
            return ResponseProgress(
                matched=True,
                complete=True,
                result=result,
                acknowledged=values is not None,
            )

        return ProtocolTransaction(
            key=("hop_vector", main_index, rts),
            correlation_key=("hop", addressing.response_id),
            request_messages=(message,),
            response_timeout_s=0.1,
            estimated_duration_s=0.004,
            response_consumer=consume,
            response_acknowledges_command=values is not None,
            late_response_guard_s=0.01,
            next_transaction=stage(index + 1) if index + 1 < len(spans) else None,
        )

    return stage(0)


class HOPSixAxisBackend(HOPBackend):
    """Reuse shared HOP identity/sensors and override model-specific objects."""

    def __init__(
        self,
        model: str,
        side: HandSide,
        *,
        request_id: int | None = None,
        brs: bool = False,
        can_fd: bool = True,
    ) -> None:
        if request_id is None:
            # Resolve metadata without opening a session or taking over user I/O.
            request_id = _native.HandRuntimeConfig(
                model, side.value, "hop", "metadata", can_fd, None
            ).request_id
        super().__init__(
            side,
            request_id=request_id,
            brs=brs,
            can_fd=can_fd,
        )
        self._model = model
        self._legacy_hop_ack = _native.hand_profiles[model]["hop_l6"]

    def identity_transaction(
        self, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction:
        if capabilities.model != self._model or capabilities.side is not self._side:
            raise ProtocolError("HOP capability identity changed")
        if not capabilities.identity.verified:
            self._sensor_metadata.clear()
            self._identity_fingerprint = None
        return identity_transaction(
            capabilities, self._addressing, on_identity=self._observe_identity
        )

    def command_transaction(
        self,
        semantic: CommandSemantic,
        values: tuple[RawNumber, ...],
        capabilities: DeviceCapabilities,
    ) -> ProtocolTransaction:
        command = capabilities.command(semantic)
        if command is None or semantic not in _COMMANDS:
            raise UnsupportedOperationError(
                f"{self._model} HOP does not support {semantic.value}"
            )
        if len(values) != 6 or any(
            type(v) is not int or not command.range_for(n).contains(v)
            for n, v in enumerate(values)
        ):
            raise ProtocolError(
                "HOP six-axis commands require six raw integers in 0..255"
            )
        mi, rts = _COMMANDS[semantic]
        return vector_transaction(
            mi,
            rts,
            self._addressing,
            capabilities,
            values=values,
            semantic=TelemetrySemantic.ANGLES
            if semantic is CommandSemantic.ANGLES
            else None,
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
        if capabilities.telemetry_channel(semantic) is None or semantic not in _READS:
            raise UnsupportedOperationError(
                f"{self._model} HOP does not support {semantic.value}"
            )
        mi, rts = _READS[semantic]
        return vector_transaction(
            mi, rts, self._addressing, capabilities, semantic=semantic, ranges=ranges
        )

    def operation_transaction(
        self, operation: str, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction:
        if operation != "save_parameters":
            raise UnsupportedOperationError(
                f"{self._model} HOP does not support {operation}"
            )
        from .management import save_transaction

        return save_transaction(self._addressing, legacy_ack=self._legacy_hop_ack)

    def can_configuration_transaction(self) -> ProtocolTransaction:
        from .management import configuration_transaction

        return configuration_transaction(self._addressing)

    def can_configuration_write(
        self, sub_index: int, payload: bytes
    ) -> ProtocolTransaction:
        from .management import configuration_write

        return configuration_write(
            self._addressing, sub_index, payload, legacy_brs=self._legacy_hop_ack
        )


__all__ = ["POSITIONS", "HOPSixAxisBackend", "vector_transaction"]
