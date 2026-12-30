"""Missing register groups exercised through the public facade and byte parser."""

from contextlib import closing

import pytest

from linkerbot_hand import (
    CommandFamily,
    CommandStage,
    DataOrigin,
    PollingPlan,
    ProtocolError,
    StallHoldTorqueSample,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_hand.protocols.l20.modbus import L20_LAYOUT
from tests.hand.api_v1.sample_contract import native_sample

from .test_l6_modbus import make_hand as l6_hand
from .test_l20_modbus import make_hand as l20_hand
from .test_o6_modbus import make_hand as o6_hand


@pytest.mark.parametrize(
    ("method", "fc", "address", "attribute"),
    [
        ("get_torques", 4, 60, "torques"),
        ("get_currents", 4, 150, "currents"),
        ("get_current_limits", 3, 150, "current_limits"),
        ("get_temperature_limits", 3, 120, "temperature_limits"),
        ("get_configured_angles", 3, 0, "configured_angles"),
        ("get_configured_torques", 3, 60, "configured_torques"),
    ],
)
def test_l20_reads_preserve_joint_order_and_configured_vs_measured_origin(
    method, fc, address, attribute
):
    hand, slave, _ = l20_hand()
    bank = slave.inputs if fc == 4 else slave.holding
    bank[1][address : address + 30] = list(range(30))
    with closing(hand.open()):
        sample = getattr(hand, method)(timeout=1)
        assert sample.raw == L20_LAYOUT.offsets
        assert getattr(hand.get_snapshot(), attribute).raw == sample.raw
        assert (
            getattr(hand.get_snapshot(), attribute).meta.sequence
            == sample.meta.sequence
        )
        assert slave.writes[-1] == (1, fc, address, 30)
        assert native_sample(sample).meta.origin is (
            DataOrigin.DEVICE_CONFIG_RESPONSE if fc == 3 else DataOrigin.DEVICE_RESPONSE
        )
        assert any(c.channel == attribute for c in hand.get_health().channels)


@pytest.mark.parametrize(
    ("method", "address"),
    [("set_torques", 60), ("set_temperature_limits", 120), ("set_current_limits", 150)],
)
def test_l20_writes_only_active_axes_and_ack_does_not_create_feedback(method, address):
    hand, slave, _ = l20_hand()
    values = tuple(range(100, 116))
    with closing(hand.open()):
        previous = hand.get_snapshot()
        handle = getattr(hand, method)(values)
        if method == "set_temperature_limits":
            assert handle.family is CommandFamily.TEMPERATURE_LIMIT
        assert handle.wait(1) is CommandStage.ACKNOWLEDGED
        assert tuple(slave.holding[1][address : address + 30]) == L20_LAYOUT.encode(
            values
        )
        assert slave.writes[-1] == (1, 16, address, 30)
        assert hand.get_snapshot().snapshot_sequence == previous.snapshot_sequence
        count = len(slave.writes)
        for invalid in ((True,) * 16, (256,) * 16, (1,) * 15):
            with pytest.raises(ValidationError):
                getattr(hand, method)(invalid)
        assert len(slave.writes) == count


def test_l6_stall_hold_current_is_distinct_from_measured_current_at_the_same_address():
    hand, slave, _ = l6_hand()
    with closing(hand.open()):
        assert (
            hand.set_stall_hold_torques((128,) * 6).wait(1) is CommandStage.ACKNOWLEDGED
        )
        sample = hand.get_stall_hold_torques(timeout=1)
        assert isinstance(sample, StallHoldTorqueSample) and sample.raw == (128,) * 6
        assert native_sample(sample).meta.origin is DataOrigin.DEVICE_CONFIG_RESPONSE
        assert hand.get_snapshot().stall_hold_torques.raw == sample.raw
        assert hand.get_currents(timeout=1).raw == tuple(range(30, 36))
        assert slave.requests[-2:] == [(40, 3, 30, 6), (40, 4, 30, 6)]
        with pytest.raises(UnsupportedOperationError):
            hand.set_stall_hold_currents((128,) * 6)


def test_l20_scalar_tactile_uses_own_queries_and_does_not_apply_other_models_sentinels():
    hand, slave, _ = l20_hand()
    slave.inputs[1][180:200] = [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        127,
        128,
        254,
        255,
        0,
        11,
        12,
        13,
        14,
        15,
    ]
    with closing(hand.open()):
        start = len(slave.writes)
        sample = hand.get_force("fns", "fts", "fds", "px", timeout=1)
        assert slave.writes[start:] == [
            (1, 4, address, 5) for address in (180, 185, 190, 195)
        ]
        assert sample.fns.raw == ((1,), (2,), (3,), (4,), (5,))
        assert sample.fds.raw == ((127,), (128,), (254,), (255,), (0,))
        assert sample.fds.valid_values is None
        assert sample.fn is None
        assert sample.px.raw[-1] == (15,)
        assert (
            sample.meta.sequence > 0
            and hand.get_snapshot().force.px.raw == sample.px.raw
        )
        assert all(field.units == ("count",) * 5 for field in sample.fields)


def test_l20_clear_faults_preserves_reserved_slots_and_rejects_removed_maintenance():
    hand, slave, transport = l20_hand()
    for method in (
        "get_modbus_configuration",
        "set_modbus_slave_id",
        "set_modbus_password",
        "set_modbus_uid",
        "erase_position_calibration",
    ):
        assert not hasattr(hand, method)
    assert not hand._get_profile().operations.save_parameters
    with closing(hand.open()):
        start = len(slave.writes)
        assert hand.clear_faults().wait(1) is CommandStage.ACKNOWLEDGED
        assert slave.writes[start:] == [(1, 16, 90, 30)]
        assert tuple(slave.holding[1][90:120]) == L20_LAYOUT.encode((1,) * 16)
        start = len(slave.writes)
        for operation in (hand.calibrate, hand.save_parameters):
            with pytest.raises(UnsupportedOperationError):
                operation()
        assert len(slave.writes) == start
        assert slave.holding[1][180:198] == [0] * 18
        assert transport.get_health().connected and not slave.closed
        assert hand.get_angles(timeout=1).meta.sequence > 0


@pytest.mark.parametrize(
    "factory", (l20_hand, l6_hand, o6_hand), ids=("L20", "L6", "O6")
)
def test_baudrate_changes_are_unsupported_without_traffic_or_connection_changes(
    factory,
):
    hand, slave, transport = factory()
    requests = slave.writes if factory is l20_hand else slave.requests
    with pytest.raises(UnsupportedOperationError, match="set_modbus_baudrate"):
        hand.set_modbus_baudrate(115200)
    assert not requests
    with closing(hand.open()):
        start = len(requests)
        for value in (115200, 921600, 4000000, 0, True):
            with pytest.raises(UnsupportedOperationError, match="set_modbus_baudrate"):
                hand.set_modbus_baudrate(value)
        assert len(requests) == start
        hand.start_polling(PollingPlan())
        with pytest.raises(UnsupportedOperationError, match="set_modbus_baudrate"):
            hand.set_modbus_baudrate(115200)
        assert len(requests) == start
        assert transport.get_health().connected and not slave.closed
        hand.stop_polling()
        assert hand.get_angles(timeout=1).meta.sequence > 0


def test_custom_register_backend_keeps_original_constructor_and_addresses():
    from linkerbot_hand.protocols.modbus import (
        JointRegisterLayout,
        MatrixRegisterLayout,
        ModbusRegisterBackend,
    )

    backend = ModbusRegisterBackend(
        slave_id=7,
        layout=JointRegisterLayout(3, (2, 0)),
        command_addresses={},
        telemetry_addresses={},
        response_timeout_s=0.4,
    )
    tx = backend.matrix_transaction(MatrixRegisterLayout(501, 504, 10))
    (select,) = tx.request_messages
    assert (select.slave_id, select.address, select.values) == (7, 501, (1,))
    (read,) = tx.next_transaction.request_messages
    assert (read.function, read.address, read.count) == (4, 504, 12)


def test_l20_modbus_fault_mask_rejects_invalid_active_slot_before_publication():
    hand, slave, _ = l20_hand()
    with closing(hand.open()):
        previous = hand.get_faults(timeout=1)
        slave.inputs[1][90 + L20_LAYOUT.offsets[0]] = 256
        with pytest.raises(ProtocolError, match="byte mask"):
            hand.get_faults(timeout=1)
        assert hand.get_snapshot().fault_statuses == previous
