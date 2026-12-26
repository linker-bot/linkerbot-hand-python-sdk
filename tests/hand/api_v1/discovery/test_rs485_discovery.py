"""Read-only register profile recognition, using actual serial frame parsing."""

from contextlib import ExitStack, closing
from dataclasses import replace
from functools import partial

import pytest

from linkerbot_hand import (
    DeviceConfig,
    DiscoveryChannel,
    DiscoveryConfig,
    IdentityMismatchError,
    IncompleteIdentityError,
    RS485DiscoveryConfig,
    RS485DiscoverySource,
    TransportKind,
    TransportSpec,
    ValidationError,
    discover_hands,
)
from linkerbot_transport.modbus import ModbusRTUTransport, crc16

from ..runtime.test_l6_modbus import L6Slave
from ..runtime.test_l20_modbus import RegisterSlave
from ..runtime.test_o6_modbus import O6Slave

# These peers stage serial bytes in write(), but the RTU worker publishes
# their responses asynchronously. The logical fixture's immediate queue
# read can time out before that worker has had a chance to publish.
pytestmark = pytest.mark.parametrize("discovery_clock", ("real",), indirect=True)

CONFIG = DiscoveryConfig(
    backends=("rs485",),
    response_timeout_s=0.1,
    send_timeout_s=0.1,
    inter_request_delay_s=0,
    rs485=RS485DiscoveryConfig(slave_ids=(1, 39, 40)),
)


def _l20():
    slave = RegisterSlave()
    data = b"LHT20-011-253-R-B-1-D".ljust(22, b"\0")
    slave.inputs[1][212:223] = [
        int.from_bytes(data[i : i + 2], "little") for i in range(0, 22, 2)
    ]
    return slave


class Source:
    def __init__(self, factories):
        self.factories = factories
        self.sessions = []
        self.serial_factories = {}

    def list_channels(self, config):
        channels = []
        for name in self.factories:
            transport = self.create_transport_for(name)
            recipe = TransportSpec(
                "rs485",
                name,
                TransportKind.RS485,
                115200,
                None,
                partial(self.create_transport_for, name),
                transport.pool_key,
            )
            channels.append(
                DiscoveryChannel(
                    "rs485",
                    name,
                    TransportKind.RS485,
                    nominal_bitrate=115200,
                    supports_classic=False,
                    supports_fd=False,
                    transport_specs=(recipe,),
                )
            )
        return tuple(channels)

    def create_transport(self, channel, wire):
        assert wire is TransportKind.RS485
        return self.create_transport_for(channel.name)

    def create_transport_for(self, name):
        if name not in self.serial_factories:
            self.serial_factories[name] = self._serial_factory(name)
        return ModbusRTUTransport(
            name,
            serial_factory=self.serial_factories[name],
            late_response_guard_s=0.005,
        )

    def _serial_factory(self, name):
        def factory(_):
            slave = self.factories[name]()
            original = slave.write

            def write(data):
                unit, fc = data[:2]
                address = int.from_bytes(data[2:4], "big")
                count = int.from_bytes(data[4:6], "big")
                # These tests emulate documented register spaces. Some real
                # devices return zero for other spaces; ambiguity tests below
                # explicitly exercise that more permissive firmware behavior.
                bank = slave.inputs.get(unit)
                if bank is None:
                    return len(data)
                if fc == 4 and address + count > len(bank):
                    response = bytes((unit, 0x84, 2))
                    with slave.lock:
                        slave.buffer.extend(
                            response + crc16(response).to_bytes(2, "little")
                        )
                    return len(data)
                return original(data)

            slave.write = write
            self.sessions.append(slave)
            return slave

        return factory


def test_three_hands_are_discovered_at_their_ids_then_open_with_the_same_api():
    source = Source({"serial0": L6Slave, "serial1": _l20, "serial2": O6Slave})
    report = discover_hands(CONFIG, source=source)
    assert not report.failures
    assert set(report.named_candidates()) == {"l6l", "l6r", "o6l", "o6r", "l20r"}
    assert all(s.closed for s in source.sessions)
    for slave in source.sessions:
        requests = slave.writes if isinstance(slave, RegisterSlave) else slave.requests
        assert all(fc == 4 for _, fc, _, _ in requests)
        assert all(address in (30, 154, 200) for _, _, address, _ in requests)
    with ExitStack() as stack:
        for candidate in report.verified_candidates:
            device = candidate.create_hand_device(
                config=DeviceConfig(transaction_timeout_s=0.05)
            )
            stack.enter_context(closing(device.open()))
            assert device.get_angles(timeout=1).meta.sequence > 0
            assert device.get_device_info(timeout=1).side == candidate.side
            assert device._get_profile().identity.verified
    assert all(s.closed for s in source.sessions)


