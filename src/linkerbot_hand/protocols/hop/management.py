"""HOP 0x35 configuration reads and single-frame reconfiguration writes."""

from ...api.can_configuration import CANConfiguration
from ...api.errors import ProtocolError
from .._native import fd
from ..base import ProtocolTransaction, ResponseProgress
from .framing import HOPAddressing, build_read_message, build_write_message
from .response import HOPRangeAssembler


def configuration_transaction(addressing: HOPAddressing) -> ProtocolTransaction:
    reader = fd.HOPCanReader()
    spans = fd.hop_config_spans

    def stage(index: int) -> ProtocolTransaction:
        start, count = spans[index]
        assembler = HOPRangeAssembler(
            fd.hop_config_mi,
            sub_index=start,
            length=count,
            rts=True,
            response_id=addressing.response_id,
        )

        def consume(message: object) -> ResponseProgress:
            matched, complete = assembler.consume(message)
            if complete is None:
                return ResponseProgress(matched=matched)
            try:
                parsed = reader.offer(index, complete)
            except RuntimeError as error:
                raise ProtocolError(str(error)) from error
            result = None if parsed is None else CANConfiguration(*parsed)
            return ResponseProgress(matched=True, complete=True, result=result)

        return ProtocolTransaction(
            key=("hop_can_configuration", index),
            correlation_key=("hop", addressing.response_id),
            request_messages=(
                build_read_message(
                    fd.hop_config_mi,
                    sub_index=start,
                    length=count,
                    rts=True,
                    request_id=addressing.request_id,
                    brs=addressing.brs,
                    can_fd=addressing.can_fd,
                ),
            ),
            response_timeout_s=0.1,
            estimated_duration_s=0.003,
            response_consumer=consume,
            late_response_guard_s=0.01,
            late_response_consumer=assembler.discard,
            next_transaction_factory=(lambda: stage(index + 1))
            if index + 1 < len(spans)
            else None,
        )

    return stage(0)


def configuration_write(
    addressing: HOPAddressing,
    sub_index: int,
    payload: bytes,
    *,
    legacy_brs: bool = False,
) -> ProtocolTransaction:
    """Dispatch only: applying a new route can prevent an old-route ACK."""
    try:
        rts = fd.hop_can_write_rts(sub_index, payload, legacy_brs)
    except (RuntimeError, TypeError) as error:
        raise ProtocolError("invalid HOP CAN configuration write") from error
    return ProtocolTransaction(
        key=("hop_can_write", sub_index),
        correlation_key=("hop", addressing.response_id),
        request_messages=(
            build_write_message(
                fd.hop_config_mi,
                sub_index=sub_index,
                payload=payload,
                rts=rts,
                request_id=addressing.request_id,
                brs=addressing.brs,
                can_fd=addressing.can_fd,
            ),
        ),
        response_timeout_s=0,
        estimated_duration_s=0.003,
    )


def save_transaction(
    addressing: HOPAddressing, *, legacy_ack: bool = False
) -> ProtocolTransaction:
    assembler = HOPRangeAssembler(
        fd.hop_config_mi,
        sub_index=fd.hop_save_si,
        length=1,
        rts=legacy_ack,
        response_id=addressing.response_id,
    )

    def consume(message: object) -> ResponseProgress:
        matched, data = assembler.consume(message)
        if data is not None:
            try:
                fd.hop_save_response(data, legacy_ack)
            except RuntimeError as error:
                raise ProtocolError(str(error)) from error
        return ResponseProgress(
            matched=matched, complete=data is not None, acknowledged=data is not None
        )

    return ProtocolTransaction(
        key=("hop_save",),
        correlation_key=("hop", addressing.response_id),
        request_messages=(
            build_write_message(
                fd.hop_config_mi,
                sub_index=fd.hop_save_si,
                payload=b"\x01",
                rts=legacy_ack,
                request_id=addressing.request_id,
                brs=addressing.brs,
                can_fd=addressing.can_fd,
            ),
        ),
        response_timeout_s=0.2,
        estimated_duration_s=0.005,
        response_consumer=consume,
        late_response_consumer=assembler.discard,
        response_acknowledges_command=True,
        late_response_guard_s=0.01,
    )
