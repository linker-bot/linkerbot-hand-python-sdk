"""Cross-platform enumeration and actual transport recipes with simulated peers."""

from types import SimpleNamespace
from unittest.mock import Mock

import can
import pytest

from linkerbot_hand import (
    CompositeDiscoverySource,
    DiscoveryConfig,
    DiscoveryEnumeration,
    MiniCANFDDiscoveryConfig,
    MiniCANFDDiscoverySource,
    PCANDiscoverySource,
    PlatformDiscoverySource,
    PythonCANDiscoveryConfig,
    SLCANDiscoverySource,
    TransportKind,
    ValidationError,
)
from linkerbot_hand.discovery import sources
from linkerbot_transport import TransportState
from linkerbot_transport import discovery as adapter_discovery
from linkerbot_transport.canfd import (
    MiniCANFDChannel,
    MiniCANFDEnumerationResult,
)
from linkerbot_transport.errors import TransportError


def pcan_result(fd=True):
    return adapter_discovery.PythonCANEnumerationResult(
        channels=(adapter_discovery.PythonCANChannel("pcan", "PCAN_USBBUS1", fd),)
    )


def slcan_result():
    return adapter_discovery.PythonCANEnumerationResult(
        channels=(adapter_discovery.PythonCANChannel("slcan", "COM5", None),)
    )


@pytest.fixture
def enumerators(monkeypatch):
    from linkerbot_transport import canfd

    monkeypatch.setattr(
        adapter_discovery, "enumerate_pcan_channels", lambda: pcan_result()
    )
    monkeypatch.setattr(
        adapter_discovery, "enumerate_slcan_channels", lambda **kw: slcan_result()
    )
    monkeypatch.setattr(
        canfd,
        "enumerate_minicanfd_channels",
        lambda *args, **kw: MiniCANFDEnumerationResult(
            channels=(MiniCANFDChannel(0, 0, "/fake/libcanbus.so"),)
        ),
    )


@pytest.mark.parametrize(
    "source_type,expected",
    [
        (PCANDiscoverySource, (TransportKind.CAN,)),
        (SLCANDiscoverySource, (TransportKind.CAN_FD,)),
        (MiniCANFDDiscoverySource, (TransportKind.CAN_FD, TransportKind.CAN)),
    ],
)
def test_default_probe_policy_and_closed_connection_recipes(
    enumerators, source_type, expected
):
    source = source_type()
    result = source.enumerate_channels(DiscoveryConfig())
    assert not result.failures
    (channel,) = result.channels
    assert channel.probe_protocols == expected
    if channel.provider == "slcan":
        assert channel.supports_fd is None
    for spec in channel.transport_specs:
        transport = spec.create_transport()
        assert transport.get_health().state is TransportState.CLOSED
        assert transport.pool_key == spec.connection_key
        assert (
            source.create_transport(channel, spec.kind).pool_key == spec.connection_key
        )


def test_connection_settings_survive_caller_mutation_and_reenumeration(enumerators):
    original = {"tty_baudrate": 460800}
    options = PythonCANDiscoveryConfig(bus_options=original, data_bitrate=2_000_000)
    original["tty_baudrate"] = 9600
    source = SLCANDiscoverySource()
    (channel,) = source.list_channels(DiscoveryConfig(slcan=options))
    (spec,) = channel.transport_specs
    source.list_channels(DiscoveryConfig())
    transport = spec.create_transport()
    assert transport.pool_key.data_bitrate == 2_000_000
    assert dict(transport.pool_key.bus_options)["tty_baudrate"] == 460800
    assert transport.pool_key == spec.connection_key


def test_pcan_explicit_fd_uses_matching_timing(enumerators):
    options = PythonCANDiscoveryConfig(
        probe_protocols=(TransportKind.CAN, TransportKind.CAN_FD),
        data_bitrate=2_000_000,
    )
    (channel,) = PCANDiscoverySource().list_channels(DiscoveryConfig(pcan=options))
    spec = channel.transport_specs[1]
    key = spec.create_transport().pool_key
    timing = can.BitTimingFd(**dict(key.timing))
    assert timing.nom_bitrate == 1_000_000
    assert timing.data_bitrate == 2_000_000


