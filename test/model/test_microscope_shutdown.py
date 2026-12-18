"""Device shutdown continues after acquisition cleanup failures."""

import logging
from types import SimpleNamespace
from typing import Optional
from unittest.mock import Mock

import pytest

from navigate.model.microscope import Microscope


@pytest.fixture
def shutdown_microscope() -> SimpleNamespace:
    """Provide independent device mocks without connecting to hardware."""
    devices = Mock()
    devices.camera.is_acquiring = True
    return SimpleNamespace(
        microscope_name="test",
        configuration={
            "configuration": {
                "microscopes": {
                    "test": {
                        "galvo": [
                            {"hardware": {"type": "asi.ASI"}},
                            {"hardware": {"type": "ASI"}},
                            {"hardware": {"type": "Synthetic"}},
                        ]
                    }
                }
            }
        },
        daq=devices.daq,
        galvo={
            "x": devices.galvo_x,
            "y": devices.galvo_y,
            "z": devices.galvo_z,
        },
        stop_stage=devices.stop_stage,
        move_stage=devices.move_stage,
        camera=devices.camera,
        shutter=devices.shutter,
        laser={"488": devices.laser_488, "561": devices.laser_561},
        current_channel=2,
        central_focus=10.0,
        zero_defocus_focus=12.0,
        acquisition_focus_restore_position=15.0,
        devices=devices,
    )


@pytest.mark.parametrize(
    "failed_step",
    [
        None,
        "daq.stop_acquisition",
        "galvo_x.turn_off",
        "stop_stage",
        "camera.close_image_series",
        "shutter.close_shutter",
        "laser_488.turn_off",
    ],
)
def test_shutdown_attempts_every_device_after_failure(
    shutdown_microscope: SimpleNamespace, failed_step: Optional[str]
) -> None:
    """Preserve the first error while still attempting all device shutdowns."""
    scope = shutdown_microscope
    error = RuntimeError(f"{failed_step} failed")
    if failed_step is not None:
        operation = scope.devices
        for name in failed_step.split("."):
            operation = getattr(operation, name)
        operation.side_effect = error
        with pytest.raises(RuntimeError) as raised:
            Microscope.end_acquisition(scope)
        assert raised.value is error
    else:
        Microscope.end_acquisition(scope)

    scope.daq.stop_acquisition.assert_called_once_with()
    scope.galvo["x"].turn_off.assert_called_once_with()
    scope.galvo["y"].turn_off.assert_called_once_with()
    scope.galvo["z"].turn_off.assert_not_called()
    scope.stop_stage.assert_called_once_with()
    scope.camera.close_image_series.assert_called_once_with()
    scope.shutter.close_shutter.assert_called_once_with()
    for laser in scope.laser.values():
        laser.turn_off.assert_called_once_with()
    # Shutdown must not move stages, even with a saved focus restore position.
    scope.move_stage.assert_not_called()

    assert scope.current_channel == 0
    assert scope.central_focus is None
    assert scope.zero_defocus_focus is None
    assert scope.acquisition_focus_restore_position is None


def test_shutdown_logs_multiple_failures_and_preserves_daq_error(
    shutdown_microscope: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Later device failures cannot hide the original NI recovery error."""
    logger = logging.Logger("microscope-shutdown-test")
    logger.addHandler(caplog.handler)
    monkeypatch.setattr("navigate.model.microscope.logger", logger)
    scope = shutdown_microscope
    daq_error = RuntimeError("Digital camera cleanup failed; NI recovery required")
    scope.daq.stop_acquisition.side_effect = daq_error
    scope.camera.close_image_series.side_effect = ValueError("camera failed")
    scope.shutter.close_shutter.side_effect = OSError("shutter failed")
    scope.laser["488"].turn_off.side_effect = RuntimeError("laser failed")

    with pytest.raises(RuntimeError) as raised:
        Microscope.end_acquisition(scope)

    assert raised.value is daq_error
    scope.laser["561"].turn_off.assert_called_once_with()
    assert len(caplog.records) == 4
    for record, description in zip(
        caplog.records,
        (
            "stop DAQ",
            "close camera image series",
            "close shutter",
            "turn off laser 488",
        ),
    ):
        assert description in record.getMessage()
        assert record.exc_info is not None


def test_shutdown_skips_inactive_camera_and_unneeded_focus_restore(
    shutdown_microscope: SimpleNamespace,
) -> None:
    """Cleanup remains valid when there is no image series or focus to restore."""
    scope = shutdown_microscope
    scope.camera.is_acquiring = False
    scope.acquisition_focus_restore_position = None

    Microscope.end_acquisition(scope)

    scope.camera.close_image_series.assert_not_called()
    scope.move_stage.assert_not_called()
    scope.shutter.close_shutter.assert_called_once_with()
    for laser in scope.laser.values():
        laser.turn_off.assert_called_once_with()
