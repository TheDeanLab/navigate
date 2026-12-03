"""Logical-axis mapping and explicit limit contracts for ASI scan wrappers."""

from dataclasses import replace
from unittest.mock import MagicMock, sentinel

import pytest

from navigate.model.devices.APIs.asi.scan_protocol import ScanError, ScanProgram
from navigate.model.devices.stage.asi import ASIStage, MS2000Stage


@pytest.fixture
def stage_factory():
    stages = []

    def build(*, stage_class=ASIStage, controller=None, limits=None, mapping=None):
        controller = controller if controller is not None else MagicMock()
        hardware = {
            "axes": ["x", "y", "z", "f", "theta"],
            "axes_mapping": mapping or ["Z", "Y", "X", "M", "T"],
            "apply_default_settings": False,
        }
        stage_config = {"hardware": hardware}
        for axis in hardware["axes"]:
            stage_config[f"{axis}_min"] = -1000
            stage_config[f"{axis}_max"] = 1000
        if limits:
            stage_config.update(limits)
        config = {"configuration": {"microscopes": {"Scope": {"stage": stage_config}}}}
        stage = stage_class("Scope", controller, config)
        stages.append(stage)
        return stage, controller

    yield build
    # Existing stage destructors own shutdown. Avoid that unrelated lifecycle
    # behavior affecting the shared-controller delegation assertions here.
    for stage in stages:
        stage.asi_controller = None


def program(**changes):
    return replace(
        ScanProgram(
            start_mm=0.25,
            stop_mm=0.75,
            speed_mm_s=0.1,
            travel_limits_mm=(-2, 2),
            encoder_divider=10,
            acceleration_ms=100,
        ),
        **changes,
    )


@pytest.mark.parametrize("stage_class", [ASIStage, MS2000Stage])
def test_scan_discovery_is_opt_in_and_maps_both_declared_axes(
    stage_factory, stage_class
):
    stage, controller = stage_factory(stage_class=stage_class)
    assert controller.mock_calls == []
    controller.discover_scan_capabilities.return_value = sentinel.capabilities
    result = stage.discover_scan_capabilities(
        "z", encoder_output="ENC_INT_2", encoder_axis="z"
    )
    assert result is sentinel.capabilities
    controller.discover_scan_capabilities.assert_called_once_with(
        "X", encoder_output="ENC_INT_2", encoder_axis="X"
    )
    controller.prepare_scan.assert_not_called()
    controller.connect_to_serial.assert_not_called()


@pytest.mark.parametrize(
    "axis,encoder_axis",
    [("missing", None), ("theta", None), ("z", "missing"), ("z", "theta")],
)
def test_invalid_scan_roles_fail_before_controller_io(
    stage_factory, axis, encoder_axis
):
    stage, controller = stage_factory()
    with pytest.raises(ValueError):
        stage.discover_scan_capabilities(axis, encoder_axis=encoder_axis)
    assert controller.mock_calls == []
    with pytest.raises(ValueError):
        stage.prepare_scan(program(), axis, encoder_axis=encoder_axis)
    assert controller.mock_calls == []


def test_prepare_scan_converts_limits_and_preserves_program_controller_units(
    stage_factory,
):
    stage, controller = stage_factory(limits={"z_min": -500, "z_max": 1200})
    controller.discover_scan_capabilities.return_value = sentinel.capabilities
    controller.prepare_scan.return_value = sentinel.prepared
    original = program()
    assert (
        stage.prepare_scan(original, "z", encoder_output="ENC_INT_2", encoder_axis="z")
        is sentinel.prepared
    )
    controller.discover_scan_capabilities.assert_called_once_with(
        "X", encoder_output="ENC_INT_2", encoder_axis="X"
    )
    capabilities, bounded = controller.prepare_scan.call_args.args
    assert capabilities is sentinel.capabilities
    assert bounded.travel_limits_mm == (-0.5, 1.2)
    assert (bounded.start_mm, bounded.stop_mm, bounded.speed_mm_s) == (0.25, 0.75, 0.1)
    assert bounded.encoder_divider == original.encoder_divider
    assert bounded.acceleration_ms == original.acceleration_ms
    assert original.travel_limits_mm == (-2, 2)
    controller.start_scan.assert_not_called()
    controller.connect_to_serial.assert_not_called()


def test_prepare_keeps_a_tighter_program_limit_even_if_manual_limits_disabled(
    stage_factory,
):
    stage, controller = stage_factory()
    stage.stage_limits = False
    requested = program(travel_limits_mm=(0, 0.9))
    stage.prepare_scan(requested)
    bounded = controller.prepare_scan.call_args.args[1]
    assert bounded.travel_limits_mm == (0, 0.9)


@pytest.mark.parametrize(
    "limits",
    [
        {"z_min": None},
        {"z_min": float("nan")},
        {"z_max": float("inf")},
        {"z_min": 1000, "z_max": -1000},
        {"z_min": 1000, "z_max": 1000},
        {"z_min": 800, "z_max": 1000},
    ],
)
def test_invalid_or_insufficient_stage_limits_fail_before_discovery(
    stage_factory, limits
):
    stage, controller = stage_factory(limits=limits)
    with pytest.raises(ValueError):
        stage.prepare_scan(program())
    assert controller.mock_calls == []


def test_missing_explicit_limits_do_not_use_stagebase_defaults(stage_factory):
    stage, controller = stage_factory()
    del stage.stage_configuration["z_min"]
    assert stage.z_min == -1000
    with pytest.raises(ValueError, match="explicit"):
        stage.prepare_scan(program())
    assert controller.mock_calls == []


