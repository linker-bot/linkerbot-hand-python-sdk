"""O30 actual-state and set-point V25 read transactions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ...api._readings import JointFaultStatus
from ...api.errors import UnsupportedOperationError
from ...capabilities.types import DeviceCapabilities, TelemetrySemantic
from ..base import ProtocolTransaction, SamplePayload
from ..hop.response import byte_vector
from .codec import (
    MI_FAULT,
    READS,
    WIRE_SLOT_COUNT,
    decode_fault_statuses,
    decode_v25,
)
from .framing import HOPAddressing


@dataclass(frozen=True, slots=True)
class _ReadObject:
    main_index: int
    rts: bool = False
    # Optional protocol-specific decoder that turns the raw vector into typed
    # per-joint status values published alongside it. Declared here rather than
    # branched on inside ``consume`` so the read table stays the single place
    # that describes each object.
    decode_statuses: (
        Callable[[tuple[int, ...]], tuple[JointFaultStatus, ...]] | None
    ) = None


_READ_OBJECTS = {
    TelemetrySemantic(name): _ReadObject(
        mi,
        rts,
        decode_fault_statuses if mi == MI_FAULT else None,
    )
    for name, (mi, rts) in READS.items()
}


def read_transaction(
    semantic: TelemetrySemantic,
    capabilities: DeviceCapabilities,
    addressing: HOPAddressing,
    *,
    ranges: list[bytes] | None = None,
) -> ProtocolTransaction | SamplePayload:
    """Build one compact 25-slot query returning twenty installed channels."""

    telemetry = capabilities.telemetry_channel(semantic)
    if telemetry is None or not telemetry.device_queried:
        raise UnsupportedOperationError(f"O30 has no active query for {semantic.value}")
    try:
        profile = _READ_OBJECTS[semantic]
    except KeyError as error:
        raise UnsupportedOperationError(
            f"O30 has no protocol read for {semantic.value}"
        ) from error
    return byte_vector(
        ("read", semantic),
        addressing,
        capabilities,
        profile.main_index,
        profile.rts,
        WIRE_SLOT_COUNT,
        decode_v25,
        decode_statuses=profile.decode_statuses,
        ranges=ranges,
    )


__all__ = ["read_transaction"]
