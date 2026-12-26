"""One model's failed request must not conceal later CAN FD endpoints."""

import errno

import pytest

from linkerbot_hand import TransportKind, discover_hands
from linkerbot_transport import SendReceipt, TransportState
from tests.hand.api_v1.runtime.l30_canfd_fake import (
    L30DeviceScript,
    ScriptedL30Transport,
)
from tests.hand.api_v1.runtime.o30_canfd_fake import (
    O30DeviceScript,
    ScriptedO30Transport,
)

from .test_discovery import _FAST, _empty_transport, _fd_channel, _Source


class FailingProbeTransport(ScriptedL30Transport):
    def __init__(
        self,
        *,
        close_on_failure=False,
        error=None,
        failed_receipt=False,
    ):
        super().__init__(L30DeviceScript())
        self.close_on_failure = close_on_failure
        self.error = error or ValueError("model-specific request rejected")
        self.failed_receipt = failed_receipt
        self.attempts = []

    def send(self, message):
        self.attempts.append(message)
        if not message.is_extended_id:
            if self.close_on_failure:
                self.close()
            if self.failed_receipt:
                return SendReceipt.failed(self.error)
            raise self.error
        return super().send(message)


def run(transport):
    source = _Source(
        _fd_channel(data_bitrate=5_000_000),
        {
            TransportKind.CAN: _empty_transport,
            TransportKind.CAN_FD: lambda: transport,
        },
    )
    return discover_hands(_FAST, source=source)


def test_verified_o30_skips_extended_probes():
    transport = ScriptedO30Transport(O30DeviceScript())
    report = run(transport)
    assert report.require_one().model == "O30"
    assert not report.failures
    assert not any(message.is_extended_id for message in transport.sent)
    assert transport.get_health().state is TransportState.CLOSED


@pytest.mark.parametrize("failed_receipt", [False, True])
def test_o30_send_failure_keeps_l30_probe(failed_receipt):
    transport = FailingProbeTransport(failed_receipt=failed_receipt)
    report = run(transport)
    assert report.require_one().model == "L30"
    assert [failure.operation for failure in report.failures] == ["probe_o30_identity"]
    assert report.failures[0].error_type == "ValueError"
    assert transport.get_health().state is TransportState.CLOSED


@pytest.mark.parametrize("close_on_failure", [False, True])
@pytest.mark.parametrize("failed_receipt", [False, True])
def test_dead_link_does_not_send_later_model_probes(close_on_failure, failed_receipt):
    transport = FailingProbeTransport(
        close_on_failure=close_on_failure,
        error=OSError(errno.ENETDOWN, "CAN link down"),
        failed_receipt=failed_receipt,
    )
    report = run(transport)
    assert not report.candidates
    assert len(transport.attempts) == 1
    assert len(report.failures) == 1
    assert transport.get_health().state is TransportState.CLOSED


def test_closed_link_after_non_transport_exception_is_still_stopped():
    transport = FailingProbeTransport(close_on_failure=True)
    report = run(transport)
    assert not report.candidates
    assert len(transport.attempts) == 1
    assert len(report.failures) == 1


def test_fatal_error_during_full_o30_identity_stops_other_addresses():
    class LostO30Transport(ScriptedO30Transport):
        def send(self, message):
            if not message.is_extended_id and message.data[:2] == b"\x41\x10":
                return SendReceipt.failed(OSError(errno.ENODEV, "adapter unplugged"))
            return super().send(message)

    transport = LostO30Transport(O30DeviceScript())
    report = run(transport)
    assert not report.verified_candidates
    assert [f.operation for f in report.failures] == ["probe_o30_identity"]
    assert not any(message.arbitration_id == 2 for message in transport.sent)
    assert transport.get_health().state is TransportState.CLOSED