def test_pcan_fd_only_skips_classic_only_hardware(monkeypatch):
    monkeypatch.setattr(
        adapter_discovery, "enumerate_pcan_channels", lambda: pcan_result(fd=False)
    )
    result = PCANDiscoverySource().enumerate_channels(
        DiscoveryConfig(
            pcan=PythonCANDiscoveryConfig(probe_protocols=(TransportKind.CAN_FD,))
        )
    )
    assert not result.channels
    assert result.failures[0].code == "unsupported_protocol"


@pytest.mark.parametrize(
    "system,expected",
    [
        ("Linux", ("socketcan", "minicanfd")),
        ("Windows", ("pcan", "slcan", "minicanfd")),
    ],
)
def test_platform_defaults_only_enumerate_selected_sources(
    monkeypatch, system, expected
):
    monkeypatch.setattr(sources.platform, "system", lambda: system)
    calls = []
    for name, cls in (
        ("socketcan", sources.SocketCANDiscoverySource),
        ("pcan", PCANDiscoverySource),
        ("slcan", SLCANDiscoverySource),
        ("minicanfd", MiniCANFDDiscoverySource),
    ):

        def enumerate_channels(self, config, name=name):
            calls.append(name)
            return DiscoveryEnumeration()

        monkeypatch.setattr(
            cls, "enumerate_channels", enumerate_channels, raising=False
        )
    source = PlatformDiscoverySource()
    assert calls == []
    assert source.enumerate_channels(DiscoveryConfig()).failures == ()
    assert tuple(calls) == expected
    calls.clear()
    source.enumerate_channels(DiscoveryConfig(backends=(expected[0],)))
    assert calls == [expected[0]]


def test_backend_failure_does_not_hide_other_channels_and_filter_is_global(enumerators):
    class Broken:
        def list_channels(self, config):
            raise OSError("missing ip command")

        def create_transport(self, channel, wire):
            pytest.fail("broken source cannot create a transport")

    source = CompositeDiscoverySource(
        {"socketcan": Broken(), "slcan": SLCANDiscoverySource()}
    )
    result = source.enumerate_channels(DiscoveryConfig(channels=("slcan:COM5",)))
    assert [c.name for c in result.channels] == ["slcan:COM5"]
    assert len(result.failures) == 1
    assert result.failures[0].backend == "socketcan"


@pytest.mark.parametrize(
    "system,channels,expected",
    [
        ("Linux", ("can0",), ("socketcan",)),
        ("Linux", ("customcan", "can2"), ("socketcan",)),
        ("Linux", ("minicanfd:0:0",), ("minicanfd",)),
        ("Linux", ("can0", "minicanfd:0:0"), ("socketcan", "minicanfd")),
        ("Windows", ("pcan:PCAN_USBBUS1",), ("pcan",)),
        ("Windows", ("slcan:COM5",), ("slcan",)),
        ("Windows", ("minicanfd:0:0",), ("minicanfd",)),
        ("Windows", ("can0",), ()),
    ],
)
def test_platform_channel_filter_does_not_load_unselected_drivers(
    monkeypatch, system, channels, expected
):
    monkeypatch.setattr(sources.platform, "system", lambda: system)
    calls = []
    for name, cls in (
        ("socketcan", sources.SocketCANDiscoverySource),
        ("pcan", PCANDiscoverySource),
        ("slcan", SLCANDiscoverySource),
        ("minicanfd", MiniCANFDDiscoverySource),
    ):

        def enumerate_channels(self, config, name=name):
            calls.append(name)
            return DiscoveryEnumeration()

        monkeypatch.setattr(
            cls, "enumerate_channels", enumerate_channels, raising=False
        )
    result = PlatformDiscoverySource().enumerate_channels(
        DiscoveryConfig(channels=channels)
    )
    assert tuple(calls) == expected
    assert {failure.native_channel for failure in result.failures} == set(channels)


