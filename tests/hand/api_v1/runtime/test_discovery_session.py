"""Drive discovery through real native sessions, with only the device end scripted."""

import os
import select
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import asdict, replace
from threading import Event
from uuid import uuid4

import pytest

from linkerbot_hand import (
    DiscoveryChannel,
    DiscoveryConfig,
    DiscoveryStatus,
    HandSide,
    IdentityMismatchError,
    IncompleteIdentityError,
    RS485DiscoveryConfig,
    TransportKind,
    discover_hands,
)
from linkerbot_hand.discovery._classic_routes import classic_discovery_route_key
from linkerbot_hand.discovery.rs485 import RS485DiscoverySource
from linkerbot_hand.protocols.l30 import codec
from linkerbot_hand.protocols.l30.framing import ACCESS_READ, build_can_id
from linkerbot_transport import CANRouteKey, _native
from linkerbot_transport.can import CANTransport
from linkerbot_transport.modbus import ModbusRTUTransport
from linkerbot_transport.rs485 import SerialConfig

from .a30_fake import A30DeviceScript, ScriptedA30Transport
from .classic_can_fake import ScriptedClassicCANTransport, make_script
from .hop_six_fake import HOPSixScript
from .native_can_fake import _fd_bus
from .o30_canfd_fake import O30DeviceScript
from .o30_classic_fake import ClassicO30Transport
from .test_l30_auto import MixedBus
from .test_native_can import _virtual_peer


class _Wire:
    def __init__(self, name, kind, factory):
        self.factory = factory
        self.channel = DiscoveryChannel(
            "socketcan",
            name,
            kind,
            1_000_000,
            None,
            probe_protocols=(kind,),
        )

    def list_channels(self, config):
        return (self.channel,)

    def create_transport(self, channel, wire_protocol):
        assert channel == self.channel and wire_protocol is channel.kind
        return self.factory()


def test_discovered_classic_endpoint_rechecks_identity(monkeypatch):
    name = "scan-" + uuid4().hex
    script = make_script("L6", HandSide.LEFT)
    source = _Wire(
        name,
        TransportKind.CAN,
        lambda: CANTransport(
            name,
            "virtual",
            route_key_of=classic_discovery_route_key,
        ),
    )
    with _virtual_peer(name, monkeypatch, ScriptedClassicCANTransport(script)):
        report = discover_hands(DiscoveryConfig(response_timeout_s=0.04), source=source)
        assert not report.failures
        candidate = report.require_one()
        assert isinstance(candidate._native_candidate, _native.HandDiscoveryCandidate)
        assert "_native_candidate" not in asdict(candidate)
        copy = replace(candidate)
        assert not hasattr(copy, "_native_candidate")
        assert candidate.identity.fingerprint == script.product_code
        with closing(candidate.create_hand_device().open()) as hand:
            assert isinstance(hand._runtime._device, _native.HandRuntime)
            assert hand.get_angles(timeout=1).raw == script.readings[1]
        script.product_code = script.product_code.replace("077", "088")
        for endpoint in (candidate, copy):
            with (
                closing(endpoint.create_hand_device()) as changed,
                pytest.raises(IdentityMismatchError),
            ):
                changed.open()


def test_attached_classic_scan_reports_mixed_legacy_and_hop(monkeypatch):
    name = "scan-mixed-" + uuid4().hex
    legacy = make_script("L6", HandSide.LEFT)
    hop = O30DeviceScript(request_id=2, response_id=0x402)
    peer = ClassicO30Transport(hop)
    send = peer.send

    def send_to_both(message):
        for reply in legacy.respond(message):
            peer.emit(reply)
        return send(message)

    monkeypatch.setattr(peer, "send", send_to_both)
    source = _Wire(name, TransportKind.CAN, lambda: CANTransport(name, "virtual"))
    with _virtual_peer(name, monkeypatch, peer):
        report = discover_hands(
            DiscoveryConfig(response_timeout_s=0.04, hop_request_ids=(2,)),
            source=source,
        )
    assert not report.failures
    assert {candidate.model for candidate in report.verified_candidates} == {
        "L6",
        "O30",
    }
    assert all(
        isinstance(candidate._native_candidate, _native.HandDiscoveryCandidate)
        for candidate in report.candidates
    )
    assert not hop.command_messages and not legacy.command_payloads


