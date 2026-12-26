"""Actor-thread execution of one protocol transaction at a time."""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable
from contextlib import closing
from dataclasses import dataclass
from typing import Any, cast

from linkerbot_transport import SendOutcome, SendReceipt

from ..api.can_configuration import CANConfiguration
from ..api.errors import (
    ClosedError,
    DeviceNotReadyError,
    ProtocolError,
    TimeoutError,
    TransportError,
    ValidationError,
)
from ..capabilities.types import DeviceCapabilities, TelemetrySemantic
from ..protocols._native import schedule
from ..protocols.base import (
    IdentityResult,
    ProtocolBackend,
    ProtocolTransaction,
    ResponseProgress,
    SamplePayload,
    SensorInfoResult,
)
from ._clock import RuntimeClock, collection_time
from ._errors import ResponseTimeoutError
from ._native_cycle import CycleResult, L6Request
from ._route_mailbox import InboundMessage
from ._transport_binding import TransportBinding
from .metrics import RuntimeMetrics
from .snapshot_store import SnapshotStore


class TransactionSuperseded(Exception):
    """Internal signal that no frame in a replaceable batch was sent."""


DispatchGuard = schedule.DispatchGuard


@dataclass(frozen=True, slots=True)
class TransactionOutcome:
    """Decoded result and publications from one complete transaction."""

    result: IdentityResult | SamplePayload | SensorInfoResult | CANConfiguration | None
    acknowledged: bool
    publications: tuple[tuple[SamplePayload, object], ...]
    sent_frames: int


@dataclass(frozen=True, slots=True)
class _StageOutcome:
    """Internal result of one dispatched stage in a transaction chain."""

    result: IdentityResult | SamplePayload | SensorInfoResult | CANConfiguration | None
    acknowledged: bool
    publications: tuple[tuple[SamplePayload, object], ...]
    sent_frames: int


@dataclass(frozen=True, slots=True)
class PendingTransaction:
    """A protocol request accepted by transport but not yet completed."""

    transaction: ProtocolTransaction
    receipt: SendReceipt
    capabilities: DeviceCapabilities
    publish_generation: int | None
    started_at_s: float
    deadline_at_s: float | None
    priority: int
    response_timeout_s: float | None = None


@dataclass(frozen=True, slots=True)
class _QuarantinedTransaction:
    transaction: ProtocolTransaction
    deadline_at_s: float


