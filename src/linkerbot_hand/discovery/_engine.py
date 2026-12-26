"""Identity-only discovery orchestration across classic CAN and CAN FD."""

from __future__ import annotations

import errno
import time
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from time import time_ns
from typing import cast

import can

from linkerbot_transport import (
    CANRouteKey,
    RouteSubscription,
    SendOutcome,
    SendResult,
    TransportState,
    _native,
)
from linkerbot_transport import ClosedError as TransportClosedError
from linkerbot_transport import DeviceNotReadyError as TransportNotReadyError
from linkerbot_transport import TimeoutError as RxTimeout
from linkerbot_transport import UnsupportedOperationError as TransportUnsupportedError
from linkerbot_transport import ValidationError as TransportValidationError
from linkerbot_transport.canfd import CANFDMessage
from linkerbot_transport.errors import LinkerbotError

from ..api._projections import project_device_info, project_version
from ..api._readings import SampleMeta
from ..api.can_configuration import NOMINAL_BITRATES
from ..api.enums import DataOrigin, HandSide, ProtocolKind, TransportKind
from ..api.errors import (
    HandError,
    IdentityMismatchError,
    ProtocolError,
    TransportError,
    ValidationError,
)
from ..api.errors import TimeoutError as HandTimeoutError
from ..capabilities.registry import get_declared_capabilities
from ..protocols.base import IdentityResult, ProtocolTransaction
from ..protocols.common.classic_can import (
    ClassicIdentityCollector,
    ClassicIdentityConflictError,
    build_classic_message,
    matching_data,
)
from ..protocols.hop.identity import _identity_result as _hop_identity_result
from ..protocols.l30.codec import PARENT_CONFIG, SUB_DEVICE_INFO, SUB_PRODUCT_CODE
from ..protocols.l30.framing import build_request as build_l30_request
from ..protocols.l30.framing import parse_can_id as parse_l30_can_id
from ..protocols.l30.framing import response_route as l30_response_route
from ..protocols.l30_z import framing as z_framing
from ..protocols.registry import create_protocol_backend
from . import _budget
from ._classic_routes import (
    CLASSIC_BROADCAST_ROUTE,
    CLASSIC_DEFAULT_ROUTES,
    CLASSIC_DISCOVERY_ROUTES,
)
from .contracts import (
    DiscoveryAddress,
    DiscoveryCandidate,
    DiscoveryChannel,
    DiscoveryConfig,
    DiscoveryFailure,
    DiscoveryIdentity,
    DiscoveryProblem,
    DiscoveryReport,
    DiscoverySource,
    DiscoveryStatus,
    TransportSpec,
)
from .errors import DiscoveryError, NoHandFoundError
from .sources import PlatformDiscoverySource, _minicanfd_fallback, enumerate_source

_CLASSIC_RESPONSE_GUARD_S = 0.02


class _NoResponse(Exception):
    def __init__(self, *, matched: bool) -> None:
        super().__init__("identity response timed out")
        self.matched = matched


