"""Adapt the Hand protocol endpoint to the shared CAN and CAN FD writer."""

from __future__ import annotations

import time
from collections.abc import Hashable

from linkerbot_transport import CANRouteKey, SendReceipt
from linkerbot_transport.can import CANTransport
from linkerbot_transport.native import NativeDevice

from ..api.errors import ValidationError
from ..discovery._classic_routes import classic_discovery_route_key
from ._clock import RuntimeClock, SystemClock


def device_descriptor(transport):
    """Drop only the built-in discovery broadcast route after probing."""
    if type(transport) is not CANTransport:
        return transport
    key = transport.pool_key
    if not transport._native_default_driver or key.routing_identity != id(
        classic_discovery_route_key
    ):
        return transport
    return CANTransport(
        key.interface_name,
        key.interface_type,
        bitrate=key.bitrate,
        receive_own_messages=key.receive_own_messages,
        bus_options=dict(key.bus_options),
    )


def _endpoint_details(endpoint: Hashable) -> tuple[str, tuple[int, ...]]:
    """Return the session identity and standard request IDs to reserve."""
    if isinstance(endpoint, CANRouteKey):
        identity = f"hand:can:{int(endpoint.is_extended_id)}:{endpoint.arbitration_id}"
        return identity, () if endpoint.is_extended_id else (endpoint.arbitration_id,)
    if (
        isinstance(endpoint, tuple)
        and len(endpoint) == 3
        and endpoint[0] == "l30"
        and all(type(value) is int for value in endpoint[1:])
    ):
        return "hand:" + ":".join(map(str, endpoint)), ()
    # Classic HOP uses the same physical request/response pair across models.
    if (
        isinstance(endpoint, tuple)
        and len(endpoint) == 3
        and endpoint[0] == "o30"
        and all(type(value) is int for value in endpoint[1:])
    ):
        _, request_id, response_id = endpoint
        return f"hand:o30:{request_id}:{response_id}", (request_id,)
    raise ValidationError("unsupported native CAN endpoint_id")


class NativeBinding(NativeDevice):
    """Use one native endpoint throughout a Hand runtime's lifecycle."""

    def __init__(
        self,
        transport,
        *,
        endpoint_id: Hashable,
        fifo_capacity: int,
        join_timeout_s: float,
        clock: RuntimeClock,
        classic_mini=False,
    ) -> None:
        if clock.monotonic not in (SystemClock.monotonic, time.monotonic):
            raise ValidationError(
                "native CAN deadlines require the system monotonic clock"
            )
        identity, standard_tx_ids = _endpoint_details(endpoint_id)
        self._classic_mini = classic_mini
        self._hand_endpoint = endpoint_id
        super().__init__(
            transport,
            identity=identity,
            standard_tx_ids=standard_tx_ids,
            arm=False,
            send_period_s=0.0,
            fifo_capacity=fifo_capacity,
            join_timeout_s=join_timeout_s,
        )

    def subscribe_routes(self, *args, **kwargs):
        inbox = super().subscribe_routes(*args, **kwargs)
        if self._classic_mini:
            from ..discovery._minican import _ClassicInbox

            return _ClassicInbox(inbox)
        return inbox

    def hand_cycle(self, command_period_s, route):
        return super().hand_cycle(
            command_period_s, route._inbox if self._classic_mini else route
        )

    def _cycle_encode(self, msg):
        return super()._cycle_encode(self._messages((msg,))[0])

    def _cycle_decode(self, msg):
        if not self._classic_mini:
            return msg
        import can

        if msg.frame_type != 0 or len(msg.data) > 8:
            raise ValidationError("expected classic CAN data frame")
        return can.Message(
            arbitration_id=msg.arbitration_id,
            is_extended_id=msg.is_extended_id,
            data=msg.data,
            check=True,
        )

    def _messages(self, messages):
        if self._classic_mini:
            from ..discovery._minican import ClassicMiniCAN

            return tuple(map(ClassicMiniCAN.to_frame, messages))
        return messages

    def _validate_batch(self, messages, endpoint_id):
        if not isinstance(messages, tuple) or not messages:
            raise ValidationError("messages must be a non-empty tuple")
        if endpoint_id != self._hand_endpoint:
            raise ValidationError("submitted endpoint_id does not match binding")

    def submit(self, messages, *, endpoint_id, **options) -> SendReceipt:
        self._validate_batch(messages, endpoint_id)
        return super().submit(
            self._messages(messages), endpoint_id=endpoint_id, **options
        )

    def replace_latest_if_pending(
        self, messages, *, endpoint_id, **options
    ) -> SendReceipt | None:
        self._validate_batch(messages, endpoint_id)
        return super().replace_latest_if_pending(
            self._messages(messages), endpoint_id=endpoint_id, **options
        )
