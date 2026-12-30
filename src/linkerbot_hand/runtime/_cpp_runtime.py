"""Use the C++ HandDevice for built-in CAN descriptors."""

from dataclasses import replace
from threading import Lock

from linkerbot_transport import _native
from linkerbot_transport._native_tx import monotonic, native_time
from linkerbot_transport.can import CANTransport
from linkerbot_transport.canfd._native import open_args
from linkerbot_transport.contracts import TransportState
from linkerbot_transport.modbus import ModbusRTUTransport

from ..api import health
from ..api._snapshot import HandSnapshot
from ..api.can_configuration import CANConfiguration
from ..api.commands import CommandFamily
from ..api.enums import AngleFeedbackPolicy, DataOrigin, ProtocolKind, TransportKind
from ..api.errors import (
    ClosedError,
    HandError,
    LifecycleError,
    TimeoutError,
    UnsupportedFirmwareError,
)
from ..api.sensor_info import sensor_info_from_profile
from ..capabilities.polling import POLL_CHANNELS, requested_force_rates
from ..capabilities.registry import project_capabilities
from ..capabilities.types import TelemetrySemantic
from ..discovery._minican import ClassicMiniCAN
from ._cpp_projection import (
    ClockProjection,
    NativeCommandHandle,
    call,
    error_info,
    project_identity,
    project_sample,
    sensor_metadata,
)
from ._errors import as_hand_error
from ._native_binding import device_descriptor

_FAMILIES = dict(
    zip(
        (
            "angle_targets",
            "speed_targets",
            "acceleration_targets",
            "current_limits",
            "control_gains",
            "torque_limits",
            "torque_targets",
            "motion_times",
            "stall",
            "limit_compensation",
            "discrete_operations",
            "voltage_limits",
            "temperature_limits",
        ),
        CommandFamily,
        strict=True,
    )
)
_CHANNELS = {
    "speeds": "measured_speeds",
    "configured_speed": "configured_speeds",
    "acceleration": "configured_accelerations",
    "current_limit": "current_limits",
    "torque_limits": "torques_limits",
    "stall_time": "stall_detection_times",
    "stall_threshold": "stall_thresholds",
    "stall_torque": "stall_hold_currents",
    "temperature": "temperatures",
    "current": "currents",
    "voltage": "voltages",
}


def _identity_pin(identity, profile):
    if identity is None or identity.fingerprint is None:
        return None
    pin = {
        "product_code": identity.product_code,
        "serial_number": identity.serial_number,
        "side": identity.side.value
        if identity.side is not None
        else profile.side.value,
    }
    if (
        profile.protocol is ProtocolKind.HOP
        and isinstance(identity.fingerprint, tuple)
        and len(identity.fingerprint) == 11
    ):
        pin["hop_fields"] = {
            field: value or ""
            for field, value in zip(
                (
                    "device_uid",
                    "protocol_name",
                    "protocol_version",
                    "interface_board_version",
                    "adapter_board_version",
                    "control_board_version",
                    "bootloader_version",
                    "application_version",
                    "mechanical_version",
                ),
                identity.fingerprint[1:10],
                strict=True,
            )
            if value is not None or field == "device_uid"
        }
    return pin


def _direct_serial(transport):
    if type(transport) is not ModbusRTUTransport:
        return False
    key = transport.pool_key
    # An open or injected port and custom half-duplex direction control
    # belong to the caller. Otherwise use the same C++ RTU line as discovery.
    mode = key.serial.rs485_mode
    if mode and (
        mode.delay_before_tx
        or mode.delay_before_rx
        or mode.rts_level_for_rx == mode.rts_level_for_tx
    ):
        return False
    return (
        key.factory_identity is None
        and transport.get_health().state is TransportState.CLOSED
    )


def try_cpp_runtime(
    transport,
    profile,
    config,
    snapshot,
    initial_health,
    *,
    detect_l30=False,
    native_identity=None,
    native_candidate=None,
    node_id=None,
    clock=None,
):
    """Choose native ownership without taking over externally injected I/O."""
    if profile.protocol is ProtocolKind.MODBUS_RTU:
        if (
            native_identity is not None and native_candidate is None
        ) or not _direct_serial(transport):
            return None
        return CppRuntime(
            transport,
            profile,
            config,
            snapshot,
            initial_health,
            False,
            native_candidate,
            None,
            clock,
        )
    if isinstance(transport, ClassicMiniCAN):
        transport = transport._transport
    descriptor = device_descriptor(transport)
    try:
        from linkerbot_transport.native import native_enabled

        if not native_enabled(descriptor):
            return None
    except ModuleNotFoundError as exc:
        if exc.name == "linkerbot_transport.native":
            return None
        raise
    except Exception as exc:
        raise as_hand_error(
            exc, operation="open", model=profile.model, generation=0
        ) from exc
    return CppRuntime(
        descriptor,
        profile,
        config,
        snapshot,
        initial_health,
        detect_l30,
        native_candidate or _identity_pin(native_identity, profile),
        node_id,
        clock,
    )


