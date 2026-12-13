import ctypes
import sys
import threading

import pytest

from linkerbot_hand.runtime._clock import SystemClock, low_latency_waits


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
