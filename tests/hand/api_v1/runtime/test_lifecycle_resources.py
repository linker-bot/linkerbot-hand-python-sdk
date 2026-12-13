"""Regression coverage for shutdown ordering and retained failure state."""

from __future__ import annotations

import gc
import threading
import weakref

import pytest

from linkerbot_hand import (
    AckSupport,
    CommandSemantic,
    DeviceConfig,
    DeviceNotReadyError,
    HandError,
    LifecycleError,
    PollingPlan,
    TimeoutError,
)
from linkerbot_hand.runtime._clock import SystemClock
from linkerbot_hand.runtime._errors import ResponseTimeoutError, fresh_error
from linkerbot_hand.runtime._transport_arbiter import ARBITERS, TRANSPORT_POOL
from linkerbot_hand.runtime.command_scheduler import CommandIngress
from linkerbot_hand.runtime.transactions import TransactionCoordinator

from .factories import make_hand, opened_runtime


@pytest.mark.parametrize("with_polling", [False, True])
def test_close_wins_over_recovery_after_final_interrupt_check(
    monkeypatch, with_polling
):
    hand, _state, _transport = make_hand()
    hand.open()
    runtime = opened_runtime(hand)
    if with_polling:
        hand.start_polling(PollingPlan(angles_hz=100))
    reached_commit = threading.Event()
    release_commit = threading.Event()
    reconfigure = runtime._polling.reconfigure
    errors: dict[str, BaseException] = {}

    def pause(capabilities):
        reached_commit.set()
        assert release_commit.wait(2)
        reconfigure(capabilities)

    def run(name, action):
        try:
            action()
        except Exception as error:  # noqa: BLE001 - collect test worker failures
            errors[name] = error

    monkeypatch.setattr(runtime._polling, "reconfigure", pause)
    recovery = threading.Thread(target=run, args=("recover", lambda: hand.recover(2)))
    closing = threading.Thread(target=run, args=("close", hand.close))
    try:
        recovery.start()
        assert reached_commit.wait(1)
        closing.start()
        assert runtime._actor._stop.wait(1)
        release_commit.set()
        recovery.join(2)
        closing.join(2)
        assert not recovery.is_alive() and not closing.is_alive()
        assert "close" not in errors
        assert isinstance(errors.get("recover"), HandError)
        assert not runtime._actor.alive
        assert not runtime._opened and not runtime._state.ready()
        assert runtime._polling.plan is None
        assert runtime._binding._lease is None
        assert runtime._binding._key not in TRANSPORT_POOL.active_keys()
        assert runtime._binding._key not in ARBITERS._entries
        assert hand.get_health().lifecycle_state.value == "closed"
        assert not hand.get_health().connected
        with pytest.raises(HandError):
            hand.get_angles(0.1)
        with pytest.raises(HandError):
            hand.set_angles((0,) * 6)
    finally:
        release_commit.set()
        recovery.join(2)
        if closing.ident is not None:
            closing.join(2)
        hand.close()


def test_close_releases_transport_when_snapshot_invalidation_fails(monkeypatch):
    hand, _state, _transport = make_hand()
    hand.open()
    runtime = opened_runtime(hand)
    invalidate = runtime._snapshot_store.invalidate

    def fail(**_kwargs):
        raise RuntimeError("snapshot invalidation failed")

    monkeypatch.setattr(runtime._snapshot_store, "invalidate", fail)
    try:
        with pytest.raises(LifecycleError, match="did not close cleanly"):
            hand.close()
        assert runtime._binding._lease is None
        assert not runtime._actor.alive
        assert not runtime._state.ready()
        assert runtime._binding._key not in TRANSPORT_POOL.active_keys()
    finally:
        monkeypatch.setattr(runtime._snapshot_store, "invalidate", invalidate)
        hand.close()
    assert hand.get_health().lifecycle_state.value == "closed"


@pytest.mark.parametrize("with_polling", [False, True])
def test_close_waits_for_committing_recovery_without_deadlocking(
    monkeypatch, with_polling
):
    hand, _state, _transport = make_hand()
    hand.open()
    runtime = opened_runtime(hand)
    if with_polling:
        hand.start_polling(PollingPlan(angles_hz=100))
    committing, release, closing_started = (threading.Event() for _ in range(3))
    activate = runtime._commands.activate
    begin_close = runtime._state.begin_close
    errors = {}

    def pause(**kwargs):
        committing.set()
        assert release.wait(2)
        activate(**kwargs)

    def close_admission():
        closing_started.set()
        begin_close()

    def run(name, action):
        try:
            action()
        except Exception as error:  # noqa: BLE001 - collect test worker failures
            errors[name] = error

    monkeypatch.setattr(runtime._commands, "activate", pause)
    monkeypatch.setattr(runtime._state, "begin_close", close_admission)
    recovery = threading.Thread(target=run, args=("recover", lambda: hand.recover(2)))
    closing = threading.Thread(target=run, args=("close", hand.close))
    try:
        recovery.start()
        assert committing.wait(1)
        closing.start()
        assert closing_started.wait(1)
        assert not runtime._actor._stop.is_set()
        release.set()
        recovery.join(2)
        closing.join(2)
        assert not recovery.is_alive() and not closing.is_alive()
        assert "close" not in errors
        assert runtime._state.generation() == 2
        assert not runtime._state.ready() and not runtime._opened
        assert not runtime._actor.alive
        assert runtime._polling.plan is None
        assert runtime._binding._lease is None
        assert runtime._binding._key not in TRANSPORT_POOL.active_keys()
        assert runtime._binding._key not in ARBITERS._entries
    finally:
        release.set()
        recovery.join(2)
        if closing.ident is not None:
            closing.join(2)
        hand.close()


