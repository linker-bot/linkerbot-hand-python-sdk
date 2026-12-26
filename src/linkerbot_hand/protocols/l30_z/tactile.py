"""L30 fingertip fragments are 61 + 11 useful bytes in protocol order."""

from __future__ import annotations

from collections.abc import Callable

from ...api._readings import TactileMatrix
from ...api.errors import ProtocolError
from ...capabilities.types import TelemetrySemantic
from .._native import fd
from ..base import ResponseProgress, SamplePayload
from ..common.tactile import unpack_12x6
from .framing import FINGERS


class TactileReader:
    """Publish one atomic five-finger sample only after every pair arrived."""

    def __init__(self, channels: tuple[str, ...]) -> None:
        self._channels = channels
        self._matrices: list[TactileMatrix] = []

    def consumer(self, index: int) -> Callable[[bytes, int], ResponseProgress]:
        native = fd.L30ZTactile()

        def consume(payload: bytes, control: int) -> ResponseProgress:
            if index != len(self._matrices):
                raise ProtocolError("out-of-order L30 fingertip response")
            try:
                data = native.offer(payload, control)
            except ValueError as exc:
                raise ProtocolError(str(exc).replace("L30-Z", "L30")) from exc
            if data is None:
                return ResponseProgress(matched=True)
            self._matrices.append(
                TactileMatrix(
                    name=self._channels[index],
                    rows=12,
                    columns=6,
                    raw=unpack_12x6(data, 1)[0],
                )
            )
            result = None
            if len(self._matrices) == len(FINGERS):
                result = SamplePayload(
                    semantic=TelemetrySemantic.FORCE,
                    tactile=tuple(self._matrices),
                )
            return ResponseProgress(matched=True, complete=True, result=result)

        return consume
