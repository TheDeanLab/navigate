"""Zaber contracts exercised without a serial port or vendor SDK."""

import builtins
import sys
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Manager
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from navigate.config.device_schema import get_configuration_schema
from navigate.model.device_startup_functions import (
    SerialConnectionFactory,
    start_device,
)
from navigate.model.devices.stage.synthetic import SyntheticStage
from navigate.model.devices.stage.zaber import ZaberController, ZaberStage


@pytest.fixture
def sdk(monkeypatch):
    """Emulate only the vendor boundary, preserving the real factory and driver."""
    units = SimpleNamespace(LENGTH_MICROMETRES="um", ANGLE_DEGREES="deg")
    axis_type = SimpleNamespace(LINEAR=1, ROTARY=2)
    axes = [MagicMock(axis_type=1) for _ in range(2)]
    for index, axis in enumerate(axes):
        axis.is_homed.return_value = True
        axis.is_busy.return_value = False
        axis.get_position.return_value = 125.125 + index
    device = MagicMock(device_address=2, serial_number=157208, axis_count=2)
    device.get_axis.side_effect = lambda number: axes[number - 1]
    connection = MagicMock()
    connection.detect_devices.return_value = [device]
    factory = MagicMock()
    factory.open_serial_port.return_value = connection
    library = MagicMock()
    db_error = type("DeviceDbFailedException", (Exception,), {})
    monkeypatch.delenv("NAVIGATE_ZABER_DEVICE_DB", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "zaber_motion",
        SimpleNamespace(
            Units=units,
            Library=library,
            DeviceDbFailedException=db_error,
            DeviceDbSourceType=SimpleNamespace(FILE="file"),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "zaber_motion.ascii",
        SimpleNamespace(Connection=factory, AxisType=axis_type),
    )
    monkeypatch.setattr(SerialConnectionFactory, "_connections", {})
    monkeypatch.setattr(SerialConnectionFactory, "_shared_connections", {})
    return SimpleNamespace(
        axes=axes,
        device=device,
        connection=connection,
        factory=factory,
        library=library,
        db_error=db_error,
    )


@pytest.mark.parametrize(
    "timeout,expected_ms", [(0.25, 1000), (1.0, 1000), (2.5, 2500)]
)
def test_request_timeout_keeps_vendor_minimum(sdk, timeout, expected_ms):
    controller = ZaberController("COM4", timeout=timeout)
    try:
        assert sdk.connection.default_request_timeout == expected_ms
    finally:
        controller.close()


def test_offline_database_is_selected_before_identification(sdk, monkeypatch, tmp_path):
    database = tmp_path / "devices-public-v2.sqlite"
    database.write_bytes(b"fixture database")
    monkeypatch.setenv("NAVIGATE_ZABER_DEVICE_DB", str(database))

    def detect():
        sdk.library.set_device_db_source.assert_called_once_with(
            "file", str(database.resolve())
        )
        return [sdk.device]

    sdk.connection.detect_devices.side_effect = detect
    controller = ZaberController("COM4")
    controller.close()


def test_missing_offline_database_never_opens_the_port(sdk, monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIGATE_ZABER_DEVICE_DB", str(tmp_path / "missing.sqlite"))
    with pytest.raises(FileNotFoundError):
        ZaberController("COM4")
    sdk.factory.open_serial_port.assert_not_called()


def test_database_failure_closes_port_and_explains_offline_setup(sdk):
    error = sdk.db_error("database unavailable")
    sdk.connection.detect_devices.side_effect = error
    with pytest.raises(RuntimeError, match="NAVIGATE_ZABER_DEVICE_DB") as failure:
        ZaberController("COM4")
    assert failure.value.__cause__ is error
    sdk.connection.close.assert_called_once()


def configuration(**hardware):
    """Return a plain-YAML-equivalent two-axis configuration."""
    entry = dict(
        type="Zaber",
        port="COM4",
        baudrate=115200,
        timeout=0.25,
        device_number=2,
        serial_number="157208",
        axes=["x", "y"],
        axes_mapping=[1, 2],
    )
    entry.update(hardware)
    return {
        "configuration": {
            "microscopes": {
                "scope": {
                    "stage": {
                        "hardware": [entry],
                        "x_min": 0.0,
                        "x_max": 300000.0,
                        "y_min": 0.0,
                        "y_max": 300000.0,
                        "theta_min": 0.0,
                        "theta_max": 360.0,
                    }
                }
            }
        }
    }


@pytest.fixture
def stage(sdk):
    instance = start_device("scope", configuration(), "stage")
    yield instance
    instance.close()


def test_startup_and_schema_without_motion(stage, sdk):
    sdk.factory.open_serial_port.assert_called_once_with("COM4", 115200, direct=True)
    assert sdk.connection.default_request_timeout == 1000
    assert stage.axes_mapping == {"x": 1, "y": 2}
    for axis in sdk.axes:
        assert axis.mock_calls == []
    schema = get_configuration_schema("stage", "zaber", "ZaberStage")
    assert {
        "port",
        "baudrate",
        "timeout",
        "axes",
        "axes_mapping",
        "device_number",
        "motion_timeout",
    } <= schema.keys()


@pytest.mark.parametrize("kind", ["ZaberStage", "zaber.Zaber", "zaber.ZaberStage"])
def test_startup_aliases(sdk, kind):
    instance = start_device("scope", configuration(type=kind), "stage")
    try:
        assert instance.axes_mapping == {"x": 1, "y": 2}
    finally:
        instance.close()


def test_released_wrapper_cannot_use_another_owners_connection(stage, sdk):
    peer = start_device("scope", configuration(), "stage")
    try:
        stage.close()
        with pytest.raises(RuntimeError, match="closed"):
            stage.report_position()
        assert not stage.move_axis_absolute("x", 10)
        sdk.axes[0].move_absolute.assert_not_called()
        assert peer.report_position()["x_pos"] == 125.125
    finally:
        peer.close()


def test_failed_initialization_preserves_error_when_close_also_fails(sdk):
    sdk.connection.close.side_effect = RuntimeError("cleanup failure")
    with pytest.raises(ValueError, match="serial number"):
        start_device("scope", configuration(serial_number="wrong"), "stage")
    assert not SerialConnectionFactory._connections
    assert not SerialConnectionFactory._shared_connections


def test_concurrent_owners_serialize_commands(stage, sdk):
    peer = start_device("scope", configuration(), "stage")
    entered, release, attempted = Event(), Event(), Event()

    def hold_command(*args, **kwargs):
        entered.set()
        assert release.wait(10)

    sdk.axes[0].move_absolute.side_effect = hold_command

    def move_peer():
        attempted.set()
        return peer.move_axis_absolute("y", 2.0)

    try:
        with ThreadPoolExecutor() as executor:
            first = executor.submit(stage.move_axis_absolute, "x", 1.0)
            assert entered.wait(10)
            second = executor.submit(move_peer)
            try:
                assert attempted.wait(10)
                sdk.axes[1].move_absolute.assert_not_called()
            finally:
                release.set()
            assert first.result(timeout=10) and second.result(timeout=10)
    finally:
        release.set()
        peer.close()


def test_position_units_and_cache(stage, sdk):
    assert stage.report_position() == {"x_pos": 125.125, "y_pos": 126.125}
    assert stage.x_pos == 125.125
    for axis in sdk.axes:
        axis.get_position.assert_called_once_with("um")
    stage.x_pos = 1000.0
    assert stage.read_position_for_monitor()["x_pos"] == 125.125
    assert stage.x_pos == 1000.0


@pytest.mark.parametrize("failure", [RuntimeError("disconnected"), float("nan")])
def test_failed_read_never_publishes_stale_or_partial_positions(stage, sdk, failure):
    if isinstance(failure, Exception):
        sdk.axes[1].get_position.side_effect = failure
    else:
        sdk.axes[1].get_position.return_value = failure
    with pytest.raises(RuntimeError):
        stage.report_position()
    with pytest.raises(RuntimeError):
        stage.read_position_for_monitor()
    assert stage.x_pos == stage.y_pos == 0


@pytest.mark.parametrize("wait", [False, True])
def test_moves_use_micrometres_and_start_both_axes_before_waiting(stage, sdk, wait):
    calls = []
    for index, axis in enumerate(sdk.axes):
        axis.move_absolute.side_effect = lambda *args, i=index, **kwargs: calls.append(
            ("move", i)
        )
        axis.is_busy.side_effect = lambda i=index: calls.append(("poll", i)) or False
    assert stage.move_absolute({"x_abs": 0.025, "y_abs": 300000.0}, wait)
    assert calls[:2] == [("move", 0), ("move", 1)]
    sdk.axes[0].move_absolute.assert_called_once_with(
        0.025, "um", wait_until_idle=False
    )
    sdk.axes[1].move_absolute.assert_called_once_with(
        300000.0, "um", wait_until_idle=False
    )
    assert sdk.axes[0].wait_until_idle.call_count == int(wait)
    assert stage.x_pos == 0  # An accepted command is not a position measurement.


@pytest.mark.parametrize("target", [-0.001, 300000.001, float("inf"), float("nan")])
def test_invalid_target_prevents_partial_motion(stage, sdk, target):
    assert not stage.move_absolute({"x_abs": 100.0, "y_abs": target})
    for axis in sdk.axes:
        axis.move_absolute.assert_not_called()


def test_limit_toggle_and_unknown_axis(stage, sdk):
    assert not stage.move_axis_absolute("z", 1.0)
    assert not stage.move_absolute({})
    stage.stage_limits = False
    assert stage.move_axis_absolute("x", -1.0)
    sdk.axes[0].move_absolute.assert_called_once_with(-1.0, "um", wait_until_idle=False)


def test_unreferenced_axis_never_homes_or_partially_moves(stage, sdk):
    sdk.axes[1].is_homed.return_value = False
    assert not stage.move_absolute({"x_abs": 10, "y_abs": 20}, True)
    for axis in sdk.axes:
        axis.home.assert_not_called()
        axis.move_absolute.assert_not_called()


@pytest.mark.parametrize("method", ["move_absolute", "wait_until_idle"])
def test_failed_move_stops_submitted_axes(stage, sdk, method):
    getattr(sdk.axes[1], method).side_effect = RuntimeError("controller fault")
    assert not stage.move_absolute({"x_abs": 1.0, "y_abs": 2.0}, True)
    for axis in sdk.axes:
        axis.stop.assert_called_once_with(wait_until_idle=False)


def test_motion_timeout_stops_only_commanded_axes(stage, sdk, monkeypatch):
    sdk.axes[0].is_busy.return_value = True
    # Deterministic deadline; no short wall-clock requirement.
    import navigate.model.devices.stage.zaber as zaber

    times = iter([0.0, 61.0])
    monkeypatch.setattr(zaber.time, "monotonic", lambda: next(times))
    assert not stage.move_axis_absolute("x", 10.0, True)
    sdk.axes[0].stop.assert_called_once_with(wait_until_idle=False)
    sdk.axes[1].stop.assert_not_called()


def test_stop_attempts_every_output_after_failure(stage, sdk):
    sdk.axes[0].stop.side_effect = RuntimeError("disconnected")
    with pytest.raises(RuntimeError, match="disconnected"):
        stage.stop()
    sdk.axes[1].stop.assert_called_once_with(wait_until_idle=False)


def test_shared_stop_interrupts_blocking_move_without_waiting_for_motion(stage, sdk):
    peer = start_device("scope", configuration(), "stage")
    polling = Event()
    sdk.axes[0].is_busy.side_effect = lambda: polling.set() or True
    try:
        with ThreadPoolExecutor() as executor:
            move = executor.submit(stage.move_axis_absolute, "x", 1000.0, True)
            assert polling.wait(10)
            peer.stop()
            assert move.result(timeout=10) is False
        assert sdk.axes[0].stop.call_count == 1
    finally:
        peer.close()


def test_monitor_skips_connection_owned_by_another_thread(stage):
    with stage.controller.lock, ThreadPoolExecutor() as executor:
        assert (
            executor.submit(stage.read_position_for_monitor).result(timeout=10) is None
        )


def test_connection_reuse_close_and_reopen(stage, sdk):
    peer = start_device("scope", configuration(port="com4"), "stage")
    assert stage.controller is peer.controller
    assert stage.position_readback_identity is peer.position_readback_identity
    assert stage.read_position_for_monitor((peer,)) == {
        "x_pos": 125.125,
        "y_pos": 126.125,
    }
    for axis in sdk.axes:
        axis.get_position.assert_called_once_with("um")
    stage.close()
    stage.close()
    sdk.connection.close.assert_not_called()
    assert peer.report_position()["x_pos"] == 125.125
    peer.close()
    sdk.connection.close.assert_called_once()
    assert not SerialConnectionFactory._connections
    assert not SerialConnectionFactory._shared_connections
    reopened = start_device("scope", configuration(), "stage")
    assert sdk.factory.open_serial_port.call_count == 2
    reopened.close()


@pytest.mark.parametrize("options", [{"baudrate": 9600}, {"timeout": 1.0}])
def test_conflicting_serial_settings_rejected_before_open(stage, sdk, options):
    with pytest.raises(ValueError, match="Incompatible shared serial"):
        start_device("scope", configuration(**options), "stage")
    assert sdk.factory.open_serial_port.call_count == 1


def test_legacy_or_other_protocol_owner_cannot_reuse_zaber_port(stage):
    builder = MagicMock()
    with pytest.raises(ValueError, match="shared connection lease"):
        SerialConnectionFactory.build_connection(builder, ("com4",))
    with pytest.raises(ValueError, match="Incompatible shared serial"):
        SerialConnectionFactory.acquire_connection(builder, ("COM4",), ("laser",))
    builder.assert_not_called()


@pytest.mark.parametrize(
    "options",
    [
        {"device_number": 1},
        {"device_number": 0},
        {"device_number": True},
        {"axes_mapping": [1, 1]},
        {"axes_mapping": [1]},
        {"axes_mapping": [1, 3]},
        {"axes_mapping": [1.5, 2]},
        {"axes_mapping": [0, 2]},
        {"axes": ["x", "x"]},
        {"serial_number": "wrong"},
        {"motion_timeout": 0},
        {"motion_timeout": float("inf")},
    ],
)
def test_bad_configuration_releases_connection(sdk, options):
    with pytest.raises(ValueError):
        start_device("scope", configuration(**options), "stage")
    sdk.connection.close.assert_called_once()
    assert not SerialConnectionFactory._shared_connections


def test_failed_peer_does_not_disconnect_existing_owner(stage, sdk):
    with pytest.raises(ValueError):
        start_device("scope", configuration(axes_mapping=[1, 99]), "stage")
    sdk.connection.close.assert_not_called()
    assert stage.report_position()["x_pos"] == 125.125


def test_detect_failure_closes_port_and_preserves_error(sdk):
    sdk.connection.detect_devices.side_effect = RuntimeError("discovery failed")
    sdk.connection.close.side_effect = RuntimeError("close failed")
    with pytest.raises(RuntimeError, match="discovery failed"):
        ZaberController("COM4")
    sdk.connection.close.assert_called_once()


def test_missing_optional_dependency_and_virtual_devices(monkeypatch):
    real_import = builtins.__import__

    def without_zaber(name, *args, **kwargs):
        if name.startswith("zaber_motion"):
            raise ImportError("SDK intentionally absent")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_zaber)
    with pytest.raises(ImportError, match=r"navigate-micro\[zaber\]"):
        ZaberController("COM4")
    assert isinstance(
        start_device("scope", configuration(), "stage", is_synthetic=True),
        SyntheticStage,
    )


def test_manager_proxy_configuration(sdk):
    config = configuration(axes_mapping=["2", "1"])
    with Manager() as manager:
        stage_config = config["configuration"]["microscopes"]["scope"]["stage"]
        stage_config["hardware"] = manager.list(
            [manager.dict(stage_config["hardware"][0])]
        )
        stage = start_device("scope", config, "stage")
        try:
            assert stage.axes_mapping == {"x": 2, "y": 1}
        finally:
            stage.close()


def test_default_mapping_and_rotary_units(sdk):
    sdk.axes[0].axis_type = 2
    stage = start_device(
        "scope", configuration(axes=["theta"], axes_mapping=None), "stage"
    )
    try:
        assert stage.move_axis_absolute("theta", 45.0)
        sdk.axes[0].move_absolute.assert_called_once_with(
            45.0, "deg", wait_until_idle=False
        )
    finally:
        stage.close()
    with pytest.raises(ValueError, match="incompatible units"):
        start_device("scope", configuration(), "stage")
