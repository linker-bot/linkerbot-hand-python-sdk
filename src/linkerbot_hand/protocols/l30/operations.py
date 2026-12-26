"""ACK-gated L30 enable, disable, and zero-calibration operations."""

from __future__ import annotations

from ...api.errors import UnsupportedOperationError
from ...capabilities.types import DeviceCapabilities
from .._native import fd
from ..base import ProtocolTransaction, ResponseProgress
from .codec import decode_ack
from .framing import build_request, matching_response_data


def operation_transaction(
    operation: str,
    capabilities: DeviceCapabilities,
    *,
    node_id: int,
    host_id: int,
) -> ProtocolTransaction:
    """Build one supported operation without exposing its internal stages."""

    if not getattr(capabilities.operations, operation, False):
        raise UnsupportedOperationError(f"L30 does not support {operation}")
    try:
        steps = fd.l30_control_sequence(operation)
    except ValueError as exc:
        raise UnsupportedOperationError(f"L30 does not support {operation}") from exc
    following = None
    for key, parent, command, payload, dlc in reversed(steps):
        following = _ack_transaction(
            key,
            parent=parent,
            subcommand=command,
            node_id=node_id,
            host_id=host_id,
            payload=payload,
            dlc=dlc,
            next_transaction=following,
        )
    assert following is not None
    return following


def _ack_transaction(
    key: str,
    *,
    parent: int,
    subcommand: int,
    node_id: int,
    host_id: int,
    payload: bytes = b"",
    dlc: int | None = None,
    next_transaction: ProtocolTransaction | None = None,
) -> ProtocolTransaction:
    def consume(message: object) -> ResponseProgress:
        data = matching_response_data(
            message,
            parent=parent,
            subcommand=subcommand,
            write=True,
            node_id=node_id,
            host_id=host_id,
        )
        if data is None:
            return ResponseProgress(matched=False)
        decode_ack(data)
        return ResponseProgress(
            matched=True,
            complete=True,
            acknowledged=True,
        )

    return ProtocolTransaction(
        key=("operation", key),
        correlation_key=("l30_write", node_id, parent, subcommand),
        request_messages=(
            build_request(
                parent=parent,
                subcommand=subcommand,
                write=True,
                payload=payload,
                dlc=dlc,
                node_id=node_id,
                host_id=host_id,
            ),
        ),
        response_timeout_s=0.1,
        estimated_duration_s=0.004,
        response_consumer=consume,
        response_acknowledges_command=True,
        late_response_guard_s=0.01,
        next_transaction=next_transaction,
    )


__all__ = ["operation_transaction"]