def test_automatic_scan_reaches_last_valid_slave_without_an_address_list(monkeypatch):
    from linkerbot_hand.discovery import _modbus
    from linkerbot_transport import TimeoutError as TransportTimeout

    slave = L6Slave()
    reads = []

    def read(_transport, address, start, count, _config):
        reads.append((address, start))
        if address != 247 or start != 154:
            raise TransportTimeout("no response")
        return tuple(slave.inputs[40][start : start + count])

    monkeypatch.setattr(_modbus, "_read", read)
    report = discover_hands(
        replace(CONFIG, rs485=RS485DiscoveryConfig()),
        source=Source({"serial0": L6Slave}),
    )
    assert report.require_one().address.node_id == 247
    assert {address for address, _ in reads} == set(range(1, 248))
    assert list(dict.fromkeys(address for address, _ in reads))[:3] == [1, 39, 40]
    assert all(start in (30, 154, 200) for _, start in reads)
    assert not report.failures


def test_wrong_direction_values_and_259_do_not_identify_a_six_axis_hand():
    def malformed():
        slave = RegisterSlave()
        slave.inputs[1][30:45] = [6, 4, 1, 2, 3, 0] + [0] * 9
        slave.inputs[1][154:164] = [6, 3, 1, 2, 3, 128, 2, 4, 5, 1]
        slave.inputs[1][259] = ord("L")
        return slave

    source = Source({"serial0": malformed})
    report = discover_hands(
        replace(CONFIG, rs485=RS485DiscoveryConfig(slave_ids=(1,))), source=source
    )
    assert not report.candidates and not report.failures
    assert all(s.closed for s in source.sessions)


def test_conflicting_direction_layouts_return_partial_and_refuse_construction():
    def ambiguous():
        slave = _l20()
        slave.inputs[1][30:45] = [6, 4, 8, 3, 1, ord("L"), 3, 0, 0, 3, 1, 3, 0, 4, 1]
        slave.inputs[1][154:164] = [6, 3, 1, 4, 1, ord("L"), 2, 4, 5, 1]
        return slave

    report = discover_hands(
        replace(CONFIG, rs485=RS485DiscoveryConfig(slave_ids=(1,))),
        source=Source({"serial0": ambiguous}),
    )
    assert not report.verified_candidates
    (candidate,) = report.partial_candidates
    assert candidate.problems[0].code == "ambiguous_modbus_profile"
    assert all(model in candidate.problems[0].message for model in ("L6", "O6", "L20"))
    with pytest.raises(IncompleteIdentityError):
        candidate.create_hand_device()


def test_discovery_cannot_accept_a_profile_before_competitors_checked_within_budget():
    source = Source({"serial0": L6Slave})
    report = discover_hands(replace(CONFIG, total_timeout_s=0.001), source=source)
    assert any(f.code == "scan_timeout" for f in report.failures), report.failures
    assert not report.candidates and all(s.closed for s in source.sessions)


def test_rs485_recipe_preserves_settings_and_deduplicates_port_aliases(tmp_path):
    actual = tmp_path / "ttyUSB0"
    actual.touch()
    alias = tmp_path / "by-path"
    alias.symlink_to(actual)
    config = DiscoveryConfig(
        rs485=RS485DiscoveryConfig(ports=(str(actual), str(alias)), baudrate=921600)
    )
    channels = RS485DiscoverySource().list_channels(config)
    assert len(channels) == 1 and channels[0].probe_protocols == (TransportKind.RS485,)
    (recipe,) = channels[0].transport_specs
    transport = recipe.create_transport()
    assert transport.serial_config.baudrate == 921600
    assert transport.pool_key == recipe.connection_key
    assert not transport.get_health().connected


def test_discovered_identity_is_rechecked_before_baseline_on_device_replacement():
    source = Source({"serial0": L6Slave})
    report = discover_hands(CONFIG, source=source)
    candidate = report.named_candidates()["l6l"]

    def replaced():
        slave = L6Slave()
        slave.inputs[40][156] = 99
        return slave

    source.factories["serial0"] = replaced
    hand = candidate.create_hand_device()
    try:
        with pytest.raises(IdentityMismatchError):
            hand.open()
        assert source.sessions[-1].requests == [(40, 4, 154, 10)]
    finally:
        hand.close()
    assert all(slave.closed for slave in source.sessions)


def test_failed_probe_close_retains_retryable_cleanup():
    source = Source({"serial0": L6Slave})
    original_create = source.create_transport
    transport = None
    fail_close = True

    def create(channel, wire):
        nonlocal transport
        transport = original_create(channel, wire)
        original_close = transport.close

        def close():
            if fail_close:
                raise RuntimeError("emulated close failure")
            original_close()

        transport.close = close
        return transport

    source.create_transport = create
    report = discover_hands(CONFIG, source=source)
    (failure,) = report.failures
    assert failure.operation == "close_modbus_probe_transport"
    assert failure.cleanup is not None
    fail_close = False
    failure.cleanup()
    assert transport is not None and not transport.get_health().connected
    assert all(slave.closed for slave in source.sessions)


@pytest.mark.parametrize(
    "options",
    [
        {"slave_ids": (0,)},
        {"slave_ids": (248,)},
        {"slave_ids": (True,)},
        {"slave_ids": (1, 1)},
        {"ports": ()},
        {"ports": ("",)},
        {"baudrate": True},
    ],
)
def test_rs485_options_validate_before_opening_ports(options):
    with pytest.raises(ValidationError):
        RS485DiscoveryConfig(**options)