class TransactionRunner:
    """Dispatch request batches and feed routed responses to model codecs."""

    def __init__(
        self,
        *,
        binding: TransportBinding,
        backend: ProtocolBackend,
        endpoint_id: Hashable,
        clock: RuntimeClock,
        wake: threading.Event,
        stop: threading.Event,
        recovery_requested: Callable[[], bool],
        next_message: Callable[[], InboundMessage | None],
        receiver_error: Callable[[], BaseException | None],
        report_error: Callable[[BaseException], None],
        snapshot_store: SnapshotStore,
        metrics: RuntimeMetrics,
        dispatch_guard: DispatchGuard | None = None,
        on_stage_start: Callable[[float], None] | None = None,
        default_response_timeout_s: float | None = None,
        execution_deadline_at_s: float | None = None,
    ) -> None:
        self._binding = binding
        self._backend = backend
        self._endpoint_id = endpoint_id
        self._clock = clock
        self._wake = wake
        self._stop = stop
        self._recovery_requested = recovery_requested
        self._next_message = next_message
        self._receiver_error = receiver_error
        self._report_error = report_error
        self._snapshot_store = snapshot_store
        self._metrics = metrics
        self._quarantined: dict[Hashable, _QuarantinedTransaction] = {}
        self._dispatch_guard = dispatch_guard or DispatchGuard()
        self._on_stage_start = on_stage_start
        self._stage_durations: dict[Hashable, float] = {}
        self._default_response_timeout_s = default_response_timeout_s
        self._execution_deadline_at_s = execution_deadline_at_s

    def probe_address(
        self,
        request: object,
        response_route: Hashable,
        *,
        capabilities: DeviceCapabilities,
        timeout_s: float,
    ) -> bool:
        """Check for a conflicting endpoint without taking over its RX route.

        Only a successfully dispatched probe followed by a full silent window
        counts as absence. A failed send or interrupted recovery must propagate.
        """
        if self._on_stage_start is not None:
            self._on_stage_start(timeout_s)
        with closing(
            self._binding.subscribe_routes(
                (response_route,), queue_capacity=1, on_available=self._wake.set
            )
        ) as route:
            key = ("address_check", response_route)
            self.execute(
                ProtocolTransaction(
                    key=key,
                    correlation_key=key,
                    request_messages=(request,),
                    response_timeout_s=0,
                    estimated_duration_s=timeout_s,
                ),
                capabilities=capabilities,
                publish_generation=None,
                latest_family=None,
                priority=100,
            )
            deadline = self._clock.monotonic() + timeout_s
            if self._execution_deadline_at_s is not None:
                deadline = min(deadline, self._execution_deadline_at_s)
            while True:
                self._wake.clear()
                now = self._clock.monotonic()
                self.raise_if_interrupted()
                if route.try_receive() is not None or route.get_health().overflows:
                    return True
                if now >= deadline:
                    return False
                self._clock.wait(self._wake, deadline - now)

    def execute(
        self,
        transaction: ProtocolTransaction,
        *,
        capabilities: DeviceCapabilities,
        publish_generation: int | None,
        latest_family: Hashable | None,
        priority: int,
        deadline_at_s: float | None = None,
        on_dispatched: Callable[[float, int], None] | None = None,
        on_stage_boundary: Callable[[float, float | None], None] | None = None,
        require_published_semantic: TelemetrySemantic | None = None,
        response_timeout_s: float | None = None,
    ) -> TransactionOutcome:
        """Execute one transaction without allowing another correlation conflict."""

        pending = self.begin(
            transaction,
            capabilities=capabilities,
            publish_generation=publish_generation,
            latest_family=latest_family,
            priority=priority,
            deadline_at_s=deadline_at_s,
            response_timeout_s=response_timeout_s,
        )
        return self.complete(
            pending,
            on_dispatched=on_dispatched,
            on_stage_boundary=on_stage_boundary,
            require_published_semantic=require_published_semantic,
        )

    def begin(
        self,
        transaction: ProtocolTransaction,
        *,
        capabilities: DeviceCapabilities,
        publish_generation: int | None,
        latest_family: Hashable | None,
        priority: int,
        deadline_at_s: float | None = None,
        response_timeout_s: float | None = None,
    ) -> PendingTransaction:
        """Submit a transaction and return before its transport receipt completes."""

        if response_timeout_s is None:
            response_timeout_s = self._default_response_timeout_s
        if self._execution_deadline_at_s is not None:
            deadline_at_s = (
                self._execution_deadline_at_s
                if deadline_at_s is None
                else min(deadline_at_s, self._execution_deadline_at_s)
            )
        self.raise_if_interrupted()
        if self._on_stage_start is not None:
            self._on_stage_start(_stage_wait_budget(transaction, response_timeout_s))
        self._wait_for_quarantine(
            transaction.correlation_key,
            pre_dispatch_delay_s=transaction.pre_dispatch_delay_s,
            capabilities=capabilities,
            generation=publish_generation,
            deadline_at_s=deadline_at_s,
        )
        started = self._clock.monotonic()
        receipt = self._binding.submit(
            transaction.request_messages,
            request_interval_s=transaction.request_interval_s,
            endpoint_id=self._endpoint_id,
            latest_family=latest_family,
            priority=priority,
            deadline_at_s=deadline_at_s,
        )
        receipt.add_done_callback(lambda _receipt: self._wake.set())
        return PendingTransaction(
            transaction=transaction,
            receipt=receipt,
            capabilities=capabilities,
            publish_generation=publish_generation,
            started_at_s=started,
            deadline_at_s=deadline_at_s,
            priority=priority,
            response_timeout_s=response_timeout_s,
        )

    def replace_pending(
        self,
        transaction: ProtocolTransaction,
        *,
        capabilities: DeviceCapabilities,
        publish_generation: int | None,
        latest_family: Hashable,
        priority: int,
        deadline_at_s: float | None = None,
    ) -> PendingTransaction | None:
        """Replace a still-unclaimed keyed request without adding a new job."""

        started = self._clock.monotonic()
        receipt = self._binding.replace_latest_if_pending(
            transaction.request_messages,
            request_interval_s=transaction.request_interval_s,
            endpoint_id=self._endpoint_id,
            latest_family=latest_family,
            priority=priority,
            deadline_at_s=deadline_at_s,
        )
        if receipt is None:
            return None
        receipt.add_done_callback(lambda _receipt: self._wake.set())
        return PendingTransaction(
            transaction=transaction,
            receipt=receipt,
            capabilities=capabilities,
            publish_generation=publish_generation,
            started_at_s=started,
            deadline_at_s=deadline_at_s,
            priority=priority,
            response_timeout_s=self._default_response_timeout_s,
        )

    def complete(
        self,
        pending: PendingTransaction,
        *,
        on_dispatched: Callable[[float, int], None] | None = None,
        on_stage_boundary: Callable[[float, float | None], None] | None = None,
        require_published_semantic: TelemetrySemantic | None = None,
    ) -> TransactionOutcome:
        """Finish every response-gated stage and publish canonical samples.

        ``require_published_semantic`` makes "the caller actually got its data"
        part of the transaction's success condition. It has to be checked here
        rather than by the caller: ``transaction_completed`` below clears the
        consecutive-error counter, so a check made after this returns would be
        counted only after the counter had already been reset.
        """

        started_at_s = pending.started_at_s
        sent_frames = 0
        publications: tuple[tuple[SamplePayload, object], ...] = ()
        result: (
            IdentityResult | SamplePayload | SensorInfoResult | CANConfiguration | None
        ) = None
        acknowledged = False

        def dispatched(timestamp: float, count: int) -> None:
            if on_dispatched is not None:
                on_dispatched(timestamp, sent_frames + count)

        # Native cycles already own their stage transitions. This adapter
        # resolves a Python backend's successor only after a successful reply.
        current = pending
        try:
            while True:
                tx = current.transaction
                final = (
                    tx.next_transaction is None and not tx.has_dynamic_next_transaction
                )
                outcome = self._complete_stage(
                    current,
                    on_dispatched=dispatched
                    if final and on_dispatched is not None
                    else None,
                )
                sent_frames += outcome.sent_frames
                publications += outcome.publications
                if outcome.result is not None:
                    result = outcome.result
                acknowledged = outcome.acknowledged
                if current is not pending or not final:
                    schedule.record_stage(
                        self._stage_durations,
                        tx.key,
                        current.started_at_s,
                        self._clock.monotonic(),
                    )
                following = tx.build_next_transaction()
                if following is None:
                    break
                if tx.yield_after_response and on_stage_boundary is not None:
                    on_stage_boundary(
                        following.estimated_duration_s,
                        self._stage_durations.get(following.key),
                    )
                current = self.begin(
                    following,
                    capabilities=pending.capabilities,
                    publish_generation=pending.publish_generation,
                    latest_family=None,
                    priority=pending.priority,
                    deadline_at_s=pending.deadline_at_s,
                    response_timeout_s=pending.response_timeout_s,
                )
            if require_published_semantic is not None and not any(
                payload.semantic is require_published_semantic
                for payload, _sample in publications
            ):
                raise ProtocolError(
                    "read transaction did not publish "
                    f"{require_published_semantic.value}"
                )
        except BaseException as error:
            _record_sent_frames(error, sent_frames)
            raise

        completed_at = self._clock.monotonic()
        self._metrics.transaction_completed(
            timestamp=completed_at,
            duration_s=max(0.0, completed_at - started_at_s),
        )
        return TransactionOutcome(result, acknowledged, publications, sent_frames)

    def resume_deadline(self) -> float:
        """Honor a prior synchronous transaction's settling and late-RX guards."""
        return max(
            self._dispatch_guard.not_before_s,
            max(
                (item.deadline_at_s for item in self._quarantined.values()), default=0.0
            ),
        )

    def complete_native(
        self,
        transaction: ProtocolTransaction | L6Request | SamplePayload,
        event: CycleResult,
        *,
        generation: int,
        require_published_semantic: TelemetrySemantic | None = None,
    ) -> TransactionOutcome:
        """Publish a decoded L6 sample or replay a generic plan after wire completion."""
        if event.sent_frames:
            self._metrics.sent(timestamp=event.dispatched_at)
        if any(event.replies) or (event.l6 and event.l6[2]):
            self._metrics.received(timestamp=event.completed_at)
        try:
            current: ProtocolTransaction | None = None
            payloads: tuple[SamplePayload, ...] = ()
            result = None
            acknowledged = False
            if isinstance(transaction, SamplePayload):
                result = transaction
                payloads = (transaction,)
            elif isinstance(transaction, L6Request):
                if event.status == "timeout":
                    raise ResponseTimeoutError(
                        transaction.key,
                        response_timeout_s=self._default_response_timeout_s
                        or transaction.response_timeout_s,
                        late_response_guard_s=transaction.late_response_guard_s,
                    )
                if event.status == "invalid":
                    raise ProtocolError("invalid native L6 response")
                if event.status != "ok":
                    # An earlier finger's rows don't prove the next send succeeded.
                    raise TransportError("native L6 transmission failed")
                result = transaction.payload(event)
                payloads = (result,)
            else:
                current = transaction
            index = 0
            while current is not None:
                replies = event.replies[index] if index < len(event.replies) else ()
                payloads += current.dispatch_publications
                if current.expects_response:
                    complete = False
                    for message in replies:
                        progress = current.consume(message)
                        if not progress.matched:
                            continue
                        batch = progress.publications
                        if isinstance(progress.result, SamplePayload):
                            batch += (progress.result,)
                        payloads += _deduplicate_payloads(batch)
                        if progress.complete:
                            complete = True
                            result = progress.result
                            acknowledged = progress.acknowledged
                            if acknowledged != current.response_acknowledges_command:
                                raise ProtocolError(
                                    "native response ACK disagrees with codec"
                                )
                            break
                    if not complete:
                        if event.status == "timeout":
                            raise ResponseTimeoutError(
                                current.key,
                                response_timeout_s=self._default_response_timeout_s
                                or current.response_timeout_s,
                                late_response_guard_s=current.late_response_guard_s,
                            )
                        if event.status == "failed" and not replies:
                            raise TransportError("native hand transmission failed")
                        raise ProtocolError("incomplete native hand response")
                current = current.build_next_transaction()
                index += 1
            if event.status != "ok":
                raise TransportError("native hand transaction failed")
            if require_published_semantic is not None and not any(
                payload.semantic is require_published_semantic for payload in payloads
            ):
                raise ProtocolError(
                    f"read transaction did not publish {require_published_semantic.value}"
                )
            publications = self._publish(
                payloads, generation=generation, received_at=event.completed_at
            )
            self._metrics.transaction_completed(
                timestamp=event.completed_at,
                duration_s=max(0.0, event.completed_at - event.dispatched_at),
            )
            return TransactionOutcome(
                result, acknowledged, publications, event.sent_frames
            )
        except BaseException as error:
            _record_sent_frames(error, event.sent_frames)
            raise

    def _complete_stage(
        self,
        pending: PendingTransaction,
        *,
        on_dispatched: Callable[[float, int], None] | None,
    ) -> _StageOutcome:
        """Finish one stage without exposing a whole-command dispatch early."""

        transaction = pending.transaction
        receipt = pending.receipt
        sent_frames = 0
        try:
            first_inbound = self._wait_for_receipt(pending)
            result = receipt.result()
            if result.outcome is SendOutcome.SUPERSEDED:
                raise TransactionSuperseded
            if result.outcome is not SendOutcome.DISPATCHED:
                raise ProtocolError(f"send ended as {result.outcome.value}")
            if result.claimed_at_s is None:
                raise ProtocolError("dispatched batch has no claim timestamp")
            dispatched_at = result.completed_at_s
            # Reserve the endpoint even if the ACK later times out or fails to
            # parse. The device may already have applied a mode-changing write.
            self._dispatch_guard.reserve(
                dispatched_at + transaction.post_dispatch_delay_s
            )
            sent_frames = len(transaction.request_messages)
            self._metrics.sent(timestamp=dispatched_at)
            if on_dispatched is not None:
                on_dispatched(dispatched_at, sent_frames)

            publications = self._publish(
                transaction.dispatch_publications,
                generation=pending.publish_generation,
            )
            if not transaction.expects_response:
                return _StageOutcome(
                    None,
                    False,
                    publications,
                    sent_frames,
                )
            response_timeout_s = (
                transaction.response_timeout_s
                if pending.response_timeout_s is None
                else pending.response_timeout_s
            )
            progress, response_publications = self._wait_for_response(
                transaction,
                capabilities=pending.capabilities,
                generation=pending.publish_generation,
                window=schedule.ResponseWindow(
                    result.claimed_at_s,
                    getattr(result, "claimed_order", None),
                    dispatched_at,
                    response_timeout_s,
                    pending.deadline_at_s,
                ),
                response_timeout_s=response_timeout_s,
                first_inbound=first_inbound,
            )
            publications += response_publications
            if progress.acknowledged != transaction.response_acknowledges_command:
                raise ProtocolError(
                    "response acknowledgement disagrees with transaction contract"
                )
            return _StageOutcome(
                progress.result,
                progress.acknowledged,
                publications,
                sent_frames,
            )
        except BaseException as error:
            if (
                sent_frames
                and transaction.late_response_consumer is not None
                and isinstance(error, ProtocolError)
            ):
                # Some write echoes share opcodes with reads. A parse failure
                # does not mean the device has stopped sending the other groups.
                self._quarantine_failed_response(transaction)
            _record_sent_frames(error, sent_frames)
            raise

    def process_unsolicited(
        self,
        inbound: InboundMessage,
        *,
        capabilities: DeviceCapabilities,
        generation: int | None,
    ) -> None:
        """Decode report traffic only when no request transaction owns it."""

        self._metrics.received(timestamp=inbound.received_at_s)
        if self._consume_quarantined(inbound.message):
            return
        self._publish_report(inbound, capabilities=capabilities, generation=generation)

    def _publish_report(
        self,
        inbound: InboundMessage,
        *,
        capabilities: DeviceCapabilities,
        generation: int | None,
    ) -> None:
        """Decode and publish report traffic behind a backend error boundary.

        ``ProtocolBackend.decode_report`` must return an empty tuple when a
        message is unmatched, but a backend that raises instead must never fail
        whichever transaction happens to be in flight.
        """

        try:
            payloads = self._backend.decode_report(inbound.message, capabilities)
        except Exception as error:  # noqa: BLE001 - report callback boundary
            self._report_error(error)
            return
        self._publish(payloads, generation=generation)

    def _wait_for_receipt(self, pending: PendingTransaction) -> InboundMessage | None:
        receipt = pending.receipt
        deadline = pending.deadline_at_s
        first = None
        while not receipt.done():
            self.raise_if_interrupted()
            self._wake.clear()
            if receipt.done():
                break
            now = self._clock.monotonic()
            if deadline is not None and now >= deadline:
                raise TimeoutError("transport queue deadline expired")
            # Leave later replies in the existing bounded route, in RX order.
            # A consumer can change identity, mapping or sensor caches: never
            # invoke it on the strength of a claim alone. DISPATCHED and the
            # final response window are checked by the normal receive path.
            if first is None:
                inbound = self._next_message()
                if inbound is not None:
                    if pending.transaction.expects_response and (
                        receipt.done()
                        or schedule.ResponseWindow.after_claim(
                            inbound.received_at_s,
                            inbound.received_order,
                            receipt.claimed_at_s,
                            getattr(receipt, "claimed_order", None),
                        )
                    ):
                        first = inbound
                    else:
                        self.process_unsolicited(
                            inbound,
                            capabilities=pending.capabilities,
                            generation=pending.publish_generation,
                        )
                    continue
            self.raise_if_interrupted()
            self._clock.wait(self._wake, None if deadline is None else deadline - now)
        return first

    def _wait_for_response(
        self,
        transaction: ProtocolTransaction,
        *,
        capabilities: DeviceCapabilities,
        generation: int | None,
        window: schedule.ResponseWindow,
        response_timeout_s: float,
        first_inbound: InboundMessage | None = None,
    ) -> tuple[ResponseProgress, tuple[tuple[SamplePayload, object], ...]]:
        """Accept only frames received before the response deadline.

        A paused actor may still drain timely frames already in the bounded,
        timestamp-ordered route queue. Newly received traffic cannot extend
        that finite backlog past the cutoff. Lifecycle/execution deadlines
        remain checked on every iteration, even while draining timely frames.
        """

        publications: tuple[tuple[SamplePayload, object], ...] = ()
        expired_inbound: InboundMessage | None = None
        try:
            while True:
                self.raise_if_interrupted()
                self._wake.clear()
                inbound = first_inbound
                first_inbound = None
                if inbound is None:
                    inbound = self._next_message()
                now = self._clock.monotonic()
                eligible = window.admit(
                    now,
                    inbound.received_at_s if inbound is not None else None,
                    inbound.received_order if inbound is not None else None,
                )
                if eligible is None:
                    expired_inbound = inbound
                    self.raise_if_interrupted()
                    raise ResponseTimeoutError(
                        transaction.key,
                        response_timeout_s=response_timeout_s,
                        late_response_guard_s=transaction.late_response_guard_s,
                    )
                if inbound is not None:
                    self._metrics.received(timestamp=inbound.received_at_s)
                    if self._consume_quarantined(inbound.message):
                        continue
                    if not eligible:
                        self._publish_report(
                            inbound, capabilities=capabilities, generation=generation
                        )
                        continue
                    self.raise_if_interrupted()
                    progress = transaction.consume(inbound.message)
                    if not progress.matched:
                        if generation is not None:
                            self._publish_report(
                                inbound,
                                capabilities=capabilities,
                                generation=generation,
                            )
                        continue
                    payloads = progress.publications
                    if isinstance(progress.result, SamplePayload):
                        payloads += (progress.result,)
                    publications += self._publish(
                        _deduplicate_payloads(payloads),
                        generation=generation,
                    )
                    if progress.complete:
                        return progress, publications
                    continue
                self.raise_if_interrupted()
                self._clock.wait(self._wake, window.deadline - now)
        except TimeoutError:
            self._quarantine_failed_response(transaction)
            if expired_inbound is not None:
                # The cutoff frame was already popped. Give it to quarantine
                # first, preserving unrelated reports without completing this
                # expired transaction or hiding its timeout behind a parser error.
                try:
                    self.process_unsolicited(
                        expired_inbound,
                        capabilities=capabilities,
                        generation=generation,
                    )
                except Exception as error:  # noqa: BLE001 - expired report boundary
                    self._report_error(error)
            raise

    def _quarantine_failed_response(self, transaction: ProtocolTransaction) -> None:
        if transaction.late_response_guard_s > 0:
            self._quarantined[transaction.correlation_key] = _QuarantinedTransaction(
                transaction=transaction,
                deadline_at_s=(
                    self._clock.monotonic() + transaction.late_response_guard_s
                ),
            )

    def _publish(
        self,
        payloads: tuple[SamplePayload, ...],
        *,
        generation: int | None,
        received_at: float | None = None,
    ) -> tuple[tuple[SamplePayload, object], ...]:
        if generation is None:
            return ()
        if payloads:
            self.raise_if_interrupted()
        published: list[tuple[SamplePayload, object]] = []
        for payload in payloads:
            now = self._clock.monotonic()
            collected_at, collected_at_ns = collection_time(self._clock)
            if received_at is not None:
                # An actor delayed by GC must not make an old wire sample fresh.
                lag = max(0.0, now - received_at)
                collected_at_ns -= round(lag * 1_000_000_000)
                collected_at = collected_at_ns / 1_000_000_000
                now = received_at
            sample = self._snapshot_store.publish(
                payload,
                generation=generation,
                collected_at=collected_at,
                collected_at_ns=collected_at_ns,
                collected_monotonic=now,
            )
            published.append((payload, sample))
        return tuple(published)

    def _wait_for_quarantine(
        self,
        correlation_key: Hashable,
        *,
        pre_dispatch_delay_s: float,
        capabilities: DeviceCapabilities,
        generation: int | None,
        deadline_at_s: float | None,
    ) -> None:
        """Quarantine first, then settle. Check the budget even under continuous RX."""
        ready_at = None
        while True:
            self.raise_if_interrupted()
            self._wake.clear()
            now = self._clock.monotonic()
            guard = self._quarantined.get(correlation_key)
            if guard is not None and now >= guard.deadline_at_s:
                del self._quarantined[correlation_key]
                guard = None
            if guard is not None:
                remaining = self._dispatch_guard.wait(
                    now, guard.deadline_at_s, deadline_at_s, settle=False
                )
            else:
                if ready_at is None:
                    ready_at = now + pre_dispatch_delay_s
                remaining = self._dispatch_guard.wait(now, ready_at, deadline_at_s)
            if remaining is None:
                raise TimeoutError("transaction deadline expired before dispatch")
            if not remaining:
                return
            inbound = self._next_message()
            if inbound is not None:
                self.process_unsolicited(
                    inbound,
                    capabilities=capabilities,
                    generation=generation,
                )
                continue
            self.raise_if_interrupted()
            self._clock.wait(self._wake, remaining)

    def _consume_quarantined(self, message: object) -> bool:
        now = self._clock.monotonic()
        for correlation_key, quarantined in tuple(self._quarantined.items()):
            if now >= quarantined.deadline_at_s:
                del self._quarantined[correlation_key]
                continue
            try:
                consumer = quarantined.transaction.late_response_consumer
                progress = (
                    quarantined.transaction.consume(message)
                    if consumer is None
                    else consumer(message)
                )
                if not isinstance(progress, ResponseProgress):
                    raise ValidationError(
                        "late_response_consumer must return ResponseProgress"
                    )
            except Exception as error:  # noqa: BLE001 - quarantine parse boundary
                # A quarantined transaction's parse failure must never be
                # attributed to whichever transaction is in flight now — the
                # same invariant _publish_report holds for decode_report. Drop
                # the entry as well: keeping it would re-raise on every later
                # frame for the rest of the guard window, and would block the
                # next transaction that shares this correlation key.
                del self._quarantined[correlation_key]
                self._report_error(error)
                return True
            if not progress.matched:
                continue
            if progress.complete:
                del self._quarantined[correlation_key]
            return True
        return False

    def wait_for_recovery_quiet(self, quiet_s: float) -> None:
        """Discard this endpoint's old replies before constructing a new round.

        Every received frame restarts the quiet interval. The recovery execution
        deadline and close still bound the wait, including continuous traffic.
        Protocols without a request sequence cannot distinguish a reply delayed
        beyond this interval from a reply to a later identical request.
        """

        quiet_until = self._clock.monotonic() + quiet_s
        while True:
            self.raise_if_interrupted()
            self._wake.clear()
            inbound = self._next_message()
            if inbound is not None:
                self._metrics.received(timestamp=inbound.received_at_s)
                quiet_until = self._clock.monotonic() + quiet_s
                continue
            self.raise_if_interrupted()
            now = self._clock.monotonic()
            if now >= quiet_until:
                self._quarantined.clear()
                return
            deadline = quiet_until
            if self._execution_deadline_at_s is not None:
                deadline = min(deadline, self._execution_deadline_at_s)
            self._clock.wait(self._wake, max(0.0, deadline - now))

    def raise_if_interrupted(self) -> None:
        """Raise when lifecycle control invalidates the active transaction."""

        if self._stop.is_set():
            raise ClosedError("device runtime is stopping")
        if self._recovery_requested():
            raise DeviceNotReadyError("device recovery was requested")
        if (
            self._execution_deadline_at_s is not None
            and self._clock.monotonic() >= self._execution_deadline_at_s
        ):
            raise TimeoutError("recovery execution budget expired")
        receiver_error = self._receiver_error()
        if receiver_error is not None:
            raise receiver_error


