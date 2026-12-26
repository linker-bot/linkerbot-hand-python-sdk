"""Range-aware HOP response assembly and device-error classification."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import can

from ...api.enums import DataOrigin
from ...api.errors import ProtocolError, UnsupportedFirmwareError
from ...capabilities.types import CommandSemantic, DeviceCapabilities, TelemetrySemantic
from .._native import fd
from ..base import ProtocolTransaction, ResponseProgress, SamplePayload
from .framing import (
    HOPAddressing,
    _AssembledRange,
    build_read_message,
    build_write_message,
    matching_response_data,
)


class HOPRangeAssembler:
    """Assemble one serialized HOP object range by absolute sub-index."""

    def __init__(
        self,
        main_index: int,
        *,
        sub_index: int,
        length: int,
        rts: bool,
        response_id: int,
        object_unavailable_is_unsupported: bool = False,
    ) -> None:
        self._response_id = response_id
        self._object_unavailable_is_unsupported = object_unavailable_is_unsupported
        self._native = fd.HOPRange(main_index, sub_index, length, rts)

    def consume(self, message: object) -> tuple[bool, bytes | None]:
        """Return ``(matched, complete_payload)`` for one routed message."""

        data = matching_response_data(message, self._response_id)
        if data is None:
            return False, None
        try:
            return self._native.offer(
                data,
                self._object_unavailable_is_unsupported,
                isinstance(message, _AssembledRange),
            )
        except fd.HOPUnsupported as exc:
            raise UnsupportedFirmwareError(str(exc)) from exc
        except ValueError as exc:
            raise ProtocolError(str(exc)) from exc

    def discard(self, message: object) -> ResponseProgress:
        """Drain a late reply without running identity, mapping or cache callbacks."""
        matched, payload = self.consume(message)
        return ResponseProgress(matched=matched, complete=payload is not None)

    def classic_requests(
        self, request_id: int, payload: bytes = b""
    ) -> tuple[can.Message, ...]:
        frames = (
            self._native.classic_writes(payload)
            if payload
            else self._native.classic_reads()
        )
        return tuple(
            can.Message(
                arbitration_id=request_id, is_extended_id=False, data=data, check=True
            )
            for data in frames
        )

    def serialize(
        self, transaction: ProtocolTransaction, addressing: HOPAddressing
    ) -> ProtocolTransaction:
        """Classic CAN advances per ACK, but only publishes a complete object."""
        if addressing.can_fd:
            return transaction
        write = transaction.response_acknowledges_command
        requests = (
            transaction.request_messages
            if write
            else self.classic_requests(addressing.request_id)
        )
        if len(requests) == 1:
            return transaction

        def stage(index: int) -> ProtocolTransaction:
            final = index + 1 == len(requests)

            def consume(response: object, *, late: bool = False) -> ResponseProgress:
                data = matching_response_data(response, self._response_id)
                if data is None:
                    return ResponseProgress(matched=False)
                try:
                    matched, complete, frame = self._native.offer_classic(
                        index, data, self._object_unavailable_is_unsupported
                    )
                except fd.HOPUnsupported as error:
                    raise UnsupportedFirmwareError(str(error)) from error
                except ValueError as error:
                    raise ProtocolError(str(error)) from error
                if complete and final and not late:
                    if frame is None:
                        raise ProtocolError("serialized HOP read omitted object bytes")
                    return transaction.consume(
                        _AssembledRange(self._response_id, frame)
                    )
                return ResponseProgress(
                    matched=matched,
                    complete=complete,
                    acknowledged=complete and write and not late,
                )

            return replace(
                transaction,
                request_messages=(requests[index],),
                estimated_duration_s=transaction.estimated_duration_s / len(requests),
                response_consumer=consume,
                late_response_consumer=lambda message: consume(message, late=True),
                next_transaction=transaction.next_transaction
                if final
                else stage(index + 1),
                next_transaction_factory=transaction.next_transaction_factory
                if final
                else None,
                yield_after_response=transaction.yield_after_response
                if final
                else False,
            )

        return stage(0)


def byte_vector(
    key: tuple,
    addressing: HOPAddressing,
    capabilities: DeviceCapabilities,
    mi: int,
    rts: bool,
    size: int,
    decode: Callable[[bytes], tuple[int, ...]],
    *,
    decode_statuses: Callable | None = None,
    payload: bytes = b"",
    following: ProtocolTransaction | None = None,
    ranges: list[bytes] | None = None,
) -> ProtocolTransaction | SamplePayload:
    """Adapt a complete native V25/V36 object to a Python response or plan."""
    write = bool(payload)
    semantic = TelemetrySemantic.ANGLES if write else key[1]

    def sample(data: bytes) -> SamplePayload:
        raw = decode(data)
        return SamplePayload(
            semantic=semantic,
            raw=raw,
            origin=DataOrigin.DEVICE_COMMAND_FEEDBACK
            if write
            else DataOrigin.DEVICE_CONFIG_RESPONSE
            if rts
            else DataOrigin.DEVICE_RESPONSE,
            fault_statuses=decode_statuses(raw) if decode_statuses else (),
        )._with_checked_range(capabilities)

    if ranges is not None:
        # A successful native poll has already run the response-gated chain.
        # Do not rebuild any of its messages, callbacks or transaction stages.
        return sample(fd.hop_collect(mi, rts, size, ranges))

    assembler = HOPRangeAssembler(
        mi, sub_index=0, length=size, rts=rts, response_id=addressing.response_id
    )

    def consume(message: object) -> ResponseProgress:
        matched, data = assembler.consume(message)
        if data is None:
            return ResponseProgress(matched=matched)
        return ResponseProgress(
            matched=True,
            complete=True,
            acknowledged=write,
            result=sample(data)
            if not write or key[1] is CommandSemantic.ANGLES
            else None,
        )

    if write and not addressing.can_fd:
        requests = assembler.classic_requests(addressing.request_id, payload)
    else:
        build = build_write_message if write else build_read_message
        requests = (
            build(
                mi,
                sub_index=0,
                rts=rts,
                request_id=addressing.request_id,
                brs=addressing.brs,
                can_fd=addressing.can_fd,
                **({"payload": payload} if write else {"length": size}),
            ),
        )
    transaction = ProtocolTransaction(
        key=key,
        correlation_key=("hop", addressing.response_id),
        request_messages=requests,
        response_timeout_s=0.1,
        estimated_duration_s=0.003 * len(requests)
        if write
        else capabilities.telemetry_channel(semantic).estimated_transaction_s,
        response_consumer=consume,
        response_acknowledges_command=write,
        late_response_consumer=assembler.discard,
        late_response_guard_s=0.01,
        next_transaction=following,
    )
    return assembler.serialize(transaction, addressing)


__all__ = ["HOPRangeAssembler", "byte_vector"]
