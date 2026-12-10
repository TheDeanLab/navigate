"""Optional servo capability routing and acquisition admission."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.model import Model
from navigate.model.microscope import Microscope
from navigate.model.devices.stage.servo import StageServoSettings


@pytest.fixture
def model():
    model = Model.__new__(Model)
    model.is_acquiring = False
    model.virtual_microscopes = {}
    model._slab_service = None
    stage = Mock(spec=StageServoSettings)
    stage.servo_settings.return_value = {"axes": {"y": {"status": "Verified"}}}
    model.microscopes = {
        "scope": SimpleNamespace(
            stages={"y": stage, "z": object()},
            camera=SimpleNamespace(is_acquiring=False),
        )
    }
    return model


def request(model, **kwargs):
    return model.stage_servo_settings(
        {"microscope": "scope", "axis": "y", "request_id": 1, **kwargs}
    )


def test_discovery_uses_existing_capabilities_and_does_not_open_connections(model):
    result = request(model, operation="discover")
    assert result["available_axes"] == ["y"]
    model.microscopes["scope"].stages["y"].servo_settings.assert_not_called()


def test_discovery_during_acquisition_keeps_refresh_controls_available(model):
    model.is_acquiring = True
    model._slab_service = SimpleNamespace(busy=True)
    result = request(model, operation="discover")
    assert result["available_axes"] == ["y"]
    assert result["error"] is None
    model.microscopes["scope"].stages["y"].servo_settings.assert_not_called()


@pytest.mark.parametrize("busy", ["acquisition", "camera", "virtual", "slab"])
def test_no_settings_io_while_devices_are_owned(model, busy):
    if busy == "acquisition":
        model.is_acquiring = True
    elif busy == "camera":
        model.microscopes["scope"].camera.is_acquiring = True
    elif busy == "virtual":
        model.virtual_microscopes = {
            "other": SimpleNamespace(camera=SimpleNamespace(is_acquiring=True))
        }
    else:
        model._slab_service = SimpleNamespace(busy=True)
    assert request(model, operation="save_preset")["error"]
    model.microscopes["scope"].stages["y"].servo_settings.assert_not_called()


def test_unsupported_stage_never_receives_servo_commands(model):
    assert request(model, axis="z")["error"]


def test_provider_error_is_returned_without_success_snapshot(model):
    model.microscopes["scope"].stages["y"].servo_settings.side_effect = TimeoutError(
        "no readback"
    )
    result = request(model)
    assert result["error"] == "no readback"
    assert "axes" not in result


def test_acquisition_checks_commissioned_profiles_before_camera_or_lasers(model):
    scope = Microscope.__new__(Microscope)
    scope.stages = model.microscopes["scope"].stages
    scope.stages["y"].verify_servo_profile.side_effect = RuntimeError(
        "profile mismatch"
    )
    scope.prepare_laser_settings = Mock()
    scope.configure_camera = Mock()
    with pytest.raises(RuntimeError, match="profile mismatch"):
        scope.prepare_acquisition()
    scope.prepare_laser_settings.assert_not_called()
    scope.configure_camera.assert_not_called()


@pytest.mark.parametrize("operation", ["home_status", "home_stop", "home_recover"])
def test_homing_cleanup_routes_even_if_acquisition_flag_is_stale(model, operation):
    model.is_acquiring = True
    model._slab_service = SimpleNamespace(busy=True)
    assert request(model, operation=operation, home_id="token")["error"] is None
    model.microscopes["scope"].stages["y"].servo_settings.assert_called_once()


def test_termination_finishes_home_before_releasing_other_devices(model):
    stage = model.microscopes["scope"].stages["y"]
    stage.finish_hardware_home.side_effect = RuntimeError("unconfirmed stop")
    model._stage_position_monitor = Mock()
    with pytest.raises(RuntimeError, match="unconfirmed stop"):
        model.terminate()
    model._stage_position_monitor.close.assert_not_called()


@pytest.mark.parametrize("failed_readback", [False, True])
def test_completed_home_refreshes_stage_display_without_moving(
    model, monkeypatch, failed_readback
):
    stage = model.microscopes["scope"].stages["y"]
    stage.servo_settings.return_value = {
        "homing": {"active": False, "state": "completed"}
    }
    model.get_stage_position = Mock(return_value={"x_pos": 0, "y_pos": 25})
    if failed_readback:
        model.get_stage_position.side_effect = TimeoutError("position timeout")
    model.event_queue = Mock()
    update = Mock()
    monkeypatch.setattr("navigate.model.stage_servo_settings.update_stage_dict", update)
    result = request(model, operation="home_status", home_id="token")
    assert result["error"] is None and not result["homing"]["active"]
    model.get_stage_position.assert_called_once_with(require_fresh=True)
    if failed_readback:
        assert result["homing"]["position_error"] == "position timeout"
        assert model.event_queue.put.call_args.args[0][0] == "warning"
        update.assert_not_called()
    else:
        update.assert_called_once_with(model, {"x_pos": 0, "y_pos": 25})
        model.event_queue.put.assert_called_once_with(
            ("update_stage", {"x_pos": 0, "y_pos": 25})
        )