def test_socketcan_selection_does_not_attempt_vendor_library_loading(monkeypatch):
    from linkerbot_hand import DiscoveryChannel
    from linkerbot_transport import _native

    monkeypatch.delenv("LINKERBOT_CANFD_LIB", raising=False)
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")
    channel = DiscoveryChannel("socketcan", "can0", TransportKind.CAN)
    monkeypatch.setattr(
        sources.SocketCANDiscoverySource,
        "enumerate_channels",
        lambda self, config: DiscoveryEnumeration((channel,)),
    )
    loader = Mock(side_effect=AssertionError("unselected MiniCANFD library loaded"))
    monkeypatch.setattr(_native, "enumerate_minicanfd", loader)
    result = PlatformDiscoverySource().enumerate_channels(
        DiscoveryConfig(channels=("can0",))
    )
    assert result.channels == (channel,)
    assert not result.failures
    loader.assert_not_called()


@pytest.mark.parametrize(
    "backend,channel", [("minicanfd", "can0"), ("socketcan", "minicanfd:0:0")]
)
def test_explicit_backend_takes_precedence_over_channel_inference(
    monkeypatch, backend, channel
):
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")
    socketcan = Mock(return_value=DiscoveryEnumeration())
    minicanfd = Mock(return_value=DiscoveryEnumeration())
    monkeypatch.setattr(
        sources.SocketCANDiscoverySource, "enumerate_channels", socketcan, raising=False
    )
    monkeypatch.setattr(MiniCANFDDiscoverySource, "enumerate_channels", minicanfd)
    result = PlatformDiscoverySource().enumerate_channels(
        DiscoveryConfig(backends=(backend,), channels=(channel,))
    )
    assert socketcan.call_count == (backend == "socketcan")
    assert minicanfd.call_count == (backend == "minicanfd")
    assert not result.channels
    assert len(result.failures) == 1
    assert result.failures[0].native_channel == channel


@pytest.mark.parametrize("explicit", [False, True])
def test_missing_vendor_library_keeps_diagnostics_without_discarding_socketcan(
    monkeypatch, explicit
):
    from linkerbot_hand import DiscoveryChannel
    from linkerbot_transport import _native

    monkeypatch.delenv("LINKERBOT_CANFD_LIB", raising=False)
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")
    channel = DiscoveryChannel("socketcan", "can0", TransportKind.CAN)
    monkeypatch.setattr(
        sources.SocketCANDiscoverySource,
        "enumerate_channels",
        lambda self, config: DiscoveryEnumeration((channel,)),
    )
    loader = Mock(side_effect=TransportError("libcanbus.so unavailable"))
    monkeypatch.setattr(_native, "enumerate_minicanfd", loader)
    result = PlatformDiscoverySource().enumerate_channels(
        DiscoveryConfig(backends=("minicanfd",) if explicit else None)
    )
    loader.assert_called_once_with(None, None)
    assert result.channels == (() if explicit else (channel,))
    assert len(result.failures) == 1
    assert result.failures[0].backend == "minicanfd"
    assert result.failures[0].code == "library"
    assert result.failures[0].message == "libcanbus.so unavailable"


def test_pcan_driver_diagnostic_survives_composition(monkeypatch):
    failure = adapter_discovery.PythonCANEnumerationFailure(
        "pcan", "driver", TransportError("DLL missing")
    )
    monkeypatch.setattr(
        adapter_discovery,
        "enumerate_pcan_channels",
        lambda: adapter_discovery.PythonCANEnumerationResult(failures=(failure,)),
    )
    report = CompositeDiscoverySource(
        {"pcan": PCANDiscoverySource()}
    ).enumerate_channels(DiscoveryConfig())
    assert report.failures[0].backend == "pcan"
    assert report.failures[0].code == "driver"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"total_timeout_s": 0},
        {"total_timeout_s": float("nan")},
        {"backends": ("unknown",)},
        {"backends": ([],)},
        {"pcan": {}},
    ],
)
def test_invalid_discovery_configuration(kwargs):
    with pytest.raises(ValidationError):
        DiscoveryConfig(**kwargs)


@pytest.mark.parametrize(
    "source_type", [PCANDiscoverySource, SLCANDiscoverySource, MiniCANFDDiscoverySource]
)
def test_direct_usb_source_respects_global_channel_filter(enumerators, source_type):
    result = source_type().enumerate_channels(DiscoveryConfig(channels=("absent",)))
    assert not result.channels
    assert result.failures[-1].native_channel == "absent"