@pytest.mark.parametrize("broadcast", [True, False])
@pytest.mark.parametrize(
    "model,side,brs",
    [
        ("O6", HandSide.RIGHT, False),
        ("O6B", HandSide.LEFT, False),
        ("O6B", HandSide.LEFT, True),
    ],
)
def test_native_hop_discovery_preserves_order_and_endpoint(broadcast, model, side, brs):
    script = HOPSixScript("O6", side=side, request_id=2)
    if model == "O6B":
        script.device_uid = "LHO6B-01.4-0006-L-B-3-A"
    product = script.device_uid if model == "O6B" else script.product_model
    ids = (0x7FF, 0x027, 0x028, 0x001, 0x002)

    def respond(request):
        if broadcast and request.arbitration_id == ids[0]:
            request = replace(request, arbitration_id=script.request_id)
        return script.respond(request)

    with _fd_bus([CANRouteKey(i, False) for i in ids], respond) as (transport, wire):
        source = _Wire("fd-test", TransportKind.CAN_FD, lambda: transport)
        report = discover_hands(
            DiscoveryConfig(response_timeout_s=0.04, l30_node_ids=(1,), hop_brs=brs),
            source=source,
        )
        assert not report.failures
        candidate = report.require_one()
        assert isinstance(candidate._native_candidate, _native.HandDiscoveryCandidate)
        assert candidate.identity.model == model and candidate.address.request_id == 2
        assert candidate.identity.side is side
        assert candidate.identity.product_code == product
        assert candidate.identity.serial_number == script.device_uid
        assert candidate.hop_brs is brs
        assert tuple(dict.fromkeys(m.arbitration_id for m in wire)) == (
            (0x7FF, 2) if broadcast else ids
        )
        with closing(candidate.create_hand_device().open()) as hand:
            assert isinstance(hand._runtime._device, _native.HandRuntime)
            assert hand.get_device_info(timeout=1).product_code == product
            assert hand.get_angles(timeout=1).raw == (10, 5, 11, 12, 13, 14)
        assert all(m.frame_type == (0x0C if brs else 0x04) for m in wire)


@pytest.mark.parametrize("native", [True, False], ids=["native", "custom"])
def test_a30_ind_missing_side_and_optional_fields_preserve_wire_evidence(native):
    class IndustrialA30(A30DeviceScript):
        def _identity_object(self, main_index):
            data = super()._identity_object(main_index)
            if main_index != 0x41:
                return data
            # FW 1.1.3 reports an ASCII space and NUL padding at SI 0x69.
            return data[:0x69] + b" " + bytes(15) + data[0x79:]

    script = IndustrialA30(
        product_model="A30_Ind.",
        device_uid="NONE",
        reported_side=None,
        application_version="1.1.3",
        protocol_version="0.0.5",
        request_id=1,
        response_id=0x401,
    )
    bus = (
        _fd_bus([CANRouteKey(1, False)], script.respond)
        if native
        else nullcontext((ScriptedA30Transport(script), None))
    )
    with bus as (transport, _):
        report = discover_hands(
            DiscoveryConfig(
                response_timeout_s=0.04, l30_node_ids=(1,), hop_request_ids=(1,)
            ),
            source=_Wire("fd-test", TransportKind.CAN_FD, lambda: transport),
        )
        assert not report.failures
        candidate = report.require_one(allow_partial=True)
        assert candidate.status is DiscoveryStatus.PARTIAL
        assert candidate.model == "A30" and candidate.side is None
        assert [p.code for p in candidate.problems] == ["missing_side"]
        assert candidate.identity.product_code == "A30_Ind."
        assert candidate.identity.serial_number is None
        assert candidate.identity.pcb_version is None
        assert candidate.identity.raw_identity == script._identity_object(0x41)
        with pytest.raises(IncompleteIdentityError):
            candidate.create_hand_device()
        with closing(candidate.create_hand_device(side="right").open()) as hand:
            for info in (
                hand.get_snapshot().device_info,
                hand.get_device_info(timeout=1),
            ):
                assert info.side is HandSide.RIGHT and info.reported_side is None
                assert info.product_code == "A30_Ind."
                assert info.serial_number is info.pcb_version is None
                assert info.raw_identity == candidate.identity.raw_identity
                assert info.firmware_version.text == "1.1.3"
            assert len(hand.get_angles(timeout=1).raw) == 21
        # Neither a native candidate nor a copy reconstructed from its
        # fingerprint may follow a replacement at the same CAN address.
        script.device_uid = "new-device-uid"
        for pinned in (candidate, replace(candidate)):
            with (
                closing(pinned.create_hand_device(side="right")) as changed,
                pytest.raises(IdentityMismatchError),
            ):
                changed.open()
        assert not script.command_messages


@pytest.mark.parametrize("torque", [True, False])
def test_native_l30_scan_and_reopen_same_node(torque):
    bus = MixedBus()
    bus.torque_control, bus.current_limit = torque, not torque
    node = 6 if torque else 1
    ids = (
        (0x006C3000, 0x006C1000, 0x006C0000, 0x00601000, 0x00635000)
        if torque
        else tuple(
            build_can_id(
                access=ACCESS_READ,
                parent=p,
                subcommand=s,
                destination_id=node,
                source_id=0,
            )
            for p, s in (
                (codec.PARENT_CONFIG, codec.SUB_DEVICE_INFO),
                (codec.PARENT_CONFIG, codec.SUB_PRODUCT_CODE),
                (codec.PARENT_QUERY, codec.SUB_POSITION),
                (codec.PARENT_QUERY, codec.SUB_FAULT),
            )
        )
    )
    with _fd_bus([CANRouteKey(i, True) for i in ids], bus.respond) as (transport, _):
        report = discover_hands(
            DiscoveryConfig(
                response_timeout_s=0.04, l30_node_ids=(node,), hop_request_ids=(1,)
            ),
            source=_Wire("l30-fd", TransportKind.CAN_FD, lambda: transport),
        )
        assert not report.failures
        candidate = report.require_one()
        assert isinstance(candidate._native_candidate, _native.HandDiscoveryCandidate)
        assert candidate.address.node_id == node
        assert candidate.reported_side is (HandSide.RIGHT if torque else HandSide.LEFT)
        with closing(candidate.create_hand_device().open()) as hand:
            assert isinstance(hand._runtime._device, _native.HandRuntime)
            assert hand.get_angles(timeout=1).raw == (
                (60,) * 17 if torque else tuple(range(100, 117))
            )
        assert not bus.command_messages


