import ctypes
import sys
import threading
from types import SimpleNamespace

import pytest

from linkerbot_hand.runtime import _clock, _cpp_projection
from linkerbot_hand.runtime._clock import SystemClock, low_latency_waits
from linkerbot_hand.runtime.transactions import TransactionCoordinator
from linkerbot_transport import _native_tx


def test_native_projection_retains_integer_wire_time_across_clock_changes(monkeypatch):
    monkeypatch.setattr(_native_tx, "_OFFSET", 40.0)
    now = 0
    seen = []

    class Clock(SystemClock):
        def project_time_ns(self, stamp):
            seen.append(stamp)
            return now

    clock = _cpp_projection.ClockProjection(clock=Clock())
    first = (1, 10_500_000_007, 1, "device_response", True)
    assert clock.meta(first).collected_at_ns == 0
    now = 17_000_000_123
    assert clock.meta(first).collected_at_ns == 0
    assert clock.meta((2, first[1] + 1, *first[2:])).collected_at_ns == now
    assert seen == [50_500_000_007, 50_500_000_008]


def test_native_hand_keeps_polling_on_a_paused_collection_clock(native_hand_link):
    from contextlib import closing

    from linkerbot_hand import DeviceConfig, HandDevice, PollingPlan

    from .hop_six_fake import HOPSixScript

    class Clock(SystemClock):
        frozen_ns = 0

        def project_time_ns(self, stamp):
            return self.frozen_ns

    clock = Clock()
    script = HOPSixScript()
    hand = HandDevice(
        model="L6",
        side="right",
        protocol="hop",
        transport=native_hand_link(script),
        config=DeviceConfig(hop_request_id=script.request_id),
        clock=clock,
    )
    with closing(hand.open()):
        first = hand.get_angles(timeout=1)
        assert first.meta.collected_at.sec == first.meta.collected_at.nanosec == 0
        hand.start_polling(PollingPlan(angles_hz=50.0))
        before = hand.get_snapshot()
        assert hand.wait_for_snapshot(before, timeout=1) is not None
        clock.frozen_ns = 1_234_567_891
        second = hand.get_angles(timeout=1)
        assert second.meta.sequence > first.meta.sequence
        assert second.meta.collected_at.sec == 1
        assert second.meta.collected_at.nanosec == 234_567_891
        assert first.meta.collected_at.nanosec == 0


def test_native_poll_before_explicit_read_cannot_satisfy_it_on_the_same_clock_tick(
    monkeypatch,
):
    # The OS tick is still 50 s, but the native reply preceded the caller by 1 ms.
    monkeypatch.setattr(_clock, "time", SimpleNamespace(monotonic=lambda: 50.0))
    monkeypatch.setattr(_native_tx, "_COARSE_CLOCK", True)
    monkeypatch.setattr(_native_tx, "_OFFSET", 40.0)
    monkeypatch.setattr(_native_tx, "_native", SimpleNamespace(now=lambda: 10.002))
    coordinator = TransactionCoordinator(
        waiter_capacity=1, clock=SystemClock(), wake=lambda: None
    )
    coordinator.activate()
    coordinator.request_poll("angles")
    assert coordinator.take_next() is not None
    waiter = coordinator.request("angles", start_sequence=0, deadline_s=51.0)
    coordinator.complete(
        "angles", "old", sequence=1, collected_at_s=_native_tx.python_time(10.001)
    )
    assert coordinator.waiter_count == 1
    assert coordinator.take_next() is not None
    coordinator.complete(
        "angles", "fresh", sequence=2, collected_at_s=_native_tx.python_time(10.003)
    )
    assert coordinator.waiter_count == 0
    assert waiter.wait() == "fresh"


def test_native_command_times_and_collection_times_use_their_own_epochs(monkeypatch):
    monkeypatch.setattr(_native_tx, "_OFFSET", 40.0)
    monkeypatch.setattr(_cpp_projection, "_native", SimpleNamespace(now=lambda: 10.0))
    monkeypatch.setattr(_cpp_projection, "time_ns", lambda: 100_000_000_000)
    command = _cpp_projection.NativeCommandHandle(
        SimpleNamespace(
            id=1,
            family=0,
            ack=False,
            history=[("accepted", 10.0, 0), ("dispatched", 10.5, 1)],
        )
    )
    assert command.accepted_at == 50.0
    assert [step.timestamp for step in command.history] == [50.0, 50.5]
    clock = _cpp_projection.ClockProjection()
    assert clock.clock_time(10.5) == 100.5
    sample = clock.meta((1, 10_500_000_007, 1, "device_response", True))
    assert sample.collected_at_ns == 100_500_000_007


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-thread timer slack")
@pytest.mark.parametrize(
    "clock",
    [
        SystemClock(),
        type("CollectionClock", (SystemClock,), {"time_ns": lambda self: 0})(),
    ],
)
def test_actor_timer_slack_is_scoped_and_restored_even_after_error(clock):
    result = []

    def run():
        prctl = ctypes.CDLL(None).prctl
        original = prctl(30, 0, 0, 0, 0)
        with pytest.raises(RuntimeError), low_latency_waits(clock):
            result.append((prctl(30, 0, 0, 0, 0), original))
            raise RuntimeError("leave actor")
        result.append(prctl(30, 0, 0, 0, 0))

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(2.0)
    assert not thread.is_alive()
    assert result and result[0][0] == 1
    assert result[1] == result[0][1]
