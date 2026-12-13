"""Software failures must not invent protocol or firmware diagnoses."""

from dataclasses import replace

import pytest

from linkerbot_hand.api.errors import ErrorCode, ErrorInfo, HandError
from linkerbot_hand.runtime._errors import as_hand_error

from .classic_can_fake import wait_until
from .factories import make_hand, opened_runtime


@pytest.mark.parametrize("error_type", [KeyError, RuntimeError])
@pytest.mark.parametrize("during_response", [False, True])
def test_software_failure_keeps_cause_and_releases_waiter(
    monkeypatch, error_type, during_response, caplog
):
    hand, _state, _transport = make_hand()
    hand.open()
    try:
        runtime = opened_runtime(hand)
        backend = runtime._actor._backend
        build = backend.read_transaction
        original = error_type("implementation failed")

        def explode(*args):
            raise original

        def broken_transaction(*args):
            return replace(build(*args), response_consumer=explode)

        monkeypatch.setattr(
            backend,
            "read_transaction",
            broken_transaction if during_response else explode,
        )
        with pytest.raises(HandError) as caught:
            hand.get_angles(timeout=1)
        error = caught.value
        assert error.code is ErrorCode.INTERNAL
        assert error.cause is original
        assert ErrorInfo.from_exception(error).error_type == error_type.__name__
        wait_until(lambda: hand.get_health().recent_error is not None)
        assert hand.get_health().recent_error.code is ErrorCode.INTERNAL
        assert hand.get_health().connected
        assert not hand._get_profile().firmware_unsupported_telemetry
        assert any(
            record.exc_info and record.exc_info[1] is original
            for record in caplog.records
        )
        monkeypatch.setattr(backend, "read_transaction", build)
        assert hand.get_angles(timeout=1) is not None
    finally:
        hand.close()


def test_direct_classification_and_known_protocol_errors_are_stable():
    from linkerbot_hand.api.errors import ProtocolError

    cause = KeyError("missing key")
    error = as_hand_error(cause, operation="read", model="L6", generation=7)
    assert error.code is ErrorCode.INTERNAL
    assert error.cause is cause
    assert error.operation == "read" and error.generation == 7
    known = ProtocolError("malformed payload")
    assert as_hand_error(known, operation="read", model="L6", generation=7) is known


@pytest.mark.parametrize(
    "cause,expected",
    [
        (KeyError("bug"), ErrorCode.INTERNAL),
        (TimeoutError("write expired"), ErrorCode.TIMEOUT),
        (OSError("bus failed"), ErrorCode.TRANSPORT),
    ],
)
def test_batch_wrapper_keeps_the_underlying_error_category(cause, expected):
    from linkerbot_hand.runtime._transport_arbiter import BatchDispatchError

    batch = BatchDispatchError("batch failed", sent_frames=0, cause=cause)
    error = as_hand_error(batch, operation="send", model="L6", generation=1)
    assert error.code is expected
    assert error.cause is batch and error.cause.cause is cause
