"""Read-only, bounded register-profile recognition on an RTU bus."""

from __future__ import annotations

from functools import partial
from typing import cast

from linkerbot_transport import MessageTransport, SendOutcome, _native
from linkerbot_transport import TimeoutError as TransportTimeout
from linkerbot_transport.modbus import (
    ModbusExceptionError,
    ModbusRequest,
    ModbusResponse,
    ModbusRouteKey,
)

from ..api.enums import TransportKind
from ..api.errors import ProtocolError
from ..protocols.modbus.identity import project_identity
from . import _budget
from .contracts import (
    DiscoveryAddress,
    DiscoveryCandidate,
    DiscoveryChannel,
    DiscoveryConfig,
    DiscoveryFailure,
    DiscoveryIdentity,
    DiscoveryProblem,
    DiscoverySource,
    DiscoveryStatus,
)
from .errors import DiscoveryError


def _read(
    transport: object, slave: int, address: int, count: int, config: DiscoveryConfig
) -> tuple[int, ...]:
    request = ModbusRequest(
        slave,
        4,
        address,
        count,
        response_timeout_s=_budget.remaining(config.response_timeout_s),
    )
    binding = cast(MessageTransport[object], transport)
    subscription = binding.subscribe_routes(
        (request.route_key,), queue_capacity=config.route_queue_capacity
    )
    try:
        overflow = subscription.get_health().overflows
        receipt = binding.send(request)
        result = receipt.result(timeout=_budget.remaining(config.send_timeout_s))
        if result.outcome is not SendOutcome.DISPATCHED:
            raise ProtocolError(
                f"Modbus discovery send completed as {result.outcome.value}"
            )
        deadline = _budget.time.monotonic() + _budget.remaining(
            config.response_timeout_s
        )
        while True:
            wait = deadline - _budget.time.monotonic()
            if wait <= 0:
                raise TransportTimeout("Modbus identity response timed out")
            routed = subscription.receive(timeout_s=wait)
            if subscription.get_health().overflows != overflow:
                raise ProtocolError("Modbus discovery receive queue overflowed")
            message = routed.message
            # RTU has no transaction token on wire. The transport owns bus
            # exclusion, CRC, request association and timeout quarantine.
            if (
                not isinstance(message, ModbusResponse)
                or message.request is not request
            ):
                continue
            message.raise_for_exception()
            if len(message.registers) != count:
                raise ProtocolError(
                    "Modbus identity response has invalid register count"
                )
            return message.registers
    finally:
        subscription.close()


def probe_modbus(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    config: DiscoveryConfig,
    candidates: list[DiscoveryCandidate],
    failures: list[DiscoveryFailure],
) -> bool:
    # Reuse discovery cleanup/recipe/report handling without coupling the
    # generic CAN identity runner to Modbus framing.
    from ._engine import (
        _close_transport,
        _open_transport,
        _probe_builtin,
        _record_failure,
        _transport_spec,
        _verified_candidate,
    )

    transport: object | None = None
    failed = False
    try:
        transport = source.create_transport(channel, TransportKind.RS485)
        native = _probe_builtin(
            source,
            channel,
            TransportKind.RS485,
            transport,
            config,
            candidates,
            failures,
        )
        if native is not None:
            return native
        _open_transport(transport)
        recipe = _transport_spec(source, channel, TransportKind.RS485)

        def read(slave: int, start: int, count: int) -> tuple[int, ...] | None:
            try:
                return _read(transport, slave, start, count, config)
            except (TransportTimeout, ModbusExceptionError):
                return None

        def emit(slave: int, matches: list[tuple[str, tuple[dict, tuple]]]) -> None:
            address = DiscoveryAddress("modbus_rtu", slave, slave, False, node_id=slave)
            if len(matches) == 1:
                model, decoded = matches[0]
                result = project_identity(model, decoded, ModbusRouteKey(slave))
                candidates.append(
                    _verified_candidate(
                        channel,
                        TransportKind.RS485,
                        address,
                        recipe,
                        result,
                        reported_side=result.device_info.side,
                    )
                )
            else:
                problem = DiscoveryProblem(
                    "ambiguous_modbus_profile",
                    "endpoint matches multiple Modbus identity layouts: "
                    + ", ".join(model for model, _ in matches),
                )
                candidates.append(
                    DiscoveryCandidate(
                        channel=channel,
                        wire_protocol=TransportKind.RS485,
                        address=address,
                        status=DiscoveryStatus.PARTIAL,
                        identity=DiscoveryIdentity(None, None),
                        transport=recipe,
                        problems=(problem,),
                    )
                )

        discover = getattr(_native.hand_modbus, "discover", None)
        if discover is None:
            raise DiscoveryError(
                "RS485 discovery requires the matching linkerbot-transport native wheel"
            )
        discover(config.rs485.slave_ids, read, lambda: not _budget.expired(), emit)
    except Exception as error:  # noqa: BLE001 - independent serial adapter boundary
        failed = True
        _record_failure(
            failures,
            operation="probe_modbus_identity",
            error=error,
            channel=channel,
            wire_protocol=TransportKind.RS485,
        )
    finally:
        if transport is not None:
            try:
                _close_transport(transport)
            except Exception as error:  # noqa: BLE001 - retain failed-close cleanup
                failed = True
                _record_failure(
                    failures,
                    operation="close_modbus_probe_transport",
                    error=error,
                    channel=channel,
                    wire_protocol=TransportKind.RS485,
                    cleanup=partial(_close_transport, transport),
                )
    return failed
