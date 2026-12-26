"""Single device actor owning protocol work, polling, and safe recovery."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Protocol, cast

from ..api._readings import ForceSample, RawNumber
from ..api.can_configuration import CANConfiguration
from ..api.commands import AckSupport, CommandFamily, CommandStage
from ..api.config import DeviceConfig, PollingPlan
from ..api.enums import DataOrigin
from ..api.errors import (
    ClosedError,
    DeviceNotReadyError,
    ErrorCode,
    HandError,
    IdentityMismatchError,
    ProtocolError,
    TimeoutError,
    TransportError,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
)
from ..api.sensor_info import sensor_info_from_profile
from ..capabilities.force import FORCE_QUERIES
from ..capabilities.types import CommandSemantic, DeviceCapabilities, TelemetrySemantic
from ..protocols._native import schedule
from ..protocols.base import (
    ProtocolBackend,
    ProtocolTransaction,
    SamplePayload,
    SensorInfoResult,
)
from ..protocols.modbus.backend import ModbusRegisterBackend
from ._can_configuration import (
    CAN_CONFIGURATION_KEY,
    CANConfigurationBackend,
    CANConfigurationWrite,
)
from ._clock import RuntimeClock, low_latency_waits
from ._connection_initializer import ConnectionInitializer
from ._errors import ResponseTimeoutError, as_hand_error
from ._native_cycle import (
    ActorWake,
    CycleResult,
    L6Request,
    NativeCycles,
    poll_result,
)
from ._operation_ticket import OperationTicket
from ._route_mailbox import InboundMessage, RouteMailbox
from ._runtime_state import RuntimeState
from ._transaction_runner import (
    DispatchGuard,
    PendingTransaction,
    TransactionRunner,
    TransactionSuperseded,
)
from ._transport_arbiter import BatchDispatchError
from ._transport_binding import TransportBinding
from .command_scheduler import CommandIngress, ScheduledCommand, SchedulingPolicy
from .metrics import RuntimeMetrics
from .poll_scheduler import PollScheduler
from .snapshot_store import SnapshotStore
from .transactions import (
    DEVICE_INFO_KEY,
    SENSOR_INFO_KEY,
    TransactionClaim,
    TransactionCoordinator,
)

_LOGGER = logging.getLogger(__name__)


class _ValueOperationBackend(Protocol):
    """Optional extension for a discrete operation carrying a validated target."""

    def operation_transaction(
        self,
        operation: str,
        capabilities: DeviceCapabilities,
        *,
        values: tuple[RawNumber, ...],
    ) -> ProtocolTransaction: ...


class DeviceActor:
    """Execute all stateful device work on one owner thread."""

    def __init__(
        self,
        *,
        config: DeviceConfig,
        backend: ProtocolBackend,
        binding: TransportBinding,
        state: RuntimeState,
        commands: CommandIngress,
        transactions: TransactionCoordinator,
        polling: PollScheduler,
        snapshot_store: SnapshotStore,
        metrics: RuntimeMetrics,
        clock: RuntimeClock,
        wake: ActorWake,
    ) -> None:
        self._config = config
        self._backend = backend
        self._binding = binding
        self._state = state
        self._commands = commands
        self._transactions = transactions
        self._polling = polling
        self._snapshot_store = snapshot_store
        self._metrics = metrics
        self._clock = clock
        self._wake = wake
        self._cycle: NativeCycles | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._mailbox = RouteMailbox(
            binding=binding,
            route_keys=backend.route_keys,
            route_capacity=config.route_queue_capacity,
            mailbox_capacity=config.mailbox_capacity,
            wake=wake,
        )
        self._initializer = ConnectionInitializer(
            backend=backend,
            state=state,
            commands=commands,
            transactions=transactions,
            polling=polling,
            snapshot_store=snapshot_store,
            metrics=metrics,
            clock=clock,
            identity_timeout_s=config.identity_timeout_s,
        )
        self._can_reconfiguring = threading.Event()
        self._control_lock = threading.Lock()
        self._initial_ticket: OperationTicket | None = None
        self._recovery = schedule.RecoveryWindow(
            config.reconnect_initial_delay_s, config.auto_reconnect
        )
        self._recovery_ticket: OperationTicket | None = None
        self._saved_polling_plan: PollingPlan | None = None
        self._next_command_at = 0.0
        self._dispatch_guard = DispatchGuard()
        self._prefer_transaction = False
        self._prefer_inbound = False

    def start(self) -> OperationTicket:
        """Start one actor generation; initialization remains actor-owned."""

        with self._control_lock:
            if self._thread is not None and self._thread.is_alive():
                if self._initial_ticket is None:
                    raise ProtocolError("actor has no initialization ticket")
                return self._initial_ticket
            self._stop = threading.Event()
            self._can_reconfiguring.clear()
            self._mailbox.reset()
            self._initial_ticket = OperationTicket(
                deadline_at_s=self._clock.monotonic() + self._config.shutdown_timeout_s
            )
            self._recovery = schedule.RecoveryWindow(
                self._config.reconnect_initial_delay_s, self._config.auto_reconnect
            )
            self._recovery_ticket = None
            self._saved_polling_plan = None
            self._next_command_at = 0.0
            self._prefer_transaction = False
            self._prefer_inbound = False
            self._thread = threading.Thread(
                target=self._run,
                name=f"LinkerbotHand.{self._state.declared.model}.actor",
                daemon=False,
            )
            self._thread.start()
            return self._initial_ticket

    def begin_can_reconfiguration(self) -> None:
        """Suppress automatic recovery with old connection parameters."""
        self._can_reconfiguring.set()

    @property
    def _performing_recovery(self) -> bool:
        return self._recovery.running

    def request_recovery(self, *, preparation_deadline_s: float) -> OperationTicket:
        """Coalesce explicit recovery callers onto the next safe generation."""

        not_ready = DeviceNotReadyError(
            "device recovery was requested",
            operation="recover",
            model=self._state.declared.model,
            generation=self._state.generation(),
        )
        with self._control_lock:
            ticket = self._recovery_ticket
            if ticket is not None and not ticket.event.is_set():
                return ticket
            ticket = OperationTicket()
            prepare_transport = not self._performing_recovery
            if prepare_transport:
                # A shared arm can veto a channel reset. Check before revoking
                # admission or invalidating the hand's current generation.
                try:
                    self._binding.check_recovery_allowed()
                except Exception as error:  # noqa: BLE001 - recovery validation boundary
                    ticket.fail(self._classify(error, "recover"))
                    return ticket
            self._recovery_ticket = ticket
            if not prepare_transport:
                # Join an automatic recovery without changing its deadline or
                # closing admission again while it is committing its baseline.
                return ticket
            deadline = self._recovery.begin(
                self._clock.monotonic(), self._config.recovery_timeout_s, True
            )
            preparation_deadline_s = min(preparation_deadline_s, deadline)
        self._state.stop_admission()
        self._commands.reject_new(not_ready)
        self._transactions.reject_new(not_ready)
        if prepare_transport:
            drain_failure: HandError | None = None
            try:
                # Make queued transport work unreachable before its public handle
                # can become FAILED. A bounded drain failure is returned to the
                # caller instead of scheduling a delayed, unobserved recovery.
                self.halt_native()
                self._binding.stop_admission_and_drain(
                    timeout_s=max(
                        1e-6, preparation_deadline_s - self._clock.monotonic()
                    )
                )
            except Exception as error:  # noqa: BLE001 - recovery preparation boundary
                drain_failure = self._classify(error, "recover")
                self._metrics.faulted(drain_failure)
        else:
            drain_failure = None
        self._commands.fail_pending(not_ready)
        self._transactions.fail_all(not_ready)
        with self._control_lock:
            self._recovery.prepared(self._clock.monotonic(), drain_failure is None)
            if drain_failure is not None:
                ticket.fail(drain_failure)
        self._wake.set()
        return ticket

    def stop(self, *, timeout_s: float) -> None:
        """Stop route admission and join actor/receiver within one deadline."""

        deadline = self._clock.monotonic() + timeout_s
        self._stop.set()
        self._wake.set()
        self._mailbox.close()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - self._clock.monotonic()))
            if thread.is_alive():
                raise TimeoutError("device actor did not stop before shutdown deadline")
        with self._control_lock:
            ticket = self._recovery_ticket
            if ticket is not None:
                ticket.fail(
                    DeviceNotReadyError(
                        "device runtime stopped during recovery",
                        operation="recover",
                        model=self._state.declared.model,
                        generation=self._state.generation(),
                    )
                )
            self._recovery = schedule.RecoveryWindow(
                self._config.reconnect_initial_delay_s, self._config.auto_reconnect
            )
            self._recovery_ticket = None
            self._saved_polling_plan = None
            self._thread = None

    @property
    def alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _run(self) -> None:
        initial = self._initial_ticket
        if initial is None:
            return
        try:
            self._mailbox.start()
            runner = self._make_runner(on_stage_start=initial.add_stage_budget)
            self._initializer.initialize(
                runner,
                recovery=False,
                polling_plan=None,
            )
            self._start_native()
        except Exception as error:  # noqa: BLE001 - actor lifecycle boundary
            classified = self._classify(error, "open")
            self._reject_failed_initialization(classified)
            self._metrics.faulted(classified)
            initial.fail(classified)
            self._stop.set()
        else:
            initial.succeed()
            # Startup budgeting must not remain on the steady-state hot path.
            self._run_main_loop(self._make_runner())
        finally:
            self._end_native(ClosedError("device actor stopped"))
            self._mailbox.stop(
                deadline_s=self._clock.monotonic() + self._config.shutdown_timeout_s
            )

    def _run_main_loop(self, runner: TransactionRunner) -> None:
        """Run the loop behind a fault boundary so the thread never dies silently.

        ``open()`` has already succeeded here, so an escaping exception would
        otherwise end the actor thread while health still reported a connected
        device and every waiter blocked until its own deadline.
        """

        try:
            with low_latency_waits(self._clock):
                self._main_loop(runner)
        except BaseException as error:
            _LOGGER.exception("actor loop stopped on an unhandled error")
            self._fault_after_start(error)
            raise

    def _fault_after_start(self, error: BaseException) -> None:
        """Publish a truthful fault and release waiters after a loop crash."""

        try:
            classified = self._classify(error, "run")
            self._reject_failed_initialization(classified)
            self._metrics.faulted(classified)
        except Exception:
            _LOGGER.exception("actor fault reporting failed")
        finally:
            self._stop.set()

    def _advance_command_deadline(self, now: float) -> None:
        self._next_command_at = schedule.next_command(
            self._next_command_at, now, 1.0 / self._config.command_rate_hz
        )

    def _main_loop(self, runner: TransactionRunner) -> None:
        while not self._stop.is_set():
            if self._recovery_requested():
                runner = self._perform_recovery(runner)
                continue
            receiver_error = self._mailbox.error()
            if receiver_error is not None and self._state.ready():
                self._disconnect(self._classify(receiver_error, "receive"))
                continue
            if not self._can_reconfiguring.is_set() and self._auto_recovery_due():
                runner = self._perform_recovery(runner)
                continue
            if not self._state.ready():
                self._wait_for_work()
                continue

            if self._cycle is not None:
                if self._state.admitting():
                    self._native_iteration(self._cycle, runner)
                elif (
                    self._can_reconfiguring.is_set()
                    and self._transactions.pending_count
                ):
                    # Ordinary admission is already closed. Park at a transaction
                    # boundary and never resume the writer on the old CAN route.
                    self._cycle.pause()
                    claim = self._transactions.take_next()
                    if claim is not None and isinstance(
                        claim.key, CANConfigurationWrite
                    ):
                        self._execute_read(runner, claim)
                else:
                    self._wait_for_work()
                continue

            now = self._clock.monotonic()
            angle_command_ready = (
                now >= self._next_command_at
                and self._commands.can_take_latest(CommandFamily.ANGLE_TARGET)
                and self._polling.angle_command_can_fulfill_feedback
            )
            canceled_angle_poll = angle_command_ready and (
                self._transactions.cancel_pending_poll(TelemetrySemantic.ANGLES)
            )
            angle_command_fulfills_due_sample = angle_command_ready and (
                canceled_angle_poll
                or self._polling.is_due(TelemetrySemantic.ANGLES, now=now)
            )
            if angle_command_fulfills_due_sample:
                command = self._commands.take_latest(CommandFamily.ANGLE_TARGET)
                if command is not None:
                    self._prefer_transaction = True
                    self._prefer_inbound = True
                    self._advance_command_deadline(now)
                    self._execute_command(runner, command)
                    continue
            due = self._polling.take_due(now=now)
            if due is not None:
                self._transactions.request_poll(due)
            command_ready = (
                self._commands.pending_count > 0 and now >= self._next_command_at
            )
            transaction_ready = self._transactions.pending_count > 0
            if self._prefer_inbound and self._process_inbound(runner):
                self._prefer_inbound = False
                continue
            if transaction_ready and (not command_ready or self._prefer_transaction):
                claim = self._transactions.take_next()
                if claim is not None:
                    self._prefer_transaction = False
                    self._prefer_inbound = True
                    self._execute_read(runner, claim)
                    continue
            if command_ready:
                command = self._commands.take_next()
                if command is not None:
                    self._prefer_transaction = True
                    self._prefer_inbound = True
                    self._advance_command_deadline(now)
                    self._execute_command(runner, command)
                    continue
            if self._process_inbound(runner):
                self._prefer_inbound = False
                continue
            self._wait_for_work()

    def _start_native(self) -> None:
        wire = self._mailbox.hand_cycle(1.0 / self._config.command_rate_hz)
        if wire is None:
            return
        cycle = NativeCycles(wire, self._config.transaction_timeout_s)
        self._cycle = cycle
        self._wake.cycle = wire
        cycle.configure(self._polling, self._backend, self._state.capabilities())
        cycle.resume(self._dispatch_guard.not_before_s or None)

    def halt_native(self) -> None:
        """Stop the writer before revoking or replacing the CAN session."""
        cycle = self._cycle
        if cycle is not None:
            cycle.stop()

    def stop_native_polling(self, deadline: float) -> bool:
        cycle = self._cycle
        if cycle is None:
            return True
        cycle.clear_polls()
        return cycle.wire.wait_polls(max(0.0, deadline - self._clock.monotonic()))

    def _end_native(self, error: HandError) -> None:
        cycle = self._cycle
        if cycle is None:
            return
        self._cycle = None
        self._wake.cycle = None
        cycle.stop()
        if not cycle.commands:
            return
        # The worker may have dispatched frames while the actor was still
        # handling another result. Never publish telemetry or assume an ACK
        # from the old generation, but keep the actual transport receipts.
        sent = {}
        for token, status, count, when in cycle.wire.command_receipts():
            if token not in cycle.commands:
                continue
            handle = cycle.commands[token][0].handle
            if handle.done:
                continue
            if status == "dispatched":
                handle._mark_dispatched(timestamp=when, sent_frames=count)
                self._commands.record_stage(handle, CommandStage.DISPATCHED)
            elif status == "superseded":
                handle._mark_superseded(timestamp=when)
                self._commands.record_stage(handle, CommandStage.SUPERSEDED)
            else:
                sent[token] = count
        for token, (command, _) in cycle.commands.items():
            handle = command.handle
            if not handle.done:
                handle._mark_failed(
                    error,
                    timestamp=self._clock.monotonic(),
                    sent_frames=max(sent.get(token, 0), handle.sent_frames),
                )
                self._commands.record_stage(handle, CommandStage.FAILED)

    def _native_iteration(self, cycle: NativeCycles, runner: TransactionRunner) -> None:
        """Service completions and user requests. C++ owns every periodic deadline."""
        cycle.configure(self._polling, self._backend, self._state.capabilities())
        event = cycle.take()
        if event is not None:
            self._native_event(cycle, runner, event)
            if self._cycle is not cycle or not self._state.admitting():
                return

        if cycle.deferred is not None:
            # A delayed protocol command still owns a FIFO position. Leave the
            # worker polling and serve active reads until its shared slot opens.
            delay = None
            if len(cycle.commands) == 1 and cycle.read_key is None:
                token = cycle.deferred
                command, transaction = cycle.commands[token]
                assert isinstance(transaction, ProtocolTransaction)
                try:
                    delay = cycle.wire.reserve_command()
                    if not delay:
                        del cycle.commands[token]
                        cycle.deferred = None
                        self._native_exclusive(cycle, runner, command, transaction)
                        return
                except Exception as error:  # noqa: BLE001 - command owns failure
                    cycle.commands.pop(token, None)
                    cycle.deferred = None
                    self._fail_command(command, error)
                    return
            if cycle.read_key is None and self._transactions.pending_count:
                self._native_read(cycle, runner)
            elif event is None:
                cycle.wire.wait(delay)
            return

        if (
            cycle.read_key is None
            and self._transactions.pending_count
            and (self._prefer_transaction or not self._commands.pending_count)
        ):
            self._prefer_transaction = False
            self._native_read(cycle, runner)
            return
        command = None
        if cycle.commands:
            # Only a pending command of the same latest-wins family can be
            # replaced. Never overtake a FIFO mode switch or forced pose.
            active, _ = next(iter(cycle.commands.values()))
            if active.policy is SchedulingPolicy.LATEST:
                command = self._commands.take_latest(active.family)
        else:
            command = self._commands.take_next()
        if command is not None:
            self._prefer_transaction = True
            self._native_command(cycle, runner, command)
            return
        if event is None:
            cycle.wire.wait()

    def _native_command(
        self,
        cycle: NativeCycles,
        runner: TransactionRunner,
        command: ScheduledCommand,
        *,
        between_stages: bool = False,
    ) -> None:
        try:
            caps = self._state.capabilities()
            # The active native poll owns the feedback policy. A verified
            # response breaks a timeout streak even under QUERY_ONLY.
            angle = (
                caps.command(CommandSemantic.ANGLES)
                if command.family is CommandFamily.ANGLE_TARGET
                else None
            )
            feedback = angle is not None and angle.returns_current_state
            if cycle.l6_command(command, caps, feedback):
                return
            if cycle.commands and hasattr(
                self._backend, "_pending_command_transaction"
            ):
                # Reuse a write counter only if the writer still has the original
                # token in its pending slot. A race with dispatch needs a new one.
                token = next(reversed(cycle.commands))
                previous, pending = cycle.commands[token]
                if (
                    command.semantic is not None
                    and command.semantic is previous.semantic
                    and isinstance(pending, ProtocolTransaction)
                ):
                    replacement = self._build_command_transaction(
                        command, caps, replacement_of=pending
                    )
                    if cycle.command(
                        command, replacement, feedback, replace_token=token
                    ):
                        return
            transaction = self._build_command_transaction(command, caps)
            if not cycle.command(command, transaction, feedback):
                if between_stages:
                    self._commands.restore_latest(command)
                else:
                    cycle.commands[command.sequence] = command, transaction
                    cycle.deferred = command.sequence
        except Exception as error:  # noqa: BLE001 - one rejected command
            self._fail_command(command, error)

    def _native_stage_boundary(
        self, cycle: NativeCycles, runner: TransactionRunner
    ) -> None:
        """Temporarily return the route for one C++-selected ready job."""
        self._raise_if_generation_ended()
        if cycle.deferred is None and all(
            queued.family is CommandFamily.ANGLE_TARGET
            and queued.policy is SchedulingPolicy.LATEST
            for queued, _ in cycle.commands.values()
        ):
            command = self._commands.take_latest(CommandFamily.ANGLE_TARGET)
            if command is not None:
                self._native_command(cycle, runner, command, between_stages=True)
        if cycle.wire.yield_once(runner.resume_deadline() or None):
            while (event := cycle.take()) is not None:
                self._native_event(cycle, runner, event)
                self._raise_if_generation_ended()

    def _native_read(self, cycle: NativeCycles, runner: TransactionRunner) -> None:
        claim = self._transactions.take_next()
        if claim is None:
            return
        if isinstance(claim.key, TelemetrySemantic) and not claim.requested_by_poll:
            try:
                if cycle.query(self._backend, claim.key, self._state.capabilities()):
                    return
            except Exception:
                _LOGGER.debug(
                    "Native query could not run; using the normal read", exc_info=True
                )
        self._native_exclusive(cycle, runner, claim=claim)

    def _native_exclusive(
        self,
        cycle: NativeCycles,
        runner: TransactionRunner,
        command: ScheduledCommand | None = None,
        transaction: ProtocolTransaction | None = None,
        *,
        claim: TransactionClaim | None = None,
    ) -> None:
        """Handoff one inbox at a transaction boundary for exclusive work."""
        cycle.pause()
        try:
            if self._cycle is not cycle or not self._state.admitting():
                if command is not None:
                    self._fail_command(
                        command, DeviceNotReadyError("hand generation ended")
                    )
                return
            while (event := cycle.take()) is not None:
                self._native_event(cycle, runner, event)
                if self._cycle is not cycle or not self._state.admitting():
                    if command is not None:
                        self._fail_command(
                            command, DeviceNotReadyError("hand generation ended")
                        )
                    return
            if command is not None:
                self._execute_command(runner, command, transaction)
            elif claim is not None and self._transactions.is_claimed(claim.key):
                self._execute_read(runner, claim)
        finally:
            if self._cycle is cycle and self._state.admitting():
                # Discovery can resolve a timer-only sensor query. Upgrade it
                # before the worker can enqueue another deferred read.
                cycle.configure(
                    self._polling, self._backend, self._state.capabilities()
                )
                cycle.resume(runner.resume_deadline() or None)

    def _native_event(
        self, cycle: NativeCycles, runner: TransactionRunner, event: CycleResult
    ) -> None:
        if event.status == "closed":
            self._disconnect(TransportError("native hand receive route closed"))
            return
        if event.status == "inbound":
            self._process_inbound(
                runner, InboundMessage(event.replies[0][0], event.completed_at)
            )
            return
        if event.key:
            semantic = TelemetrySemantic(event.key)
            if event.token:
                if cycle.read_key is not semantic:
                    raise ProtocolError("native hand result has an unknown read key")
                cycle.read_key = None
                self._execute_read(
                    runner, TransactionClaim(semantic, False), native=event
                )
                return
            if not self._polling.record_cycle_tick(
                semantic,
                now=event.dispatched_at if event.sent_frames else event.completed_at,
            ):
                return
            if event.status == "due":
                self._transactions.request_poll(semantic)
                return
            if not self._polling.begin_poll(semantic):
                return
            try:
                self._execute_read(
                    runner, TransactionClaim(semantic, True), native=event
                )
            finally:
                self._polling.finish_poll()
            return

        command, transaction = cycle.commands[event.token]
        handle = command.handle
        if event.status == "dispatched":
            handle._mark_dispatched(
                timestamp=event.dispatched_at, sent_frames=event.sent_frames
            )
            self._commands.record_stage(handle, CommandStage.DISPATCHED)
            return
        del cycle.commands[event.token]
        if event.status == "superseded":
            handle._mark_superseded(timestamp=event.completed_at)
            self._commands.record_stage(handle, CommandStage.SUPERSEDED)
            return
        try:
            outcome = runner.complete_native(
                transaction, event, generation=self._state.generation()
            )
            self._record_command_feedback(outcome.publications, now=event.completed_at)
            if handle.ack_support is AckSupport.SUPPORTED:
                if not outcome.acknowledged:
                    raise ProtocolError("native command was not acknowledged")
                handle._mark_acknowledged(timestamp=event.completed_at)
                self._commands.record_stage(handle, CommandStage.ACKNOWLEDGED)
        except Exception as error:  # noqa: BLE001 - command handle owns failure
            self._fail_command(command, error)

    def _process_inbound(
        self, runner: TransactionRunner, inbound: InboundMessage | None = None
    ) -> bool:
        """Process one report so sustained scheduled work cannot starve RX."""

        if inbound is None:
            inbound = self._mailbox.pop()
        if inbound is None:
            return False
        try:
            runner.process_unsolicited(
                inbound,
                capabilities=self._state.capabilities(),
                generation=self._state.generation(),
            )
        except Exception as error:  # noqa: BLE001 - report boundary
            self._metrics.record_error(self._classify(error, "report"))
        return True

    def _execute_command(
        self,
        runner: TransactionRunner,
        command: ScheduledCommand,
        transaction: ProtocolTransaction | None = None,
    ) -> None:
        active = command
        try:
            capabilities = self._state.capabilities()
            if transaction is None:
                transaction = self._build_command_transaction(active, capabilities)
            pending = runner.begin(
                transaction,
                capabilities=capabilities,
                publish_generation=self._state.generation(),
                latest_family=(
                    active.family if active.policy is SchedulingPolicy.LATEST else None
                ),
                priority=100,
            )
            if active.policy is SchedulingPolicy.LATEST:
                active, pending = self._replace_unclaimed_target(
                    runner,
                    active,
                    pending,
                    capabilities=capabilities,
                )
            handle = active.handle
            expects_ack = handle.ack_support is AckSupport.SUPPORTED

            def mark_dispatched(timestamp: float, sent_frames: int) -> None:
                handle._mark_dispatched(
                    timestamp=timestamp,
                    sent_frames=sent_frames,
                )
                self._commands.record_stage(handle, CommandStage.DISPATCHED)

            outcome = runner.complete(
                pending,
                on_dispatched=mark_dispatched,
            )
            self._record_command_feedback(outcome.publications)
            if expects_ack:
                if not outcome.acknowledged:
                    raise ProtocolError("device response did not acknowledge command")
                handle._mark_acknowledged(timestamp=self._clock.monotonic())
                self._commands.record_stage(handle, CommandStage.ACKNOWLEDGED)
        except TransactionSuperseded:
            active.handle._mark_superseded(timestamp=self._clock.monotonic())
            self._commands.record_stage(active.handle, CommandStage.SUPERSEDED)
        except Exception as error:  # noqa: BLE001 - command handle owns failure
            self._fail_command(active, error)

    def _fail_command(self, active: ScheduledCommand, error: BaseException) -> None:
        classified = self._classify(error, "command")
        if active.family is CommandFamily.ANGLE_TARGET and isinstance(
            classified, TimeoutError
        ):
            self._polling.mark_command_feedback_timeout()
        handle = active.handle
        if not handle.done:
            sent_frames = _sent_frames(error, handle.sent_frames)
            handle._mark_failed(
                classified,
                timestamp=self._clock.monotonic(),
                sent_frames=sent_frames,
            )
            self._commands.record_stage(handle, CommandStage.FAILED)
        if _connection_failure(classified):
            # Nested interstage work may already have ended this generation
            # and disconnected; a second _disconnect would clobber the saved
            # polling plan, so only disconnect the generation still running.
            if self._state.ready():
                self._disconnect(classified)
        else:
            self._metrics.record_error(classified)

    def _record_command_feedback(
        self,
        publications: tuple[tuple[object, object], ...],
        *,
        now: float | None = None,
    ) -> None:
        """Let verified angle-command feedback fulfill the periodic plan."""

        has_angle_feedback = any(
            getattr(payload, "semantic", None) is TelemetrySemantic.ANGLES
            and getattr(payload, "origin", None) is DataOrigin.DEVICE_COMMAND_FEEDBACK
            for payload, _sample in publications
        )
        if not has_angle_feedback:
            return
        if now is None and self._cycle is not None:
            # A dynamic command ran synchronously while the worker was parked.
            self._cycle.wire.reset_poll_failures(TelemetrySemantic.ANGLES.value)
        if self._polling.mark_angle_command_feedback(
            now=self._clock.monotonic() if now is None else now
        ):
            self._transactions.cancel_pending_poll(TelemetrySemantic.ANGLES)

    def _replace_unclaimed_target(
        self,
        runner: TransactionRunner,
        active: ScheduledCommand,
        pending: PendingTransaction,
        *,
        capabilities: DeviceCapabilities,
    ) -> tuple[ScheduledCommand, PendingTransaction]:
        """Push newer targets through the final transport latest slot."""

        while not pending.receipt.done() and pending.receipt.claimed_at_s is None:
            self._wake.clear()
            replacement = self._commands.take_latest(active.family)
            if replacement is not None:
                try:
                    transaction = self._build_command_transaction(
                        replacement,
                        capabilities,
                        replacement_of=pending.transaction,
                    )
                except Exception as error:  # noqa: BLE001 - handle owns failure
                    classified = self._classify(error, "command")
                    replacement.handle._mark_failed(
                        classified,
                        timestamp=self._clock.monotonic(),
                        sent_frames=0,
                    )
                    self._commands.record_stage(
                        replacement.handle,
                        CommandStage.FAILED,
                    )
                    self._metrics.record_error(classified)
                    continue
                try:
                    updated = runner.replace_pending(
                        transaction,
                        capabilities=capabilities,
                        publish_generation=self._state.generation(),
                        latest_family=active.family,
                        priority=100,
                    )
                except Exception:
                    self._commands.restore_latest(replacement)
                    raise
                if updated is None:
                    self._commands.restore_latest(replacement)
                    break
                active.handle._mark_superseded(timestamp=self._clock.monotonic())
                self._commands.record_stage(active.handle, CommandStage.SUPERSEDED)
                active = replacement
                pending = updated
                self._process_inbound(runner)
                continue
            if pending.receipt.done() or pending.receipt.claimed_at_s is not None:
                break
            if self._stop.is_set() or self._mailbox.error() is not None:
                break
            if self._process_inbound(runner):
                continue
            runner.raise_if_interrupted()
            self._clock.wait(self._wake, None)
        return active, pending

    def _build_command_transaction(
        self,
        command: ScheduledCommand,
        capabilities: DeviceCapabilities,
        *,
        replacement_of: ProtocolTransaction | None = None,
    ) -> ProtocolTransaction:
        # A backend may reuse the wire sequence of the unclaimed slot. If
        # the writer wins the race, normal dispatch builds a fresh transaction.
        rebuild = (
            getattr(self._backend, "_pending_command_transaction", None)
            if replacement_of is not None
            else None
        )
        if command.semantic is not None and rebuild is not None:
            transaction = rebuild(
                command.semantic, command.values, capabilities, replacement_of
            )
        elif command.semantic is not None:
            transaction = self._backend.command_transaction(
                command.semantic,
                command.values,
                capabilities,
            )
        elif command.values:
            backend = cast(_ValueOperationBackend, self._backend)
            transaction = backend.operation_transaction(
                command.operation or "", capabilities, values=command.values
            )
        else:
            transaction = self._backend.operation_transaction(
                command.operation or "", capabilities
            )
        expects_ack = command.handle.ack_support is AckSupport.SUPPORTED
        if transaction.terminal_acknowledges_command != expects_ack:
            raise ProtocolError("transaction ACK behavior disagrees with capability")
        return transaction

    def _execute_read(
        self,
        runner: TransactionRunner,
        claim: TransactionClaim,
        *,
        native: CycleResult | None = None,
    ) -> None:
        poll_in_flight = native is not None and claim.requested_by_poll
        transaction: ProtocolTransaction | L6Request | SamplePayload | None = None
        read_deadline = None
        caller_limited = False
        try:
            if claim.key == CAN_CONFIGURATION_KEY or isinstance(
                claim.key, CANConfigurationWrite
            ):
                backend = cast(CANConfigurationBackend, self._backend)
                changing = isinstance(claim.key, CANConfigurationWrite)
                transaction = (
                    backend.can_configuration_write(
                        claim.key.sub_index, claim.key.payload
                    )
                    if isinstance(claim.key, CANConfigurationWrite)
                    else backend.can_configuration_transaction()
                )
                configuration_runner = (
                    self._make_runner(execution_deadline_at_s=claim.key.deadline_s)
                    if isinstance(claim.key, CANConfigurationWrite)
                    else runner
                )
                outcome = configuration_runner.execute(
                    transaction,
                    capabilities=self._state.capabilities(),
                    publish_generation=self._state.generation(),
                    latest_family=None,
                    priority=80,
                )
                if changing:
                    self._state.mark_not_ready()
                    self._transactions.complete(claim.key, True, sequence=1)
                else:
                    if not isinstance(outcome.result, CANConfiguration):
                        raise ProtocolError("invalid CAN configuration response")
                    self._transactions.complete(claim.key, outcome.result, sequence=1)
                return
            if claim.key == SENSOR_INFO_KEY:
                capabilities = self._state.capabilities()
                generation = self._state.generation()
                discover = getattr(self._backend, "sensor_info_transaction", None)
                if discover is not None:
                    result = discover(capabilities)
                    if isinstance(result, ProtocolTransaction):
                        transaction = result
                        result = runner.execute(
                            transaction,
                            capabilities=capabilities,
                            publish_generation=generation,
                            latest_family=None,
                            priority=80,
                        ).result
                    if not isinstance(result, SensorInfoResult):
                        raise ProtocolError("invalid sensor information response")
                    capabilities = self._state.observe_sensor_metadata(
                        result.sensors, generation=generation
                    )
                    self._snapshot_store.observe_force_capabilities(
                        capabilities, generation=generation
                    )
                    self._polling.observe_force_capabilities(capabilities)
                self._transactions.complete(
                    claim.key, sensor_info_from_profile(capabilities), sequence=1
                )
                return
            if claim.key == DEVICE_INFO_KEY:
                was_verified = getattr(self._backend, "mapping_verified", True)
                try:
                    published, sequence = self._initializer.refresh_identity(runner)
                finally:
                    # A command accepted during a failed mapping check or its
                    # retry must never become valid retroactively. The worker
                    # is parked until both queues have been revoked.
                    if not was_verified or not getattr(
                        self._backend, "mapping_verified", True
                    ):
                        invalid = UnsupportedOperationError(
                            "A30 joint mapping has not been verified; retry get_device_info()"
                        )
                        if self._cycle is not None:
                            for command in self._cycle.invalidate_plans():
                                self._fail_command(command, invalid)
                        self._commands.fail_pending(invalid)
                self._transactions.complete(
                    claim.key,
                    published,
                    sequence=sequence,
                )
                return
            if not isinstance(claim.key, TelemetrySemantic):
                raise ProtocolError("active transaction key is not telemetry")
            semantic = claim.key
            if claim.requested_by_poll and native is None:
                poll_in_flight = self._polling.begin_poll(semantic)
                if not poll_in_flight and self._transactions.cancel_poll_if_unobserved(
                    semantic
                ):
                    return
            capabilities = self._state.capabilities()
            reservations = 0

            def on_stage_boundary(
                estimated_duration_s: float, observed_duration_s: float | None
            ) -> None:
                nonlocal reservations
                if self._cycle is not None:
                    self._native_stage_boundary(self._cycle, runner)
                    return
                command_deadline = self._next_command_at
                if self._dispatch_interstage_angle_work(
                    runner,
                    next_stage_duration_s=estimated_duration_s,
                    allow_handoff=reservations
                    < schedule.MAX_ANGLE_RESERVATIONS_PER_READ,
                ):
                    reservations += 1
                if (
                    semantic in FORCE_QUERIES
                    # A dispatched target already consumed this boundary's
                    # command/query allowance. Keep pure-query reservations.
                    and self._next_command_at == command_deadline
                    and observed_duration_s is not None
                    and reservations < schedule.MAX_ANGLE_RESERVATIONS_PER_READ
                    and self._wait_for_interstage_angle_poll(
                        runner, stage_duration_s=observed_duration_s
                    )
                ):
                    reservations += 1
                    self._dispatch_one_interstage_angle_transaction(runner)
                    self._raise_if_generation_ended()

            if native is not None:
                transaction = poll_result(self._backend, semantic, capabilities, native)
                outcome = runner.complete_native(
                    transaction,
                    native,
                    generation=self._state.generation(),
                    require_published_semantic=semantic,
                )
            else:
                if semantic is TelemetrySemantic.FORCE and isinstance(
                    self._backend, ModbusRegisterBackend
                ):
                    budget, plan = self._backend.prepare_matrix()
                    now = self._clock.monotonic()
                    limit = now + budget
                    read_deadline = self._transactions.read_deadline(claim, limit, now)
                    caller_limited = read_deadline < limit
                    if read_deadline <= now:
                        raise TimeoutError(
                            "Modbus matrix round no longer has an active reader"
                        )
                    transaction = plan(read_deadline)
                else:
                    transaction = self._backend.read_transaction(semantic, capabilities)
                outcome = runner.execute(
                    transaction,
                    capabilities=capabilities,
                    publish_generation=self._state.generation(),
                    latest_family=None,
                    priority=80,
                    deadline_at_s=read_deadline,
                    on_stage_boundary=on_stage_boundary,
                    require_published_semantic=semantic,
                )
            published = next(
                (
                    sample
                    for payload, sample in outcome.publications
                    if payload.semantic is semantic
                ),
                None,
            )
            if published is None:
                # Unreachable: require_published_semantic makes the runner fail
                # the transaction before it clears the consecutive-error count.
                raise ProtocolError(
                    f"read transaction did not publish {semantic.value}"
                )
            sequence = self._snapshot_store.sequence(semantic)
            if isinstance(published, ForceSample):
                observed = self._state.observe_force_sample(published)
                self._snapshot_store.observe_force_capabilities(
                    observed, generation=published.meta.connection_generation
                )
                self._polling.observe_force_capabilities(observed)
            # Native events can wait in the actor queue. A later caller cannot
            # use the publication sequence alone to distinguish an old sample.
            self._transactions.complete(
                semantic,
                published,
                sequence=sequence,
                collected_at_s=native.completed_at if native is not None else None,
            )
            self._polling.mark_completed(
                semantic,
                now=self._clock.monotonic() if native is None else native.completed_at,
                requested_by_poll=poll_in_flight,
            )
            if native is None and self._cycle is not None:
                self._cycle.wire.reset_poll_failures(semantic.value)
        except Exception as error:  # noqa: BLE001 - transaction waiter boundary
            classified = self._classify(error, "read")
            if claim.key in FORCE_QUERIES and isinstance(
                classified, (ProtocolError, TimeoutError)
            ):
                invalidate = getattr(self._backend, "invalidate_sensor_metadata", None)
                if invalidate is not None:
                    invalidate()
            if (
                isinstance(claim.key, TelemetrySemantic)
                and isinstance(transaction, (ProtocolTransaction, L6Request))
                and transaction.firmware_optional
                and _sent_frames(error, 0) > 0
                and isinstance(classified, UnsupportedFirmwareError)
            ):
                # Never let bookkeeping failures skip the waiter release below.
                try:
                    classified = self._disable_firmware_unsupported_read(
                        claim.key, classified
                    )
                except Exception:
                    _LOGGER.exception(
                        "optional-query degradation failed for %s",
                        claim.key.value,
                    )
            self._transactions.fail(
                claim.key,
                classified,
                failed_at_s=native.completed_at if native is not None else None,
                deadline_through_s=read_deadline
                if (
                    caller_limited
                    and isinstance(classified, TimeoutError)
                    and self._clock.monotonic() >= read_deadline
                )
                else None,
            )
            if (
                poll_in_flight
                and isinstance(claim.key, TelemetrySemantic)
                and self._polling.mark_timeout(claim.key, pause_after_failures=True)
            ):
                _LOGGER.warning(
                    "%s polling paused after 3 consecutive failures; "
                    "retry an explicit read or reapply the polling plan: %s",
                    claim.key.value,
                    classified,
                )
            identity_failure = claim.key == DEVICE_INFO_KEY and isinstance(
                classified,
                IdentityMismatchError,
            )
            if _connection_failure(classified) or identity_failure:
                # See _execute_command: interstage work may already have
                # disconnected this generation, so avoid a second _disconnect.
                if self._state.ready():
                    self._disconnect(classified)
            else:
                self._metrics.record_error(classified)
        finally:
            if poll_in_flight and native is None:
                self._polling.finish_poll()

    def _dispatch_interstage_angle_work(
        self,
        runner: TransactionRunner,
        *,
        next_stage_duration_s: float,
        allow_handoff: bool = True,
    ) -> bool:
        """Dispatch bounded angle work; report use of one extra reservation.

        With a queued target, allow one command/query pair before advancing the
        outer read. Pure queries retain their existing phase-drift allowance.
        An ACK may briefly yield to a single-in-flight producer before the
        second dispatch; no boundary waits again after that allowance is used.
        """

        def dispatch() -> bool | None:
            previous_command_deadline = self._next_command_at
            if not self._dispatch_one_interstage_angle_transaction(runner):
                return None
            self._raise_if_generation_ended()
            return self._next_command_at != previous_command_deadline

        return schedule.interstage_angles(
            self._commands.can_take_latest(CommandFamily.ANGLE_TARGET),
            allow_handoff,
            dispatch,
            lambda: self._polling.angle_command_can_fulfill_feedback,
            lambda seconds: self._wait_for_imminent_interstage_angle_command(
                runner,
                next_stage_duration_s=next_stage_duration_s,
                handoff_s=seconds,
            ),
        )

    def _raise_if_generation_ended(self) -> None:
        """Abort the outer transaction when nested work ended this generation.

        Interstage angle work runs re-entrantly inside a multi-stage read's
        stage boundary. A dispatched command or read that hits a connection
        failure disconnects in place and returns normally, so this loop — and
        the outer transaction that would otherwise submit its next stage — must
        stop before either sends a frame to a generation that has ended.
        """

        if self._state.ready():
            return
        raise DeviceNotReadyError(
            "connection generation ended during interstage angle work",
            operation="recover",
            model=self._state.declared.model,
            generation=self._state.generation(),
        )

    def _wait_for_imminent_interstage_angle_command(
        self,
        runner: TransactionRunner,
        *,
        next_stage_duration_s: float,
        handoff_s: float = 0.0,
    ) -> bool:
        """Wait for queued work, or briefly hand an ACK back to its producer."""

        horizon = self._clock.monotonic() + (
            min(next_stage_duration_s, handoff_s)
            if handoff_s > 0
            else next_stage_duration_s
        )
        while True:
            runner.raise_if_interrupted()
            # Clear before inspecting admission/queue state so a new submit or
            # stop cannot be lost between the predicate and the interruptible wait.
            self._wake.clear()
            now = self._clock.monotonic()
            pending = self._commands.can_take_latest(CommandFamily.ANGLE_TARGET)
            if handoff_s and not self._polling.angle_command_can_fulfill_feedback:
                return False
            if pending:
                if now >= self._next_command_at:
                    return True
                if self._next_command_at > horizon:
                    return False
                deadline = self._next_command_at
            elif handoff_s:
                deadline = horizon
            else:
                return False
            if now >= horizon:
                return False
            self._clock.wait(self._wake, max(0.0, deadline - now))

    def _wait_for_interstage_angle_poll(
        self, runner: TransactionRunner, *, stage_duration_s: float
    ) -> bool:
        """Reserve one due query before a measured long tactile stage.

        Never send early, overlap responses, or repeatedly chase a new plan's
        deadline. At most two reservations per complete read keep tactile
        progress bounded even when the angle target exceeds link capacity.
        """
        self._wake.clear()
        now = self._clock.monotonic()
        delay = self._polling.angle_poll_delay_before_stage(
            now=now, duration_s=stage_duration_s
        )
        if delay is None:
            return False
        deadline = now + delay
        while True:
            runner.raise_if_interrupted()
            self._wake.clear()
            now = self._clock.monotonic()
            if self._polling.is_due(TelemetrySemantic.ANGLES, now=now):
                return True
            if now >= deadline or not self._polling.active:
                return False
            # A command submitted during this reservation may provide the same
            # sample sooner. Do not keep it waiting for the fallback query tick.
            command_pending = (
                self._polling.angle_command_can_fulfill_feedback
                and self._commands.can_take_latest(CommandFamily.ANGLE_TARGET)
            )
            if command_pending and now >= self._next_command_at:
                return True
            wake_at = (
                min(deadline, self._next_command_at) if command_pending else deadline
            )
            self._clock.wait(self._wake, wake_at - now)

    def _dispatch_one_interstage_angle_transaction(
        self,
        runner: TransactionRunner,
    ) -> bool:
        """Dispatch one due angle transaction and report whether work ran."""

        runner.raise_if_interrupted()
        now = self._clock.monotonic()
        command_ready = now >= self._next_command_at and self._commands.can_take_latest(
            CommandFamily.ANGLE_TARGET
        )
        command_fulfills_due_sample = (
            command_ready
            and self._polling.angle_command_can_fulfill_feedback
            and (
                self._transactions.cancel_pending_poll(TelemetrySemantic.ANGLES)
                or self._polling.is_due(TelemetrySemantic.ANGLES, now=now)
            )
        )
        if command_fulfills_due_sample:
            command = self._commands.take_latest(CommandFamily.ANGLE_TARGET)
            if command is not None:
                self._prefer_transaction = True
                self._prefer_inbound = True
                self._advance_command_deadline(now)
                self._execute_command(runner, command)
                return True

        due = self._polling.take_due_channel(TelemetrySemantic.ANGLES, now=now)
        if due is not None:
            self._transactions.request_poll(due)
        transaction_ready = self._transactions.has_pending(TelemetrySemantic.ANGLES)
        if transaction_ready and (not command_ready or self._prefer_transaction):
            claim = self._transactions.take(TelemetrySemantic.ANGLES)
            if claim is not None:
                self._prefer_transaction = False
                self._prefer_inbound = True
                self._execute_read(runner, claim)
                return True
        if command_ready:
            command = self._commands.take_latest(CommandFamily.ANGLE_TARGET)
            if command is not None:
                self._prefer_transaction = True
                self._prefer_inbound = True
                self._advance_command_deadline(now)
                self._execute_command(runner, command)
                return True
        if transaction_ready:
            claim = self._transactions.take(TelemetrySemantic.ANGLES)
            if claim is not None:
                self._prefer_transaction = False
                self._prefer_inbound = True
                self._execute_read(runner, claim)
                return True
        return False

    def _disable_firmware_unsupported_read(
        self,
        semantic: TelemetrySemantic,
        cause: BaseException,
    ) -> UnsupportedFirmwareError:
        """Disable one optional query without ending the connection generation."""

        try:
            capabilities = self._state.mark_firmware_unsupported_telemetry(semantic)
            if semantic in FORCE_QUERIES:
                self._snapshot_store.observe_force_capabilities(
                    capabilities, generation=self._state.generation()
                )
        except HandError as error:
            # This runs inside an ``except`` handler, so raising here would
            # escape the caller entirely. A generation that can no longer accept
            # capability updates is already ending, which makes the downgrade
            # meaningless; report the original cause instead.
            _LOGGER.warning(
                "could not disable unsupported %s: %s",
                semantic.value,
                error,
            )
            return UnsupportedFirmwareError(
                f"{self._state.declared.model} firmware does not support "
                f"{semantic.value}",
                operation=f"get_{semantic.value}",
                model=self._state.declared.model,
                generation=self._state.generation(),
                cause=cause,
            )
        self._polling.disable_firmware_unsupported(semantic, capabilities)
        error = UnsupportedFirmwareError(
            f"{capabilities.model} firmware "
            f"{capabilities.identity.firmware or 'unknown'} does not support "
            f"{semantic.value}",
            operation=f"get_{semantic.value}",
            model=capabilities.model,
            generation=self._state.generation(),
            cause=cause,
        )
        _LOGGER.warning("%s; disabling this query for the current connection", error)
        return error

    def _disconnect(self, error: HandError) -> None:
        self._state.mark_not_ready()
        self._end_native(error)
        self._mailbox.close()
        not_ready = DeviceNotReadyError(
            "connection generation ended",
            operation="recover",
            model=self._state.declared.model,
            generation=self._state.generation(),
            cause=error,
        )
        self._commands.reject_new(not_ready)
        self._commands.fail_pending(not_ready)
        self._transactions.reject_new(not_ready)
        self._transactions.fail_all(not_ready)
        self._saved_polling_plan = self._polling.plan
        self._polling.stop()
        generation = self._state.generation()
        if generation > 0:
            self._snapshot_store.invalidate(
                generation=generation,
                captured_at=self._clock.time(),
            )
        with self._control_lock:
            retrying = self._recovery.disconnected(
                self._clock.monotonic(), isinstance(error, IdentityMismatchError)
            )
        if retrying:
            self._metrics.recovering(error)
        else:
            self._metrics.faulted(error)

    def _perform_recovery(self, runner: TransactionRunner) -> TransactionRunner:
        with self._control_lock:
            if self._performing_recovery:
                return runner
            deadline = self._recovery.begin(
                self._clock.monotonic(), self._config.recovery_timeout_s, False
            )
        self._metrics.recovering()
        if self._state.ready():
            self._disconnect(
                DeviceNotReadyError("connection replaced by explicit recovery")
            )
        try:
            if self._stop.is_set():
                raise ClosedError("device runtime is stopping")
            if deadline is not None and self._clock.monotonic() >= deadline:
                raise TimeoutError("recovery execution budget expired")
            self._mailbox.stop(
                deadline_s=self._clock.monotonic() + self._config.shutdown_timeout_s
            )
            self._binding.recover()
            self._mailbox.reset()
            self._mailbox.start()
            runner = self._make_runner(execution_deadline_at_s=deadline)
            runner.raise_if_interrupted()
            self._initialize_recovery(runner)
            self._start_native()
        except Exception as error:  # noqa: BLE001 - recovery lifecycle boundary
            classified = self._classify(error, "recover")
            self._reject_failed_initialization(classified)
            self._metrics.faulted(classified)
            with self._control_lock:
                ticket = self._recovery_ticket
                if ticket is not None:
                    ticket.fail(classified)
                    self._recovery_ticket = None
                self._recovery.finish(
                    self._clock.monotonic(),
                    False,
                    not isinstance(classified, IdentityMismatchError),
                    self._config.reconnect_max_delay_s,
                )
        else:
            with self._control_lock:
                self._recovery.finish(
                    self._clock.monotonic(),
                    True,
                    False,
                    self._config.reconnect_max_delay_s,
                )
                ticket = self._recovery_ticket
                if ticket is not None:
                    ticket.succeed()
                    self._recovery_ticket = None
        return self._make_runner()

    def _initialize_recovery(self, runner: TransactionRunner) -> None:
        """Retry only a complete read-only initialization after response loss."""

        limit = self._config.recovery_max_attempts
        for attempt in range(1, limit + 1):
            runner.raise_if_interrupted()
            try:
                self._initializer.initialize(
                    runner,
                    recovery=True,
                    polling_plan=self._saved_polling_plan,
                )
                return
            except ResponseTimeoutError as error:
                # A failed attempt must not expose its staged identity/baseline.
                # Reuse the transport and runner so neither shared-channel peers
                # nor device settling deadlines are reset for a lost reply.
                self._reject_failed_initialization(error)
                quiet_s = self._recovery.retry_quiet(
                    attempt,
                    limit,
                    self._config.recovery_retry_delay_s,
                    error.response_timeout_s,
                    error.late_response_guard_s,
                )
                if quiet_s is None:
                    raise TimeoutError(
                        f"recovery failed after {attempt}/{limit} initialization "
                        f"attempts: {error}",
                        operation="recover",
                        model=self._state.declared.model,
                        generation=self._state.generation(),
                        cause=error,
                    ) from error
                # The terminal error is recorded once by the outer lifecycle
                # boundary; only intermediate failures need recording here.
                self._metrics.record_error(self._classify(error, "recover"))
                _LOGGER.warning(
                    "%s recovery attempt %d/%d timed out: %s; "
                    "waiting for %.3f s of quiet before retry",
                    self._state.declared.model,
                    attempt,
                    limit,
                    error,
                    quiet_s,
                )
                runner.wait_for_recovery_quiet(quiet_s)

    def _reject_failed_initialization(self, error: HandError) -> None:
        """Close every admission gate and discard a partial baseline."""

        self._state.mark_not_ready()
        self._end_native(error)
        not_ready = DeviceNotReadyError(
            "connection generation did not initialize",
            operation=error.operation,
            model=self._state.declared.model,
            generation=self._state.generation(),
            cause=error,
        )
        self._commands.reject_new(not_ready)
        self._commands.fail_pending(not_ready)
        self._transactions.reject_new(not_ready)
        self._transactions.fail_all(not_ready)
        self._polling.stop()
        capabilities = self._state.capabilities()
        self._polling.reconfigure(capabilities)
        self._snapshot_store.reset_invalid(
            capabilities,
            generation=self._state.generation(),
            captured_at=self._clock.time(),
        )

    def _recovery_requested(self) -> bool:
        with self._control_lock:
            ticket = self._recovery_ticket
            return (
                not self._performing_recovery
                and ticket is not None
                and not ticket.event.is_set()
            )

    def _auto_recovery_due(self) -> bool:
        with self._control_lock:
            return self._recovery.ready(self._clock.monotonic())

    def _recovery_deadline(self) -> float | None:
        if self._can_reconfiguring.is_set():
            return None
        with self._control_lock:
            return self._recovery.next_attempt()

    def _make_runner(
        self,
        *,
        on_stage_start: Callable[[float], None] | None = None,
        execution_deadline_at_s: float | None = None,
    ) -> TransactionRunner:
        return TransactionRunner(
            binding=self._binding,
            backend=self._backend,
            endpoint_id=self._backend.endpoint_id,
            clock=self._clock,
            wake=self._wake,
            stop=self._stop,
            recovery_requested=self._recovery_requested,
            next_message=self._mailbox.pop,
            receiver_error=self._mailbox.error,
            report_error=lambda error: self._metrics.record_error(
                self._classify(error, "report")
            ),
            snapshot_store=self._snapshot_store,
            metrics=self._metrics,
            dispatch_guard=self._dispatch_guard,
            on_stage_start=on_stage_start,
            default_response_timeout_s=self._config.transaction_timeout_s,
            execution_deadline_at_s=execution_deadline_at_s,
        )

    def _wait_for_work(self) -> None:
        # Clear first, then inspect every work source. A producer racing any
        # later check leaves the event set, so the final wait cannot lose it.
        self._wake.clear()
        now = self._clock.monotonic()
        polling_deadline = self._polling.next_deadline()
        recovery_deadline = self._recovery_deadline()
        command_pending = self._commands.pending_count > 0
        command_ready = command_pending and now >= self._next_command_at
        polling_ready = polling_deadline is not None and polling_deadline <= now
        recovery_ready = recovery_deadline is not None and recovery_deadline <= now
        route_ready = self._state.ready()
        if (
            self._stop.is_set()
            or self._recovery_requested()
            or command_ready
            or polling_ready
            or recovery_ready
            or self._transactions.pending_count
            or (route_ready and self._mailbox.has_pending())
            or (route_ready and self._mailbox.error() is not None)
        ):
            return
        deadlines = tuple(
            value
            for value in (
                polling_deadline,
                recovery_deadline,
                self._next_command_at if command_pending else None,
            )
            if value is not None
        )
        timeout = None if not deadlines else max(0.0, min(deadlines) - now)
        self._clock.wait(self._wake, timeout)

    def _classify(self, error: BaseException, operation: str) -> HandError:
        classified = as_hand_error(
            error,
            operation=operation,
            model=self._state.declared.model,
            generation=self._state.generation(),
        )
        if classified.code is ErrorCode.INTERNAL and classified is not error:
            _LOGGER.error(
                "internal SDK failure during %s",
                operation,
                exc_info=(type(error), error, error.__traceback__),
            )
        return classified


def _connection_failure(error: HandError) -> bool:
    return isinstance(error, (TransportError, DeviceNotReadyError))


def _sent_frames(error: BaseException, fallback: int) -> int:
    current: BaseException | None = error
    while current is not None:
        transaction_sent_frames = getattr(current, "transaction_sent_frames", None)
        if isinstance(transaction_sent_frames, int):
            return transaction_sent_frames
        if isinstance(current, BatchDispatchError):
            return current.sent_frames
        current = getattr(current, "cause", None)
    return fallback


__all__ = ["DeviceActor"]
