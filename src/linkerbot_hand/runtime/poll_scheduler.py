"""Deadline-based, non-backlogging SDK polling scheduler."""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass

from ..api.config import PollingPlan
from ..api.enums import AngleFeedbackPolicy
from ..api.errors import (
    PollingPlanError,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
    ValidationError,
)
from ..api.health import ChannelMetrics, DataAge, ForceFieldMetrics
from ..capabilities.force import FORCE_QUERIES, ForceFieldCapability
from ..capabilities.polling import (
    POLL_CHANNELS,
    requested_force_rates,
    resolve_poll_rates,
)
from ..capabilities.types import (
    CommandSemantic,
    DeviceCapabilities,
    TelemetrySemantic,
)
from ..protocols._native import schedule
from ._clock import RuntimeClock

_DEADLINE_EPSILON_S = 1e-12
_CHANNEL_ORDER = {semantic: index for index, semantic in enumerate(TelemetrySemantic)}
_LOGGER = logging.getLogger(__name__)


_PollState = schedule.PollState


@dataclass(frozen=True, slots=True)
class _ForceMetricsIntent:
    capabilities: DeviceCapabilities
    plan: PollingPlan | None
    fields: tuple[tuple[ForceFieldCapability, float], ...]


class PollScheduler:
    """Own only the next deadline for every enabled telemetry channel."""

    def __init__(self, capabilities: DeviceCapabilities) -> None:
        if not isinstance(capabilities, DeviceCapabilities):
            raise ValidationError("capabilities must be DeviceCapabilities")
        self._capabilities = capabilities
        self._lock = threading.Lock()
        self._plan: PollingPlan | None = None
        self._force_metrics_intent: _ForceMetricsIntent | None = None
        self._states: dict[TelemetrySemantic, _PollState] = {}
        self._disabled_states: dict[TelemetrySemantic, _PollState] = {}
        self._periods = None
        self._in_flight = 0
        self._idle = threading.Event()
        self._idle.set()

    def reconfigure(self, capabilities: DeviceCapabilities) -> None:
        """Replace the verified profile only while polling is stopped."""

        if not isinstance(capabilities, DeviceCapabilities):
            raise ValidationError("capabilities must be DeviceCapabilities")
        with self._lock:
            if self._states:
                raise PollingPlanError("cannot change capabilities while polling")
            self._capabilities = capabilities
            self._disabled_states.clear()

    def replace(self, plan: PollingPlan, *, now: float) -> bool:
        """Install a plan, or rearm paused channels when reapplied unchanged."""

        if not isinstance(plan, PollingPlan):
            raise ValidationError("plan must be PollingPlan")
        _validate_time(now)
        with self._lock:
            self._validate_channels(plan)
            if plan == self._plan:
                changed = False
                for state in self._states.values():
                    if state.paused:
                        state.rearm(now)
                        self._periods = None
                        changed = True
                return changed
            self._plan = plan
            states: dict[TelemetrySemantic, _PollState] = {}
            for semantic, rate in resolve_poll_rates(plan, self._capabilities).items():
                waits_for_first_period = semantic is TelemetrySemantic.ANGLES and (
                    plan.angle_feedback is AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
                )
                states[semantic] = _PollState(rate, now, waits_for_first_period)
            self._periods = None
            self._states = states
            self._disabled_states.clear()
            return True

    def stop(self) -> bool:
        """Cancel every future deadline without retaining missed ticks."""

        with self._lock:
            changed = self._plan is not None
            self._plan = None
            self._periods = None
            self._states.clear()
            self._disabled_states.clear()
            return changed

    def observe_force_capabilities(self, capabilities: DeviceCapabilities) -> None:
        """Resolve unknown descriptor fields without restarting existing polls."""
        with self._lock:
            if capabilities is self._capabilities:
                return
            self._capabilities = capabilities
            if self._plan is None:
                return
            for field in capabilities.force_fields:
                if (
                    field.supported is False
                    and getattr(self._plan, f"force_{field.name}_hz") > 0
                ):
                    _LOGGER.warning(
                        "sensor descriptor does not expose %s; disabling its requested polling",
                        field.name,
                    )
            self._periods = None
            rates = resolve_poll_rates(self._plan, capabilities, strict=False)
            for semantic in tuple(self._states):
                if semantic not in FORCE_QUERIES:
                    continue
                rate = rates.get(semantic, 0)
                state = self._states[semantic]
                if rate == 0:
                    self._disabled_states[semantic] = self._states.pop(semantic)
                elif rate != state.requested_hz:
                    state.set_rate(rate)

    def force_metrics(self, *, now: float) -> tuple[ForceFieldMetrics, ...]:
        """Expose field intent without counting a shared query twice."""
        with self._lock:
            capabilities, plan = self._capabilities, self._plan
            intent = self._force_metrics_intent
            # Copy only changing counters. Descriptor projection and public
            # result construction must not hold up the actor's due checks.
            counters = {
                semantic: (
                    0 if state.paused else state.requested_hz,
                    state.feedback_samples,
                    state.started_at_s,
                )
                for semantic, state in self._states.items()
                if semantic in FORCE_QUERIES
            }
        if (
            intent is None
            or intent.capabilities is not capabilities
            or intent.plan is not plan
        ):
            rates = requested_force_rates(plan or PollingPlan(), capabilities)
            intent = _ForceMetricsIntent(
                capabilities,
                plan,
                tuple(
                    (field, rates[field.name]) for field in capabilities.force_fields
                ),
            )
            with self._lock:
                if self._capabilities is capabilities and self._plan is plan:
                    self._force_metrics_intent = intent
        result = []
        for field, rate in intent.fields:
            query_hz, samples, started_at = counters.get(
                field.query_channel, (0, 0, now)
            )
            elapsed = max(0, now - started_at)
            result.append(
                ForceFieldMetrics(
                    field=field.name,
                    requested_hz=rate,
                    query_hz=query_hz,
                    achieved_hz=(
                        samples / elapsed
                        if elapsed > 0 and field.supported is True
                        else 0
                    ),
                    query_channel=None
                    if field.query_channel is None
                    else field.query_channel.value,
                    supported=field.supported,
                )
            )
        return tuple(result)

    def cycle_periods(
        self,
    ) -> tuple[dict[TelemetrySemantic, tuple[float, float]], AngleFeedbackPolicy]:
        """Export installed periods without claiming a deadline from Python."""
        with self._lock:
            policy = self._angle_feedback_policy_locked()
            if self._periods is None:
                # Passive angles have no wire work. Account for elapsed periods
                # at feedback and inspection time instead of emitting empty ticks.
                self._periods = {
                    key: (state.period_s, state.installed_at_s)
                    for key, state in self._states.items()
                    if not state.paused
                    and not (
                        key is TelemetrySemantic.ANGLES
                        and policy is AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
                    )
                }
            return self._periods, policy

    def record_cycle_tick(self, semantic: TelemetrySemantic, *, now: float) -> bool:
        """Account for a native tick, rejecting events from a superseded plan.

        The deadline here only tracks missed samples. A timestamp slightly
        earlier than projected must never suppress an actual native tick.
        """
        with self._lock:
            state = self._states.get(semantic)
            if state is None or state.paused or now < state.installed_at_s:
                return False
            if state.next_deadline_s <= now + _DEADLINE_EPSILON_S:
                self._advance_due_locked(semantic, state, now)
            return not (
                semantic is TelemetrySemantic.ANGLES
                and self._angle_feedback_policy_locked()
                is AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
            )

    def take_due(self, *, now: float) -> TelemetrySemantic | None:
        """Take one most-overdue channel and advance directly into the future."""

        _validate_time(now)
        with self._lock:
            selected = schedule.select(
                self._states, _CHANNEL_ORDER, now + _DEADLINE_EPSILON_S
            )
            if selected is None:
                return None
            return self._advance_due_locked(selected, self._states[selected], now)

    def take_due_channel(
        self,
        semantic: TelemetrySemantic,
        *,
        now: float,
    ) -> TelemetrySemantic | None:
        """Take one named channel only when its deadline is due.

        This is used at protocol-safe stage boundaries where only one telemetry
        family may run. Deadlines for unrelated channels remain untouched for
        the main actor loop.
        """

        if not isinstance(semantic, TelemetrySemantic):
            raise ValidationError("semantic must be TelemetrySemantic")
        _validate_time(now)
        with self._lock:
            state = self._states.get(semantic)
            if (
                state is None
                or state.paused
                or state.next_deadline_s > now + _DEADLINE_EPSILON_S
            ):
                return None
            return self._advance_due_locked(semantic, state, now)

    def _advance_due_locked(
        self,
        semantic: TelemetrySemantic,
        state: _PollState,
        now: float,
    ) -> TelemetrySemantic | None:
        """Advance one due state while ``_lock`` is held."""

        return semantic if state.advance(now) else None

    def mark_completed(
        self,
        semantic: TelemetrySemantic,
        *,
        now: float,
        requested_by_poll: bool,
    ) -> None:
        """Count one complete read without adding latency to poll deadlines."""

        _validate_time(now)
        if not isinstance(requested_by_poll, bool):
            raise ValidationError("requested_by_poll must be bool")
        with self._lock:
            state = self._states.get(semantic) or self._disabled_states.get(semantic)
            if state is None:
                return
            if state.paused:
                self._periods = None
            state.complete(now, requested_by_poll)

    def mark_angle_command_feedback(self, *, now: float) -> bool:
        """Record verified current-state feedback from an angle command.

        Returns:
            ``True`` when the sample fulfills the active feedback policy.
        """

        _validate_time(now)
        with self._lock:
            state = self._states.get(TelemetrySemantic.ANGLES)
            if state is None:
                return False
            if not self._angle_commands_return_current_state_locked():
                raise RuntimeError(
                    "angle command feedback was recorded for a capability "
                    "without verified current-state responses"
                )
            if state.paused:
                self._periods = None
            return state.command(
                now,
                self._angle_feedback_policy_locked() is AngleFeedbackPolicy.QUERY_ONLY,
            )

    def mark_command_feedback_timeout(self) -> None:
        """Count one missing response from a verified angle command."""

        with self._lock:
            state = self._states.get(TelemetrySemantic.ANGLES)
            if state is not None and self._angle_commands_return_current_state_locked():
                state.timeout(False)

    def mark_timeout(
        self, semantic: TelemetrySemantic, *, pause_after_failures: bool = False
    ) -> bool:
        """Count one failed due transaction without creating a retry backlog."""

        with self._lock:
            state = self._states.get(semantic) or self._disabled_states.get(semantic)
            if state is not None and state.timeout(
                pause_after_failures and semantic in self._states
            ):
                self._periods = None
                return True
            return False

    def disable_firmware_unsupported(
        self,
        semantic: TelemetrySemantic,
        capabilities: DeviceCapabilities,
    ) -> None:
        """Stop one channel while retaining its final timeout metrics."""

        if not isinstance(semantic, TelemetrySemantic):
            raise ValidationError("semantic must be TelemetrySemantic")
        if not isinstance(capabilities, DeviceCapabilities):
            raise ValidationError("capabilities must be DeviceCapabilities")
        if semantic not in capabilities.firmware_unsupported_telemetry:
            raise ValidationError("capabilities do not mark semantic unsupported")
        with self._lock:
            self._periods = None
            state = self._states.pop(semantic, None)
            if state is not None:
                state.reset()
                self._disabled_states[semantic] = state
            self._capabilities = capabilities

    def begin_poll(self, semantic: TelemetrySemantic) -> bool:
        """Register a due poll only if its plan is still active."""

        if not isinstance(semantic, TelemetrySemantic):
            raise ValidationError("semantic must be TelemetrySemantic")
        with self._lock:
            state = self._states.get(semantic)
            if state is None or state.paused:
                return False
            if self._in_flight == 0:
                self._idle.clear()
            self._in_flight += 1
            return True

    def finish_poll(self) -> None:
        """Release one registered poll and wake a stopping caller."""

        with self._lock:
            if self._in_flight <= 0:
                raise RuntimeError("poll in-flight count moved below zero")
            self._in_flight -= 1
            if self._in_flight == 0:
                self._idle.set()

    def wait_idle(self, *, clock: RuntimeClock, timeout_s: float) -> bool:
        """Wait boundedly until every poll that already started has finished."""

        if not callable(getattr(clock, "wait", None)):
            raise ValidationError("clock must provide wait()")
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or timeout_s < 0
        ):
            raise ValidationError("timeout_s must be finite and non-negative")
        return clock.wait(self._idle, float(timeout_s))

    def next_deadline(self) -> float | None:
        """Return the next scheduler wake-up time without changing state."""

        with self._lock:
            return min(
                (
                    state.next_deadline_s
                    for state in self._states.values()
                    if not state.paused
                ),
                default=None,
            )

    def is_due(self, semantic: TelemetrySemantic, *, now: float) -> bool:
        """Return whether one enabled channel has reached its next deadline."""

        if not isinstance(semantic, TelemetrySemantic):
            raise ValidationError("semantic must be TelemetrySemantic")
        _validate_time(now)
        with self._lock:
            state = self._states.get(semantic)
            return (
                state is not None
                and not state.paused
                and state.next_deadline_s <= now + _DEADLINE_EPSILON_S
            )

    def angle_poll_delay_before_stage(
        self, *, now: float, duration_s: float
    ) -> float | None:
        """Wait only if a non-preemptible stage would skip an angle tick.

        Ordinary lateness below one period does not need a reservation. A
        command-feedback-only plan must never create an active angle query.
        """
        with self._lock:
            state = self._states.get(TelemetrySemantic.ANGLES)
            if (
                state is None
                or state.paused
                or self._angle_feedback_policy_locked()
                is AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
            ):
                return None
            return schedule.angle_poll_delay(
                state.next_deadline_s, state.period_s, now, duration_s
            )

    @property
    def active(self) -> bool:
        """Return whether at least one periodic feedback channel is enabled."""

        with self._lock:
            return any(not state.paused for state in self._states.values())

    @property
    def plan(self) -> PollingPlan | None:
        """Return the immutable installed plan."""

        with self._lock:
            return self._plan

    @property
    def angle_command_can_fulfill_feedback(self) -> bool:
        """Return whether an angle command can satisfy the current plan."""

        with self._lock:
            return (
                TelemetrySemantic.ANGLES in self._states
                and self._angle_commands_return_current_state_locked()
                and self._angle_feedback_policy_locked()
                is not AngleFeedbackPolicy.QUERY_ONLY
            )

    def metrics(
        self,
        *,
        now: float,
        data_ages: dict[TelemetrySemantic, DataAge],
    ) -> tuple[ChannelMetrics, ...]:
        """Return requested/achieved rates while preserving all declared channels."""

        _validate_time(now)
        with self._lock:
            return tuple(
                self._channel_metrics(telemetry.semantic, now, data_ages)
                for telemetry in self._capabilities.telemetry
            )

    def _channel_metrics(
        self,
        semantic: TelemetrySemantic,
        now: float,
        data_ages: dict[TelemetrySemantic, DataAge],
    ) -> ChannelMetrics:
        active_state = self._states.get(semantic)
        state = active_state or self._disabled_states.get(semantic)
        policy = (
            self._angle_feedback_policy_locked()
            if state is not None and semantic is TelemetrySemantic.ANGLES
            else None
        )
        missed = 0 if state is None else state.missed_deadlines
        if (
            active_state is not None
            and not active_state.paused
            and policy is AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
        ):
            # A pending feedback event can have an earlier timestamp. Project
            # misses without committing them or moving the feedback deadline.
            missed += active_state.missed_before(now)
        elapsed = 0.0 if state is None else max(0.0, now - state.started_at_s)
        achieved = (
            0.0
            if state is None or elapsed <= 0
            else float(state.feedback_samples) / elapsed
        )
        return ChannelMetrics(
            channel=semantic.value,
            requested_hz=0.0 if active_state is None else active_state.requested_hz,
            achieved_hz=achieved,
            missed_deadlines=missed,
            timeouts=0 if state is None else state.timeouts,
            completed_reads=0 if state is None else state.completed_reads,
            command_feedback_samples=(
                0 if state is None else state.command_feedback_samples
            ),
            feedback_samples=0 if state is None else state.feedback_samples,
            feedback_policy=policy,
            data_age=data_ages[semantic],
            paused=False if state is None else state.paused,
        )

    def _angle_feedback_policy_locked(self) -> AngleFeedbackPolicy:
        if self._plan is None:
            return AngleFeedbackPolicy.ADAPTIVE
        return self._plan.angle_feedback

    def _angle_commands_return_current_state_locked(self) -> bool:
        command = self._capabilities.command(CommandSemantic.ANGLES)
        return command is not None and command.returns_current_state

    def _validate_channels(self, plan: PollingPlan) -> None:
        try:
            resolve_poll_rates(plan, self._capabilities)
        except (UnsupportedOperationError, UnsupportedFirmwareError) as error:
            raise PollingPlanError(
                str(error), operation="start_polling", model=self._capabilities.model
            ) from error
        if (
            plan.angles_hz > 0
            and plan.angle_feedback is AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY
        ):
            angles = self._capabilities.command(CommandSemantic.ANGLES)
            if angles is None or not angles.returns_current_state:
                raise PollingPlanError(
                    f"{self._capabilities.model} angle commands do not return "
                    "verified current-state feedback",
                    operation="start_polling",
                    model=self._capabilities.model,
                )


def _validate_time(value: object) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValidationError("scheduler time must be finite numeric")


__all__ = ["POLL_CHANNELS", "PollScheduler"]
