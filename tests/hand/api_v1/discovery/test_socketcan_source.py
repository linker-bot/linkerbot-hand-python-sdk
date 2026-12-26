"""Read-only SocketCAN discovery-source contract tests."""

from __future__ import annotations

import json

import pytest

from linkerbot_hand import (
    DiscoveryConfig,
    DiscoveryError,
    PlatformDiscoverySource,
    SocketCANDiscoverySource,
    TransportKind,
    discover_hands,
)
from linkerbot_hand.discovery import socketcan, sources
from linkerbot_transport.can import CANTransport
from linkerbot_transport.canfd import SocketCANFDTransport


def _link(
    name: str,
    *,
    mtu: int,
    up: bool = True,
    bitrate: int = 1_000_000,
    data_bitrate: int | None = None,
) -> dict[str, object]:
    info_data: dict[str, object] = {"bittiming": {"bitrate": bitrate}}
    if data_bitrate is not None:
        info_data["data_bittiming"] = {"bitrate": data_bitrate}
    return {
        "ifname": name,
        "mtu": mtu,
        "flags": ["UP", "LOWER_UP"] if up else ["NOARP"],
        "linkinfo": {"info_kind": "can", "info_data": info_data},
    }


def test_source_lists_only_active_can_links_and_preserves_bitrates() -> None:
    payload = json.dumps(
        [
            _link("can2", mtu=72, data_bitrate=5_000_000),
            _link("can0", mtu=16),
            _link("can1", mtu=16, up=False),
            {"ifname": "eth0", "mtu": 1500, "flags": ["UP"]},
        ]
    )
    source = SocketCANDiscoverySource(command_runner=lambda command: payload)

    channels = source.list_channels(DiscoveryConfig())

    assert tuple(channel.name for channel in channels) == ("can0", "can2")
    assert channels[0].kind is TransportKind.CAN
    assert channels[0].nominal_bitrate == 1_000_000
    assert channels[0].data_bitrate is None
    assert channels[1].kind is TransportKind.CAN_FD
    assert channels[1].data_bitrate == 5_000_000
    assert channels[1].probe_protocols == (TransportKind.CAN_FD, TransportKind.CAN)


def test_source_channel_filter_rejects_missing_or_down_links() -> None:
    payload = json.dumps([_link("can0", mtu=16), _link("can1", mtu=16, up=False)])
    source = SocketCANDiscoverySource(command_runner=lambda command: payload)

    with pytest.raises(DiscoveryError, match="not active"):
        source.list_channels(DiscoveryConfig(channels=("can1",)))


@pytest.mark.parametrize("platform_source", [False, True])
@pytest.mark.parametrize("selected", [None, ("can0",)])
def test_down_interface_is_reported_without_opening_transport(
    monkeypatch, platform_source, selected
) -> None:
    payload = json.dumps([_link("can0", mtu=16, up=False)])
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")
    monkeypatch.setattr(socketcan, "_run_command", lambda command: payload)
    source = (
        PlatformDiscoverySource() if platform_source else SocketCANDiscoverySource()
    )

    def unexpected_transport(*args):
        pytest.fail("DOWN interface must never be probed")

    monkeypatch.setattr(
        SocketCANDiscoverySource, "create_transport", unexpected_transport
    )
    report = discover_hands(
        DiscoveryConfig(backends=("socketcan",), channels=selected), source=source
    )

    assert not report.channels and not report.candidates
    assert len(report.failures) == 1
    failure = report.failures[0]
    assert failure.backend == "socketcan"
    assert failure.native_channel == "can0"
    assert failure.code == "interface_down"
    assert "DOWN" in failure.message and "UP" in failure.message


def test_bus_off_interface_is_not_probed(monkeypatch):
    item = _link("can3", mtu=72, data_bitrate=2_000_000)
    item["linkinfo"]["info_data"]["state"] = "BUS-OFF"
    source = SocketCANDiscoverySource(command_runner=lambda command: json.dumps([item]))

    def unexpected_transport(*args):
        pytest.fail("BUS-OFF interface must never be probed")

    monkeypatch.setattr(source, "create_transport", unexpected_transport)
    report = discover_hands(DiscoveryConfig(channels=("can3",)), source=source)
    assert not report.candidates
    assert [failure.code for failure in report.failures] == ["interface_bus_off"]


def test_selected_interface_omits_unrelated_down_interface(monkeypatch) -> None:
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")
    payload = json.dumps([_link("can0", mtu=16), _link("can1", mtu=16, up=False)])
    monkeypatch.setattr(socketcan, "_run_command", lambda command: payload)
    result = PlatformDiscoverySource().enumerate_channels(
        DiscoveryConfig(backends=("socketcan",), channels=("can0",))
    )
    assert tuple(channel.name for channel in result.channels) == ("can0",)
    assert not result.failures


def test_missing_interface_is_not_reported_as_down(monkeypatch) -> None:
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")
    monkeypatch.setattr(socketcan, "_run_command", lambda command: "[]")
    result = PlatformDiscoverySource().enumerate_channels(
        DiscoveryConfig(backends=("socketcan",), channels=("can0",))
    )
    assert not result.channels
    assert len(result.failures) == 1
    assert result.failures[0].code == "unavailable"


def test_down_interface_does_not_discard_active_links() -> None:
    payload = json.dumps([_link("can0", mtu=16, up=False), _link("can1", mtu=16)])
    result = SocketCANDiscoverySource(
        command_runner=lambda command: payload
    ).enumerate_channels(DiscoveryConfig())
    assert tuple(channel.name for channel in result.channels) == ("can1",)
    assert len(result.failures) == 1
    assert result.failures[0].native_channel == "can0"


@pytest.mark.parametrize("operstate", ["UNKNOWN", "DOWN"])
def test_admin_up_is_not_confused_with_operational_state(operstate) -> None:
    link = _link("can0", mtu=16)
    link["operstate"] = operstate
    result = SocketCANDiscoverySource(
        command_runner=lambda command: json.dumps([link])
    ).enumerate_channels(DiscoveryConfig())
    assert tuple(channel.name for channel in result.channels) == ("can0",)
    assert not result.failures


def test_transport_factories_are_closed_and_never_auto_reconfigure() -> None:
    payload = json.dumps([_link("can0", mtu=72, data_bitrate=5_000_000)])
    source = SocketCANDiscoverySource(command_runner=lambda command: payload)
    channel = source.list_channels(DiscoveryConfig())[0]

    classic = source.create_transport(channel, TransportKind.CAN)
    can_fd = source.create_transport(channel, TransportKind.CAN_FD)

    assert isinstance(classic, CANTransport)
    assert isinstance(can_fd, SocketCANFDTransport)
    assert can_fd.pool_key.auto_reconfigure is False
    assert can_fd.pool_key.bitrate == 1_000_000
    assert can_fd.pool_key.data_bitrate == 5_000_000


def test_source_rejects_unknown_can_mtu() -> None:
    payload = json.dumps([_link("can0", mtu=64)])
    source = SocketCANDiscoverySource(command_runner=lambda command: payload)

    with pytest.raises(DiscoveryError, match="unsupported MTU"):
        source.list_channels(DiscoveryConfig())