class _ResponseError(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


class _TransportProbeError(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def discover_hands(
    config: DiscoveryConfig | None = None,
    *,
    source: DiscoverySource | None = None,
) -> DiscoveryReport:
    """Actively read identity from all selected channels and then close them."""

    resolved_config = DiscoveryConfig() if config is None else config
    if not isinstance(resolved_config, DiscoveryConfig):
        raise DiscoveryError(
            "config must be DiscoveryConfig", operation="discover_hands"
        )
    resolved_source = PlatformDiscoverySource() if source is None else source
    if not isinstance(resolved_source, DiscoverySource):
        raise DiscoveryError(
            "source must implement DiscoverySource",
            operation="discover_hands",
        )
    started = time.monotonic()
    token = _budget.deadline.set(started + resolved_config.total_timeout_s)
    try:
        return _discover(resolved_config, resolved_source, started)
    finally:
        _budget.deadline.reset(token)


def _discover(
    resolved_config: DiscoveryConfig, resolved_source: DiscoverySource, started: float
) -> DiscoveryReport:
    try:
        enumeration = enumerate_source(resolved_source, resolved_config)
        channels = enumeration.channels
    except (DiscoveryError, ValidationError):
        raise
    except Exception as error:
        raise DiscoveryError(
            "discovery source could not list channels",
            operation="discover_hands",
            cause=error,
        ) from error
    if not isinstance(channels, tuple) or any(
        not isinstance(channel, DiscoveryChannel) for channel in channels
    ):
        raise DiscoveryError(
            "discovery source returned invalid channels",
            operation="discover_hands",
        )
    candidates: list[DiscoveryCandidate] = []
    failures = list(enumeration.failures)
    report_channels = list(channels)
    for channel in channels:
        if _budget.expired():
            break
        first_failure = len(failures)
        _probe_channel(resolved_source, channel, resolved_config, candidates, failures)
        if (
            _budget.expired()
            or any(candidate.channel == channel for candidate in candidates)
            or any(f.cleanup is not None for f in failures[first_failure:])
        ):
            continue
        try:
            fallback = _minicanfd_fallback(channel, resolved_config)
        except Exception as error:  # noqa: BLE001 - independent adapter boundary
            _record_failure(
                failures,
                operation="enumerate_minicanfd_fallback",
                error=error,
                channel=channel,
                wire_protocol=TransportKind.CAN_FD,
            )
            continue
        if fallback is None:
            continue
        failures.extend(fallback.failures)
        if any(
            failure.code in {"library", "busy", "lifecycle", "scan", "cleanup"}
            for failure in fallback.failures
        ):
            # The fallback could not run; retain its driver/lifecycle diagnosis
            # instead of claiming a completed search found no hand.
            continue
        report_channels.extend(fallback.channels)
        for next_channel in fallback.channels:
            if _budget.expired():
                break
            _probe_channel(
                resolved_source, next_channel, resolved_config, candidates, failures
            )
        if not _budget.expired() and not any(
            candidate.channel in (channel, *fallback.channels)
            for candidate in candidates
        ):
            adapter = channel.name.rsplit(":", 1)[0]
            failures.append(
                DiscoveryFailure(
                    operation="probe_minicanfd_channels",
                    code=NoHandFoundError.code.value,
                    message=f"no hand found on {adapter} channels 0 or 1",
                    error_type=NoHandFoundError.__name__,
                    channel=channel,
                    wire_protocol=TransportKind.CAN_FD,
                    backend="minicanfd",
                )
            )
    if _budget.expired() and not any(f.code == "scan_timeout" for f in failures):
        failures.append(
            DiscoveryFailure(
                operation="discover_hands",
                code="scan_timeout",
                message="discovery total time budget exhausted; remaining probes were skipped",
                error_type="TimeoutError",
            )
        )
    return DiscoveryReport(
        channels=tuple(report_channels),
        candidates=tuple(candidates),
        failures=tuple(failures),
        elapsed_s=max(0.0, time.monotonic() - started),
    )


def _probe_channel(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    config: DiscoveryConfig,
    candidates: list[DiscoveryCandidate],
    failures: list[DiscoveryFailure],
) -> None:
    for wire in channel.probe_protocols or ():
        if _budget.expired():
            break
        failed = False
        if wire is TransportKind.CAN and (
            channel.nominal_bitrate is None
            or channel.nominal_bitrate in NOMINAL_BITRATES
        ):
            failed = _probe_classic(source, channel, config, candidates, failures)
        elif wire is TransportKind.RS485:
            from ._modbus import probe_modbus

            failed = probe_modbus(source, channel, config, candidates, failures)
        elif wire is TransportKind.CAN_FD:
            failed = _probe_can_fd(source, channel, config, candidates, failures)
        if failed or any(_wire_probe_finished(channel, c) for c in candidates):
            break


def _wire_probe_finished(
    channel: DiscoveryChannel, candidate: DiscoveryCandidate
) -> bool:
    if candidate.channel != channel:
        return False
    return candidate.status is DiscoveryStatus.VERIFIED or (
        channel.provider == "socketcan"
        and candidate.wire_protocol is TransportKind.CAN_FD
        and candidate.address.scheme in {"hop_endpoint", "o30_hop_endpoint"}
    )


def _native_candidate(native, channel, wire, spec, brs):
    """Project a verified endpoint; keep the native evidence for the subsequent open."""
    from ..runtime._cpp_projection import ClockProjection, project_identity

    address = DiscoveryAddress(*native.address)
    data = native.identity
    model = data["model"] if data["model"] not in ("", "Unknown", "unknown") else None
    side = HandSide(data["side"]) if data["side"] in ("left", "right") else None
    problems = tuple(DiscoveryProblem(*problem) for problem in native.problems)
    fields = data["hop_fields"]
    l30 = address.scheme in ("l30_node_id", "l30_z_node_id")
    reported = None
    if not native.verified and not fields:
        candidate = _partial_candidate(
            channel=channel,
            wire_protocol=wire,
            address=address,
            transport=spec,
            model=model,
            side=HandSide.NOT_APPLICABLE if l30 else side,
            problem=problems[0],
            product_code=data["product_code"],
            raw_identity=data["raw"] or None,
        )
    else:
        if fields:
            declared = get_declared_capabilities(
                model,
                side=side or HandSide.LEFT,
                protocol=ProtocolKind.HOP,
                transport_kind=wire,
            )
            result = _hop_identity_result(
                declared,
                {k: v[0] for k, v in fields.items()},
                {k: v[1] for k, v in fields.items()},
                data["reported_side"],
                data["raw"],
                product_code=data["product_code"],
            )
            reported = result.device_info.reported_side
        elif wire is TransportKind.RS485:
            from linkerbot_transport.modbus import ModbusRouteKey

            from ..protocols.modbus.identity import identity_from_bytes

            result = identity_from_bytes(
                model, data["raw"], ModbusRouteKey(address.node_id)
            )
            if result is None:
                raise ProtocolError("missing Modbus identity evidence")
            reported = result.device_info.side
        else:
            torque = address.scheme == "l30_z_node_id"
            declared = get_declared_capabilities(
                model,
                side=None if l30 else side,
                protocol=ProtocolKind.L30_Z if torque else ProtocolKind.LEGACY,
            )
            info, profile = project_identity(data, declared, ClockProjection())
            fingerprint = info.product_code
            if l30:
                reported = info.reported_side
                fingerprint = (
                    ("l30_z", address.node_id, reported.value, info.product_code)
                    if torque
                    else (0x13, info.serial_number, info.product_code)
                )
            result = IdentityResult(profile, info, fingerprint)
        if native.verified:
            candidate = _verified_candidate(
                channel, wire, address, spec, result, reported_side=reported
            )
        else:
            candidate = DiscoveryCandidate(
                channel,
                wire,
                address,
                DiscoveryStatus.PARTIAL,
                _identity_from_result(result, side=None),
                spec,
                problems=problems,
            )
    if brs and wire is TransportKind.CAN_FD and address.scheme.endswith("hop_endpoint"):
        candidate = replace(candidate, hop_brs=True)
    object.__setattr__(candidate, "_native_candidate", native)
    return candidate


def _probe_builtin(source, channel, wire, transport, config, candidates, failures):
    """Return None only for injected I/O. A failed native probe must never send twice."""
    from linkerbot_transport import _native
    from linkerbot_transport.native import NativeDevice, native_enabled

    from ..runtime._cpp_projection import call
    from ..runtime._cpp_runtime import _direct_serial
    from ..runtime._native_binding import device_descriptor
    from ._minican import ClassicMiniCAN

    owner = None
    serial_args = ()
    if wire is TransportKind.RS485:
        if not _direct_serial(transport):
            return None
        serial_args = (transport.pool_key,)
    else:
        if isinstance(transport, ClassicMiniCAN):
            transport = transport._transport
        descriptor = device_descriptor(transport)
        if not native_enabled(descriptor):
            return None
        owner = NativeDevice(
            descriptor,
            identity="hand:discovery",
            arm=False,
            send_period_s=0,
            fifo_capacity=config.route_queue_capacity,
            join_timeout_s=1.0,
        )
    session = None
    try:
        session = owner._open_native_session() if owner is not None else None
        endpoints, errors = call(
            _native.discover_hand_endpoints,
            session,
            config,
            channel,
            wire.value,
            _budget.remaining(config.total_timeout_s),
            *serial_args,
        )
        spec = _transport_spec(source, channel, wire)
        for endpoint in endpoints:
            candidates.append(
                _native_candidate(endpoint, channel, wire, spec, config.hop_brs)
            )
        for error in errors:
            if _budget.expired() and (
                error[1] == "scan_timeout" or error[:2] == ("scan", "timeout")
            ):
                continue  # _discover reports the shared scan deadline once.
            failures.append(DiscoveryFailure(*error, channel, wire))
        failed = bool(errors)
    finally:
        if owner is not None:
            try:
                owner.close()
            except Exception as error:  # noqa: BLE001 - retain the failed-close cleanup
                failed = True
                _record_failure(
                    failures,
                    operation="close_native_probe_transport",
                    error=error,
                    channel=channel,
                    wire_protocol=wire,
                    cleanup=owner.close,
                )
    return failed


def _probe_classic(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    config: DiscoveryConfig,
    candidates: list[DiscoveryCandidate],
    failures: list[DiscoveryFailure],
) -> bool:
    transport: object | None = None
    failed = False
    mode_initialization = True
    products: dict[CANRouteKey, DiscoveryCandidate] = {}
    try:
        _budget.remaining(config.total_timeout_s)
        transport = source.create_transport(channel, TransportKind.CAN)
        native = _probe_builtin(
            source, channel, TransportKind.CAN, transport, config, candidates, failures
        )
        if native is not None:
            return native
        _open_transport(transport)
        mode_initialization = False
        for attempt, request_route in enumerate(
            (CLASSIC_BROADCAST_ROUTE, *CLASSIC_DEFAULT_ROUTES)
            if _channel_matches_classic(channel)
            else ()
        ):
            routes = CLASSIC_DISCOVERY_ROUTES if attempt == 0 else (request_route,)
            messages = _collect(
                transport,
                routes,
                (build_classic_message(request_route, b"\xc0"),),
                config,
                discard_s=_CLASSIC_RESPONSE_GUARD_S,
            )
            found: list[DiscoveryCandidate] = []
            for route, replies in _group_by_route(messages).items():
                responses = tuple(
                    message
                    for message in replies
                    if (data := matching_data(message, route)) is not None
                    and data.startswith(b"\xc0")
                    and len(data) > 1
                )
                if not responses:
                    continue
                product = _classic_product_candidate(source, channel, route, responses)
                # Replace a previous incomplete attempt; never join its fragments.
                products[route] = product
                found.append(product)
            if any(
                product.problems[0].code != "product_code_incomplete"
                for product in found
            ):
                break
        for product in products.values():
            candidates.append(
                _verify_classic_candidate(transport, product, config, failures)
            )
        if not any(
            c.channel == channel and c.status is DiscoveryStatus.VERIFIED
            for c in candidates
        ):
            _probe_hop(source, channel, transport, config, candidates, can_fd=False)
    except Exception as error:  # noqa: BLE001 - discovery source boundary
        # A mode-specific construction/open failure is isolated from the next
        # explicitly requested wire mode. Once the mode is open, a dead link
        # still stops the channel and prevents sends on a failed generation.
        failed = _fatal_link_error(error, transport, initializing=mode_initialization)
        _record_failure(
            failures,
            operation="probe_classic_identity",
            error=error,
            channel=channel,
            wire_protocol=TransportKind.CAN,
        )
        # A failed fallback must not erase evidence from the broadcast attempt.
        for product in products.values():
            if not any(
                candidate.channel == channel and candidate.address == product.address
                for candidate in candidates
            ):
                candidates.append(
                    replace(
                        product,
                        problems=(
                            DiscoveryProblem(
                                "transport_error",
                                "transport failed during classic discovery",
                            ),
                        ),
                    )
                )
    finally:
        if transport is not None:
            try:
                _close_transport(transport)
            except Exception as error:  # noqa: BLE001 - transport boundary
                failed = True
                _record_failure(
                    failures,
                    operation="close_classic_probe_transport",
                    error=error,
                    channel=channel,
                    wire_protocol=TransportKind.CAN,
                    cleanup=partial(_close_transport, transport),
                )
    return failed


def _classic_product_candidate(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    route: CANRouteKey,
    responses: tuple[object, ...],
) -> DiscoveryCandidate:
    address = DiscoveryAddress(
        scheme="classic_can_id",
        request_id=route.arbitration_id,
        response_id=route.arbitration_id,
        is_extended_id=False,
    )
    prefix = (
        next(
            (
                data[2:]
                for message in responses
                if (data := matching_data(message, route)) is not None
                and len(data) >= 3
                and data[1] == 0
            ),
            b"",
        )
        .split(b"-", 1)[0]
        .strip()
        .upper()
    )
    collector = ClassicIdentityCollector(
        route,
        l6_pcb_format=prefix == b"LHL6",
        allow_short_product_code=prefix == b"LHT10",
    )
    product_code: str | None = None
    model: str | None = None
    side: HandSide | None = None
    raw = _classic_response_bytes(responses, route)
    try:
        for message in responses:
            collector.offer(message)
        if not collector.product_code_complete:
            problem = DiscoveryProblem(
                "product_code_incomplete", "classic product code has missing fragments"
            )
        else:
            raw = collector.product_code_bytes
            product_code = collector.product_code()
            model, side_name, product_code, code, detail = (
                _native.hand_classic.classify_product(
                    product_code, route.arbitration_id
                )
            )
            side = HandSide(side_name) if side_name is not None else None
            problem = DiscoveryProblem(code, detail)
    except ClassicIdentityConflictError as error:
        problem = DiscoveryProblem("address_collision", str(error))
    except HandError as error:
        problem = _problem_from_error(error)
    return _partial_candidate(
        channel=channel,
        wire_protocol=TransportKind.CAN,
        address=address,
        transport=_transport_spec(source, channel, TransportKind.CAN),
        model=model,
        side=side,
        product_code=product_code,
        raw_identity=raw,
        problem=problem,
    )


def _verify_classic_candidate(
    transport: object,
    candidate: DiscoveryCandidate,
    config: DiscoveryConfig,
    failures: list[DiscoveryFailure],
) -> DiscoveryCandidate:
    if candidate.problems[0].code != "identity_pending":
        return candidate
    assert candidate.model is not None and candidate.side is not None
    capabilities = get_declared_capabilities(candidate.model, side=candidate.side)
    backend = create_protocol_backend(capabilities)
    try:
        transaction = backend.identity_transaction(capabilities)
        result = _execute_identity(
            transport,
            cast(tuple[CANRouteKey, ...], backend.route_keys),
            transaction,
            config,
            discard_s=max(_CLASSIC_RESPONSE_GUARD_S, transaction.late_response_guard_s),
        )
        if result.device_info.product_code != candidate.identity.product_code:
            raise _ResponseError(
                IdentityMismatchError(
                    "product code changed during identity verification"
                )
            )
    except _NoResponse:
        problem = DiscoveryProblem(
            "identity_timeout",
            "classic product code responded but complete identity timed out",
        )
    except _ResponseError as wrapped:
        problem = _problem_from_error(wrapped.error)
    except _TransportProbeError as wrapped:
        if _fatal_link_error(wrapped, transport):
            raise
        _record_failure(
            failures,
            operation="verify_classic_identity",
            error=wrapped.error,
            channel=candidate.channel,
            wire_protocol=TransportKind.CAN,
        )
        problem = DiscoveryProblem(
            "transport_error", "transport failed during complete identity verification"
        )
    else:
        return _verified_candidate(
            candidate.channel,
            TransportKind.CAN,
            candidate.address,
            candidate.transport,
            result,
        )
    return replace(candidate, problems=(problem,))


def _probe_can_fd(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    config: DiscoveryConfig,
    candidates: list[DiscoveryCandidate],
    failures: list[DiscoveryFailure],
) -> bool:
    compatible_l30 = _channel_matches_model(channel, "L30", None)
    # HOP device bitrates are configurable; probe at the adapter's already
    # selected timing without retuning it or assuming the factory default.
    compatible_hop = (
        channel.nominal_bitrate is None or channel.nominal_bitrate in NOMINAL_BITRATES
    )
    if not (compatible_l30 or compatible_hop):
        return False
    transport: object | None = None
    failed = False
    mode_initialization = True
    try:
        _budget.remaining(config.total_timeout_s)
        transport = source.create_transport(channel, TransportKind.CAN_FD)
        native = _probe_builtin(
            source,
            channel,
            TransportKind.CAN_FD,
            transport,
            config,
            candidates,
            failures,
        )
        if native is not None:
            return native
        _open_transport(transport)
        mode_initialization = False
        probes = (
            (
                "o30",  # Preserve the existing pre-identity diagnostic operation tag.
                compatible_hop,
                lambda: _probe_hop(source, channel, transport, config, candidates),
            ),
            (
                "l30",
                compatible_l30,
                lambda: _probe_l30(
                    source, channel, transport, config, candidates, failures
                ),
            ),
        )
        for model, compatible, probe in probes:
            _budget.remaining(config.total_timeout_s)
            if not compatible:
                continue
            if not _probe_transport_open(transport):
                failed = True
                break
            try:
                probe()
            except Exception as error:  # noqa: BLE001 - per-model probe boundary
                _record_failure(
                    failures,
                    operation=f"probe_{model}_identity",
                    error=error,
                    channel=channel,
                    wire_protocol=TransportKind.CAN_FD,
                )
                if _fatal_link_error(error, transport):
                    failed = True
                    break
            if any(_wire_probe_finished(channel, c) for c in candidates):
                break
    except Exception as error:  # noqa: BLE001 - discovery source boundary
        failed = _fatal_link_error(error, transport, initializing=mode_initialization)
        _record_failure(
            failures,
            operation="probe_can_fd_identity",
            error=error,
            channel=channel,
            wire_protocol=TransportKind.CAN_FD,
        )
    finally:
        if transport is not None:
            try:
                _close_transport(transport)
            except Exception as error:  # noqa: BLE001 - transport boundary
                failed = True
                _record_failure(
                    failures,
                    operation="close_can_fd_probe_transport",
                    error=error,
                    channel=channel,
                    wire_protocol=TransportKind.CAN_FD,
                    cleanup=partial(_close_transport, transport),
                )
    return failed


def _fatal_link_error(
    error: Exception, transport: object | None, *, initializing: bool = False
) -> bool:
    if not initializing and (transport is None or not _probe_transport_open(transport)):
        return True
    cause: BaseException | None = error
    seen: set[int] = set()
    mode_error = False
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (TransportClosedError, TransportNotReadyError)):
            return True
        if isinstance(cause, OSError) and cause.errno in {
            errno.ENETDOWN,
            errno.ENODEV,
            errno.EBADF,
            errno.ENXIO,
            errno.EBUSY,
            errno.EACCES,
            errno.EPERM,
        }:
            return True
        if isinstance(
            cause,
            (
                can.CanInitializationError,
                can.CanInterfaceNotImplementedError,
                TransportUnsupportedError,
                TransportValidationError,
                ValidationError,
                NotImplementedError,
            ),
        ):
            mode_error = True
        cause = (
            getattr(cause, "error", None)
            or getattr(cause, "cause", None)
            or cause.__cause__
        )
    # Before open succeeds, CLOSED/FAULTED alone says nothing about the next
    # wire mode. Allow diagnosed initialization/configuration failures only;
    # unknown I/O failures remain terminal. The caller still requires cleanup.
    return initializing and not mode_error


def _probe_transport_open(transport: object) -> bool:
    """Stop a dead managed link; custom sources may omit health inspection."""

    get_health = getattr(transport, "get_health", None)
    if not callable(get_health):
        return True
    return get_health().state is TransportState.OPEN


@dataclass(frozen=True, slots=True)
class _L30Probe:
    node_id: int
    protocol: ProtocolKind
    request: CANFDMessage
    routes: tuple[CANRouteKey, ...]

    def continue_identity(self, response: object) -> ProtocolTransaction:
        """Validate the first reply with the same codec used on hand.open()."""
        capabilities = get_declared_capabilities("L30", protocol=self.protocol)
        backend = create_protocol_backend(capabilities, l30_node_id=self.node_id)
        transaction = backend.identity_transaction(capabilities)
        progress = transaction.consume(response)
        if not progress.matched or not progress.complete:
            raise ProtocolError("L30 identity probe response was incomplete")
        next_transaction = transaction.build_next_transaction()
        if next_transaction is None:
            raise ProtocolError("L30 identity omitted its product-code stage")
        return next_transaction

    def verify(
        self, transport: object, response: object, config: DiscoveryConfig
    ) -> IdentityResult:
        return _execute_identity(
            transport,
            self.routes,
            self.continue_identity(response),
            config,
            single_reply=True,
        )


# J16 current limits and Z2 speeds share the exact write ID 0x02205000
# and the same vector length. They cannot safely coexist on a CAN FD bus.
_L30_SHARED_WRITE = frozenset({(16, ProtocolKind.LEGACY), (2, ProtocolKind.L30_Z)})
L30_WRITE_CONFLICT = (
    "L30 node 16 current limits and node 2 speeds share write ID 0x02205000"
)


def l30_write_peer(
    endpoint_id: Hashable, protocol: ProtocolKind
) -> tuple[CANFDMessage, CANRouteKey] | None:
    """Return only the other controller sharing this endpoint's write frame."""
    for node, kind in _L30_SHARED_WRITE:
        if protocol is kind and endpoint_id == ("l30", node, 0):
            (peer,) = _L30_SHARED_WRITE - {(node, kind)}
            probe = _l30_probe(*peer)
            return probe.request, probe.routes[0]
    return None


def _l30_probe(node_id: int, protocol: ProtocolKind) -> _L30Probe:
    if protocol is ProtocolKind.LEGACY:
        return _L30Probe(
            node_id,
            ProtocolKind.LEGACY,
            build_l30_request(
                parent=PARENT_CONFIG,
                subcommand=SUB_DEVICE_INFO,
                write=False,
                node_id=node_id,
            ),
            tuple(
                l30_response_route(
                    parent=PARENT_CONFIG,
                    subcommand=command,
                    write=False,
                    node_id=node_id,
                )
                for command in (SUB_DEVICE_INFO, SUB_PRODUCT_CODE)
            ),
        )
    return _L30Probe(
        node_id,
        ProtocolKind.L30_Z,
        z_framing.build_request(node_id, z_framing.DEVICE_ADDRESS),
        tuple(
            z_framing.response_route(node_id, command)
            for command in (
                z_framing.DEVICE_ADDRESS,
                z_framing.VERSION,
                z_framing.PRODUCT_CODE,
            )
        ),
    )


def _l30_replies(
    transport: object, config: DiscoveryConfig
) -> dict[int, list[tuple[_L30Probe, object]]]:
    """Read both address formats in one bounded window, without motion commands.

    Group by physical node rather than wire format. Even a malformed response
    on the other protocol's route forbids selecting that node by elimination.
    """
    probes = [
        _l30_probe(node_id, protocol)
        for node_id in config.l30_node_ids
        for protocol in (ProtocolKind.LEGACY, ProtocolKind.L30_Z)
    ]
    replies = _collect(
        transport,
        tuple(probe.routes[0] for probe in probes),
        tuple(probe.request for probe in probes),
        config,
        drain_queued=True,
    )
    grouped = _group_by_route(replies)
    nodes: dict[int, list[tuple[_L30Probe, object]]] = defaultdict(list)
    for probe in probes:
        for reply in grouped.get(probe.routes[0], ()):
            nodes[probe.node_id].append((probe, reply))
    # A filtered scan can hide the other controller on the very same write
    # address. Only check its read-only identity if the requested peer answered.
    for node, protocol in _L30_SHARED_WRITE:
        if node in config.l30_node_ids:
            continue
        if not any(
            (p.node_id, p.protocol) in _L30_SHARED_WRITE
            for responses in nodes.values()
            for p, _ in responses
        ):
            break
        peer = _l30_probe(node, protocol)
        for reply in _collect(
            transport, (peer.routes[0],), (peer.request,), config, drain_queued=True
        ):
            nodes[node].append((peer, reply))
    return nodes


def select_l30_endpoint(
    transport: object, config: DiscoveryConfig
) -> tuple[ProtocolKind, int, Hashable]:
    """Pin the only responding hand, not just its reusable node address."""
    deadline = time.monotonic() + config.total_timeout_s
    outer = _budget.deadline.get()
    token = _budget.deadline.set(
        min(deadline, outer) if outer is not None else deadline
    )
    try:
        nodes = _l30_replies(transport, config)
        # Do not select from a partial response window.
        _budget.remaining(config.total_timeout_s)
        if not nodes:
            raise HandTimeoutError(
                "No L30 replied to an identity probe", operation="open", model="L30"
            )
        replies = next(iter(nodes.values()))
        if len(nodes) != 1 or len(replies) != 1:
            raise IdentityMismatchError(
                "Multiple L30 identity replies; select a unique endpoint via discovery",
                operation="open",
                model="L30",
            )
        probe, response = replies[0]
        try:
            identity = probe.verify(transport, response, config)
        except (_ResponseError, _TransportProbeError) as wrapped:
            raise wrapped.error from None
        _budget.remaining(config.total_timeout_s)
        return probe.protocol, probe.node_id, identity.fingerprint
    except HandTimeoutError:
        raise
    except (TimeoutError, _NoResponse) as error:
        raise HandTimeoutError(
            "L30 address scan timed out", operation="open", model="L30", cause=error
        ) from error
    except LinkerbotError:
        # The runtime normalizes typed transport failures (e.g. closed, queue
        # full) at the same boundary as the subsequent identity transaction.
        raise
    except Exception as error:
        if isinstance(error, HandError) and not isinstance(error, DiscoveryError):
            raise
        raise TransportError(
            f"L30 address scan failed: {error}",
            operation="open",
            model="L30",
            cause=error,
        ) from error
    finally:
        _budget.deadline.reset(token)


def _probe_l30(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    transport: object,
    config: DiscoveryConfig,
    candidates: list[DiscoveryCandidate],
    failures: list[DiscoveryFailure],
) -> None:
    nodes = _l30_replies(transport, config)
    spec = _transport_spec(source, channel, TransportKind.CAN_FD)
    overlap = _L30_SHARED_WRITE.issubset(
        (p.node_id, p.protocol) for replies in nodes.values() for p, _ in replies
    )
    for node_id, responses in nodes.items():
        if node_id not in config.l30_node_ids:
            continue
        probe, response = responses[0]
        address = DiscoveryAddress(
            scheme="l30_z_node_id"
            if probe.protocol is ProtocolKind.L30_Z
            else "l30_node_id",
            request_id=probe.request.arbitration_id,
            response_id=probe.routes[0].arbitration_id,
            is_extended_id=True,
            node_id=node_id,
        )
        if len(responses) != 1:
            problem = DiscoveryProblem(
                "address_collision",
                "multiple L30 identity replies used the same node ID",
            )
        elif overlap and (node_id, probe.protocol) in _L30_SHARED_WRITE:
            problem = DiscoveryProblem("address_collision", L30_WRITE_CONFLICT)
        else:
            try:
                result = probe.verify(transport, response, config)
                if result.device_info.reported_side not in (
                    HandSide.LEFT,
                    HandSide.RIGHT,
                ):
                    raise ProtocolError("L30 identity did not report a physical side")
            except _NoResponse:
                problem = DiscoveryProblem(
                    "identity_timeout",
                    "L30 responded but identity verification timed out",
                )
            except _ResponseError as wrapped:
                problem = _problem_from_error(wrapped.error)
            except _TransportProbeError as wrapped:
                if _fatal_link_error(wrapped, transport):
                    raise
                _record_failure(
                    failures,
                    operation="verify_l30_identity",
                    error=wrapped.error,
                    channel=channel,
                    wire_protocol=TransportKind.CAN_FD,
                )
                problem = DiscoveryProblem(
                    "transport_error",
                    "transport failed during complete L30 identity verification",
                )
            except HandError as error:
                problem = _problem_from_error(error)
            else:
                candidates.append(
                    _verified_candidate(
                        channel,
                        TransportKind.CAN_FD,
                        address,
                        spec,
                        result,
                        reported_side=result.device_info.reported_side,
                    )
                )
                continue
        candidates.append(
            _partial_candidate(
                channel=channel,
                wire_protocol=TransportKind.CAN_FD,
                address=address,
                transport=spec,
                model="L30",
                side=HandSide.NOT_APPLICABLE,
                problem=problem,
            )
        )


def _probe_hop(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    transport: object,
    config: DiscoveryConfig,
    candidates: list[DiscoveryCandidate],
    *,
    can_fd: bool = True,
) -> None:
    discover = getattr(_native.hand_fd, "discover_hop", None)
    if discover is None:
        raise DiscoveryError(
            "HOP discovery requires the matching linkerbot-transport native wheel"
        )
    from linkerbot_transport.routing import _MaskedCANRoute

    wire = TransportKind.CAN_FD if can_fd else TransportKind.CAN
    brs = can_fd and config.hop_brs

    def exchange(request_id, response_id, response_mask, payload, consume):
        broadcast = response_mask != 0x7FF
        route = (
            _MaskedCANRoute(response_id, False, response_mask)
            if broadcast
            else CANRouteKey(response_id, False)
        )
        request = (
            CANFDMessage(
                request_id,
                payload,
                is_extended_id=False,
                frame_type=0x0C if brs else 0x04,
            )
            if can_fd
            else can.Message(
                arbitration_id=request_id,
                data=payload,
                is_extended_id=False,
                check=True,
            )
        )

        def accept(message):
            if getattr(message, "is_extended_id", True):
                return False
            if can_fd:
                if not isinstance(message, CANFDMessage):
                    return False
            elif (
                not isinstance(message, can.Message)
                or message.is_fd
                or message.is_remote_frame
                or message.is_error_frame
            ):
                return False
            return consume(message.arbitration_id, bytes(message.data))

        _collect(
            transport,
            (route,),
            (request,),
            config,
            discard_s=_CLASSIC_RESPONSE_GUARD_S if can_fd else 0,
            consume=accept,
            shared_claim=broadcast,
        )

    def emit(request_id, model, fields, product, code, message):
        address = DiscoveryAddress(
            scheme="o30_hop_endpoint" if model == "O30" else "hop_endpoint",
            request_id=request_id,
            response_id=request_id | 0x400,
            is_extended_id=False,
        )
        spec = _transport_spec(source, channel, wire)
        if fields is None:
            candidate = _partial_candidate(
                channel=channel,
                wire_protocol=wire,
                address=address,
                transport=spec,
                model=model,
                side=None,
                problem=DiscoveryProblem(code, message),
            )
        else:
            side = HandSide(fields[2]) if fields[2] is not None else None
            declared = get_declared_capabilities(
                model,
                side=side or HandSide.LEFT,
                protocol=ProtocolKind.HOP,
                transport_kind=wire,
            )
            result = _hop_identity_result(declared, *fields, product_code=product)
            if code:
                candidate = DiscoveryCandidate(
                    channel=channel,
                    wire_protocol=wire,
                    address=address,
                    status=DiscoveryStatus.PARTIAL,
                    identity=_identity_from_result(result, side=None),
                    transport=spec,
                    problems=(DiscoveryProblem(code, message),),
                )
            else:
                candidate = _verified_candidate(
                    channel,
                    wire,
                    address,
                    spec,
                    result,
                    reported_side=side,
                )
        candidates.append(replace(candidate, hop_brs=brs))

    discover(
        can_fd, brs, config.hop_request_ids, config.o30_request_ids, exchange, emit
    )


def _response_waits(
    subscription: RouteSubscription[object, CANRouteKey],
    timeout_s: float,
    *,
    drain_queued: bool,
) -> Iterator[float]:
    deadline = time.monotonic() + _budget.remaining(timeout_s)
    while (remaining := deadline - time.monotonic()) > 0:
        yield remaining
    if drain_queued and not _budget.expired():
        # A delayed reader can miss a second L30 already in the inbox. Drain
        # only the backlog present now; traffic must not extend this window.
        for _ in range(subscription.get_health().queue_depth):
            yield 0.0


def _collect(
    transport: object,
    route_keys: tuple[CANRouteKey, ...],
    requests: tuple[object, ...],
    config: DiscoveryConfig,
    *,
    discard_s: float = _CLASSIC_RESPONSE_GUARD_S,
    drain_queued: bool = False,
    consume: Callable[[object], bool] | None = None,
    shared_claim: bool = False,
) -> tuple[object, ...]:
    subscribe = getattr(transport, "subscribe_routes", None)
    if not callable(subscribe):
        raise DiscoveryError("probe transport lacks subscribe_routes()")
    subscription = subscribe(
        route_keys,
        queue_capacity=config.route_queue_capacity,
    )
    messages: list[object] = []
    try:
        _discard_responses(subscription, discard_s)
        overflows = subscription.get_health().overflows
        results = _send_requests(transport, requests, config)
        if shared_claim:
            if len(results) != 1 or results[0].claimed_at_s is None:
                raise DiscoveryError(
                    "broadcast identity probe has no single send claim"
                )
            claims = {(route_keys[0], None): results[0]}
        else:
            claims = _claim_results(route_keys, requests, results)
        # Compare transport timestamps, not the time the consumer ran. A
        # delayed peer is evidence of ambiguity, not evidence of absence.
        cutoff = (
            results[-1].completed_at_s + config.response_timeout_s
            if drain_queued
            else None
        )
        for remaining in _response_waits(
            subscription, config.response_timeout_s, drain_queued=drain_queued
        ):
            try:
                routed = subscription.receive(timeout_s=remaining)
            except RxTimeout:
                break
            if _response_after_claim(
                route_keys[0] if shared_claim else routed.route_key,
                routed.message,
                routed.received_at_s,
                claims,
                received_order=getattr(routed, "received_order", None),
            ):
                if cutoff is not None and routed.received_at_s >= cutoff:
                    raise TimeoutError("late L30 node reply invalidated the scan")
                if consume is None:
                    messages.append(routed.message)
                elif consume(routed.message):
                    break
        if subscription.get_health().overflows != overflows:
            raise DiscoveryError("discovery receive queue overflowed")
    finally:
        subscription.close()
    return tuple(messages)


def _execute_identity(
    transport: object,
    route_keys: tuple[CANRouteKey, ...],
    transaction: ProtocolTransaction,
    config: DiscoveryConfig,
    *,
    discard_s: float = _CLASSIC_RESPONSE_GUARD_S,
    single_reply: bool = False,
) -> IdentityResult:
    subscribe = getattr(transport, "subscribe_routes", None)
    if not callable(subscribe):
        raise _TransportProbeError(
            DiscoveryError("probe transport lacks subscribe_routes()")
        )
    try:
        subscription = subscribe(
            route_keys,
            queue_capacity=config.route_queue_capacity,
        )
    except Exception as error:
        raise _TransportProbeError(error) from error
    matched_any = False
    current: ProtocolTransaction | None = transaction
    result: IdentityResult | None = None
    try:
        try:
            _discard_responses(subscription, discard_s)
        except Exception as error:
            raise _TransportProbeError(error) from error
        while current is not None:
            overflows = subscription.get_health().overflows
            try:
                results = _send_requests(
                    transport,
                    current.request_messages,
                    config,
                    minimum_interval_s=current.request_interval_s,
                )
                claims = _claim_results(route_keys, current.request_messages, results)
            except Exception as error:
                raise _TransportProbeError(error) from error
            complete = False
            cutoff = (
                results[-1].completed_at_s + config.response_timeout_s
                if single_reply
                else None
            )
            # Classic identities have no transaction token. Check the whole
            # response window, including contradictory trailing duplicates.
            for remaining in _response_waits(
                subscription, config.response_timeout_s, drain_queued=single_reply
            ):
                if subscription.get_health().overflows != overflows:
                    raise _TransportProbeError(
                        DiscoveryError("identity receive queue overflowed")
                    )
                try:
                    routed = subscription.receive(timeout_s=remaining)
                except RxTimeout as error:
                    if complete:
                        break
                    raise _NoResponse(matched=matched_any) from error
                if not _response_after_claim(
                    routed.route_key,
                    routed.message,
                    routed.received_at_s,
                    claims,
                    received_order=getattr(routed, "received_order", None),
                ):
                    continue
                try:
                    progress = current.consume(routed.message)
                except Exception as error:
                    raise _ResponseError(error) from error
                if not progress.matched:
                    continue
                matched_any = True
                if cutoff is not None and routed.received_at_s >= cutoff:
                    raise _NoResponse(matched=True)
                if complete and single_reply:
                    raise _ResponseError(
                        ProtocolError(
                            "multiple replies to a single-frame identity request"
                        )
                    )
                if complete and not progress.complete:
                    raise _ResponseError(
                        ProtocolError("trailing response invalidated complete identity")
                    )
                complete = progress.complete
                if isinstance(progress.result, IdentityResult):
                    result = progress.result
                if complete and not discard_s:
                    break
            if single_reply and subscription.get_health().overflows != overflows:
                raise _TransportProbeError(
                    DiscoveryError("identity receive queue overflowed")
                )
            if not complete or (single_reply and _budget.expired()):
                raise _NoResponse(matched=matched_any)
            try:
                current = current.build_next_transaction()
            except Exception as error:
                raise _ResponseError(error) from error
    finally:
        subscription.close()
    if result is None:
        raise _ResponseError(ProtocolError("identity transaction returned no result"))
    return result


def _discard_responses(
    subscription: RouteSubscription[object, CANRouteKey], duration_s: float
) -> None:
    """Drain one bounded late-response window before starting a fresh attempt."""

    deadline = time.monotonic() + _budget.remaining(duration_s)
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            subscription.receive(timeout_s=remaining)
        except RxTimeout:
            break


def _send_requests(
    transport: object,
    requests: tuple[object, ...],
    config: DiscoveryConfig,
    *,
    minimum_interval_s: float = 0.0,
) -> tuple[SendResult, ...]:
    send = getattr(transport, "send", None)
    if not callable(send):
        raise DiscoveryError("probe transport lacks send()")
    results: list[SendResult] = []
    for index, request in enumerate(requests):
        _budget.remaining(config.send_timeout_s)
        receipt = send(request)
        result = receipt.result(timeout=_budget.remaining(config.send_timeout_s))
        if result.outcome is not SendOutcome.DISPATCHED:
            raise DiscoveryError(
                f"probe send completed as {result.outcome.value}",
                operation="send_identity_probe",
            )
        results.append(result)
        interval = max(config.inter_request_delay_s, minimum_interval_s)
        if index + 1 < len(requests) and interval:
            time.sleep(_budget.remaining(interval))
    return tuple(results)


def _claim_results(
    route_keys: tuple[CANRouteKey, ...],
    requests: tuple[object, ...],
    results: tuple[SendResult, ...],
) -> dict[tuple[CANRouteKey, int | None], SendResult]:
    """Associate each sent request with its exact response route.

    A transaction may subscribe to more routes than its current stage uses
    (for example L30 identity keeps both DeviceInfo and product-code routes).
    Derive the stage route from the request and retain the individual claim
    boundary so a later request cannot authorize an earlier response.
    """

    if len(requests) != len(results):
        raise DiscoveryError("identity request and receipt counts differ")
    claims: dict[tuple[CANRouteKey, int | None], SendResult] = {}
    for request, result in zip(requests, results, strict=True):
        if result.claimed_at_s is None:
            raise DiscoveryError("dispatched identity probe has no claim timestamp")
        route = _response_route_for_request(request, route_keys)
        discriminator = (
            request.data[0]
            if isinstance(request, can.Message)
            and request.data
            and route.arbitration_id == request.arbitration_id
            else None
        )
        claims.setdefault((route, discriminator), result)
    return claims


def _response_route_for_request(
    request: object, route_keys: tuple[CANRouteKey, ...]
) -> CANRouteKey:
    """Find the subscribed route corresponding to one protocol request."""

    candidates: list[CANRouteKey] = []
    if isinstance(request, can.Message):
        candidates.append(CANRouteKey(request.arbitration_id, request.is_extended_id))
        if not request.is_extended_id:
            candidates.append(CANRouteKey(request.arbitration_id | 0x400, False))
    elif isinstance(request, CANFDMessage):
        if request.is_extended_id:
            # L30 sets the response bit or swaps source and destination.
            candidates.append(
                CANRouteKey(request.arbitration_id | z_framing.RESPONSE_BIT, True)
            )
            try:
                frame = parse_l30_can_id(request.arbitration_id)
            except (HandError, ValueError):
                pass
            else:
                candidates.append(
                    l30_response_route(
                        parent=frame.parent,
                        subcommand=frame.subcommand,
                        write=frame.access == 1,
                        node_id=frame.destination_id,
                        host_id=frame.source_id,
                    )
                )
        else:
            # O30 uses standard request IDs and response_id=request_id|0x400.
            candidates.append(CANRouteKey(request.arbitration_id | 0x400, False))
    for candidate in candidates:
        if candidate in route_keys:
            return candidate
    raise DiscoveryError("identity request has no subscribed response route")


def _response_after_claim(
    route: CANRouteKey,
    message: object,
    received_at_s: float,
    claims: dict[tuple[CANRouteKey, int | None], SendResult],
    *,
    received_order: int | None = None,
) -> bool:
    if getattr(message, "is_rx", True) is False:
        return False
    discriminator = (
        message.data[0] if isinstance(message, can.Message) and message.data else None
    )
    claim = claims.get((route, discriminator))
    if claim is None:
        # HOP classic uses request_id | 0x400 and may return an error MI instead
        # of the requested MI. Its claim is endpoint-wide, as with HOP FD.
        claim = claims.get((route, None))
    # The broadcast C0 request is sent to 0xFF while a transport routes a
    # device's reply on its real 0x27/0x28 address. Permit that explicit
    # discovery claim for either default reply route only.
    if claim is None and route in CLASSIC_DEFAULT_ROUTES:
        claim = claims.get((CLASSIC_BROADCAST_ROUTE, discriminator))
    if claim is None:
        return False
    claimed_order = getattr(claim, "claimed_order", None)
    if received_order is not None and claimed_order is not None:
        return received_order > claimed_order
    return claim.claimed_at_s is not None and received_at_s >= claim.claimed_at_s


def _open_transport(transport: object) -> None:
    open_transport = getattr(transport, "open", None)
    if not callable(open_transport):
        raise DiscoveryError("probe transport lacks open()")
    open_transport()


def _close_transport(transport: object) -> None:
    close_transport = getattr(transport, "close", None)
    if not callable(close_transport):
        raise DiscoveryError("probe transport lacks close()")
    close_transport()


def _group_by_route(
    messages: tuple[object, ...],
) -> dict[CANRouteKey, tuple[object, ...]]:
    grouped: defaultdict[CANRouteKey, list[object]] = defaultdict(list)
    for message in messages:
        if not isinstance(message, (can.Message, CANFDMessage)):
            continue
        grouped[CANRouteKey(message.arbitration_id, message.is_extended_id)].append(
            message
        )
    return {key: tuple(value) for key, value in grouped.items()}


def _classic_response_bytes(
    responses: tuple[object, ...],
    route: CANRouteKey,
) -> bytes | None:
    fragments: list[bytes] = []
    for response in responses:
        data = matching_data(response, route)
        if data is not None and len(data) >= 3:
            fragments.append(data[2:])
    raw = b"".join(fragments).rstrip(b"\x00")
    return raw or None


def _channel_matches_model(
    channel: DiscoveryChannel,
    model: str,
    side: HandSide | None,
) -> bool:
    capabilities = get_declared_capabilities(model, side=side)
    required = capabilities.transport
    return (
        channel.nominal_bitrate is None
        or channel.nominal_bitrate == required.nominal_bitrate
    ) and (
        # A profile with no declared data bitrate (e.g. O30, CAN FD with BRS
        # disabled) accepts any interface data bitrate.
        required.data_bitrate is None
        or channel.data_bitrate is None
        or channel.data_bitrate == required.data_bitrate
    )


def _channel_matches_classic(channel: DiscoveryChannel) -> bool:
    required = get_declared_capabilities("L6", side=HandSide.LEFT).transport
    return (
        channel.nominal_bitrate is None
        or channel.nominal_bitrate == required.nominal_bitrate
    )


def _transport_spec(
    source: DiscoverySource,
    channel: DiscoveryChannel,
    wire_protocol: TransportKind,
) -> TransportSpec:
    if channel.transport_specs:
        for spec in channel.transport_specs:
            if spec.kind is wire_protocol:
                return spec
        raise DiscoveryError("channel has no matching transport recipe")
    return TransportSpec(
        provider=channel.provider,
        channel=channel.name,
        kind=wire_protocol,
        nominal_bitrate=channel.nominal_bitrate,
        data_bitrate=(
            channel.data_bitrate if wire_protocol is TransportKind.CAN_FD else None
        ),
        factory=lambda: source.create_transport(channel, wire_protocol),
    )


def _verified_candidate(
    channel: DiscoveryChannel,
    wire_protocol: TransportKind,
    address: DiscoveryAddress,
    transport: TransportSpec,
    result: IdentityResult,
    *,
    reported_side: HandSide | None = None,
) -> DiscoveryCandidate:
    if (result.capabilities.model, result.capabilities.side) != (
        result.device_info.model,
        result.device_info.side,
    ):
        raise ValidationError("verified identity profile disagrees with device info")
    return DiscoveryCandidate(
        channel=channel,
        wire_protocol=wire_protocol,
        address=address,
        status=DiscoveryStatus.VERIFIED,
        identity=_identity_from_result(result, side=result.device_info.side),
        transport=transport,
        reported_side=reported_side,
        # Discovery completes a real identity acquisition, independently of
        # any future connection. Keep wire evidence private, just as get_device_info.
        device_info=project_device_info(
            replace(
                result.device_info,
                meta=SampleMeta(1, time_ns(), 0, DataOrigin.DEVICE_RESPONSE),
            )
        ),
    )


def _identity_from_result(
    result: IdentityResult,
    *,
    side: HandSide | None,
) -> DiscoveryIdentity:
    info = result.device_info
    return DiscoveryIdentity(
        model=info.model,
        side=side,
        serial_number=info.serial_number,
        pcb_version=project_version(info.pcb_version),
        firmware_version=project_version(info.firmware_version),
        mechanical_version=project_version(info.mechanical_version),
        product_code=info.product_code,
        sensor_variant=info.sensor_variant,
        raw_identity=info.raw_identity,
        fingerprint=result.fingerprint,
    )


def _partial_candidate(
    *,
    channel: DiscoveryChannel,
    wire_protocol: TransportKind,
    address: DiscoveryAddress,
    transport: TransportSpec,
    model: str | None,
    side: HandSide | None,
    problem: DiscoveryProblem,
    product_code: str | None = None,
    raw_identity: bytes | tuple[int, ...] | None = None,
) -> DiscoveryCandidate:
    return DiscoveryCandidate(
        channel=channel,
        wire_protocol=wire_protocol,
        address=address,
        status=DiscoveryStatus.PARTIAL,
        identity=DiscoveryIdentity(
            model=model,
            side=side,
            product_code=product_code,
            raw_identity=raw_identity,
        ),
        transport=transport,
        problems=(problem,),
    )


def _problem_from_error(error: Exception) -> DiscoveryProblem:
    if isinstance(error, IdentityMismatchError):
        code = "identity_mismatch"
    elif isinstance(error, ProtocolError):
        code = "malformed_identity"
    elif isinstance(error, HandError):
        code = error.code.value
    else:
        code = "malformed_identity"
    message = str(error) or type(error).__name__
    return DiscoveryProblem(code, message)


def _record_failure(
    failures: list[DiscoveryFailure],
    *,
    operation: str,
    error: Exception,
    channel: DiscoveryChannel,
    wire_protocol: TransportKind,
    cleanup: Callable[[], None] | None = None,
) -> None:
    cause = error.error if isinstance(error, _TransportProbeError) else error
    code_value = getattr(getattr(cause, "code", None), "value", None)
    failures.append(
        DiscoveryFailure(
            operation=operation,
            code=code_value
            or (
                "scan_timeout"
                if isinstance(cause, TimeoutError) and _budget.expired()
                else "discovery_failure"
            ),
            message=str(cause) or type(cause).__name__,
            error_type=type(cause).__name__,
            channel=channel,
            wire_protocol=wire_protocol,
            cleanup=cleanup,
        )
    )


__all__ = ["discover_hands"]
