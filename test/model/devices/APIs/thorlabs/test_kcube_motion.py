"""Check native parameter ordering without loading a Kinesis installation."""

import ctypes
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest

from navigate.model.devices.APIs import thorlabs


@pytest.fixture
def library(monkeypatch):
    dll = Mock()
    monkeypatch.setattr(ctypes, "WinDLL", lambda path: dll, raising=False)
    return dll


def test_stepper_velocity_does_not_overwrite_acceleration(library):
    api = runpy.run_path(
        str(Path(thorlabs.__file__).with_name("kcube_steppermotor.py"))
    )

    def read(serial, acceleration, velocity):
        acceleration._obj.value = 1234
        velocity._obj.value = 5678

    library.SCC_GetStatusBits.return_value = 0
    library.SCC_GetVelParams.side_effect = read
    assert api["KST_GetVelocityParams"]("123") == (5678, 1234)
    api["KST_SetVelocityParams"]("123", 4321)
    library.SCC_SetVelParams.assert_called_once_with(b"123", 1234, 4321)


def test_inertial_motor_preserves_voltage_and_refuses_a_moving_channel(library):
    api = runpy.run_path(str(Path(thorlabs.__file__).with_name("kcube_inertial.py")))

    def read(serial, channel, voltage, rate, acceleration):
        voltage._obj.value = 98
        rate._obj.value = 100
        acceleration._obj.value = 200

    library.KIM_GetStatusBits.side_effect = [0x10, 0]
    library.KIM_GetDriveOPParameters.side_effect = read
    assert api["KIM_GetDriveOPParameters"]("123", 2) == (98, 100, 200)
    with pytest.raises(RuntimeError, match="stop"):
        api["KIM_SetVelocityParams"]("123", 2, 120, 200)
    api["KIM_SetVelocityParams"]("123", 2, 120, 200)
    library.KIM_SetDriveOPParameters.assert_called_once_with(b"123", 2, 98, 120, 200)
