"""Fixtures for the native HandDevice and custom transport compatibility."""

import sys

import pytest


@pytest.fixture
def native_cycle_timer():
    """Keep the Windows timer tick below the virtual CAN polling intervals."""
    if sys.platform != "win32":
        yield
        return

    import ctypes

    winmm = ctypes.WinDLL("winmm.dll")
    if winmm.timeBeginPeriod(1) != 0:
        pytest.fail("Could not request a 1 ms Windows timer for virtual CAN")
    try:
        yield
    finally:
        if winmm.timeEndPeriod(1) != 0:
            pytest.fail("Could not release the virtual CAN timer request")


@pytest.fixture
def compatibility_cycle(monkeypatch):
    """Exercise the compatibility cycle when inspecting its private callbacks."""
    from linkerbot_hand.api import _device_core

    monkeypatch.setattr(
        _device_core, "_cpp_runtime_for", lambda *_args, **_options: None
    )


@pytest.fixture
def native_hand_link(monkeypatch):
    """Expose a standard SDK descriptor with a scripted peer on the wire."""
    from contextlib import ExitStack
    from uuid import uuid4

    from linkerbot_hand.runtime.device_runtime import DeviceRuntime
    from linkerbot_transport import CANRouteKey
    from linkerbot_transport.can import CANTransport

    from .native_can_fake import _fd_bus
    from .test_native_can import _virtual_peer

    def forbid_actor(*args, **kwargs):
        pytest.fail("a built-in CAN descriptor selected the legacy Hand actor")

    monkeypatch.setattr(DeviceRuntime, "__init__", forbid_actor)

    with ExitStack() as peers:

        def connect(script, *, classic_peer=None, extra_ids=()):
            if classic_peer is not None:
                channel = f"hand-wire-{uuid4().hex}"
                patcher = peers.enter_context(monkeypatch.context())
                peers.enter_context(_virtual_peer(channel, patcher, classic_peer))
                return CANTransport(channel, "virtual")
            routes = [CANRouteKey(i, False) for i in (script.request_id, *extra_ids)]
            descriptor, _ = peers.enter_context(_fd_bus(routes, script.respond))
            return descriptor

        yield connect


@pytest.fixture
def native_o30_hand(native_hand_link):
    """Build an unopened O30 hand whose standard link reaches the test peer."""
    from linkerbot_hand import DeviceConfig, HandDevice, HandSide, TransportKind

    from .o30_classic_fake import ClassicO30Transport

    def make(script, classic=False, side=HandSide.RIGHT, *, batch=True):
        transport = native_hand_link(
            script, classic_peer=ClassicO30Transport(script) if classic else None
        )
        return HandDevice(
            model="O30",
            side=side,
            transport=transport,
            config=DeviceConfig(
                o30_tactile_batch_reads=batch,
                hop_transport=TransportKind.CAN if classic else TransportKind.CAN_FD,
            ),
        )

    return make
