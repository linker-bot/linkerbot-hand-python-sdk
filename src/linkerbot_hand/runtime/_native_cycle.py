"""Translate verified hand transactions to native, response-gated CAN plans."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from linkerbot_transport import _native

from ..api._readings import TactileMatrix
from ..api.commands import AckSupport
from ..api.enums import AngleFeedbackPolicy, DataOrigin, ProtocolKind
from ..api.errors import (
    ProtocolError,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
)
from ..capabilities.force import FORCE_QUERIES
from ..capabilities.types import CommandSemantic, DeviceCapabilities, TelemetrySemantic
from ..protocols._native import classic
from ..protocols.base import ProtocolBackend, ProtocolTransaction, SamplePayload
from ..protocols.common.classic_can import classic_route
from ..protocols.common.six_axis import ANGLE_GUARD_S, ANGLE_TIMEOUT_S, _u8_vector
from ..protocols.common.tactile import (
    MATRIX_12X6_GUARD_S,
    MATRIX_12X6_TIMEOUT_S,
    unpack_12x6,
)
from ..protocols.hop.backend import HOPBackend
from ..protocols.hop.framing import _AssembledRange
from ..protocols.l6 import L6ProtocolBackend
from ..protocols.l20 import L20ProtocolBackend
from .command_scheduler import ScheduledCommand
from .poll_scheduler import PollScheduler


class ActorWake(threading.Event):
    """Wake the current route owner, including when it is waiting in C++."""

    cycle: Any = None

    def set(self) -> None:
        super().set()
        cycle = self.cycle
        if cycle is not None:
            cycle.wake()


@dataclass(frozen=True, slots=True)
class CycleResult:
    key: str
    token: int
    status: str
    sent_frames: int
    dispatched_at: float
    completed_at: float
    replies: list[list[object]]
    # Only linked L6 cycles return (complete bytes, command feedback, saw RX).
    l6: tuple[bytes, bool, bool] | None = None
    expanded: bool = False


@dataclass(frozen=True, slots=True)
class L6Request:
    """Publication metadata for a Classic L6 plan owned entirely by cpphand."""

    key: tuple[str, CommandSemantic | TelemetrySemantic]
    response_timeout_s: float = ANGLE_TIMEOUT_S
    late_response_guard_s: float = ANGLE_GUARD_S
    channels: tuple[str, ...] = ()

    @property
    def firmware_optional(self) -> bool:
        return self.key[1] is TelemetrySemantic.FORCE

    @classmethod
    def read(cls, semantic: TelemetrySemantic, caps: DeviceCapabilities) -> L6Request:
        channel = caps.telemetry_channel(semantic)
        if channel is None or not channel.device_queried:
            raise UnsupportedOperationError(f"{semantic.value} has no active query")
        if channel.raw_encoding != "u8":
            raise ProtocolError("unexpected L6 raw encoding")
        if semantic is TelemetrySemantic.ANGLES:
            if channel.shape != (6,):
                raise ProtocolError("unexpected L6 angle layout")
            return cls(("read", semantic))
        if semantic is not TelemetrySemantic.FORCE or channel.shape != (5, 12, 6):
            raise ProtocolError("unexpected L6 cycle layout")
        return cls(
            ("read", semantic),
            MATRIX_12X6_TIMEOUT_S,
            MATRIX_12X6_GUARD_S,
            channel.channels,
        )

    def payload(self, event: CycleResult) -> SamplePayload:
        if event.l6 is None:
            raise ProtocolError("missing L6 result")
        raw, feedback, received = event.l6
        if not received or feedback != (self.key[0] == "command"):
            raise ProtocolError("invalid L6 response origin")
        if self.key[1] is TelemetrySemantic.FORCE:
            if len(raw) != 360 or len(self.channels) != 5 or event.sent_frames != 5:
                raise ProtocolError("incomplete L6 tactile sample")
            return SamplePayload(
                semantic=TelemetrySemantic.FORCE,
                tactile=tuple(
                    TactileMatrix(name, 12, 6, rows)
                    for name, rows in zip(
                        self.channels, unpack_12x6(raw, 5), strict=True
                    )
                ),
            )
        if len(raw) != 6 or event.sent_frames != 1:
            raise ProtocolError("incomplete L6 angle sample")
        return SamplePayload(
            semantic=TelemetrySemantic.ANGLES,
            raw=tuple(raw),
            origin=(
                DataOrigin.DEVICE_COMMAND_FEEDBACK
                if feedback
                else DataOrigin.DEVICE_RESPONSE
            ),
        )


_L6_COMMAND = L6Request(("command", CommandSemantic.ANGLES))


def _response_match(transaction: ProtocolTransaction):
    """Use the codec's correlation key without inferring response IDs from TX."""
    if not transaction.expects_response:
        return []
    key = transaction.correlation_key
    if not isinstance(key, tuple):
        return None
    return _native.hand_response_match(
        key, transaction.key, transaction.request_messages[0]
    )