@pytest.mark.skipif(os.name != "posix", reason="requires a pseudo terminal")
@pytest.mark.parametrize("custom_line", [False, True])
def test_rs485_scan_reads_only_and_shares_an_open_line(tmp_path, custom_line):
    import pty

    master, slave = pty.openpty()
    port = os.ttyname(slave)
    alias = tmp_path / "serial-alias"
    alias.symlink_to(port)
    stop = Event()
    updated_firmware = Event()
    replaced_hand = Event()
    reads = []

    def serve():
        buffer = bytearray()
        while not stop.is_set():
            if not select.select([master], [], [], 0.02)[0]:
                continue
            buffer += os.read(master, 256)
            while len(buffer) >= 8:
                message = bytes(buffer[:8])
                del buffer[:8]
                unit, function, address, count = struct.unpack(">BBHH", message[:6])
                assert function in (3, 4)
                assert _native.modbus_crc(message[:-2]) == int.from_bytes(
                    message[-2:], "little"
                )
                reads.append((unit, address))
                words = {
                    154: [
                        6,
                        3,
                        9 if replaced_hand.is_set() else 1,
                        4,
                        1,
                        ord("L"),
                        2,
                        4,
                        6 if updated_firmware.is_set() else 5,
                        1,
                    ],
                    0: [1, 3, 5, 7, 9, 11],
                }.get(address, [0] * count)
                reply = bytes((unit, function, 2 * count)) + struct.pack(
                    f">{count}H", *words
                )
                os.write(
                    master, reply + _native.modbus_crc(reply).to_bytes(2, "little")
                )

    class ConfiguredLine(RS485DiscoverySource):
        def __init__(self, gap):
            self.gap = gap

        def enumerate_channels(self, config):
            result = super().enumerate_channels(config)
            return replace(
                result,
                channels=tuple(replace(c, transport_specs=()) for c in result.channels),
            )

        def create_transport(self, channel, wire_protocol):
            assert wire_protocol is TransportKind.RS485
            return ModbusRTUTransport(
                SerialConfig(
                    channel.name[6:], baudrate=9600, stopbits=2, write_timeout_s=0.07
                ),
                inter_frame_s=self.gap,
                late_response_guard_s=0.13,
                bus_acquire_timeout_s=0.35,
            )

    def discover(unit, path=port, *, conflict=False):
        report = discover_hands(
            DiscoveryConfig(
                backends=("rs485",),
                total_timeout_s=2,
                rs485=RS485DiscoveryConfig(
                    ports=(str(path),), baudrate=9600, slave_ids=(unit,)
                ),
            ),
            source=ConfiguredLine(0.006 if conflict else 0.005)
            if custom_line
            else None,
        )
        if conflict:
            assert not report.candidates
            (error,) = report.failures
            assert "different serial settings" in error.message
            return None
        assert not report.failures
        candidate = report.require_one()
        assert isinstance(candidate._native_candidate, _native.HandDiscoveryCandidate)
        assert candidate.address.node_id == unit and candidate.model == "L6"
        return candidate

    try:
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(serve)
            try:
                candidate = discover(1)
                updated_firmware.set()
                with closing(candidate.create_hand_device().open()) as first:
                    assert isinstance(first._runtime._device, _native.HandRuntime)
                    info = first.get_device_info(timeout=1)
                    assert info.reported_side is HandSide.LEFT
                    assert info.protocol_name == "modbus_rtu"
                    assert info.serial_number_parts == (1, 4, 1)
                    assert info.degrees_of_freedom == 6
                    assert info.identification_method == "modbus_direction_register:159"
                    assert info.hand_version.major == 3
                    assert info.firmware_version.text == "2.4.6"
                    assert info.firmware_version.raw == b"\x00\x02\x00\x04\x00\x06"
                    cached = first.get_snapshot().device_info
                    assert cached.firmware_version == info.firmware_version
                    assert cached.serial_number_parts == info.serial_number_parts
                    assert info.microcontroller_uid is None
                    if custom_line:
                        discover(247, alias, conflict=True)
                    assert discover(247, alias).side is HandSide.LEFT
                    assert first.get_angles(timeout=1).raw == (1, 3, 5, 7, 9, 11)
                    assert (247, 154) in reads
                replaced_hand.set()
                before = len(reads)
                with (
                    closing(candidate.create_hand_device()) as replacement,
                    pytest.raises(IdentityMismatchError),
                ):
                    replacement.open()
                assert reads[before:] == [(1, 154)]
            finally:
                stop.set()
                worker.result(timeout=2)
    finally:
        os.close(master)
        os.close(slave)