@pytest.mark.parametrize("entry", ["read", "exclusive", "command", "cached"])
def test_rejected_requests_do_not_retain_caller_locals(entry):
    coordinator = TransactionCoordinator(
        waiter_capacity=4, clock=SystemClock(), wake=lambda: None
    )
    template = DeviceNotReadyError("recovery preparation failed", generation=3)
    coordinator.reject_new(template)
    commands = CommandIngress(
        discrete_capacity=4, monotonic=SystemClock.monotonic, wake=lambda: None
    )
    commands.reject_new(template)
    references = []

    class Payload:
        pass

    def read():
        payload = Payload()
        references.append(weakref.ref(payload))
        with pytest.raises(DeviceNotReadyError):
            if entry == "command":
                commands.submit(
                    CommandSemantic.ANGLES, (0,) * 6, ack_support=AckSupport.SUPPORTED
                )
            elif entry == "cached":
                coordinator.raise_if_rejected()
            elif entry == "exclusive":
                coordinator.request_exclusive(
                    "configuration",
                    start_sequence=0,
                    deadline_s=SystemClock.monotonic() + 1,
                    error=template,
                )
            else:
                coordinator.request(
                    "angles", start_sequence=0, deadline_s=SystemClock.monotonic() + 1
                )

    for _ in range(100):
        read()
    gc.collect()
    assert template.__traceback__ is None
    assert all(reference() is None for reference in references)


def test_waiters_do_not_share_or_extend_a_stored_traceback():
    coordinator = TransactionCoordinator(
        waiter_capacity=4, clock=SystemClock(), wake=lambda: None
    )
    coordinator.activate()
    waiters = [
        coordinator.request(
            "angles", start_sequence=0, deadline_s=SystemClock.monotonic() + 1
        )
        for _ in range(2)
    ]
    template = DeviceNotReadyError("link ended", model="L6", generation=3)
    coordinator.fail_all(template)
    caught = []
    for waiter in waiters:
        for _ in range(2):
            with pytest.raises(DeviceNotReadyError) as error:
                waiter.wait()
            caught.append(error.value)
    assert len({id(error) for error in caught}) == 4
    assert all(error.args == template.args for error in caught)
    assert all(error.model == "L6" and error.generation == 3 for error in caught)
    assert template.__traceback__ is None


def test_stored_errors_are_independent_and_keep_subclass_context():
    cause = RuntimeError("device did not reply")
    error = ResponseTimeoutError(
        ("read", "angles"), response_timeout_s=0.1, late_response_guard_s=0.01
    )
    error.cause = cause
    error.operation = "get_angles"
    first, second = fresh_error(error), fresh_error(error)
    assert type(first) is type(second) is ResponseTimeoutError
    assert first is not second and first is not error
    assert first.args == error.args
    assert first.response_timeout_s == 0.1
    assert first.late_response_guard_s == 0.01
    assert first.operation == "get_angles" and first.cause is cause
    assert first.__traceback__ is None and error.__traceback__ is None


def test_failed_recovery_preparation_reports_disconnected_and_rejects_new_work():
    hand, _state, transport = make_hand(config=DeviceConfig(shutdown_timeout_s=0.02))
    hand.open()
    transport.command_gate.clear()
    handle = hand.set_angles((10,) * 6)
    assert transport.command_send_started.wait(1)
    try:
        with pytest.raises(TimeoutError):
            hand.recover(0.5)
        assert not hand.get_health().connected
        with pytest.raises(DeviceNotReadyError, match="open but faulted"):
            hand._runtime.open()
        with pytest.raises(DeviceNotReadyError):
            hand.get_angles(0.1)
        with pytest.raises(DeviceNotReadyError):
            hand.set_angles((0,) * 6)
        transport.command_gate.set()
        handle.wait(1)
        hand.recover(1)
        assert hand.get_health().connected
    finally:
        transport.command_gate.set()
        hand.close()


def test_successful_recovery_clears_the_old_read_admission_error():
    hand, _state, transport = make_hand(config=DeviceConfig(shutdown_timeout_s=0.02))
    hand.open()
    transport.command_gate.clear()
    handle = hand.set_angles((10,) * 6)
    assert transport.command_send_started.wait(1)
    try:
        with pytest.raises(TimeoutError):
            hand.recover(0.1)
        transport.command_gate.set()
        handle.wait(1)
        hand.recover(1)
        assert hand.get_health().connected
        assert hand._runtime._transactions._admission_error.cause is None
    finally:
        transport.command_gate.set()
        hand.close()
