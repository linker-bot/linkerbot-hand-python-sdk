"""Poll recovery and stop barriers on a shared native hand route."""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from itertools import pairwise
from threading import Event

import pytest

from linkerbot_hand import (
    AngleFeedbackPolicy,
    CommandStage,
    DeviceConfig,
    HandDevice,
    HandSide,
    PollingPlan,
    TimeoutError,
)
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import TelemetrySemantic
from linkerbot_hand.runtime._native_cycle import NativeCycles
from linkerbot_hand.runtime._transaction_runner import TransactionRunner
from linkerbot_hand.runtime.poll_scheduler import PollScheduler
from linkerbot_transport.can import CANTransport

from .classic_can_fake import ScriptedClassicCANTransport, make_script, wait_until
from .test_native_can import _virtual_peer
from .test_poll_scheduler import data_ages_for_l6

_QUERY = PollingPlan(angles_hz=5, angle_feedback=AngleFeedbackPolicy.QUERY_ONLY)
_PASSIVE = AngleFeedbackPolicy.COMMAND_FEEDBACK_ONLY


@contextmanager
def _left_hand(monkeypatch, **options):
    monkeypatch.setenv("LINKERBOT_TRANSPORT_BACKEND", "native")
    channel = f"native-poll-{uuid.uuid4().hex}"
    script = make_script("L6", HandSide.LEFT)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6",
                side="left",
                transport=CANTransport(channel, "virtual"),
                config=DeviceConfig(**options),
            ).open()
        ) as hand,
    ):
        yield hand, script


def _angles(hand):
    return next(c for c in hand.get_health().channels if c.channel == "angles")


def test_delayed_torque_and_native_angles_share_command_rate(monkeypatch):
    with _left_hand(monkeypatch, command_rate_hz=5) as (hand, script):
        hand.start_polling(PollingPlan(angles_hz=40))
        wait_until(lambda: _angles(hand).completed_reads > 0)
        first = hand.set_angles(script.readings[1])
        assert first.wait(1) is CommandStage.DISPATCHED
        commands = [
            first,
            hand.set_torques((1,) * 6),
            hand.set_torques((2,) * 6),
            hand.set_angles(script.readings[1]),
        ]
        before = _angles(hand).completed_reads
        assert commands[-1].wait(2) is CommandStage.DISPATCHED
        times = [
            next(t.timestamp for t in c.history if t.stage is CommandStage.DISPATCHED)
            for c in commands
        ]
        # Admission is paced at 200 ms. Only torque writes have an additional
        # 20 ms pre-dispatch guard, so use a margin around the wire intervals.
        assert all(b - a >= 0.15 for a, b in pairwise(times))
        assert _angles(hand).completed_reads >= before + 4


@pytest.mark.parametrize("drop", [False, True], ids=["old-sample", "old-timeout"])
@pytest.mark.usefixtures("compatibility_cycle")
def test_queued_poll_cannot_resolve_a_later_explicit_read(monkeypatch, drop):
    ready, release = Event(), Event()
    take = NativeCycles.take

    def delay_publication(cycle):
        event = take(cycle)
        if event and event.key == "angles" and not ready.is_set():
            ready.set()
            assert release.wait(2)
        return event

    monkeypatch.setattr(NativeCycles, "take", delay_publication)
    with (
        _left_hand(monkeypatch, transaction_timeout_s=0.05) as (hand, script),
        ThreadPoolExecutor(1) as pool,
    ):
        if drop:
            script.unsupported_queries.add(1)
        hand.start_polling(_QUERY)
        try:
            assert ready.wait(1)
            script.unsupported_queries.clear()
            script.readings[1] = (17, 18, 19, 20, 21, 22)
            read = pool.submit(hand.get_angles, timeout=1)
            wait_until(lambda: hand._runtime._transactions.waiter_count == 1)
        finally:
            release.set()
        assert read.result(1).raw == script.readings[1]


@pytest.mark.parametrize("recovery", ["read", "command"])
def test_native_success_breaks_poll_timeout_streak(monkeypatch, recovery):
    with _left_hand(monkeypatch, transaction_timeout_s=0.03) as (hand, script):
        script.unsupported_queries.add(1)
        hand.start_polling(_QUERY)
        wait_until(lambda: _angles(hand).timeouts == 2)
        if recovery == "read":
            script.unsupported_queries.clear()
            hand.get_angles(timeout=1)
            script.unsupported_queries.add(1)
        else:
            hand.set_angles(script.readings[1])
            wait_until(lambda: _angles(hand).command_feedback_samples == 1)
            assert _angles(hand).feedback_samples == 0
        wait_until(lambda: _angles(hand).timeouts == 3)
        assert not _angles(hand).paused
        previous = _angles(hand).completed_reads
        script.unsupported_queries.clear()
        wait_until(lambda: _angles(hand).completed_reads > previous)


