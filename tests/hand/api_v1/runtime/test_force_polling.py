"""Field rates share physical schedules without hiding their requested rates."""

from contextlib import closing
from dataclasses import replace
from threading import Event, Thread
from time import monotonic

import pytest

from linkerbot_hand import HandDevice, PollingPlan, TelemetrySemantic, ValidationError
from linkerbot_hand.api._initial_state import make_initial_snapshot
from linkerbot_hand.api.enums import SampleProjection
from linkerbot_hand.capabilities.polling import resolve_poll_rates
from linkerbot_hand.capabilities.registry import get_declared_capabilities
from linkerbot_hand.capabilities.types import DeviceCapabilities
from linkerbot_hand.protocols.base import SamplePayload
from linkerbot_hand.runtime.poll_scheduler import PollScheduler
from linkerbot_hand.runtime.snapshot_store import SnapshotStore
from tests.hand.api_v1.sample_contract import native_sample

from .o30_canfd_fake import O30DeviceScript, ScriptedO30Transport


def independent_fields():
    caps = get_declared_capabilities("L6", side="left")
    force = caps.telemetry_channel(TelemetrySemantic.FORCE)
    scalar = replace(
        force,
        semantic=TelemetrySemantic.FORCE_FNS,
        shape=(5,),
        payload_projection=SampleProjection.RAW_VECTOR,
        force_fields=("fns",),
    )
    return replace(caps, telemetry=(*caps.telemetry, scalar))


@pytest.mark.parametrize(
    "plan",
    [
        PollingPlan(force_fn_hz=20),
        PollingPlan(force_fns_hz=20),
        PollingPlan(force_fn_hz=10, force_fns_hz=20),
        PollingPlan(force_hz=20),
    ],
)
def test_o30_has_one_physical_deadline_at_maximum_rate(plan):
    caps = get_declared_capabilities("O30", side="left")
    assert resolve_poll_rates(plan, caps) == {TelemetrySemantic.FORCE: 20}
    scheduler = PollScheduler(caps)
    scheduler.replace(plan, now=0)
    assert scheduler.take_due(now=0) is TelemetrySemantic.FORCE
    assert scheduler.take_due(now=0) is None
    scheduler.mark_completed(TelemetrySemantic.FORCE, now=0.01, requested_by_poll=True)
    assert scheduler.take_due(now=0.049) is None
    assert scheduler.take_due(now=0.05) is TelemetrySemantic.FORCE
    assert scheduler.take_due(now=0.05) is None
    assert scheduler.next_deadline() == pytest.approx(0.1)
    fields = {field.field: field for field in scheduler.force_metrics(now=0.05)}
    assert fields["fn"].query_hz == fields["fns"].query_hz == 20


def test_independent_fields_have_independent_deadlines_and_default_rates():
    caps = independent_fields()
    assert resolve_poll_rates(PollingPlan(force_hz=10), caps) == {
        TelemetrySemantic.FORCE: 10,
        TelemetrySemantic.FORCE_FNS: 10,
    }
    scheduler = PollScheduler(caps)
    scheduler.replace(PollingPlan(force_fn_hz=20, force_fns_hz=10), now=0)
    assert scheduler.take_due(now=0) is TelemetrySemantic.FORCE
    assert scheduler.take_due(now=0) is TelemetrySemantic.FORCE_FNS
    assert scheduler.take_due(now=0.05) is TelemetrySemantic.FORCE
    assert scheduler.take_due(now=0.05) is None
    assert scheduler.take_due(now=0.1) is TelemetrySemantic.FORCE
    assert scheduler.take_due(now=0.1) is TelemetrySemantic.FORCE_FNS


@pytest.mark.parametrize("field", ["force_fn_hz", "force_fns_hz"])
def test_shorthand_rejects_conflicting_positive_field_rate(field):
    with pytest.raises(ValidationError, match="force_hz"):
        PollingPlan(force_hz=10, **{field: 20})
    PollingPlan(force_hz=10, **{field: 0})
    PollingPlan(force_hz=10, force_px_hz=5)