def wire_stages(
    first: ProtocolTransaction, timeout_s: float | None, *, counter=None, delays=False
):
    """Freeze only deterministic chains. Returned frames never call Python."""
    stages = []
    current: ProtocolTransaction | None = first
    while current is not None:
        # A post-send guard must survive recovery and reuse the actor's
        # connection-local dispatch fence. Native pre-delays need no handoff.
        delayed = current.pre_dispatch_delay_s
        if (
            (delayed and not delays)
            or current.post_dispatch_delay_s
            or current.has_dynamic_next_transaction
        ):
            return None
        matches = _response_match(current)
        if matches is None:
            return None
        stage = (
            current.request_messages,
            current.request_interval_s,
            (timeout_s or current.response_timeout_s) if matches else 0.0,
            matches,
            current.late_response_guard_s,
            counter,
            current.yield_after_response,
        )
        if delayed:
            stage += (
                None,  # Leave HOP delivery mode at the endpoint default.
                current.pre_dispatch_delay_s,
            )
        stages.append(stage)
        current = current.next_transaction
    return stages


def poll_result(
    backend: ProtocolBackend,
    semantic: TelemetrySemantic,
    caps: DeviceCapabilities,
    event: CycleResult,
) -> L6Request | SamplePayload | ProtocolTransaction:
    if event.l6 is not None:
        return L6Request.read(semantic, caps)
    if isinstance(backend, HOPBackend) and event.expanded:
        return backend.sensor_transaction(caps, replay_discovery=True)
    if (
        isinstance(backend, HOPBackend)
        and event.status == "ok"
        and event.replies
        and all(
            len(group) == 1
            and isinstance(group[0], _AssembledRange)
            and group[0].arbitration_id == backend.endpoint_id[2]
            for group in event.replies
        )
    ):
        ranges = [group[0].data for group in event.replies]
        try:
            if semantic in FORCE_QUERIES:
                return backend.sensor_poll_sample(ranges)
            return backend.read_transaction(semantic, caps, ranges=ranges)
        except (RuntimeError, ValueError) as error:
            raise ProtocolError(str(error)) from error
    if (
        type(backend) is L20ProtocolBackend
        and semantic is TelemetrySemantic.FORCE
        and event.replies
        and event.replies[0]
        and event.replies[0][0].data.startswith(classic.l20_probe)
    ):
        return backend.replay_force_probe(caps)
    # Preserve the model's precise error classification on failed stages.
    return poll_transaction(backend, semantic, caps)


def poll_transaction(
    backend: ProtocolBackend, semantic: TelemetrySemantic, caps: DeviceCapabilities
) -> ProtocolTransaction:
    if caps.protocol is ProtocolKind.L30_Z:
        from ..protocols.l30_z.transactions import L30ZProtocolBackend

        if isinstance(backend, L30ZProtocolBackend):
            return backend._read_transaction(semantic, caps, counter=0)
    return backend.read_transaction(semantic, caps)


