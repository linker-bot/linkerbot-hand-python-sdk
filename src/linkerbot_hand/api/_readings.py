"""Private cache evidence; public tactile objects validate at the wire boundary."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import ClassVar, TypeAlias

from linkerbot_transport import _native

from ._force_names import validate_force_field
from .enums import DataOrigin
from .errors import UnsupportedOperationError, ValidationError

if not all(
    hasattr(_native, feature)
    for feature in (
        "hand_faults",
        "hand_declared_capabilities",
        "hand_wrist_feedback",
        "hand_tactile_layout",
        "HandRuntime",
        "HandRuntimeConfig",
        "HandDiscoveryCandidate",
    )
) or not (
    hasattr(_native.HandRuntime, "read_force")
    and hasattr(_native.HandRuntimeConfig, "serial_line")
    and getattr(_native, "hand_serial_discovery_line", False)
    and getattr(_native, "hand_force_sample_schema", None) == 2
):
    raise ImportError(
        "linkerbot-hand requires a matching full linkerbot-transport[all]>=2.0.0,<3 "
        "wheel with force sample schema 2"
    )

RawNumber: TypeAlias = int | float
TactileValue: TypeAlias = RawNumber | tuple[RawNumber, RawNumber, RawNumber]


def _is_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


@dataclass(frozen=True, slots=True)
class SampleMeta:
    """Only collection evidence is stored; age/staleness belongs to health."""

    sequence: int
    collected_at_ns: int | None
    connection_generation: int
    origin: DataOrigin
    within_declared_range: bool = True

    @property
    def valid(self) -> bool:
        return self.collected_at_ns is not None

    @property
    def collected_at(self) -> float | None:
        return None if self.collected_at_ns is None else self.collected_at_ns / 1e9

    @classmethod
    def unavailable(cls, *, connection_generation: int = 0) -> SampleMeta:
        return cls(0, None, connection_generation, DataOrigin.NONE)


@dataclass(frozen=True, slots=True)
class _RawVectorSample:
    """One canonical raw tuple, independent of its public semantic class."""

    raw: tuple[RawNumber, ...]
    meta: SampleMeta
    sample_name: str = "AngleSample"


# Angles use the same cache representation as every other numeric channel.
AngleSample = _RawVectorSample


@dataclass(frozen=True, slots=True)
class _FaultStatus:
    raw: int
    bits: ClassVar[Mapping[str, tuple[int, str]]]
    reserved_mask: ClassVar[int]
    _codes: ClassVar[Callable[[int], tuple[str, ...]]]
    label: ClassVar[str]

    def __post_init__(self) -> None:
        if type(self.raw) is not int or not 0 <= self.raw <= 0xFF:
            raise ValidationError(f"{self.label} fault raw must be an unsigned byte")

    def __getattr__(self, name: str) -> bool:
        if name not in self.bits:
            raise AttributeError(name)
        return bool(self.raw & self.bits[name][0])

    @property
    def reserved_bits(self) -> int:
        return self.raw & self.reserved_mask

    @property
    def codes(self) -> tuple[str, ...]:
        return self._codes(self.raw)

    @property
    def descriptions(self) -> tuple[str, ...]:
        texts = tuple(text for mask, text in self.bits.values() if self.raw & mask)
        return texts + (
            (f"Undefined fault bits: 0x{self.reserved_bits:02X}",)
            if self.reserved_bits
            else ()
        )


class JointFaultStatus(_FaultStatus):
    __slots__ = ()
    label = "joint"
    reserved_mask, bits, _codes = _native.hand_faults["joint"]


class _ServoFaultStatus(_FaultStatus):
    __slots__ = ()
    label = "L20Lite"
    reserved_mask, bits, _codes = _native.hand_faults["servo"]


class L20LiteFaultStatus(_ServoFaultStatus):
    __slots__ = ()
    label = "L20Lite"


class O6FaultStatus(_ServoFaultStatus):
    __slots__ = ()
    label = "O6"


class L30FaultStatus(_ServoFaultStatus):
    __slots__ = ()
    label = "L30"


class L6FaultStatus(_FaultStatus):
    __slots__ = ()
    label = "L6"
    reserved_mask, bits, _codes = _native.hand_faults["L6"]


class L20FaultStatus(_FaultStatus):
    __slots__ = ()
    label = "L20"
    reserved_mask, bits, _codes = _native.hand_faults["L20"]


class L20ModbusFaultStatus(L20FaultStatus):
    __slots__ = ()
    label = "L20 Modbus"
    reserved_mask, bits, _codes = _native.hand_faults["L20 Modbus"]

    @property
    def software_over_current(self) -> bool:
        return self.soft_rotor_lock


@dataclass(frozen=True, slots=True)
class FaultSample(_RawVectorSample):
    statuses: tuple[_FaultStatus, ...] = ()


@dataclass(frozen=True, slots=True)
class TactileFieldDescriptor:
    """One declared field in an assembled tactile byte stream."""

    semantic: str
    data_type: str
    element_count: int
    byte_offset: int
    byte_length: int

    def __post_init__(self) -> None:
        for name in ("semantic", "data_type"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValidationError(f"tactile field {name} must be a non-empty str")
        if type(self.element_count) is not int or self.element_count <= 0:
            raise ValidationError("tactile field element_count must be a positive int")
        if type(self.byte_offset) is not int or self.byte_offset < 0:
            raise ValidationError("tactile field byte_offset must be non-negative")
        if type(self.byte_length) is not int or self.byte_length <= 0:
            raise ValidationError("tactile field byte_length must be positive")


@dataclass(frozen=True, slots=True)
class TactileFieldSample:
    """Decoded values referencing the existing immutable static descriptor."""

    descriptor: TactileFieldDescriptor
    values: tuple[TactileValue, ...]

    @property
    def semantic(self) -> str:
        return self.descriptor.semantic

    @property
    def data_type(self) -> str:
        return self.descriptor.data_type

    @property
    def element_count(self) -> int:
        return self.descriptor.element_count

    @property
    def byte_offset(self) -> int:
        return self.descriptor.byte_offset

    @property
    def byte_length(self) -> int:
        return self.descriptor.byte_length

    def __post_init__(self) -> None:
        if not isinstance(self.descriptor, TactileFieldDescriptor):
            raise ValidationError("descriptor must be TactileFieldDescriptor")
        if not isinstance(self.values, tuple) or len(self.values) != self.element_count:
            raise ValidationError("tactile field values must match element_count")
        if self.semantic == "xyz":
            if any(
                not isinstance(value, tuple)
                or len(value) != 3
                or any(not _is_finite_number(component) for component in value)
                for value in self.values
            ):
                raise ValidationError(
                    "xyz tactile values must contain finite xyz triples"
                )
        elif any(not _is_finite_number(value) for value in self.values):
            raise ValidationError("tactile field values must contain finite numbers")


@dataclass(frozen=True, slots=True)
class TactileSensorMetadata:
    """Static metadata for one selected fingertip sensor."""

    selected_sensor: int
    sensor_name: str
    sensor_type: str
    data_unit: str | None
    data_range: int
    maximum_rows: int
    maximum_columns: int
    requested_rows: int
    requested_columns: int
    valid_data_position_mode: bool
    rectangle_fill: bool
    descriptor_text: str | None
    field_descriptors: tuple[TactileFieldDescriptor, ...]
    total_data_length: int

    def __post_init__(self) -> None:
        if type(self.selected_sensor) is not int or not 1 <= self.selected_sensor <= 5:
            raise ValidationError("selected_sensor must be in 1..5")
        for name in ("sensor_name", "sensor_type"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValidationError(f"{name} must be a non-empty str")
        if self.data_unit is not None and (
            not isinstance(self.data_unit, str) or not self.data_unit
        ):
            raise ValidationError("data_unit must be a non-empty str or None")
        for name in (
            "data_range",
            "maximum_rows",
            "maximum_columns",
            "requested_rows",
            "requested_columns",
        ):
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value <= 0xFF:
                raise ValidationError(f"{name} must be an unsigned byte")
        for name in ("valid_data_position_mode", "rectangle_fill"):
            if not isinstance(getattr(self, name), bool):
                raise ValidationError(f"{name} must be bool")
        if self.descriptor_text is not None and (
            not isinstance(self.descriptor_text, str) or not self.descriptor_text
        ):
            raise ValidationError("descriptor_text must be a non-empty str or None")
        if not isinstance(self.field_descriptors, tuple) or any(
            not isinstance(value, TactileFieldDescriptor)
            for value in self.field_descriptors
        ):
            raise ValidationError(
                "field_descriptors must contain TactileFieldDescriptor values"
            )
        if type(self.total_data_length) is not int or not (
            0 <= self.total_data_length <= 0xFFFF
        ):
            raise ValidationError("total_data_length must be an unsigned 16-bit int")
        if bool(self.descriptor_text) != bool(self.field_descriptors):
            raise ValidationError(
                "descriptor_text and field_descriptors must both be present or absent"
            )
        described_length = sum(value.byte_length for value in self.field_descriptors)
        if self.field_descriptors and described_length != self.total_data_length:
            raise ValidationError(
                "tactile descriptor byte length must match total_data_length"
            )

    @property
    def descriptor_length(self) -> int:
        """Return the descriptor's exact ASCII byte length."""

        return (
            0
            if self.descriptor_text is None
            else len(self.descriptor_text.encode("ascii"))
        )

    @property
    def available(self) -> bool:
        """Return whether metadata describes a readable sensor data stream."""

        return (
            self.sensor_type != "NO_SENSOR"
            and self.total_data_length > 0
            and bool(self.field_descriptors)
        )