def test_scalar_publication_does_not_refresh_matrix_or_overwrite_raw_data():
    from linkerbot_hand.api.readings import TactileMatrix

    caps = independent_fields()
    store = SnapshotStore(caps, make_initial_snapshot(caps))
    matrices = tuple(
        TactileMatrix(name=name, rows=12, columns=6, raw=((7,) * 6,) * 12)
        for name in caps.force_field("fn").sensor_names
    )
    store.publish(
        SamplePayload(TelemetrySemantic.FORCE, tactile=matrices),
        generation=0,
        collected_at=100,
        collected_monotonic=10,
    )
    first = store.view(captured_at=100, monotonic_now=10)
    store.publish(
        SamplePayload(TelemetrySemantic.FORCE_FNS, raw=(0, 1, 2, 3, 4)),
        generation=0,
        collected_at=101,
        collected_monotonic=11,
    )
    second = store.view(captured_at=101.1, monotonic_now=11.1)
    assert second.force.fn.meta.collected_at == 100
    at_read = store.data_ages(captured_at=101.1, monotonic_now=11.1)
    assert at_read[TelemetrySemantic.FORCE].age_s == pytest.approx(1.1)
    assert at_read[TelemetrySemantic.FORCE].stale
    assert second.force.fns.meta.collected_at == 101
    assert at_read[TelemetrySemantic.FORCE_FNS].age_s == pytest.approx(0.1)
    assert not at_read[TelemetrySemantic.FORCE_FNS].stale
    assert second.force.fns.raw[0] == (0,)
    assert second.force.fns.valid_values is None
    assert second.force.fn.raw is first.force.fn.raw
    assert first.force.fns is None
    assert first.force.fn.meta.collected_at == 100
    ages = store.data_ages(captured_at=102, monotonic_now=12)
    assert ages[TelemetrySemantic.FORCE].age_s == 2
    assert ages[TelemetrySemantic.FORCE_FNS].age_s == 1


def test_o30_unknown_absent_field_disables_poll_without_disconnect(caplog):
    script = O30DeviceScript(sensor_variant="TSSP_JZG")
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    with closing(hand.open()):
        hand.start_polling(PollingPlan(force_ft_hz=20))
        deadline = monotonic() + 1
        while hand._get_profile().force_field("ft").supported is None:
            assert monotonic() < deadline
            previous = hand.get_snapshot()
            hand.wait_for_snapshot(previous, timeout=0.01)
        health = hand.get_health()
        assert health.connected and not health.polling_active
        assert "does not expose ft" in caplog.text
        fields = {field.field: field for field in health.force_fields}
        assert fields["ft"].requested_hz == 20
        assert fields["ft"].query_hz == fields["ft"].achieved_hz == 0
        hand.start_polling(PollingPlan(force_fn_hz=20, force_fns_hz=10))
        fields = {field.field: field for field in hand.get_health().force_fields}
        assert fields["fn"].requested_hz == 20
        assert fields["fns"].requested_hz == 10
        assert fields["fn"].query_hz == fields["fns"].query_hz == 20
        hand.stop_polling()
        assert not hand.get_health().polling_active


@pytest.mark.parametrize(
    "plan",
    [
        PollingPlan(force_hz=20),
        PollingPlan(force_fn_hz=20, force_ft_hz=10, force_fd_hz=10, force_px_hz=5),
    ],
    ids=["default_without_fns", "four_shared_fields"],
)
def test_tashan_polling_learns_four_fields_and_keeps_one_physical_schedule(plan):
    script = O30DeviceScript(sensor_variant="TASHAN_GATHER")
    hand = HandDevice(model="O30", side="right", transport=ScriptedO30Transport(script))
    with closing(hand.open()):
        assert hand._get_profile().force_field("fns").supported is None
        hand.start_polling(plan)
        deadline = monotonic() + 1
        while (
            hand.get_snapshot().force is None
            or hand.get_snapshot().force.meta.sequence < 2
        ):
            assert monotonic() < deadline
            previous = hand.get_snapshot()
            hand.wait_for_snapshot(previous, timeout=0.01)
        force = hand.get_snapshot().force
        assert tuple(field.name for field in force.fields) == ("fn", "ft", "fd", "px")
        assert native_sample(force).status("fns") == "unsupported"
        assert all(field.meta.sequence == force.meta.sequence for field in force.fields)
        health = hand.get_health()
        assert health.connected and health.polling_active
        fields = {field.field: field for field in health.force_fields}
        for name in ("fn", "ft", "fd", "px"):
            assert fields[name].supported
            assert native_sample(fields[name]).query_channel == "force"
            assert fields[name].query_hz == 20
        assert not fields["fns"].supported
        assert fields["fns"].achieved_hz == 0

        # Use a deterministic scheduler to verify de-duplication, without
        # asserting wall-clock throughput against an immediate-response fake.
        capabilities = hand._get_profile()
        assert resolve_poll_rates(plan, capabilities) == {TelemetrySemantic.FORCE: 20}
        scheduler = PollScheduler(capabilities)
        scheduler.replace(plan, now=0)
        assert scheduler.take_due(now=0) is TelemetrySemantic.FORCE
        assert scheduler.take_due(now=0) is None
        scheduler.mark_completed(
            TelemetrySemantic.FORCE, now=0.01, requested_by_poll=True
        )
        assert scheduler.take_due(now=0.049) is None
        assert scheduler.take_due(now=0.05) is TelemetrySemantic.FORCE
        assert scheduler.take_due(now=0.05) is None
        hand.stop_polling()
        assert not hand.get_health().polling_active