def test_mini_layout_is_snapshotted():
    channels = [0]
    layouts = {0: channels}
    options = MiniCANFDDiscoveryConfig(linux_channels=layouts)
    channels.append(1)
    layouts[1] = [0]
    assert dict(options.linux_channels) == {0: (0,)}


@pytest.fixture
def minicanfd_library(monkeypatch, tmp_path):
    from linkerbot_transport import _native

    lib = SimpleNamespace(
        _name=str(tmp_path / "libcanbus.so"),
        CAN_ScanDevice=Mock(return_value=3),
        CAN_GetCHType=Mock(return_value=1),
        LibCANbus_Init=Mock(return_value=0),
        LibCANbus_Exit=Mock(return_value=0),
    )
    for name in (
        "CAN_OpenDevice",
        "CAN_CloseDevice",
        "CAN_ReadDevInfo",
        "CANFD_Init",
        "CANFD_Transmit",
        "CANFD_Receive",
    ):
        setattr(lib, name, Mock(side_effect=AssertionError("unexpected channel I/O")))
    monkeypatch.setattr(sources.platform, "system", lambda: "Linux")

    def enumerate_mini(path, layouts):
        # Synthetic C++ adapter results. Keep the channel queries visible to
        # discovery tests to check when fallback happens relative to probing.
        windows = sources.platform.system() == "Windows"
        lifecycle = not windows and hasattr(lib, "LibCANbus_Init")
        if lifecycle:
            lib.LibCANbus_Init()
        channels, failures = [], []
        for device in range(lib.CAN_ScanDevice()):
            selected = (0, 1) if layouts is None else layouts.get(device, ())
            for channel in selected:
                if windows or not hasattr(lib, "CAN_GetCHType"):
                    if channel:
                        failures.append(
                            (
                                "layout",
                                "",
                                "only confirmed channel 0",
                                device,
                                channel,
                                None,
                            )
                        )
                        continue
                    kind = lib.CAN_GetDevType(device)
                else:
                    kind = lib.CAN_GetCHType(device, channel)
                if kind == 1:
                    channels.append((device, channel, lib._name))
                    if layouts is None:
                        break
                elif layouts is None and channel == 1:
                    failures.append(
                        (
                            "type",
                            "",
                            "channels 0 and 1 are unavailable",
                            device,
                            None,
                            kind,
                        )
                    )
                elif layouts is not None and kind < 0:
                    failures.append(
                        ("type", "", "channel type unavailable", device, channel, kind)
                    )
        if lifecycle:
            lib.LibCANbus_Exit()
        return channels, failures

    monkeypatch.setattr(_native, "enumerate_minicanfd", enumerate_mini)
    return lib


@pytest.mark.parametrize(
    "layouts,channel_filter,expected_devices",
    [
        (None, None, (0, 1, 2)),
        (None, ("minicanfd:1:0",), (1,)),
        ({0: (), 1: (0,), 2: ()}, None, (1,)),
    ],
)
def test_linux_mini_native_enumeration_preserves_defaults_and_explicit_selection(
    minicanfd_library, layouts, channel_filter, expected_devices
):
    lib = minicanfd_library

    result = MiniCANFDDiscoverySource().enumerate_channels(
        DiscoveryConfig(
            channels=channel_filter,
            minicanfd=MiniCANFDDiscoveryConfig(linux_channels=layouts),
        )
    )

    assert not result.failures
    assert [channel.name for channel in result.channels] == [
        f"minicanfd:{device}:0" for device in expected_devices
    ]
    lib.CAN_ScanDevice.assert_called_once_with()
    lib.LibCANbus_Init.assert_called_once_with()
    lib.LibCANbus_Exit.assert_called_once_with()
    expected_queries = (0, 1, 2) if layouts is None else (1,)
    assert [call.args for call in lib.CAN_GetCHType.call_args_list] == [
        (device, 0) for device in expected_queries
    ]
    for channel, device in zip(result.channels, expected_devices, strict=True):
        transport = channel.transport_specs[0].create_transport()
        assert transport.get_health().state is TransportState.CLOSED
        assert transport.pool_key.device_index == device
        assert transport.pool_key.channel_index == 0
        assert transport.pool_key.library_path == lib._name