@dataclass(frozen=True, slots=True)
class TactileSensorSample:
    """One sensor's decoded fields and the static metadata that describes them."""

    metadata: TactileSensorMetadata
    fields: tuple[TactileFieldSample, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, TactileSensorMetadata):
            raise ValidationError("metadata must be TactileSensorMetadata")
        if not isinstance(self.fields, tuple) or any(
            not isinstance(value, TactileFieldSample) for value in self.fields
        ):
            raise ValidationError("fields must contain TactileFieldSample values")
        if self.metadata.available:
            descriptors = tuple(
                (
                    field.semantic,
                    field.data_type,
                    field.element_count,
                    field.byte_offset,
                    field.byte_length,
                )
                for field in self.fields
            )
            expected = tuple(
                (
                    field.semantic,
                    field.data_type,
                    field.element_count,
                    field.byte_offset,
                    field.byte_length,
                )
                for field in self.metadata.field_descriptors
            )
            if descriptors != expected:
                raise ValidationError("decoded tactile fields must match metadata")
        elif self.fields:
            raise ValidationError("an unavailable tactile sensor cannot contain data")


@dataclass(frozen=True, slots=True)
class TactileMatrix:
    """One named row-major tactile matrix containing exact device values."""

    name: str
    rows: int
    columns: int
    raw: tuple[tuple[RawNumber, ...], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValidationError("tactile name must be a non-empty str")
        if type(self.rows) is not int or self.rows <= 0:
            raise ValidationError("tactile rows must be a positive int")
        if type(self.columns) is not int or self.columns <= 0:
            raise ValidationError("tactile columns must be a positive int")
        if not isinstance(self.raw, tuple) or len(self.raw) != self.rows:
            raise ValidationError("tactile raw rows do not match the shape")
        if any(
            not isinstance(row, tuple)
            or len(row) != self.columns
            or any(not _is_finite_number(value) for value in row)
            for row in self.raw
        ):
            raise ValidationError("tactile raw values do not match the shape")


@dataclass(frozen=True, slots=True)
class ForceFieldSample:
    """One tactile quantity in finger order, retaining raw values and validity.

    Every finger has a tuple, including scalar fields (length one). ``None``
    means this sensor did not supply the field; it is never a synthetic zero.
    For ``xyz``, each finger contains one (x, y, z) tuple per point and validity
    is per point. Other fields retain scalar elements. ``t`` uses degrees C;
    force fields retain the device-reported force unit without conversion.
    Layout evidence is independent of values. ``meta`` belongs to this physical query only.
    """

    name: str
    sensor_names: tuple[str, ...]
    raw: tuple[tuple[TactileValue, ...] | None, ...]
    units: tuple[str | None, ...]
    encodings: tuple[str | None, ...]
    valid_values: tuple[tuple[bool, ...] | None, ...] | None
    meta: SampleMeta
    query_channel: str = "force"
    scale_note: str | None = None


@dataclass(frozen=True, slots=True)
class ForceSample:
    """Raw tactile results with independently timestamped public quantities.

    ``meta`` describes the last query, not simultaneous acquisition of every
    field. Snapshot fields may have different ages; getters contain only their
    requested queries and any fields supplied by the same native response.
    """

    meta: SampleMeta
    fields: tuple[ForceFieldSample, ...] = ()
    sensor_metadata: tuple[TactileSensorMetadata, ...] = ()
    matrix_shapes: tuple[tuple[int, int], ...] = ()
    unsupported_fields: tuple[str, ...] = ()
    query_channel: str = "force"

    def field(self, name: str) -> ForceFieldSample | None:
        """Look up a lowercase quantity without device I/O."""
        validate_force_field(name)
        return next((field for field in self.fields if field.name == name), None)

    def status(self, name: str) -> str:
        """Distinguish available, invalidated, unsupported and unread fields.

        Failed reads raise; the snapshot retains its preceding complete sample.
        A valid numeric zero is ``available``; inspect ``valid_values`` for
        per-element sentinels such as an undefined direction.
        """
        value = self.field(name)
        if value is not None:
            return "available" if value.meta.valid else "invalidated"
        if name in self.unsupported_fields:
            return "unsupported"
        return "not_read"

    @property
    def fn(self) -> ForceFieldSample | None:
        return self.field("fn")

    @property
    def fns(self) -> ForceFieldSample | None:
        return self.field("fns")

    @property
    def ft(self) -> ForceFieldSample | None:
        return self.field("ft")

    @property
    def fts(self) -> ForceFieldSample | None:
        return self.field("fts")

    @property
    def fd(self) -> ForceFieldSample | None:
        return self.field("fd")

    @property
    def fds(self) -> ForceFieldSample | None:
        return self.field("fds")

    @property
    def px(self) -> ForceFieldSample | None:
        return self.field("px")

    @property
    def xyz(self) -> ForceFieldSample | None:
        return self.field("xyz")

    @property
    def x(self) -> ForceFieldSample | None:
        return self.field("x")

    @property
    def y(self) -> ForceFieldSample | None:
        return self.field("y")

    @property
    def z(self) -> ForceFieldSample | None:
        return self.field("z")

    @property
    def xs(self) -> ForceFieldSample | None:
        return self.field("xs")

    @property
    def ys(self) -> ForceFieldSample | None:
        return self.field("ys")

    @property
    def zs(self) -> ForceFieldSample | None:
        return self.field("zs")

    @property
    def t(self) -> ForceFieldSample | None:
        return self.field("t")


@dataclass(frozen=True, slots=True)
class NormalForceResultantSample:
    sample_name: ClassVar[str] = "NormalForceResultantSample"
    """One raw FnS value and declared unit for every fingertip."""

    sensor_names: tuple[str, ...]
    raw: tuple[RawNumber, ...]
    units: tuple[str | None, ...]
    meta: SampleMeta

    @classmethod
    def from_force_sample(cls, sample: ForceSample) -> NormalForceResultantSample:
        """Extract one scalar ``FnS`` value per fingertip without conversion."""

        if not isinstance(sample, ForceSample):
            raise ValidationError("sample must be ForceSample")
        expected_names = ("thumb", "index", "middle", "ring", "pinky")
        field = sample.fns
        if field is not None:
            if not field.meta.valid or field.sensor_names != expected_names:
                raise UnsupportedOperationError(
                    "force sample has no complete fingertip FnS field"
                )
            if len(field.raw) != len(expected_names):
                raise UnsupportedOperationError(
                    "force sample does not contain all five fingertip FnS values"
                )
            raw_values: list[RawNumber] = []
            for name, values in zip(expected_names, field.raw, strict=True):
                if values is None or len(values) != 1:
                    raise UnsupportedOperationError(
                        f"{name} sensor does not expose one scalar FnS field"
                    )
                if isinstance(values[0], tuple):
                    raise ValidationError("FnS must contain scalar protocol values")
                raw_values.append(values[0])
            return cls(expected_names, tuple(raw_values), field.units, field.meta)
        raise UnsupportedOperationError("force sample has no fingertip FnS field")