class NativeCycles:
    """One generation, with the actor as sole owner of Python handles/codecs."""

    def __init__(self, wire, timeout_s: float | None) -> None:
        self.wire = wire
        wire._hop_range_type = _AssembledRange
        self.timeout_s = timeout_s
        self.commands: dict[
            int, tuple[ScheduledCommand, ProtocolTransaction | L6Request]
        ] = {}
        self.deferred: int | None = None
        self.read_key: TelemetrySemantic | None = None
        self._l6: bool | None = None
        self._lock = threading.Lock()
        self._installed = None
        self._polls: dict[
            TelemetrySemantic, tuple[float, float, bool, tuple | None]
        ] = {}
        self._stopped = False

    def configure(
        self, polling: PollScheduler, backend: ProtocolBackend, caps: DeviceCapabilities
    ) -> None:
        with self._lock:
            if self._stopped:
                return
            # The backend and receive route are fixed for this generation.
            if self._l6 is None:
                route = self.wire.l6_route
                self._l6 = type(backend) is L6ProtocolBackend and route is not None
                if self._l6 and (
                    caps.model != "L6"
                    or caps.protocol is not ProtocolKind.LEGACY
                    or route != backend.endpoint_id
                    or route != classic_route(caps.side)
                ):
                    raise ProtocolError(
                        "L6 cycle route disagrees with verified profile"
                    )
            if not getattr(backend, "mapping_verified", True):
                # Keep the requested rates for re-verification, never reinstall
                # the old numeric plans while only identity reads are safe.
                return
            rates, policy = polling.cycle_periods()
            # The scheduler replaces this snapshot on plan or pause changes.
            # Never recompile or rescan a stable plan on every received frame.
            metadata = (
                caps.tactile_sensors
                if getattr(backend, "sensor_metadata_ready", True)
                else None
            )
            if self._installed is not None:
                prior, old_policy, sensors = self._installed
                if rates is prior and policy is old_policy and metadata == sensors:
                    return
            for semantic in self._polls.keys() - rates.keys():
                self.wire.set_poll(semantic.value, 0.0, [], False)
                del self._polls[semantic]
            for semantic, (period, installed_at) in rates.items():
                angle = semantic is TelemetrySemantic.ANGLES
                adaptive = angle and policy is AngleFeedbackPolicy.ADAPTIVE
                sensors = metadata if semantic in FORCE_QUERIES else ()
                spec = period, installed_at, adaptive, sensors
                if self._polls.get(semantic) == spec:
                    continue
                self._install_read(backend, semantic, caps, period, adaptive)
                self._polls[semantic] = spec
            self._installed = rates, policy, metadata

    def query(
        self,
        backend: ProtocolBackend,
        semantic: TelemetrySemantic,
        caps: DeviceCapabilities,
    ) -> bool:
        if self.read_key is not None or not getattr(backend, "mapping_verified", True):
            return False
        if not self._install_read(backend, semantic, caps, None, False):
            return False
        self.read_key = semantic
        return True

    def _install_read(
        self,
        backend: ProtocolBackend,
        semantic: TelemetrySemantic,
        caps: DeviceCapabilities,
        period: float | None,
        adaptive: bool,
    ) -> bool:
        if self._l6 and semantic in (TelemetrySemantic.ANGLES, TelemetrySemantic.FORCE):
            try:
                request = L6Request.read(semantic, caps)
            except (UnsupportedOperationError, UnsupportedFirmwareError):
                pass  # Retain the generic optional-sensor discovery path.
            else:
                self.wire.set_l6_poll(
                    semantic.value,
                    period,
                    self.timeout_s or request.response_timeout_s,
                    request.late_response_guard_s,
                    adaptive,
                )
                return True
        if semantic is TelemetrySemantic.FORCE and not getattr(
            backend, "sensor_metadata_ready", True
        ):
            if isinstance(backend, HOPBackend):
                tx = backend.sensor_transaction(caps)
                self.wire.set_hop_sensor_poll(
                    period,
                    *backend.sensor_poll_options(caps),
                    self.timeout_s or tx.response_timeout_s,
                    tx.late_response_guard_s,
                )
                return True
            if type(backend) is L20ProtocolBackend:
                info = backend.sensor_info_transaction(caps)
                if isinstance(info, ProtocolTransaction):
                    self.wire.set_l20_probe_poll(
                        period,
                        backend.endpoint_id.arbitration_id,
                        self.timeout_s or info.response_timeout_s,
                        info.late_response_guard_s,
                    )
                    return True
        stages = self._poll_stages(backend, semantic, caps)
        if period is not None:
            # An unsupported plan emits a timer event for the injected codec.
            self.wire.set_poll(semantic.value, period, stages or [], adaptive)
            return True
        if not stages:
            return False
        self.wire.query(semantic.value, stages)
        return True

    def _poll_stages(
        self,
        backend: ProtocolBackend,
        semantic: TelemetrySemantic,
        caps: DeviceCapabilities,
    ):
        try:
            transaction = poll_transaction(backend, semantic, caps)
        except (UnsupportedOperationError, UnsupportedFirmwareError):
            # An absent or unverified sensor is classified by the normal read
            # path, without stopping unrelated joint feedback.
            if semantic in FORCE_QUERIES:
                return None
            raise
        counter = None
        if caps.protocol is ProtocolKind.L30_Z:
            from ..protocols.l30_z.transactions import L30ZProtocolBackend

            if isinstance(backend, L30ZProtocolBackend):
                counter = backend._read_frames
        return wire_stages(transaction, self.timeout_s, counter=counter)

    def invalidate_plans(self) -> list[ScheduledCommand]:
        """Drop only parked work; completed events were drained before refresh."""
        with self._lock:
            self.wire.discard_pending()
            self._installed = None
            self._polls.clear()
            self.deferred = None
            pending = [command for command, _ in self.commands.values()]
            self.commands.clear()
            return pending

    def pause(self) -> None:
        with self._lock:
            if self._stopped:
                return
        # stop() must be able to interrupt a response wait during close.
        self.wire.pause()

    def resume(self, not_before_s: float | None = None) -> None:
        with self._lock:
            if self._stopped:
                return
            self.wire.resume(not_before_s)

    def clear_polls(self) -> None:
        """Remove polls without disturbing the active route owner or its guard."""
        with self._lock:
            if self._stopped or not self._polls:
                return
            for semantic in self._polls:
                self.wire.set_poll(semantic.value, 0.0, [], False)
            self._installed = None
            self._polls.clear()

    def stop(self) -> None:
        with self._lock:
            if not self._stopped:
                self._stopped = True
                self.wire.stop()

    def l6_command(
        self, command: ScheduledCommand, caps: DeviceCapabilities, fulfills_angle: bool
    ) -> bool:
        if not self._l6 or command.semantic is not CommandSemantic.ANGLES:
            return False
        capability = caps.command(CommandSemantic.ANGLES)
        if capability is None or not capability.returns_current_state:
            return False
        if command.handle.ack_support is AckSupport.SUPPORTED:
            raise ProtocolError("L6 current-state feedback is not a command ACK")
        telemetry = caps.telemetry_channel(TelemetrySemantic.ANGLES)
        if (
            telemetry is None
            or telemetry.shape != (6,)
            or capability.raw_encoding != "u8"
            or telemetry.raw_encoding != "u8"
        ):
            raise ProtocolError("unexpected L6 angle layout")
        raw = _u8_vector(command.values, command.semantic.value)
        if not self.wire.l6_command(
            command.sequence,
            raw,
            self.timeout_s or ANGLE_TIMEOUT_S,
            ANGLE_GUARD_S,
            fulfills_angle,
        ):
            raise ProtocolError("native L6 command was rejected")
        self.commands[command.sequence] = command, _L6_COMMAND
        return True

    def command(
        self,
        command: ScheduledCommand,
        transaction: ProtocolTransaction,
        fulfills_angle: bool,
        *,
        replace_token: int = 0,
    ) -> bool:
        stages = wire_stages(
            transaction,
            self.timeout_s,
            delays=True,
        )
        if stages is None:
            return False
        if not self.wire.command(
            command.sequence, stages, fulfills_angle, replace_token
        ):
            return False
        self.commands[command.sequence] = command, transaction
        return True

    def take(self) -> CycleResult | None:
        result = self.wire.take()
        if result is None:
            return None
        event = CycleResult(*result)
        if event.token and not event.key and event.token not in self.commands:
            raise ProtocolError("native hand result has an unknown command token")
        return event