def _valid_for_generation(sample, generation):
    return (
        sample is not None
        and sample.meta.valid
        and sample.meta.connection_generation == generation
    )


class CppRuntime:
    """Connection ownership and API projections; no protocol or polling worker."""

    def __init__(
        self,
        descriptor,
        profile,
        config,
        initial,
        initial_health,
        detect_l30,
        pin,
        node_id,
        clock=None,
    ):
        self._descriptor = descriptor
        self._serial = profile.protocol is ProtocolKind.MODBUS_RTU
        self._declared = self._profile = profile
        self._config = config
        self._detect_l30 = detect_l30
        self._node_id = node_id
        self._pin = pin
        self._fault_profile = None
        self._profile_generation = None
        self._snapshot = initial
        self._snapshot_inputs = None
        self._health = initial_health
        self._collection_clock = clock
        self._clock = ClockProjection(clock=clock)
        self._snapshot_lock = Lock()
        self._sample_lock = Lock()
        self._numeric_samples = {}
        self._session = self._device = None

    def _options(self):
        config, profile = self._config, self._declared
        address = config.hop_request_id
        if address is None:
            address = config.o30_request_id if self._node_id is None else self._node_id
        key = self._descriptor.pool_key
        if self._serial:
            channel = key.port
            address = config.modbus_slave_id
        elif type(self._descriptor) is CANTransport:
            channel = key.interface_name
        else:
            channel = open_args(key)[1]
        opts = call(
            _native.HandRuntimeConfig,
            profile.model,
            profile.side.value,
            profile.protocol.value,
            channel,
            profile.transport.kind is TransportKind.CAN_FD,
            address,
        )
        if self._serial:
            call(opts.serial, key.serial.baudrate, config.modbus_matrix_size)
            mode = key.serial.rs485_mode
            call(
                opts.serial_line,
                key.serial.parity,
                key.serial.stopbits,
                key.inter_frame_s,
                key.late_response_guard_s,
                key.bus_acquire_timeout_s,
                key.serial.write_timeout_s,
                None if mode is None else mode.rts_level_for_tx,
            )
        opts.hop_brs = config.hop_brs
        opts.command_rate_hz = config.command_rate_hz
        opts.discrete_queue_capacity = config.discrete_queue_capacity
        opts.read_waiter_capacity = config.mailbox_capacity
        opts.route_queue_capacity = config.route_queue_capacity
        opts.recovery_attempts = config.recovery_max_attempts
        call(
            opts.reconnect,
            config.auto_reconnect,
            config.reconnect_initial_delay_s,
            config.reconnect_max_delay_s,
        )
        call(
            opts.timing,
            config.identity_timeout_s,
            config.transaction_timeout_s,
            config.shutdown_timeout_s,
            config.recovery_timeout_s,
            config.recovery_retry_delay_s,
        )
        return opts

    def open(self):
        if self._device is not None:
            call(self._device.open)
            return
        if (
            not getattr(_native, "hand_can_generation", False)
            or not getattr(_native, "hand_operation_generation", False)
            or not callable(getattr(_native.HandRuntime, "close_until", None))
        ):
            raise LifecycleError(
                "HandDevice requires a matching linkerbot-transport wheel; "
                "reinstall compatible Hand and Transport builds before opening",
                operation="open",
                model=self._declared.model,
            )
        self._clock = ClockProjection(
            self._snapshot.connection_generation, clock=self._collection_clock
        )
        self._revision_offset = self._snapshot.snapshot_sequence
        options = self._options()
        address = options.request_id
        ids = options.standard_tx_ids
        # Reserve standard TX IDs even against other protocol models. The
        # identity is used for the logical lease, not to claim a second bus.
        endpoint = f"hand:cpp:{self._declared.model}:{self._node_id or address}"
        try:
            if self._serial:
                args = (options,) if self._pin is None else (options, self._pin)
                self._device = call(_native.HandRuntime, *args)
            else:
                from linkerbot_transport.native import NativeDevice

                if self._session is not None:
                    self._session.close()
                self._session = NativeDevice(
                    self._descriptor,
                    identity=endpoint,
                    standard_tx_ids=ids,
                    arm=False,
                    send_period_s=0.0,
                    fifo_capacity=self._config.mailbox_capacity,
                    join_timeout_s=self._config.shutdown_timeout_s,
                )
                self._device = call(
                    self._session._open_hand_device,
                    options,
                    self._detect_l30,
                    self._pin,
                )
            call(self._device.open)
            if self._pin is None:
                # Recreate native sessions on reopen, retaining only the
                # identity verified by C++ on the first successful open.
                self._pin = call(getattr, self._device, "identity_pin")
            self.get_snapshot()
        except HandError:
            raise
        except Exception as exc:
            raise as_hand_error(
                exc, operation="open", model=self._declared.model, generation=0
            ) from exc

    def close(self):
        self._close_until(monotonic() + self._config.shutdown_timeout_s)

    def _close_until(self, until):
        device = self._device
        if device is not None:
            call(device.close_until, native_time(until))
        if self._session is not None:
            self._session._close_until(until)
            self._session = None
        if device is None:
            return
        # The closed device retains its cache. A delayed reader must not pin
        # the channel or turn the caller's shutdown deadline into a fresh wait.
        if not self._snapshot_lock.acquire(timeout=max(0, until - monotonic())):
            raise TimeoutError("close waiting for snapshot publication; retry close")
        try:
            # Failed open: do not project the same rejected identity a second
            # time during cleanup and mask the original error.
            if self._snapshot.connection_generation == self._clock.generation_offset:
                return
            self._snapshot = self._project_snapshot(device.snapshot())
            self._health = self._project_health(
                device.health(), self._snapshot, self._clock
            )
        finally:
            self._device = None
            self._profile = self._declared
            self._profile_generation = None
            self._snapshot_inputs = None
            self._snapshot_lock.release()

    def _require(self, operation):
        if self._device is None:
            raise ClosedError(
                f"{operation} requires an open device",
                operation=operation,
                model=self._declared.model,
            )
        return self._device

    def _verified_generation(self):
        generation = self._device.verified_generation if self._device is not None else 0
        return generation + self._clock.generation_offset if generation else None

    def _profile_is_current(self, generation):
        return (
            generation is not None
            and generation == self._profile_generation == self._verified_generation()
        )

    def _refresh_profile(self, generation):
        """Replace generation-local metadata only after C++ verified the endpoint."""
        if generation is None or self._verified_generation() != generation:
            return
        data = call(self._device.capabilities, True)
        if data is None:
            return
        protocol = self._declared.protocol
        if self._detect_l30 and self._device.l30_torque:
            protocol = ProtocolKind.L30_Z
        profile = project_capabilities(
            data, self._declared.model, self._declared.side, protocol
        )
        if self._profile_generation == generation:
            profile = replace(
                profile,
                identity=self._profile.identity,
                tactile_sensors=self._profile.tactile_sensors,
            )
        if self._verified_generation() != generation:
            return
        self._profile = profile
        self._fault_profile = data["fault"]
        self._profile_generation = generation

    def _get_profile(self):
        if self._config.auto_reconnect:
            generation = self._verified_generation()
            if generation is not None and generation != self._profile_generation:
                self.get_snapshot()
        return self._profile

    def _snapshot_profile(self):
        # The snapshot was already projected with this verified profile.
        # Do not start a second (unbounded) refresh on an auto-reconnect.
        return self._profile

    def start_polling(self, plan):
        # The public facade has validated support. Pass requested rates to the
        # device instead of resolving and then discarding a physical force plan.
        rates = {
            POLL_CHANNELS[name].value: hz
            for name, hz in plan.enabled_rates()
            if name in POLL_CHANNELS and name != "force"
        }
        force = [
            (name, rate)
            for name, rate in requested_force_rates(plan, self._profile).items()
            if rate > 0
        ]
        call(
            self._require("start_polling").start_polling,
            rates,
            tuple(AngleFeedbackPolicy).index(plan.angle_feedback),
            force,
        )

    def stop_polling(self):
        if self._device is not None:
            call(self._device.stop_polling)

    def get_cached_angles(self):
        """Check age against the native monotonic stamp, before ROS time projection."""
        device = self._device
        projection = self._projection()
        clock, profile, _ = projection
        if device is None:
            return None
        data = device.snapshot(None)
        value = data.get("angles")
        channel = profile.telemetry_channel(TelemetrySemantic.ANGLES)
        if value is None or channel is None:
            return None
        _, stamp, generation, _, _ = value["meta"]
        if stamp is None or generation != data["generation"]:
            return None
        sample = self._sample(TelemetrySemantic.ANGLES, value, projection)
        if (
            device is not self._device
            or clock is not self._clock
            or not self._profile_is_current(sample.meta.connection_generation)
            or not 0 <= _native.now() - stamp / 1e9 <= channel.stale_after_s
        ):
            return None
        return sample

    def _target_generation(self):
        device = self._device
        return device, device.verified_generation if device is not None else 0

    def _submit_target(self, name, values, expected_generation, *, operation=False):
        device, generation = expected_generation or self._target_generation()
        if device is not self._require(name):
            raise ClosedError(f"{name} interrupted by reopen", operation=name)
        submit = device.operate if operation else device.submit
        return NativeCommandHandle(call(submit, name, values, generation))

    def submit(self, semantic, values, *, expected_generation=None):
        return self._submit_target(semantic.value, values, expected_generation)

    def operate(self, operation, *, values=(), expected_generation=None):
        return self._submit_target(
            operation, values, expected_generation, operation=True
        )

    def read(self, semantic, timeout):
        device, projection = self._read_context(f"get_{semantic.value}")
        try:
            value = call(device.read, semantic.value, timeout)
        except UnsupportedFirmwareError:
            if device is self._device:
                self._refresh_profile(self._profile_generation)
            raise
        return self._sample(semantic, value, projection)

    def _read_native_force(self, fields, timeout):
        device, projection = self._read_context("get_force")
        try:
            value = call(device.read_force, fields, timeout)
        except UnsupportedFirmwareError:
            if device is self._device:
                self._refresh_profile(self._profile_generation)
            raise
        sample = self._sample(TelemetrySemantic.FORCE, value, projection)
        return tuple(field.name for field in sample.fields), sample

    def _projection(self):
        return self._clock, self._profile, self._fault_profile

    def _read_context(self, operation):
        # Native I/O releases the GIL. A successful result may return to Python
        # after close/reopen, when the native generation counter has restarted.
        device = self._require(operation)
        projection = self._projection()
        if device is not self._device:
            raise ClosedError(f"{operation} interrupted by close", operation=operation)
        return device, projection

    def _identity(self, value, projection=None):
        clock, profile, _ = projection or self._projection()
        info, profile = project_identity(value, profile, clock)
        if (
            self._profile_is_current(info.meta.connection_generation)
            and profile != self._profile
        ):
            self._profile = profile
        return info

    def read_device_info(self, timeout):
        device, projection = self._read_context("get_device_info")
        value = call(device.identity, timeout)
        clock = projection[0]
        if clock is self._clock:
            self._refresh_profile(clock.meta(value["meta"]).connection_generation)
            if clock is self._clock:
                projection = self._projection()
        return self._identity(value, projection)

    def read_sensor_info(self, timeout):
        device = self._require("get_sensor_info")
        profile = self._get_profile()
        if profile.protocol is ProtocolKind.HOP or (
            profile.protocol is ProtocolKind.LEGACY and profile.model == "L20"
        ):
            generation = self._profile_generation
            value = call(device.sensor_info, timeout)
            sensors = tuple(sensor_metadata(tuple(item)) for item in value)
            if self._profile_is_current(generation):
                self._profile = replace(self._profile, tactile_sensors=sensors)
                profile = self._profile
            else:
                profile = replace(profile, tactile_sensors=sensors)
        return sensor_info_from_profile(profile)

    def read_can_configuration(self, timeout):
        value = call(self._require("get_can_configuration").can_configuration, timeout)
        return CANConfiguration(*value)

    def write_can_configuration(
        self, sub_index, payload, timeout, *, expected_generation=None
    ):
        device, generation = expected_generation or self._target_generation()
        if device is not self._require("set_can_configuration"):
            raise ClosedError("CAN configuration interrupted by reopen")
        try:
            call(
                device.write_can_configuration, sub_index, payload, timeout, generation
            )
        finally:
            # Recovery temporarily clears is_open too. A rejected write must
            # never turn another caller's recovery into a shutdown.
            if not device.is_open and device.health()["lifecycle"] in (
                "closing",
                "closed",
            ):
                self.close()

    def recover(self, timeout):
        call(self._require("recover").recover, timeout)
        self.get_snapshot()

    def _sample(self, semantic, value, projection=None):
        clock, profile, fault = projection or self._projection()
        meta = clock.meta(value["meta"])
        if not meta.valid:
            # Retained evidence at shutdown is never a live numeric cache hit.
            return project_sample(semantic, value, profile, fault, clock, meta)
        if not semantic.value.startswith("force"):
            # An active read and a cache read can project the same native sample.
            # Keep the immutable object so public views also share its raw tuple.
            if not self._sample_lock.acquire(blocking=False):
                # Sharing an immutable tuple is optional, never hold up a wait.
                return project_sample(semantic, value, profile, fault, clock, meta)
            try:
                previous = self._numeric_samples.get(semantic)
                if previous is not None and previous.meta == meta:
                    return previous
                sample = project_sample(semantic, value, profile, fault, clock, meta)
                if clock is self._clock and (
                    previous is None
                    or (meta.connection_generation, meta.sequence)
                    >= (previous.meta.connection_generation, previous.meta.sequence)
                ):
                    self._numeric_samples[semantic] = sample
                return sample
            finally:
                self._sample_lock.release()
        # Different field plans can expose different parts of the same tactile evidence.
        sample = project_sample(semantic, value, profile, fault, clock, meta)
        if (
            semantic is TelemetrySemantic.FORCE
            and sample.meta.valid
            and self._profile_is_current(sample.meta.connection_generation)
        ):
            if (
                sample.sensor_metadata
                and sample.sensor_metadata != self._profile.tactile_sensors
            ):
                self._profile = replace(
                    self._profile, tactile_sensors=sample.sensor_metadata
                )
            force = self._profile.telemetry_channel(TelemetrySemantic.FORCE)
            if (
                sample.matrix_shapes
                and force is not None
                and force.max_matrix_cells is not None
                and force.matrix_shapes != sample.matrix_shapes
            ):
                self._profile = replace(
                    self._profile,
                    telemetry=tuple(
                        replace(channel, matrix_shapes=sample.matrix_shapes)
                        if channel is force
                        else channel
                        for channel in self._profile.telemetry
                    ),
                )
        return sample

    def _project_snapshot(self, data, *, filtered=False):
        revision = data["revision"] + self._revision_offset
        generation = data["generation"] + self._clock.generation_offset
        previous = self._snapshot
        if generation < previous.connection_generation:
            return previous
        if generation == previous.connection_generation:
            if revision == previous.snapshot_sequence:
                return previous
            # A filtered wait may legitimately exclude more recent command
            # feedback, but it must never publish that view as the latest cache.
            if revision < previous.snapshot_sequence and not (
                filtered and self._device.is_open
            ):
                return previous
        identity = data.get("device_info")
        if (
            identity is not None
            and self._profile_generation != generation
            and self._device.is_open
        ):
            self._refresh_profile(generation)
        # The binding returns private copies. Retain only the last published
        # inputs, under _snapshot_lock, and compare the entire native evidence:
        # a force sequence alone does not identify the field plan or its stamps.
        old_identity = old_force = None
        if self._snapshot_inputs is not None:
            clock, profile, old_identity, old_force = self._snapshot_inputs
            if (
                clock is not self._clock
                or profile is not self._profile
                or generation != previous.connection_generation
            ):
                old_identity = old_force = None
        values = {}
        for key, value in data.items():
            if key in {"device_info", "captured", "revision", "generation"}:
                continue
            if key == "force" and old_force is not None and value == old_force:
                values[key] = previous.force
            else:
                values[key] = self._sample(TelemetrySemantic(key), value)
        if identity is not None:
            values["device_info"] = (
                previous.device_info
                if identity == old_identity
                else self._identity(identity)
            )
        result = HandSnapshot(
            self._clock.clock_time(data["captured"]) or 0.0,
            revision,
            generation,
            **values,
        )
        if not filtered:
            tactile = result.force
            valid_info = _valid_for_generation(result.device_info, generation)
            valid_force = _valid_for_generation(tactile, generation) and all(
                _valid_for_generation(field, generation) for field in tactile.fields
            )
            self._snapshot_inputs = (
                self._clock,
                self._profile,
                identity if valid_info else None,
                data.get("force") if valid_force else None,
            )
        return result

    def get_snapshot(self, *, until=None):
        device = self._device
        if device is None:
            return self._snapshot
        # The native call can release the GIL. Serialize only publication, so a
        # delayed old result cannot overwrite the state of a reopened device.
        previous = self._snapshot
        generation = previous.connection_generation - self._clock.generation_offset
        revision = previous.snapshot_sequence - self._revision_offset
        data = device.snapshot(
            (generation, revision) if generation > 0 and revision >= 0 else None
        )
        if not self._snapshot_lock.acquire(
            timeout=-1 if until is None else max(0, until - monotonic())
        ):
            return self._snapshot
        try:
            if data is not None and device is self._device:
                self._snapshot = self._project_snapshot(data)
            return self._snapshot
        finally:
            self._snapshot_lock.release()

    def wait_for_snapshot(self, previous, timeout, *, wake_on_command_feedback=True):
        until = monotonic() + timeout
        device, (clock, _, _) = self._read_context("wait_for_snapshot")
        native_generation = previous.connection_generation - clock.generation_offset
        native_revision = previous.snapshot_sequence - self._revision_offset
        if native_generation < 0 or native_revision < 0:
            return self.get_snapshot(until=until)
        remaining = until - monotonic()
        if remaining <= 0:
            return self._snapshot
        data = call(
            device.wait_snapshot,
            native_generation,
            native_revision,
            remaining,
            wake_on_command_feedback,
        )
        if not self._snapshot_lock.acquire(timeout=max(0, until - monotonic())):
            return self._snapshot
        try:
            if clock is not self._clock or device is not self._device:
                return self._snapshot
            result = self._project_snapshot(data, filtered=not wake_on_command_feedback)
            if wake_on_command_feedback:
                self._snapshot = result
            return result
        finally:
            self._snapshot_lock.release()

    def get_health(self):
        # Both native calls release the GIL. Retry only if the session changed
        # between them, never project a previous connection onto the new clock.
        while True:
            device, clock = self._device, self._clock
            if device is None:
                return self._health
            h = device.health()
            snapshot = self.get_snapshot()
            if device is not self._device or clock is not self._clock:
                continue
            generation = h["generation"] + clock.generation_offset
            if generation >= snapshot.connection_generation or not h["connected"]:
                return self._project_health(h, snapshot, clock)

    @staticmethod
    def _project_health(h, snapshot, clock):
        families = tuple(
            health.CommandFamilyMetrics(_FAMILIES[name], *data)
            for name, *data in h["families"]
        )
        channels = []
        force_sources = (
            {field.query_channel: field for field in snapshot.force.fields}
            if snapshot.force is not None
            else {}
        )
        for (
            name,
            hz,
            actual,
            missed,
            timeouts,
            reads,
            feedback,
            samples,
            policy,
            age,
            valid,
            stale,
            sequence,
            generation,
            supported,
            paused,
        ) in h["channels"]:
            if not supported:
                continue
            name = _CHANNELS.get(name, name)
            source = (
                force_sources.get(name)
                if name.startswith("force")
                else getattr(snapshot, name, None)
            )
            origin = (
                source.meta.origin if source is not None and valid else DataOrigin.NONE
            )
            channels.append(
                health.ChannelMetrics(
                    name,
                    hz,
                    actual,
                    missed,
                    timeouts,
                    reads,
                    feedback,
                    samples,
                    AngleFeedbackPolicy(policy) if policy else None,
                    health.DataAge(
                        name,
                        age,
                        valid,
                        stale,
                        sequence,
                        generation + clock.generation_offset,
                        origin,
                        source.meta.within_declared_range
                        if source is not None and valid
                        else None,
                    ),
                    paused=paused,
                )
            )
        tx, rx, txb, rxb, overflow, misses, pending_tx, pending_rx = h["transport"]
        return health.HealthStatus(
            health.LifecycleState(h["lifecycle"]),
            health.ConnectionState(h["connection"]),
            h["connected"],
            h["polling"],
            h["generation"] + clock.generation_offset,
            h["verified"],
            h["recoveries"],
            clock.clock_time(h["tx"]),
            clock.clock_time(h["rx"]),
            clock.clock_time(h["round"]),
            h["errors"],
            error_info(h["error"]) if h["error"] else None,
            families,
            h["fifo"],
            tuple(channels),
            health.LatencyMetrics(*h["latency"]),
            health.TransportMetrics(
                tx,
                rx,
                txb,
                rxb,
                overflow,
                misses,
                pending_tx=pending_tx,
                pending_rx=pending_rx,
            ),
            tuple(health.ForceFieldMetrics(*field) for field in h["force"]),
        )
