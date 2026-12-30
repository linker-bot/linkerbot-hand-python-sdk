"""Exercise the public SDK on a transport owned by C++ HandDevice."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest

from linkerbot_hand import (
    DeviceConfig,
    HandDevice,
    PollingPlan,
    TelemetrySemantic,
    TransportKind,
)
from linkerbot_hand.api import (
    ClosedError,
    CommandStage,
    DeviceNotReadyError,
    HandSide,
    IdentityMismatchError,
    LifecycleError,
    ProtocolKind,
    UnsupportedFirmwareError,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.api import TimeoutError as HandTimeout
from linkerbot_hand.protocols.l30 import codec
from linkerbot_hand.protocols.l30.framing import ACCESS_READ, ACCESS_WRITE, build_can_id
from linkerbot_hand.runtime._cpp_runtime import CppRuntime
from linkerbot_transport import CANRouteKey, _native
from linkerbot_transport.can import CANTransport
from tests.hand.api_v1.sample_contract import (
    assert_force_matches_payloads,
    native_sample,
)

from .classic_can_fake import ScriptedClassicCANTransport, make_script, wait_until
from .hop_six_fake import HOPSixScript
from .native_can_fake import _fd_bus
from .o30_classic_fake import ClassicO30Transport
from .test_l30_auto import MixedBus
from .test_native_can import _virtual_peer
from .test_o30_yuanchu_force import YuanChuScript


def test_native_snapshot_reuses_unchanged_evidence_only_until_reopen(native_o30_hand):
    with closing(native_o30_hand(YuanChuScript()).open()) as hand:
        runtime = hand._runtime
        hand.get_force("xyz", "t", timeout=2)
        first = runtime.get_snapshot()
        hand.get_angles(timeout=1)
        updated = runtime.get_snapshot()
        assert updated.snapshot_sequence > first.snapshot_sequence
        assert updated.angles.meta.valid
        assert updated.device_info is first.device_info
        assert updated.force is first.force

        hand.get_device_info(timeout=1)
        hand.get_force("xyz", "t", timeout=2)
        refreshed = runtime.get_snapshot()
        assert refreshed.device_info.meta.sequence > first.device_info.meta.sequence
        assert refreshed.force.meta.sequence > first.force.meta.sequence
        assert refreshed.force.field("xyz").raw == first.force.field("xyz").raw

        hand.close()
        closed = runtime.get_snapshot()
        assert not closed.device_info.meta.valid
        assert not closed.force.meta.valid
        hand.open()
        reopened = runtime.get_snapshot()
        assert reopened.connection_generation > first.connection_generation
        assert (
            reopened.device_info.meta.connection_generation
            == reopened.connection_generation
        )
        assert not reopened.force.meta.valid
        hand.get_force("xyz", timeout=2)
        force = runtime.get_snapshot().force
        assert force.meta.connection_generation == reopened.connection_generation
        assert force.meta.sequence == first.force.meta.sequence


def test_native_snapshot_checks_each_field_even_at_the_same_sequence(native_o30_hand):
    with closing(native_o30_hand(YuanChuScript()).open()) as hand:
        runtime = hand._runtime
        hand.get_force("xyz", "t", timeout=2)
        first = runtime.get_snapshot()
        hand.get_angles(timeout=1)
        # A filtered wait can carry another plan with the same enclosing meta.
        data = runtime._device.snapshot()
        xyz = next(field for field in data["force"]["fields"] if field[0] == "xyz")
        data["force"]["fields"] = [xyz]
        filtered = runtime._project_snapshot(data, filtered=True)
        assert filtered.force.meta == first.force.meta
        assert filtered.force.field("t") is None
        # A filtered result never replaces the last published inputs.
        assert runtime.get_snapshot().force is first.force


@pytest.mark.parametrize("change", ["stamp", "query", "identity"])
def test_native_snapshot_compares_more_than_sample_meta(
    native_o30_hand, monkeypatch, change
):
    with closing(native_o30_hand(YuanChuScript()).open()) as hand:
        runtime = hand._runtime
        hand.get_force("xyz", timeout=2)
        first = runtime.get_snapshot()
        hand.get_angles(timeout=1)
        data = runtime._device.snapshot()
        fields = data["force"]["fields"]
        xyz = fields[0]
        assert xyz[0] == "xyz"
        if change == "identity":
            data["device_info"]["hop_fields"]["application_version"] = (
                b"1.2.1\x00\x00\x00",
                "1.2.1",
            )
        elif change == "query":
            fields[0] = (*xyz[:-1], "force_xyz")
        else:
            seq, stamp, *rest = xyz[6]
            fields[0] = (*xyz[:6], (seq, stamp - 1, *rest), *xyz[7:])
        with monkeypatch.context() as patch:
            patch.setattr(_native.HandRuntime, "snapshot", lambda *_: data)
            updated = runtime.get_snapshot()
        assert updated.device_info.meta == first.device_info.meta
        assert updated.force.meta == first.force.meta
        if change == "identity":
            assert updated.device_info.firmware_version.text == "1.2.1"
        elif change == "query":
            assert updated.force.field("xyz").query_channel == "force_xyz"
        else:
            assert (
                updated.force.field("xyz").meta.collected_at_ns
                == first.force.field("xyz").meta.collected_at_ns - 1
            )


def test_cached_angles_are_fresh_local_and_bound_to_one_connection(monkeypatch):
    channel = "cached-angles-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    hand = HandDevice(
        model="L6", side="left", transport=CANTransport(channel, "virtual")
    )
    assert hand.get_cached_angles() is None
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(hand.open()),
    ):
        assert hand.get_cached_angles() == hand.get_snapshot().angles
        measured = hand.get_angles(timeout=1)
        before = tuple(script.sent_payloads)
        sample = hand.get_cached_angles()
        assert sample == measured
        assert sample == hand.get_cached_angles()
        generation = hand.get_snapshot().connection_generation
        with monkeypatch.context() as no_read:
            no_read.setattr(
                _native.HandRuntime,
                "snapshot",
                lambda *_: pytest.fail("extra snapshot"),
            )
            assert hand._profile_for_generation(generation) is hand._get_profile()
        assert hand._profile_for_generation(generation + 1) is None
        with monkeypatch.context() as advance:
            now = _native.now()
            advance.setattr(_native, "now", lambda: now + 60)
            assert hand.get_cached_angles() is None
        assert tuple(script.sent_payloads) == before
        hand.recover(timeout=2)
        assert hand.get_cached_angles() == hand.get_snapshot().angles
        with pytest.raises(ClosedError):
            hand._echo_angles(sample)
    assert hand.get_cached_angles() is None


@pytest.mark.parametrize("transition", ("read", "recover", "reopen", "close"))
def test_native_snapshot_cannot_restore_stale_data(monkeypatch, transition):
    channel = "snapshot-generation-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    captured = Event()
    project = Event()
    snapshot = _native.HandRuntime.snapshot

    def delay_one_read(device, previous=None):
        result = snapshot(device, previous)
        if not captured.is_set():
            captured.set()
            assert project.wait(5)
        return result

    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as tasks,
    ):
        initial = hand.get_snapshot()
        hand.get_angles(timeout=1)
        monkeypatch.setattr(_native.HandRuntime, "snapshot", delay_one_read)
        reading = tasks.submit(hand.get_snapshot)
        try:
            assert captured.wait(3)
            script.readings[1] = (75,) * 6
            if transition == "read":
                hand.get_angles(timeout=1)
            elif transition == "recover":
                hand.recover(timeout=2)
            else:
                hand.close()
                if transition == "reopen":
                    hand.open()
            fresh = hand.get_snapshot()
            if transition in ("recover", "reopen"):
                assert fresh.connection_generation > initial.connection_generation
            else:
                assert fresh.snapshot_sequence > initial.snapshot_sequence
        finally:
            project.set()
        observed = reading.result(timeout=3)
        assert observed.connection_generation == fresh.connection_generation
        assert observed.snapshot_sequence == fresh.snapshot_sequence
        if transition == "close":
            assert observed.angles is fresh.angles is None
        else:
            assert observed.angles.raw == fresh.angles.raw == script.readings[1]


@pytest.mark.parametrize("transition", ["recover", "reopen"])
def test_delayed_health_cannot_relabel_old_reads(monkeypatch, transition):
    channel = "health-generation-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    captured, release = Event(), Event()
    health = _native.HandRuntime.health

    def delay_one_read(device):
        result = health(device)
        if not captured.is_set():
            captured.set()
            assert release.wait(5)
        return result

    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as tasks,
    ):
        hand.get_stall_thresholds(timeout=1)
        monkeypatch.setattr(_native.HandRuntime, "health", delay_one_read)
        reading = tasks.submit(hand.get_health)
        try:
            assert captured.wait(3)
            if transition == "recover":
                hand.recover(timeout=2)
            else:
                hand.close()
                hand.open()
            current = hand.get_snapshot().connection_generation
        finally:
            release.set()
        observed = reading.result(timeout=3)
        assert observed.connection_generation == current
        age = next(
            c.data_age for c in observed.channels if c.channel == "stall_thresholds"
        )
        assert age.connection_generation == current
        assert not age.valid


def test_failed_initial_projection_preserves_error_and_releases_route(monkeypatch):
    channel = "open-projection-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            )
        ) as hand,
    ):
        with monkeypatch.context() as patch:
            failed = Mock(side_effect=ValidationError("invalid identity"))
            patch.setattr(CppRuntime, "_identity", failed)
            with pytest.raises(ValidationError, match="invalid identity"):
                hand.open()
            failed.assert_called_once()
        assert not hand.get_health().connected
        hand.open()
        assert hand.get_angles(timeout=1).raw == script.readings[1]


def test_close_releases_native_session_if_final_projection_fails(monkeypatch):
    channel = "close-projection-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime, CppRuntime)
        with monkeypatch.context() as patch:
            failed = Mock(side_effect=RuntimeError("projection failed"))
            patch.setattr(hand._runtime, "_project_snapshot", failed)
            with pytest.raises(RuntimeError, match="projection failed"):
                hand.close()
            failed.assert_called_once()
        # A second facade must be able to lease the same route immediately.
        with closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as reopened:
            assert reopened.get_angles(timeout=1).raw == script.readings[1]


@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_builtin_l6_classic_reads_and_publishes_stall_settings(monkeypatch, side):
    channel = "cpp-l6-stall-" + uuid4().hex
    script = make_script("L6", side)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side=side.value, transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        for field, opcode in (
            ("stall_detection_times", 0xC5),
            ("stall_thresholds", 0xC6),
            ("stall_hold_currents", 0xC7),
        ):
            before = len(script.sent_payloads)
            read = getattr(hand, "get_" + field)(timeout=1)
            assert read.raw == script.readings[opcode]
            assert getattr(hand.get_snapshot(), field) == read
            assert script.sent_payloads[before:] == [bytes((opcode,))]


@pytest.mark.parametrize("side", [HandSide.LEFT, HandSide.RIGHT])
def test_builtin_o6_classic_queries_configured_speeds(monkeypatch, side):
    channel = "cpp-o6-speed-" + uuid4().hex
    script = make_script("O6", side)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="O6", side=side.value, transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        before = len(script.sent_payloads)
        assert hand.get_configured_speeds(timeout=1).raw == (90,) * 6
        target = (20, 21, 22, 23, 24, 25)
        command = hand.set_speeds(target)
        assert command.wait(1) is CommandStage.ACKNOWLEDGED, command.error
        assert hand.get_configured_speeds(timeout=1).raw == target

        script.readings[0x05] = (43,) * 6
        read = hand.get_configured_speeds(timeout=1)
        assert read.raw == (43,) * 6
        assert hand.get_snapshot().configured_speeds == read
        speeds = next(
            c for c in hand.get_health().channels if c.channel == "configured_speeds"
        )
        assert speeds.data_age.channel == speeds.channel
        assert speeds.data_age.origin.value == "device_config_response"
        assert speeds.data_age.within_declared_range is True
        query = bytes((0x05,))
        assert script.sent_payloads[before:] == [
            query,
            bytes((0x05, *target)),
            query,
            query,
        ]


def test_native_health_tracks_independent_tactile_queries(monkeypatch):
    channel = "cpp-health-" + uuid4().hex
    script = make_script("L20Lite", HandSide.LEFT)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L20Lite", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        hand.get_force("fns", "fts", timeout=1)
        hand.get_speeds(timeout=1)
        ages = {c.channel: c.data_age for c in hand.get_health().channels}
        for name in ("force_fns", "force_fts", "measured_speeds"):
            assert ages[name].channel == name
            assert ages[name].valid
            assert ages[name].origin.value == "device_response"
            assert ages[name].within_declared_range is True
        for name in ("force", "force_fds", "force_px"):
            assert not ages[name].valid
            assert ages[name].origin.value == "none"
            assert ages[name].within_declared_range is None


@pytest.mark.parametrize(
    ("model", "getter"),
    [
        ("O6", "get_current_limits"),
        ("L20Lite", "get_configured_speeds"),
    ],
)
def test_builtin_unpopulated_configuration_cache_does_not_send(
    monkeypatch, model, getter
):
    channel = "cpp-config-cache-" + uuid4().hex
    script = make_script(model, HandSide.LEFT)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model=model, side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        before = tuple(script.sent_payloads)
        with pytest.raises(
            UnsupportedOperationError, match="no configuration response"
        ):
            getattr(hand, getter)(timeout=1)
        assert tuple(script.sent_payloads) == before


@pytest.mark.parametrize("sensor_type", (2, 3), ids=("hwk", "matrix-only"))
def test_builtin_l20_classic_exposes_only_device_reported_fns(monkeypatch, sensor_type):
    channel = "cpp-l20-fns-" + uuid4().hex
    script = make_script("L20", HandSide.LEFT)
    script.sensor_type = sensor_type
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L20", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        force = hand.get_force(timeout=1)
        assert force.fn is not None and len(force.fn.raw[0]) == 72
        if sensor_type == 2:
            assert force.fns.raw == tuple((value,) for value in script.l20_fns)
            assert hand.get_normal_force_resultant(timeout=1).raw == script.l20_fns
        else:
            assert force.fns is None
            with pytest.raises(UnsupportedOperationError):
                hand.get_normal_force_resultant(timeout=1)


def test_builtin_classic_uses_cpp_with_fractional_hz_and_recovers(monkeypatch):
    channel = "cpp-hand-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        hand.start_polling(PollingPlan(angles_hz=118.5))
        assert hand.set_angles(script.readings[1]).wait(1) is CommandStage.DISPATCHED
        wait_until(
            lambda: any(
                c.completed_reads
                for c in hand.get_health().channels
                if c.channel == "angles"
            )
        )
        row = next(c for c in hand.get_health().channels if c.channel == "angles")
        assert row.requested_hz == pytest.approx(118.5, rel=0.0002)
        generation = hand.get_snapshot().connection_generation
        hand.recover(2)
        assert hand.get_snapshot().connection_generation > generation
        assert hand.get_health().polling_active
        hand.stop_polling()
        generation = hand.get_snapshot().connection_generation
        hand.close()
        hand.open()
        assert hand.get_snapshot().connection_generation > generation
        hand.get_angles(timeout=1)
        row = next(c for c in hand.get_health().channels if c.channel == "angles")
        assert (
            row.data_age.connection_generation
            == hand.get_snapshot().connection_generation
        )


@pytest.mark.parametrize("model", ["L6", "O6"])
def test_builtin_hop_absent_sensors_disable_force_without_retry(model):
    script = HOPSixScript(model, side=HandSide.RIGHT)
    with (
        _fd_bus([CANRouteKey(script.request_id, False)], script.respond) as (
            transport,
            wire,
        ),
        closing(
            HandDevice(
                model=model,
                side="right",
                protocol="hop",
                transport=transport,
            ).open()
        ) as hand,
    ):
        with pytest.raises(UnsupportedFirmwareError):
            hand.get_force(timeout=1)
        before = len(wire)
        with pytest.raises(UnsupportedFirmwareError):
            hand.get_force(timeout=1)
        assert len(wire) == before
        assert not hand._get_profile().telemetry_supported(TelemetrySemantic.FORCE)
        assert hand.get_health().connected


@pytest.mark.parametrize("brs", [True, False])
def test_builtin_o30_fd_batches_and_projects_xyz(brs):
    script = YuanChuScript()
    with (
        _fd_bus([CANRouteKey(script.request_id, False)], script.respond) as (
            transport,
            wire,
        ),
        closing(
            HandDevice(
                model="O30",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_brs=brs),
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        info = hand.get_sensor_info()
        assert len(info) == 5
        sense = hand.get_force("xyz", "t", timeout=2)
        assert_force_matches_payloads(
            sense, (script._sensor_finger(i).data for i in range(1, 6))
        )
        assert sense.xyz.raw[0][0] == (-28, -27, -26)
        assert sense.t.raw[4] == (-5,)
        data = [m for m in wire if m.data[0] == 0x32]
        assert [tuple(m.data) for m in data] == [(0x32, 0, 241)] * 5
        assert all(bool(m.frame_type & 0x08) == brs for m in data)


@pytest.mark.parametrize("reopen", [False, True], ids=["recover", "reopen"])
def test_native_completed_force_read_cannot_publish_descriptors_after_recovery(
    monkeypatch, reopen
):
    channel = "force-generation-" + uuid4().hex
    script = YuanChuScript()
    completed = Event()
    project = Event()
    read_force = _native.HandRuntime.read_force

    def delay_projection(device, fields, timeout):
        result = read_force(device, fields, timeout)
        completed.set()
        assert project.wait(5)
        return result

    monkeypatch.setattr(_native.HandRuntime, "read_force", delay_projection)
    with (
        _virtual_peer(channel, monkeypatch, ClassicO30Transport(script)),
        closing(
            HandDevice(
                model="O30",
                side="right",
                transport=CANTransport(channel, "virtual"),
                config=DeviceConfig(hop_transport=TransportKind.CAN),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as tasks,
    ):
        generation = hand.get_snapshot().connection_generation
        reading = tasks.submit(hand.get_force, "xyz", timeout=2)
        try:
            assert completed.wait(3)
            if reopen:
                hand.close()
                hand.open()
            else:
                hand.recover(timeout=2)
            assert hand.get_snapshot().connection_generation > generation
            fresh = hand._get_profile().tactile_sensors
        finally:
            project.set()
        sample = reading.result(timeout=3)
        assert sample.xyz.raw[0][0] == (-28, -27, -26)
        assert native_sample(sample).meta.connection_generation == generation
        assert hand._get_profile().tactile_sensors == fresh


@pytest.mark.parametrize("method", ("set_angles", "set_percent_angles"))
def test_iterable_target_is_bound_before_iteration(method):
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    script.device_uid = "LHO6B 01.4-00P6-R-B-3-A"
    with (
        _fd_bus([CANRouteKey(1, False)], script.respond) as (transport, wire),
        closing(
            HandDevice(
                model="O6B",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_request_id=1),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        entered, resume = Event(), Event()

        def values():
            yield 10
            entered.set()
            assert resume.wait(5)
            yield from [20, 30, 40, 50, 60]

        before = hand.get_health().connection_generation
        task = pool.submit(getattr(hand, method), values())
        try:
            assert entered.wait(2)
            hand.close()
            hand.open()
            assert hand.get_health().connection_generation > before
            count = len(wire)
        finally:
            resume.set()
        with pytest.raises((ClosedError, DeviceNotReadyError)):
            task.result(timeout=2)
        assert len(wire) == count
        assert not script.command_messages


@pytest.mark.parametrize("native", (True, False))
def test_recovery_during_target_iteration_cannot_cross_generation(monkeypatch, native):
    channel = "target-generation-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    peer = ScriptedClassicCANTransport(script)
    with (
        _virtual_peer(channel, monkeypatch, peer) if native else closing(peer),
        closing(
            HandDevice(
                model="L6",
                side="left",
                transport=CANTransport(channel, "virtual") if native else peer,
            ).open()
        ) as hand,
    ):

        def target():
            yield 10
            hand.recover(timeout=2)
            script.sent_payloads.clear()
            yield from (20, 30, 40, 50, 60)

        with pytest.raises(DeviceNotReadyError):
            hand.set_angles(target())
        assert not script.sent_payloads


@pytest.mark.parametrize("transition", ("reopen", "recover"))
@pytest.mark.parametrize("native", (True, False))
@pytest.mark.parametrize("operation", ("set_can_mode", "save_parameters"))
def test_can_preflight_cannot_write_or_close_another_generation(
    monkeypatch, native, transition, operation
):
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    channel = "can-preflight-" + uuid4().hex
    peer = ClassicO30Transport(script)
    with (
        _virtual_peer(channel, monkeypatch, peer) if native else closing(peer),
        closing(
            HandDevice(
                model="O6",
                protocol="hop",
                side="right",
                transport=CANTransport(channel, "virtual") if native else peer,
                config=DeviceConfig(hop_request_id=1, hop_transport=TransportKind.CAN),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as tasks,
    ):
        checked, release = Event(), Event()
        preflight = (
            "get_can_configuration"
            if operation == "set_can_mode"
            else "_target_runtime"
        )
        read = getattr(hand, preflight)

        def pause_after_read(*args, **kwargs):
            result = read(*args, **kwargs)
            checked.set()
            assert release.wait(5)
            return result

        monkeypatch.setattr(hand, preflight, pause_after_read)
        before = hand.get_health().connection_generation
        writing = (
            tasks.submit(hand.set_can_mode, "can", 5)
            if operation == "set_can_mode"
            else tasks.submit(hand.save_parameters)
        )
        try:
            assert checked.wait(2)
            if transition == "reopen":
                hand.close()
                script.configuration[7] = 1
                hand.open()
            else:
                hand.recover(timeout=2)
            assert hand.get_health().connection_generation > before
        finally:
            release.set()
        with pytest.raises((ClosedError, DeviceNotReadyError)):
            writing.result(timeout=2)
        assert not script.command_messages
        assert hand.get_angles(timeout=1).raw


def test_rejected_configuration_during_native_recovery_does_not_close_peer(monkeypatch):
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    channel = "can-recover-" + uuid4().hex
    with (
        _virtual_peer(channel, monkeypatch, ClassicO30Transport(script)),
        closing(
            HandDevice(
                model="O6",
                protocol="hop",
                side="right",
                transport=CANTransport(channel, "virtual"),
                config=DeviceConfig(
                    hop_request_id=1,
                    hop_transport=TransportKind.CAN,
                    identity_timeout_s=2,
                    transaction_timeout_s=2,
                ),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=2) as tasks,
    ):
        entered, release = Event(), Event()
        respond = script.respond

        def pause_recovery(request):
            entered.set()
            assert release.wait(3)
            return respond(request)

        monkeypatch.setattr(script, "respond", pause_recovery)
        recovering = tasks.submit(hand.recover, 4)
        try:
            assert entered.wait(2)
            with pytest.raises(DeviceNotReadyError):
                tasks.submit(hand.set_can_brs, True).result(timeout=1)
        finally:
            release.set()
        recovering.result(timeout=3)
        assert not script.command_messages
        assert hand.get_angles(timeout=1).raw


def test_close_releases_rebound_channel_while_recovery_error_is_retained(monkeypatch):
    from can.interfaces.virtual import VirtualBus

    channel = "rebound-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    shutdown = VirtualBus.shutdown
    stopped = []

    def record_shutdown(bus):
        shutdown(bus)
        stopped.append(bus)

    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            ).open()
        ) as hand,
    ):
        monkeypatch.setattr(VirtualBus, "shutdown", record_shutdown)
        script.product_code = script.product_code.replace("077", "088")
        with pytest.raises(IdentityMismatchError) as failure:
            hand.recover(timeout=2)
        # The exception holds the native method through its traceback. A
        # successful close must release both drivers without waiting for GC.
        hand.close()
        assert failure.value.__traceback__ is not None
        assert len(stopped) == 2 and stopped[0] is not stopped[1]


def test_close_with_busy_snapshot_is_bounded_and_retryable():
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    with (
        _fd_bus([CANRouteKey(1, False)], script.respond) as (transport, _),
        closing(
            HandDevice(
                model="O6",
                protocol="hop",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_request_id=1, shutdown_timeout_s=0.06),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as tasks,
    ):
        first = hand.get_snapshot()
        with hand._runtime._snapshot_lock:
            with pytest.raises(HandTimeout, match="snapshot"):
                tasks.submit(hand.close).result(timeout=1)
            with pytest.raises(LifecycleError, match="retry close"):
                hand.open()
        hand.close()
        assert hand.get_snapshot().snapshot_sequence > first.snapshot_sequence
        assert not hand.get_health().connected
        hand.open()
        assert hand.get_angles(timeout=1).raw


@pytest.mark.parametrize("lock", ("runtime", "view"))
def test_snapshot_wait_includes_publication_contention(lock):
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    with (
        _fd_bus([CANRouteKey(1, False)], script.respond) as (transport, wire),
        closing(
            HandDevice(
                model="O6",
                protocol="hop",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_request_id=1),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as tasks,
    ):
        previous = hand.get_snapshot()
        sent = len(wire)
        with hand._runtime._snapshot_lock if lock == "runtime" else hand._view_lock:
            waiting = tasks.submit(hand.wait_for_snapshot, previous, 0.04)
            assert waiting.result(timeout=0.3) is previous
        assert len(wire) == sent


@pytest.mark.parametrize(
    "missing", ("hand_can_generation", "hand_operation_generation", "close_until")
)
def test_incompatible_native_wheel_is_rejected_before_open(monkeypatch, missing):
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    with _fd_bus([CANRouteKey(1, False)], script.respond) as (transport, wire):
        hand = HandDevice(
            model="O6",
            protocol="hop",
            side="right",
            transport=transport,
            config=DeviceConfig(hop_request_id=1),
        )
        with monkeypatch.context() as patch:
            target = _native.HandRuntime if missing == "close_until" else _native
            patch.delattr(target, missing)
            with pytest.raises(LifecycleError, match="matching linkerbot-transport"):
                hand.open()
            assert not wire
        with closing(hand.open()):
            assert hand.get_angles(timeout=1).raw


def test_older_transport_only_blocks_hop_tactile_reads(monkeypatch, native_o30_hand):
    script = YuanChuScript()
    monkeypatch.delattr(_native, "hand_hop_tactile_pages")
    with closing(native_o30_hand(script).open()) as hand:
        assert hand.get_angles(timeout=1).raw
        before = len(script.sent_messages)
        with pytest.raises(LifecycleError, match="matching linkerbot-transport"):
            hand.get_force()
        with pytest.raises(LifecycleError, match="matching linkerbot-transport"):
            hand.start_polling(PollingPlan(force_xyz_hz=10))
        assert len(script.sent_messages) == before


def test_close_fences_a_late_native_open():
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    script.device_uid = "LHO6B 01.4-00P6-R-B-3-A"
    entered, release = Event(), Event()

    def respond(req):
        entered.set()
        assert release.wait(2)
        return script.respond(req)

    with (
        _fd_bus([CANRouteKey(1, False)], respond) as (transport, _),
        closing(
            HandDevice(
                model="O6B",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_request_id=1, shutdown_timeout_s=0.05),
            )
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        opening = pool.submit(hand.open)
        try:
            assert entered.wait(2)
            with pytest.raises(HandTimeout, match="retry close"):
                hand.close()
        finally:
            release.set()
        with pytest.raises(ClosedError, match="interrupted"):
            opening.result(timeout=3)
        hand.close()
        hand.open()
        assert hand.get_angles(timeout=1).raw


def test_configuration_and_recovery_expire_before_lifecycle_admission():
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    block, entered, release = Event(), Event(), Event()

    def respond(req):
        if block.is_set():
            entered.set()
            assert release.wait(2)
        return script.respond(req)

    with (
        _fd_bus([CANRouteKey(1, False)], respond) as (transport, wire),
        closing(
            HandDevice(
                model="O6",
                protocol="hop",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_request_id=1),
            ).open()
        ) as hand,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        before = hand.get_health().connection_generation
        count = len(wire)
        block.set()
        reading = pool.submit(hand.get_device_info, 1)
        try:
            assert entered.wait(2)
            with pytest.raises(HandTimeout, match="lifecycle"):
                hand.set_can_id(0x123, timeout=0.02)
            with pytest.raises(HandTimeout, match="before recovery was admitted"):
                hand.recover(timeout=0.02)
        finally:
            release.set()
        reading.result(timeout=2)
        assert hand.get_angles(timeout=1).raw
        assert hand.get_health().connection_generation == before
        assert all(req.data[0] & 127 != 0x35 for req in wire[count:])


def test_builtin_o6b_reopen_retains_first_identity_even_after_a_failed_retry():
    script = HOPSixScript("O6", HandSide.RIGHT, 1)
    original = script.device_uid = "LHO6B 01.4-00P6-R-B-3-A"
    with (
        _fd_bus([CANRouteKey(1, False)], script.respond) as (transport, _),
        closing(
            HandDevice(
                model="O6B",
                side="right",
                transport=transport,
                config=DeviceConfig(hop_request_id=1),
            ).open()
        ) as hand,
    ):
        first = hand.get_snapshot().connection_generation
        hand.close()
        script.device_uid = original.replace("00P6", "00P7")
        with pytest.raises(IdentityMismatchError):
            hand.open()
        script.device_uid = original
        hand.open()
        assert hand.get_snapshot().connection_generation > first
        assert not script.command_messages


def _l30_current_limit_read_routes():
    return tuple(
        CANRouteKey(
            build_can_id(
                access=ACCESS_READ,
                parent=p,
                subcommand=s,
                destination_id=1,
                source_id=0,
            ),
            True,
        )
        for p, s in (
            (codec.PARENT_CONFIG, codec.SUB_DEVICE_INFO),
            (codec.PARENT_CONFIG, codec.SUB_PRODUCT_CODE),
            (codec.PARENT_QUERY, codec.SUB_POSITION),
            (codec.PARENT_QUERY, codec.SUB_FAULT),
        )
    )


@pytest.mark.parametrize("torque", [False, True])
def test_builtin_l30_autodetects_protocol_without_writes(torque):
    script = MixedBus()
    script.torque_control = torque
    script.current_limit = not torque
    routes = (
        tuple(
            CANRouteKey(can_id, True)
            for can_id in (
                0x006C3000,
                0x006C1000,
                0x006C0000,
                0x00601000,
                0x00635000,
                0x02602000,
            )
        )
        if torque
        else _l30_current_limit_read_routes()
    )
    with (
        _fd_bus(routes, script.respond) as (
            transport,
            wire,
        ),
        closing(HandDevice(model="L30", transport=transport).open()) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        info = hand.get_device_info(timeout=1)
        assert info.reported_side is (HandSide.RIGHT if torque else HandSide.LEFT)
        assert hand.get_angles(timeout=1).raw == (
            (60,) * 17 if torque else tuple(range(100, 117))
        )
        assert wire and not script.command_messages
        assert hand._get_profile().protocol is (
            ProtocolKind.L30_Z if torque else ProtocolKind.LEGACY
        )
        if torque:
            target = (-50,) * 17
            command = hand.set_torques(target)
            assert command.wait(1) is CommandStage.ACKNOWLEDGED, command.error
            assert wire[-1].arbitration_id == 0x02602000
            assert hand.get_configured_torques(timeout=1).raw == target
            hand.close()
            script.code = b"Z-ABC124"
            with pytest.raises(IdentityMismatchError):
                hand.open()  # Reprobing the protocol must not replace the pin.


@pytest.mark.parametrize(
    ("setter", "getter", "subcommand"),
    [
        ("set_speeds", "get_configured_speeds", codec.SUB_SPEED),
        ("set_current_limits", "get_current_limits", codec.SUB_CURRENT_LIMIT),
    ],
)
def test_builtin_l30_target_is_cached_before_dispatch_completes(
    setter, getter, subcommand
):
    write_id = build_can_id(
        access=ACCESS_WRITE,
        parent=codec.PARENT_CONTROL,
        subcommand=subcommand,
        destination_id=1,
        source_id=0,
    )
    script = MixedBus()
    script.torque_control, script.current_limit = False, True
    routes = (*_l30_current_limit_read_routes(), CANRouteKey(write_id, True))
    with (
        _fd_bus(routes, script.respond) as (transport, _),
        closing(
            HandDevice(model="L30", protocol="legacy", transport=transport).open()
        ) as hand,
    ):
        for target in ((value,) * 17 for value in range(61, 66)):
            command = getattr(hand, setter)(target)
            assert command.wait(1) is CommandStage.DISPATCHED, command.error
            assert getattr(hand, getter)(timeout=1).raw == target


@pytest.mark.parametrize("custom_line", (False, True))
def test_builtin_rs485_runs_cpp_over_virtual_serial(custom_line):
    import os
    import select
    import struct

    if os.name != "posix":
        pytest.skip("requires a Unix pseudo-terminal")
    import pty

    from linkerbot_transport.modbus import ModbusRTUTransport
    from linkerbot_transport.rs485.serial import SerialConfig

    master, slave = pty.openpty()
    port = os.ttyname(slave)
    stop = Event()
    target = [12, 34, 56, 78, 90, 120]
    identity = [6, 4, 1, 2, 3, 76, 1, 2, 3, 15]
    observed = []
    drop_one = Event()
    hold_identity, identity_started, release = Event(), Event(), Event()
    hold_poll, poll_started, resume = Event(), Event(), Event()

    def serve():
        buffer = bytearray()
        while not stop.is_set():
            if not select.select([master], [], [], 0.02)[0]:
                continue
            buffer += os.read(master, 4096)
            while len(buffer) >= 8:
                unit, function, address, quantity = struct.unpack(">BBHH", buffer[:6])
                size = 9 + buffer[6] if function == 16 else 8
                if len(buffer) < size:
                    break
                request = bytes(buffer[:size])
                del buffer[:size]
                observed.append((unit, function, address))
                assert _native.modbus_crc(request[:-2]) == int.from_bytes(
                    request[-2:], "little"
                )
                if function in (3, 4):
                    if address == 154 and hold_identity.is_set():
                        identity_started.set()
                        release.wait(1)
                    values = {
                        154: identity,
                        0: target,
                        24: [0x8001] + [0] * 5,
                    }[address]
                    assert len(values) == quantity
                    reply = bytes((unit, function, 2 * len(values))) + struct.pack(
                        ">" + "H" * len(values), *values
                    )
                    if address == 0 and hold_poll.is_set():
                        hold_poll.clear()
                        poll_started.set()
                        resume.wait(1)
                        if custom_line:
                            reply = bytes((unit, function | 0x80, 4))
                else:
                    assert (function, address, quantity) == (16, 0, 6)
                    assert request[7:-2] == struct.pack(">6H", *target)
                    reply = request[:6]
                if function in (3, 4) and address == 0 and drop_one.is_set():
                    drop_one.clear()
                    # The response arrives after the public deadline, while
                    # the line is quarantined, and must not satisfy the next read.
                    stop.wait(0.08)
                    reply = bytes((unit, function, 12)) + bytes(12)
                os.write(
                    master, reply + _native.modbus_crc(reply).to_bytes(2, "little")
                )

    try:
        with ThreadPoolExecutor(3) as pool:
            worker = pool.submit(serve)
            try:
                line = (
                    ModbusRTUTransport(
                        SerialConfig(port, baudrate=9600, stopbits=2),
                        inter_frame_s=0.01,
                        late_response_guard_s=0.12,
                        bus_acquire_timeout_s=0.4,
                    )
                    if custom_line
                    else ModbusRTUTransport(port)
                )
                with closing(
                    HandDevice(
                        model="L6",
                        side="left",
                        protocol="modbus_rtu",
                        config=DeviceConfig(modbus_slave_id=247),
                        transport=line,
                    ).open()
                ) as hand:
                    assert isinstance(hand._runtime._device, _native.HandRuntime)
                    faults = hand.get_faults(timeout=1)
                    assert faults.fault_statuses == (("unknown_status",),) * 6
                    assert native_sample(faults).raw == (0x8001, 0, 0, 0, 0, 0)
                    angles = hand.get_angles(timeout=1)
                    assert angles.raw == tuple(target)
                    snapshot = hand.get_snapshot()
                    assert snapshot.angles == angles
                    assert snapshot.fault_statuses == faults
                    from linkerbot_hand import TimeoutError as HandTimeout

                    drop_one.set()
                    with pytest.raises(HandTimeout):
                        hand.get_angles(timeout=0.04)
                    assert hand.get_angles(timeout=1).raw == tuple(target)
                    assert hand.set_angles(target).wait(1) is CommandStage.ACKNOWLEDGED
                    # A busy RTU lane counts against an active read's timeout.
                    # Replace the plan before its old reply or exception arrives.
                    hold_poll.set()
                    hand.start_polling(PollingPlan(angles_hz=2))
                    try:
                        assert poll_started.wait(1)
                        queries = len(observed)
                        with pytest.raises(HandTimeout):
                            hand.get_device_info(timeout=0.01)
                        assert len(observed) == queries
                        # The first reply has already been encoded. Only the
                        # new plan can publish the changed angle.
                        target[0] += 1
                        hand.start_polling(PollingPlan(angles_hz=1))
                    finally:
                        resume.set()
                    wait_until(
                        lambda: (
                            hand.get_snapshot().angles.raw == tuple(target)
                            and hand.get_health().channels[0].completed_reads >= 1
                        )
                    )
                    channel = hand.get_health().channels[0]
                    assert channel.completed_reads == channel.feedback_samples == 1
                    assert channel.timeouts == 0
                    hand.stop_polling()
                    hand.close()
                    identity[2] += 1  # Different serial number at the same station.
                    with pytest.raises(IdentityMismatchError):
                        hand.open()
                    identity[2] -= 1
                    hand.open()
                    if custom_line:
                        from linkerbot_hand import ClosedError, DeviceNotReadyError

                        hand.start_polling(PollingPlan(angles_hz=25))
                        hold_identity.set()
                        refresh = pool.submit(hand.get_device_info, timeout=1)
                        assert identity_started.wait(1)
                        device = hand._runtime._device
                        closing_hand = pool.submit(hand.close)
                        wait_until(lambda: not device.is_open)
                        release.set()
                        with pytest.raises((ClosedError, DeviceNotReadyError)):
                            refresh.result(timeout=2)
                        closing_hand.result(timeout=2)
            finally:
                release.set()
                stop.set()
                worker.result(timeout=2)
        assert observed.count((247, 16, 0)) == 1
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize("outcome", ("recover", "mismatch", "close"))
def test_auto_reconnect_native_drops_old_commands_and_restores_polling(
    monkeypatch, outcome
):
    from time import monotonic

    from can.interfaces.virtual import VirtualBus

    channel = "auto-hand-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    receive = VirtualBus.recv
    fault = Event()

    failed_bus = None

    def disconnect_once(bus, *args, **kwargs):
        nonlocal failed_bus
        if fault.is_set():
            failed_bus = bus
            fault.clear()
        if bus is failed_bus:
            raise OSError("virtual CAN disconnected")
        return receive(bus, *args, **kwargs)

    monkeypatch.setattr(VirtualBus, "recv", disconnect_once)
    with (
        _virtual_peer(channel, monkeypatch, ScriptedClassicCANTransport(script)),
        closing(
            HandDevice(
                model="L6",
                side="left",
                transport=CANTransport(channel, "virtual"),
                config=DeviceConfig(
                    auto_reconnect=True,
                    reconnect_initial_delay_s=2.0 if outcome == "close" else 0.02,
                ),
            ).open()
        ) as hand,
    ):
        assert isinstance(hand._runtime._device, _native.HandRuntime)
        hand.start_polling(PollingPlan(angles_hz=45.5))
        assert hand.set_angles(script.readings[1]).wait(1) is CommandStage.DISPATCHED
        before = hand.get_snapshot().connection_generation
        if outcome == "mismatch":
            script.product_code = script.product_code.replace("077", "088")
        fault.set()
        if outcome == "close":
            wait_until(lambda: not hand.get_health().connected, timeout_s=2)
            start = monotonic()
            hand.close()
            assert monotonic() - start < 1.0
            assert script.identity_queries == 1
            return
        if outcome == "mismatch":
            wait_until(lambda: script.identity_queries == 2, timeout_s=3)
            wait_until(
                lambda: hand._runtime._device.health()["connection"] == "faulted",
                timeout_s=2,
            )
            assert (
                hand._runtime._device.health()["error"]["code"] == "identity_mismatch"
            )
            # A replacement device is terminal even after multiple backoff windows.
            fault.wait(0.15)
            assert script.identity_queries == 2
            assert hand.get_snapshot().connection_generation == before
            assert len(script.command_payloads) == 1
            return
        wait_until(
            lambda: hand.get_snapshot().connection_generation > before, timeout_s=3
        )
        assert hand.get_health().polling_active
        assert hand.get_angles(timeout=1).raw == script.readings[1]
        assert len(script.command_payloads) == 1