def _stage_wait_budget(
    transaction: ProtocolTransaction, response_timeout_s: float | None
) -> float:
    """Budget one actual startup stage, including its protocol-imposed waits."""

    response_wait = (
        transaction.response_timeout_s
        if response_timeout_s is None
        else response_timeout_s
    )
    return schedule.stage_budget(
        response_wait if transaction.expects_response else 0.0,
        len(transaction.request_messages),
        transaction.request_interval_s,
        transaction.pre_dispatch_delay_s,
        transaction.post_dispatch_delay_s,
        transaction.late_response_guard_s,
    )


def _deduplicate_payloads(
    payloads: tuple[SamplePayload, ...],
) -> tuple[SamplePayload, ...]:
    result: list[SamplePayload] = []
    for payload in payloads:
        if payload not in result:
            result.append(payload)
    return tuple(result)


def _record_sent_frames(error: BaseException, prior_frames: int) -> None:
    """Attach a cumulative count without obscuring the original error type."""

    current_frames = getattr(error, "transaction_sent_frames", None)
    if current_frames is None:
        current_frames = getattr(error, "sent_frames", 0)
    try:
        cast(Any, error).transaction_sent_frames = prior_frames + current_frames
    except (AttributeError, TypeError):
        pass


__all__ = [
    "DispatchGuard",
    "PendingTransaction",
    "TransactionOutcome",
    "TransactionRunner",
    "TransactionSuperseded",
]
