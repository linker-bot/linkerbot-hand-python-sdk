"""A30 physical V36 objects over scripted HOP CAN FD and classic CAN."""

from __future__ import annotations

from dataclasses import dataclass

import can

from linkerbot_hand.protocols.a30.codec import WIRE_SLOT_COUNT
from linkerbot_transport import CANRouteKey, SendReceipt
from linkerbot_transport.canfd import CANFDMessage
from linkerbot_transport.testing import FakeTransport

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport


@dataclass
class A30DeviceScript(O30DeviceScript):
    """Keep actual feedback independent from writes to all eleven targets."""

    device_uid: str = "DEVICE-UID-A30"
    product_model: str = "A30"
    identity_layout: str = "documented"
    mapping_enabled: bool = False

    def __post_init__(self) -> None:
        # Deliberately do not initialize O30's compact twenty-joint objects.
        for main_index in range(1, 13):
            actual = (
                bytes(WIRE_SLOT_COUNT)
                if main_index == 12
                else bytes(main_index * 10 + slot for slot in range(WIRE_SLOT_COUNT))
            )
            self.actual.setdefault(main_index, actual)
            self.targets.setdefault(
                main_index,
                bytes(value + 80 for value in actual),
            )

    def _identity_object(self, main_index: int) -> bytes | None:
        if main_index == 0:
            configuration = bytearray(0x26)
            configuration[0x25] = int(self.mapping_enabled)
            return bytes(configuration)
        return super()._identity_object(main_index)

    def _write(
        self,
        main_index: int,
        sub_index: int,
        length: int,
        payload: bytes,
        *,
        rts: bool = False,
    ) -> tuple[CANFDMessage, ...]:
        if main_index == 0x31:
            return self._write_sensor(sub_index, length, payload)
        if (
            main_index not in range(1, 12)
            or length < 1
            or len(payload) < length
            or sub_index + length > WIRE_SLOT_COUNT
        ):
            return (self._error(sub_index, 0x02),)
        target = bytearray(self.targets[main_index])
        target[sub_index : sub_index + length] = payload[:length]
        self.targets[main_index] = bytes(target)
        source = self.targets if rts else self.actual
        return (
            self._response(
                main_index,
                sub_index,
                source[main_index][sub_index : sub_index + length],
                rts=rts,
            ),
        )


class ScriptedA30Transport(ScriptedO30Transport):
    """Reuse the transport-neutral HOP FD exchange with A30 object semantics."""


class ClassicA30Transport(FakeTransport[can.Message]):
    """Preserve arbitrary A30 range writes and fragment replies to five bytes."""

    def __init__(self, script: A30DeviceScript) -> None:
        super().__init__(
            route_key_of=lambda message: CANRouteKey(
                message.arbitration_id, message.is_extended_id
            )
        )
        self.script = script
        self.requests: list[can.Message] = []

    def send(self, message: can.Message) -> SendReceipt:
        assert isinstance(message, can.Message)
        assert not message.is_fd and not message.bitrate_switch
        assert len(message.data) <= 8
        receipt = super().send(message)
        if receipt.exception() is not None:
            return receipt
        self.requests.append(message)
        replies = self.script.respond(
            CANFDMessage(
                arbitration_id=message.arbitration_id,
                data=bytes(message.data),
                is_extended_id=message.is_extended_id,
                frame_type=4,
            )
        )
        for reply in replies:
            control, start, size = reply.data[:3]
            payload = reply.data[3 : 3 + size]
            for offset in range(0, len(payload), 5):
                chunk = payload[offset : offset + 5]
                self.emit(
                    can.Message(
                        arbitration_id=reply.arbitration_id,
                        data=bytes((control, start + offset, len(chunk))) + chunk,
                        is_extended_id=False,
                    )
                )
        return receipt
