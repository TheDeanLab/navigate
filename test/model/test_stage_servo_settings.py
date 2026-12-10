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
