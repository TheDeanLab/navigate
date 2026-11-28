"""Explicit ASI moves must not depend on stale position readbacks."""

from unittest.mock import MagicMock

import pytest

from navigate.model.devices.APIs.asi.asi_tiger_controller import ASIException
from navigate.model.devices.stage.asi import ASIStage, MFC2000Stage, MS2000Stage

StageFixture = tuple[ASIStage, MagicMock, dict[str, float]]


@pytest.fixture(params=[ASIStage, MS2000Stage, MFC2000Stage])
def recording_stage(request: pytest.FixtureRequest) -> StageFixture:
    """Provide a stage whose controller positions are independent of its cache."""
    config = {
        "configuration": {
            "microscopes": {
                "Scope": {
                    "stage": {
                        "hardware": {
                            "axes": ["z", "f"],
                            "axes_mapping": ["X", "P"],
                            "apply_default_settings": False,
                        },
                        "z_min": -200,
                        "z_max": 200,
                        "f_min": -75,
                        "f_max": 75,
                    },
                }
            }
        }
    }
    actual = {"X": 1000.0, "P": 0.0}
    controller = MagicMock()
    controller.get_position.side_effect = lambda axes: {
        axis: actual[axis] for axis in axes
    }
    controller.move.side_effect = actual.update
    controller.move_axis.side_effect = lambda axis, value: actual.update({axis: value})
    stage = request.param("Scope", controller, config)
    assert stage.report_position() == {"z_pos": 100.0, "f_pos": 0.0}
    controller.reset_mock()
    return stage, controller, actual


def test_combined_move_returns_focus_after_axis_move_without_readback(
    recording_stage: StageFixture,
) -> None:
    """A channel focus move must not prevent return to the cached plane focus."""
    stage, controller, actual = recording_stage
    assert stage.move_axis_absolute("f", 1.0, wait_until_done=True)
    assert actual["P"] == 10.0
    assert stage.f_pos == 0.0  # No readback occurs during cached acquisition.

    assert stage.move_absolute({"z_abs": 110.0, "f_abs": 0.0}, wait_until_done=True)

    assert actual == {"X": 1100.0, "P": 0.0}
    controller.move.assert_called_once_with({"X": 1100.0, "P": 0.0})
    controller.get_position.assert_not_called()
    assert controller.wait_for_device.call_count == 2


def test_acknowledged_unchanged_targets_are_successful(
    recording_stage: StageFixture,
) -> None:
    """A valid explicit request succeeds even when every target equals the cache."""
    stage, controller, actual = recording_stage

    assert stage.move_absolute({"z_abs": 100.0, "f_abs": 0.0}, wait_until_done=True)

    assert actual == {"X": 1000.0, "P": 0.0}
    controller.move.assert_called_once_with({"X": 1000.0, "P": 0.0})
    controller.get_position.assert_not_called()
    controller.wait_for_device.assert_called_once_with()


@pytest.mark.parametrize(
    "target", [{}, {"x_abs": 1.0}, {"f_abs": 75.1}, {"z_abs": 110.0, "f_abs": 75.1}]
)
def test_invalid_request_still_fails_without_device_motion(
    recording_stage: StageFixture, target: dict[str, float]
) -> None:
    """Removing cached-position filtering must preserve bounds/axis validation."""
    stage, controller, actual = recording_stage

    assert stage.move_absolute(target, wait_until_done=True) is False

    assert actual == {"X": 1000.0, "P": 0.0}
    controller.move.assert_not_called()
    controller.wait_for_device.assert_not_called()
    controller.get_position.assert_not_called()


@pytest.mark.parametrize("single_axis", [False, True])
def test_controller_rejection_still_fails(
    recording_stage: StageFixture, single_axis: bool
) -> None:
    """A failed controller command cannot be reported as an acknowledged no-op."""
    stage, controller, actual = recording_stage
    command = controller.move_axis if single_axis else controller.move
    command.side_effect = ASIException(":N-1")

    if single_axis:
        assert stage.move_axis_absolute("f", 0.0) is False
        command.assert_called_once_with("P", 0.0)
    else:
        assert stage.move_absolute({"z_abs": 100.0, "f_abs": 0.0}) is False
        command.assert_called_once_with({"X": 1000.0, "P": 0.0})

    assert actual == {"X": 1000.0, "P": 0.0}
    controller.wait_for_device.assert_not_called()
    controller.get_position.assert_not_called()