def test_stop_polling_times_out_and_close_can_interrupt_inflight_read(monkeypatch):
    with _left_hand(monkeypatch, transaction_timeout_s=1, shutdown_timeout_s=0.1) as (
        hand,
        script,
    ):
        before = script.read_counts[1]
        script.unsupported_queries.add(1)
        hand.start_polling(_QUERY)
        wait_until(lambda: script.read_counts[1] > before)
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="polling transaction"):
            hand.stop_polling()
        assert time.monotonic() - start < 0.6
        assert not hand.get_health().polling_active
        # The removed plan is still draining; a retry must not report idle.
        with pytest.raises(TimeoutError, match="polling transaction"):
            hand.stop_polling()
        hand.close()


def test_stop_polling_does_not_wait_for_a_command_reply(monkeypatch):
    with _left_hand(monkeypatch, transaction_timeout_s=1, shutdown_timeout_s=0.1) as (
        hand,
        script,
    ):
        hand.start_polling(_QUERY)
        wait_until(lambda: _angles(hand).completed_reads > 0)
        script.dropped_command_responses.add(1)
        command = hand.set_angles(script.readings[1])
        assert command.wait(1) is CommandStage.DISPATCHED
        start = time.monotonic()
        hand.stop_polling()
        assert time.monotonic() - start < 0.6


@pytest.mark.parametrize("native_query", (True, False))
@pytest.mark.usefixtures("compatibility_cycle")
def test_stop_polling_preserves_explicit_read_guard(monkeypatch, native_query):
    if not native_query:
        monkeypatch.setattr(NativeCycles, "query", lambda *args: False)
    with _left_hand(monkeypatch, transaction_timeout_s=0.03) as (hand, script):
        hand.start_polling(
            PollingPlan(angles_hz=1, angle_feedback=_QUERY.angle_feedback)
        )
        wait_until(lambda: _angles(hand).completed_reads > 0)
        # Extend the real 5 ms guard to avoid relying on sub-ms test scheduling.
        guards = []
        original = TransactionRunner.resume_deadline

        def extend_guard(runner):
            deadline = original(runner)
            if deadline:
                deadline += 0.15
                guards.append(deadline)
            return deadline

        if native_query:
            original_take = NativeCycles.take

            def record_guard(cycle):
                event = original_take(cycle)
                if event and event.key == "angles" and event.token:
                    assert event.status == "timeout"
                    guards.append(event.completed_at + 0.0048)
                return event

            monkeypatch.setattr(NativeCycles, "take", record_guard)
        else:
            monkeypatch.setattr(TransactionRunner, "resume_deadline", extend_guard)
        script.unsupported_queries.add(1)
        with pytest.raises(TimeoutError):
            hand.get_angles(timeout=1)
        wait_until(lambda: bool(guards))
        hand.stop_polling()
        command = hand.set_angles(script.readings[1])
        assert command.wait(1) is CommandStage.DISPATCHED
        assert command.history[-1].timestamp >= guards[0]


def test_passive_angles_have_no_native_ticks_but_report_misses(monkeypatch):
    with _left_hand(monkeypatch) as (hand, script):
        before = script.read_counts[1]
        hand.start_polling(PollingPlan(angles_hz=200, angle_feedback=_PASSIVE))
        wait_until(lambda: _angles(hand).missed_deadlines >= 10)
        assert script.read_counts[1] == before
        hand.start_polling(_QUERY)
        wait_until(lambda: _angles(hand).completed_reads > 0)
        assert script.read_counts[1] > before


@pytest.mark.parametrize("start", [0.0, 1_000_000.0])
def test_passive_misses_are_projected_once_across_feedback_deadlines(start):
    scheduler = PollScheduler(get_declared_capabilities("l6", side="left"))
    scheduler.replace(PollingPlan(angles_hz=10, angle_feedback=_PASSIVE), now=start)
    assert TelemetrySemantic.ANGLES not in scheduler.cycle_periods()[0]

    def missed(now):
        channels = scheduler.metrics(now=start + now, data_ages=data_ages_for_l6())
        return next(c.missed_deadlines for c in channels if c.channel == "angles")

    assert missed(0.21) == missed(0.29) == 2
    assert scheduler.mark_angle_command_feedback(now=start + 0.3)
    assert missed(0.31) == 2
    assert missed(0.52) == 4
    assert scheduler.mark_angle_command_feedback(now=start + 0.54)
    assert missed(0.56) == 4
    assert scheduler.mark_angle_command_feedback(now=start + 0.60)
    assert missed(0.71) == 5
