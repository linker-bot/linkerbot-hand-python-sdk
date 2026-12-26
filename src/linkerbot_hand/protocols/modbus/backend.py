"""Model-independent RTU transaction building; no L20 register addresses here."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from linkerbot_transport.modbus import ModbusRequest, ModbusResponse, ModbusRouteKey

from ...api._readings import RawNumber, TactileMatrix
from ...api.enums import DataOrigin
from ...api.errors import ProtocolError, UnsupportedOperationError, ValidationError
from ...capabilities.types import CommandSemantic, DeviceCapabilities, TelemetrySemantic
from .._native import modbus
from ..base import (
    IdentityResult,
    NextTransactionFactory,
    ProtocolTransaction,
    ResponseProgress,
    SamplePayload,
)
from .identity import identity_from_registers


@dataclass(frozen=True, slots=True)
class JointRegisterLayout:
    """Public channel index to offset in one contiguous register block."""

    register_count: int
    offsets: tuple[int, ...]

    def __post_init__(self) -> None:
        if type(self.register_count) is not int or not 1 <= self.register_count <= 123:
            raise ValidationError("register_count must be within 1..123")
        if (
            not isinstance(self.offsets, tuple)
            or not self.offsets
            or any(
                type(i) is not int or not 0 <= i < self.register_count
                for i in self.offsets
            )
            or len(set(self.offsets)) != len(self.offsets)
        ):
            raise ValidationError("layout offsets must be unique register offsets")

    def encode(self, values: tuple[RawNumber, ...]) -> tuple[int, ...]:
        if len(values) != len(self.offsets):
            raise ValidationError("command length does not match register layout")
        if any(type(value) is not int or not 0 <= value <= 65535 for value in values):
            raise ValidationError("register values must be unsigned 16-bit ints")
        return modbus.encode(self.register_count, self.offsets, values)

    def decode(self, registers: tuple[int, ...]) -> tuple[int, ...]:
        if len(registers) != self.register_count:
            raise ProtocolError("response length does not match register layout")
        return modbus.decode(self.register_count, self.offsets, registers)


@dataclass(frozen=True, slots=True)
class MatrixRegisterLayout:
    """A selector followed by input selector, packed dimensions and cells."""

    selector_address: int
    input_address: int
    max_cells: int
    size_address: int | None = None
    cell_max: int = 65535
    selector_function: int = 0x06
    read_geometry_first: bool = False


def sdk_registers(model: str):
    """Expose the SDK register profile with the existing Python value types."""
    count, slots, writes, reads, identity, matrix = modbus.profile(model)
    return (
        JointRegisterLayout(count, slots),
        {CommandSemantic(k): v for k, v in writes.items()},
        {TelemetrySemantic(k): v for k, v in reads.items()},
        identity,
        MatrixRegisterLayout(*matrix),
    )


def register_transaction(
    request: ModbusRequest,
    *,
    key: object,
    decode: Callable[[ModbusResponse], ResponseProgress] | None = None,
    acknowledged: bool = False,
    next_transaction: ProtocolTransaction | None = None,
    next_transaction_factory: NextTransactionFactory | None = None,
) -> ProtocolTransaction:
    """Associate replies with one bus-owned request, preserving device errors."""

    def consume(message: object) -> ResponseProgress:
        if not isinstance(message, ModbusResponse) or message.request is not request:
            return ResponseProgress(matched=False)
        message.raise_for_exception()
        if decode is not None:
            return decode(message)
        return ResponseProgress(matched=True, complete=True, acknowledged=acknowledged)

    # The transport owns bus exclusion and drains late traffic after timeouts.
    # Request object identity also prevents an old routed reply from matching
    # another local transaction; RTU itself has no on-wire request sequence.
    return ProtocolTransaction(
        key=key,
        correlation_key=("modbus", request.route_key),
        request_messages=(request,),
        response_timeout_s=request.response_timeout_s,
        estimated_duration_s=0.012,
        response_consumer=consume,
        response_acknowledges_command=acknowledged,
        next_transaction=next_transaction,
        next_transaction_factory=next_transaction_factory,
    )


class ModbusRegisterBackend:
    """Shared SDK register operations; custom layouts keep their own addresses."""

    _sdk_model: str | None = None
    _identity_block: tuple[int, int] | None = None
    _identity_timeout_s: float = 0.2
    _matrix_layout: MatrixRegisterLayout | None = None
    _matrix_size: tuple[int, int] | None = None

    def __init__(
        self,
        *,
        slave_id: int,
        layout: JointRegisterLayout,
        command_addresses: Mapping[CommandSemantic, int],
        telemetry_addresses: Mapping[TelemetrySemantic, tuple[int, int]],
        response_timeout_s: float,
        telemetry_layouts: Mapping[TelemetrySemantic, JointRegisterLayout]
        | None = None,
    ) -> None:
        self._route = ModbusRouteKey(slave_id)
        self._layout = layout
        self._command_addresses = dict(command_addresses)
        self._telemetry_addresses = dict(telemetry_addresses)
        self._response_timeout_s = response_timeout_s
        self._telemetry_layouts = dict(telemetry_layouts or {})

    @property
    def endpoint_id(self) -> ModbusRouteKey:
        return self._route

    @property
    def route_keys(self) -> tuple[ModbusRouteKey, ...]:
        return (self._route,)

    def request(
        self,
        function: int,
        address: int,
        count: int = 1,
        values: tuple[int, ...] = (),
        *,
        timeout_s: float | None = None,
        deadline_s: float | None = None,
    ) -> ModbusRequest:
        return ModbusRequest(
            self._route.slave_id,
            function,
            address,
            count,
            values,
            self._response_timeout_s if timeout_s is None else timeout_s,
            _deadline_s=deadline_s,
        )

    def identity_transaction(
        self, capabilities: DeviceCapabilities
    ) -> ProtocolTransaction:
        if self._sdk_model is not None:
            spec = modbus.identity_request(self._sdk_model)
        elif self._identity_block is not None:
            spec = (0x04, *self._identity_block)
        else:
            raise UnsupportedOperationError("no Modbus identity block is configured")
        request = self.request(*spec, timeout_s=self._identity_timeout_s)

        def decode(response: ModbusResponse) -> ResponseProgress:
            return ResponseProgress(
                matched=True,
                complete=True,
                result=self.identity_from_registers(response.registers, capabilities),
            )

        return register_transaction(
            request, key=("identity", self.endpoint_id), decode=decode
        )

    def identity_from_registers(
        self, regs: tuple[int, ...], capabilities: DeviceCapabilities
    ) -> IdentityResult:
        result = identity_from_registers(
            capabilities.model, regs, self.endpoint_id, capabilities
        )
        if result is None:
            raise ProtocolError("incomplete Modbus identity response")
        return result

    def baseline_semantics(
        self, capabilities: DeviceCapabilities
    ) -> tuple[TelemetrySemantic, ...]:
        return (TelemetrySemantic.ANGLES, TelemetrySemantic.FAULTS)

    def command_transaction(
        self,
        semantic: CommandSemantic,
        values: tuple[RawNumber, ...],
        capabilities: DeviceCapabilities,
    ) -> ProtocolTransaction:
        address = self._command_addresses.get(semantic)
        if address is None or capabilities.command(semantic) is None:
            raise UnsupportedOperationError(
                f"unsupported Modbus command {semantic.value}"
            )
        if self._sdk_model is None:
            request = self.request(
                0x10, address, self._layout.register_count, self._layout.encode(values)
            )
        else:
            if any(type(value) is not int for value in values):
                raise ValidationError("register values must be unsigned 16-bit ints")
            try:
                spec = modbus.command_request(self._sdk_model, semantic.value, values)
            except (ValueError, TypeError) as exc:
                raise ValidationError(str(exc)) from exc
            request = self.request(*spec)
        return register_transaction(request, key=("write", semantic), acknowledged=True)

    def read_transaction(
        self,
        semantic: TelemetrySemantic,
        capabilities: DeviceCapabilities,
    ) -> ProtocolTransaction:
        if semantic is TelemetrySemantic.FORCE and self._matrix_layout is not None:
            return self.matrix_transaction(self._matrix_layout, size=self._matrix_size)
        spec = self._telemetry_addresses.get(semantic)
        if spec is None or capabilities.telemetry_channel(semantic) is None:
            raise UnsupportedOperationError(
                f"unsupported Modbus telemetry {semantic.value}"
            )
        model = self._sdk_model
        if model is None:
            layout = self._telemetry_layouts.get(semantic, self._layout)
            request = self.request(*spec, layout.register_count)
        else:
            request = self.request(*modbus.read_request(model, semantic.value))

        def decode(response: ModbusResponse) -> ResponseProgress:
            if model is None:
                raw = layout.decode(response.registers)
            else:
                try:
                    raw = modbus.decode_read(model, semantic.value, response.registers)
                except (ValueError, TypeError) as exc:
                    raise ProtocolError(str(exc)) from exc
            payload = self.vector_payload(semantic, raw, capabilities)
            return ResponseProgress(matched=True, complete=True, result=payload)

        return register_transaction(request, key=("read", semantic), decode=decode)

    def vector_payload(
        self,
        semantic: TelemetrySemantic,
        raw: tuple[int, ...],
        capabilities: DeviceCapabilities,
    ) -> SamplePayload:
        channel = capabilities.telemetry_channel(semantic)
        assert channel is not None
        in_range = channel.raw_range is None or all(
            channel.raw_range.contains(v) for v in raw
        )
        return SamplePayload(
            semantic,
            raw=raw,
            within_declared_range=in_range,
            origin=DataOrigin.DEVICE_CONFIG_RESPONSE
            if self._telemetry_addresses[semantic][0] == 0x03
            else DataOrigin.DEVICE_RESPONSE,
        )

    def operation_transaction(
        self,
        operation: str,
        capabilities: DeviceCapabilities,
    ) -> ProtocolTransaction:
        if (
            self._sdk_model is not None
            and operation == "clear_faults"
            and capabilities.operations.clear_faults
        ):
            try:
                request = self.request(*modbus.clear_faults_request(self._sdk_model))
            except ValueError as exc:
                raise UnsupportedOperationError(str(exc)) from exc
            return register_transaction(
                request, key=("operation", operation), acknowledged=True
            )
        raise UnsupportedOperationError(f"unsupported Modbus operation {operation}")

    def matrix_transaction(
        self,
        layout: MatrixRegisterLayout,
        *,
        size: tuple[int, int] | None = None,
    ) -> ProtocolTransaction:
        """Native code owns the selector, geometry, chunks and complete round."""
        return self._matrix_stage(self._matrix_round(layout, size))

    def prepare_matrix(self):
        if self._matrix_layout is None:
            raise UnsupportedOperationError("no Modbus matrix layout")
        reader = self._matrix_round(self._matrix_layout, self._matrix_size)
        # One bounded window for the whole round, with time for shared-bus
        # admission, deliberate inter-finger yields and selector writes.
        budget = reader.max_exchanges() * self._response_timeout_s + 1.0
        return budget, lambda deadline: self._matrix_stage(reader, deadline)

    @staticmethod
    def _matrix_round(layout: MatrixRegisterLayout, size: tuple[int, int] | None):
        try:
            return modbus.MatrixRound(
                layout.selector_address,
                layout.input_address,
                layout.max_cells,
                layout.size_address,
                layout.cell_max,
                layout.selector_function,
                layout.read_geometry_first,
                size,
            )
        except (ValueError, TypeError) as exc:
            raise ValidationError(str(exc)) from exc

    def _matrix_stage(
        self, reader, deadline_s: float | None = None
    ) -> ProtocolTransaction:
        plan, yield_after, final = reader.stage()
        key, spec = plan.pop()

        def decode(response: ModbusResponse) -> ResponseProgress:
            try:
                matrices = reader.offer(response.registers)
            except ValueError as exc:
                raise ProtocolError(str(exc)) from exc
            result = None
            if matrices is not None:
                fingers = ("thumb", "index", "middle", "ring", "pinky")
                result = SamplePayload(
                    TelemetrySemantic.FORCE,
                    tactile=tuple(
                        TactileMatrix(name, len(rows), len(rows[0]), rows)
                        for name, rows in zip(fingers, matrices, strict=True)
                    ),
                )
            return ResponseProgress(matched=True, complete=True, result=result)

        transaction = register_transaction(
            self.request(*spec, deadline_s=deadline_s),
            key=key,
            decode=decode,
            next_transaction_factory=None
            if final
            else lambda: self._matrix_stage(reader, deadline_s),
        )
        if yield_after:
            transaction = replace(transaction, yield_after_response=True)
        for key, spec in reversed(plan):
            transaction = register_transaction(
                self.request(*spec, deadline_s=deadline_s),
                key=key,
                next_transaction=transaction,
            )
        return transaction

    def decode_report(
        self,
        message: object,
        capabilities: DeviceCapabilities,
    ) -> tuple[SamplePayload, ...]:
        # Modbus slaves never publish unsolicited device state.
        return ()
