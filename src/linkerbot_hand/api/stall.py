"""Minimal stall-protection configuration samples."""

from dataclasses import dataclass

from .readings import _RawVectorSample


@dataclass(frozen=True, slots=True)
class StallDetectionTimeSample(_RawVectorSample):
    """Configured stall detection times."""


@dataclass(frozen=True, slots=True)
class StallThresholdSample(_RawVectorSample):
    """Configured stall thresholds."""


@dataclass(frozen=True, slots=True)
class StallHoldCurrentSample(_RawVectorSample):
    """Configured current held after stall detection."""


@dataclass(frozen=True, slots=True)
class StallHoldTorqueSample(_RawVectorSample):
    """L6 RS485 stall hold current counts, retaining the legacy sample name."""


@dataclass(frozen=True, slots=True)
class LimitCompensationSample(_RawVectorSample):
    """Configured angle-limit compensation."""


__all__ = [
    "LimitCompensationSample",
    "StallDetectionTimeSample",
    "StallHoldCurrentSample",
    "StallHoldTorqueSample",
    "StallThresholdSample",
]