def test_force_metrics_refresh_counts_without_rebuilding_descriptor_intent(monkeypatch):
    scheduler = PollScheduler(independent_fields())
    scheduler.replace(PollingPlan(force_fn_hz=20, force_fns_hz=10), now=0)
    first = {field.field: field for field in scheduler.force_metrics(now=1)}
    scheduler.mark_completed(TelemetrySemantic.FORCE, now=1, requested_by_poll=True)

    def unexpected_projection(_self):
        pytest.fail("unchanged diagnostics must reuse the descriptor projection")

    monkeypatch.setattr(
        DeviceCapabilities, "force_fields", property(unexpected_projection)
    )
    second = {field.field: field for field in scheduler.force_metrics(now=2)}
    assert first["fn"].achieved_hz == 0
    assert second["fn"].requested_hz == second["fn"].query_hz == 20
    assert second["fn"].achieved_hz == 0.5
    assert second["fns"].requested_hz == second["fns"].query_hz == 10
    assert second["fns"].achieved_hz == 0


def test_force_metric_intent_follows_plan_stop_restart_and_reconfiguration():
    caps = independent_fields()
    scheduler = PollScheduler(caps)
    plan = PollingPlan(force_fn_hz=20, force_fns_hz=10)
    scheduler.replace(plan, now=0)
    scheduler.force_metrics(now=0)
    scheduler.replace(PollingPlan(force_fn_hz=30), now=1)
    fields = {field.field: field for field in scheduler.force_metrics(now=2)}
    assert fields["fn"].requested_hz == fields["fn"].query_hz == 30
    assert fields["fns"].requested_hz == fields["fns"].query_hz == 0

    scheduler.stop()
    assert all(
        field.requested_hz == field.query_hz == 0
        for field in scheduler.force_metrics(now=3)
    )
    scheduler.replace(plan, now=3)
    assert (
        next(
            field for field in scheduler.force_metrics(now=4) if field.field == "fns"
        ).query_hz
        == 10
    )
    scheduler.stop()
    scheduler.reconfigure(get_declared_capabilities("o30", side="left"))
    assert (
        next(
            field for field in scheduler.force_metrics(now=5) if field.field == "xyz"
        ).supported
        is None
    )


def test_force_metric_cache_follows_descriptor_and_firmware_support():
    from .test_o30_yuanchu_force import YuanChuScript, make_hand

    with closing(make_hand(YuanChuScript()).open()) as hand:
        scheduler = PollScheduler(hand._get_profile())
        scheduler.replace(PollingPlan(force_hz=30), now=0)
        assert all(field.supported is None for field in scheduler.force_metrics(now=0))
        hand.get_force(timeout=1)
        caps = hand._get_profile()
        scheduler.observe_force_capabilities(caps)
        scheduler.mark_completed(
            TelemetrySemantic.FORCE, now=0.1, requested_by_poll=True
        )
        fields = {field.field: field for field in scheduler.force_metrics(now=1)}
        assert fields["xyz"].supported and fields["xyz"].achieved_hz == 1
        assert fields["fn"].supported is False and fields["fn"].requested_hz == 0

        scheduler.disable_firmware_unsupported(
            TelemetrySemantic.FORCE,
            replace(caps, firmware_unsupported_telemetry=(TelemetrySemantic.FORCE,)),
        )
        fields = scheduler.force_metrics(now=2)
        assert all(field.supported is False for field in fields)
        assert all(field.query_hz == field.achieved_hz == 0 for field in fields)


def test_descriptor_projection_does_not_block_due_checks_or_cache_a_replaced_plan(
    monkeypatch,
):
    scheduler = PollScheduler(independent_fields())
    scheduler.replace(PollingPlan(angles_hz=1000, force_fn_hz=20), now=0)
    entered, release = Event(), Event()
    projection = DeviceCapabilities.force_fields.fget
    results = []

    def delayed_projection(caps):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
        return projection(caps)

    monkeypatch.setattr(
        DeviceCapabilities, "force_fields", property(delayed_projection)
    )
    reader = Thread(target=lambda: results.append(scheduler.force_metrics(now=1)))
    reader.start()
    try:
        assert entered.wait(1)
        assert (
            scheduler.take_due_channel(TelemetrySemantic.ANGLES, now=0)
            is TelemetrySemantic.ANGLES
        )
        scheduler.replace(PollingPlan(force_fn_hz=30), now=1)
    finally:
        release.set()
        reader.join(2)
    assert not reader.is_alive() and len(results) == 1
    old = next(field for field in results[0] if field.field == "fn")
    assert old.requested_hz == old.query_hz == 20
    new = next(field for field in scheduler.force_metrics(now=2) if field.field == "fn")
    assert new.requested_hz == new.query_hz == 30