def test_explicit_extra_travel_margin_is_checked_before_discovery(stage_factory):
    stage, controller = stage_factory()
    with pytest.raises(ValueError, match="travel limits"):
        stage.prepare_scan(program(extra_margin_mm=0.3))
    assert controller.mock_calls == []


def test_wrong_program_type_is_rejected_before_discovery(stage_factory):
    stage, controller = stage_factory()
    with pytest.raises(TypeError, match="ScanProgram"):
        stage.prepare_scan({"start_mm": 0})
    assert controller.mock_calls == []


def test_two_stage_wrappers_delegate_to_the_same_controller(stage_factory):
    first, controller = stage_factory()
    second, same_controller = stage_factory(controller=controller)
    controller.discover_scan_capabilities.return_value = sentinel.capabilities
    controller.prepare_scan.return_value = sentinel.prepared
    assert first.prepare_scan(program()) is sentinel.prepared
    assert second.prepare_scan(program()) is sentinel.prepared
    assert controller is same_controller
    assert controller.prepare_scan.call_count == 2
    controller.connect_to_serial.assert_not_called()
    controller.disconnect_from_serial.assert_not_called()


@pytest.mark.parametrize("operation", ["discover_scan_capabilities", "prepare_scan"])
def test_checked_scan_errors_propagate_to_the_caller(stage_factory, operation):
    stage, controller = stage_factory()
    getattr(controller, operation).side_effect = ScanError("controller cannot prepare")
    with pytest.raises(ScanError, match="cannot prepare"):
        stage.prepare_scan(program())


def test_legacy_speed_maps_all_logical_axes_without_unit_conversion(stage_factory):
    stage, controller = stage_factory()
    assert stage.set_speed({"x": 0.12, "z": 0.34, "theta": 5})
    controller.set_speed.assert_called_once_with({"Z": 0.12, "X": 0.34, "T": 5})
    controller.get_speed.return_value = 0.12
    assert stage.get_speed("x") == 0.12
    controller.get_speed.assert_called_once_with("Z")


@pytest.mark.parametrize("velocities", [None, {}, {"x": 0.1, "missing": 0.2}])
def test_invalid_legacy_speed_axes_do_not_partially_write(stage_factory, velocities):
    stage, controller = stage_factory()
    assert not stage.set_speed(velocities)
    controller.set_speed.assert_not_called()


def test_aliases_in_legacy_speed_targets_are_rejected(stage_factory):
    stage, controller = stage_factory(mapping=["X", "Y", "X", "M", "T"])
    assert not stage.set_speed({"x": 0.1, "z": 0.2})
    controller.set_speed.assert_not_called()


def test_legacy_percent_speed_path_is_unchanged(stage_factory):
    stage, controller = stage_factory()
    assert stage.set_speed(percent=0.9)
    controller.set_speed_as_percent_max.assert_called_once_with(0.9)
    controller.set_speed.assert_not_called()


@pytest.mark.parametrize(
    "operation,args,expected",
    [
        ("scanr", (0, 1, 0.001, "z"), (0, 1, 0.001, "X")),
        ("scanv", (0, 0, 1, 10, "x"), (0, 0, 1, 10, "Z")),
        ("start_scan", ("y",), ("Y",)),
        ("stop_scan", ("z",), ("X",)),
        ("stop_scan", (), (None,)),
    ],
)
def test_legacy_scan_wrappers_map_axes_and_return_success(
    stage_factory, operation, args, expected
):
    stage, controller = stage_factory()
    assert getattr(stage, operation)(*args)
    getattr(controller, operation).assert_called_once_with(
        *expected,
        **({"is_single_axis_scan": None} if operation == "start_scan" else {}),
    )


@pytest.mark.parametrize("error", [ScanError("unsupported"), ValueError("invalid")])
@pytest.mark.parametrize(
    "operation,args",
    [
        ("scanr", (0, 1, 0.001)),
        ("scanv", (0, 0, 1, 10)),
        ("start_scan", ("z",)),
        ("stop_scan", ("z",)),
    ],
)
def test_legacy_scan_wrappers_return_false_for_checked_errors(
    stage_factory, error, operation, args
):
    stage, controller = stage_factory()
    getattr(controller, operation).side_effect = error
    assert not getattr(stage, operation)(*args)


@pytest.mark.parametrize(
    "operation,args",
    [
        ("scanr", (0, 1, 0.001, "missing")),
        ("scanv", (0, 0, 1, 10, "missing")),
        ("start_scan", ("missing",)),
        ("stop_scan", ("missing",)),
    ],
)
def test_legacy_scan_unknown_axis_never_reaches_controller(
    stage_factory, operation, args
):
    stage, controller = stage_factory()
    assert not getattr(stage, operation)(*args)
    assert controller.mock_calls == []


def test_speed_accepts_legacy_physical_keys_and_rejects_alias_collision(stage_factory):
    stage, controller = stage_factory()
    assert stage.set_speed({"X": 0.12, "y": 0.25})
    controller.set_speed.assert_called_once_with({"X": 0.12, "Y": 0.25})
    controller.reset_mock()
    assert not stage.set_speed({"X": 0.12, "z": 0.25})
    controller.set_speed.assert_not_called()


def test_stage_start_preserves_preconfigured_scan(stage_factory):
    stage, controller = stage_factory()
    assert stage.start_scan("z")
    controller.start_scan.assert_called_once_with("X", is_single_axis_scan=None)
