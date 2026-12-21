"""Check native parameter ordering without loading a Kinesis installation."""

import ctypes
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.devices.APIs import thorlabs
from navigate.model.devices.APIs.thorlabs import kcube_requests


@pytest.fixture
def library(monkeypatch):
    dll = Mock()
    monkeypatch.setattr(ctypes, "WinDLL", lambda path: dll, raising=False)
    # Delayed replies keep the old DLL cache until the simulated clock advances.
    clock = SimpleNamespace(now=0, last=-1, due=None, enabled=False)
    dll.clock = clock

    def sleep(seconds: float) -> None:
        clock.now += seconds
        if clock.due is not None and clock.now >= clock.due:
            clock.last, clock.due = clock.due, None

    def monitor(serial, enabled, timeout) -> None:
        clock.enabled = enabled

    def age(serial, value) -> bool:
        value._obj.value = round((clock.now - clock.last) * 1000)
        return clock.enabled

    def request(*args) -> None:
        clock.due = clock.now + 0.16

    monkeypatch.setattr(
        kcube_requests,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
    )
    for prefix in ("KIM", "SCC"):
        getattr(dll, f"{prefix}_PollingDuration").return_value = 0
        getattr(dll, f"{prefix}_EnableLastMsgTimer").side_effect = monitor
        getattr(dll, f"{prefix}_TimeSinceLastMsgReceived").side_effect = age
        getattr(dll, f"{prefix}_RequestStatusBits").side_effect = request
    dll.SCC_RequestVelParams.side_effect = request
    dll.KIM_RequestDriveOPParameters.side_effect = request
    return dll


def test_stepper_velocity_does_not_overwrite_acceleration(library):
    api = runpy.run_path(
        str(Path(thorlabs.__file__).with_name("kcube_steppermotor.py"))
    )

    def read(serial, acceleration, velocity):
        if library.clock.due is not None:
            return
        acceleration._obj.value = 1234
        velocity._obj.value = 5678

    library.SCC_GetStatusBits.return_value = 0
    library.SCC_GetVelParams.side_effect = read
    assert api["KST_GetVelocityParams"]("123") == (5678, 1234)
    api["KST_SetVelocityParams"]("123", 4321)
    library.SCC_SetVelParams.assert_called_once_with(b"123", 1234, 4321)
    assert not library.clock.enabled


def test_inertial_motor_preserves_voltage_and_refuses_a_moving_channel(library):
    api = runpy.run_path(str(Path(thorlabs.__file__).with_name("kcube_inertial.py")))

    def read(serial, channel, voltage, rate, acceleration):
        if library.clock.due is not None:
            return
        voltage._obj.value = 98
        rate._obj.value = 100
        acceleration._obj.value = 200

    moving = iter([0x10, 0])
    library.KIM_GetStatusBits.side_effect = lambda *_: (
        0 if library.clock.due is not None else next(moving)
    )
    library.KIM_GetDriveOPParameters.side_effect = read
    assert api["KIM_GetDriveOPParameters"]("123", 2) == (98, 100, 200)
    with pytest.raises(RuntimeError, match="stop"):
        api["KIM_SetVelocityParams"]("123", 2, 120, 200)
    api["KIM_SetVelocityParams"]("123", 2, 120, 200)
    library.KIM_SetDriveOPParameters.assert_called_once_with(b"123", 2, 98, 120, 200)


def test_stepper_rejects_motion_after_delayed_status(library) -> None:
    api = runpy.run_path(
        str(Path(thorlabs.__file__).with_name("kcube_steppermotor.py"))
    )
    library.clock.enabled = True
    library.SCC_GetStatusBits.side_effect = lambda *_: (
        0 if library.clock.due is not None else 0x10
    )
    with pytest.raises(RuntimeError, match="stop"):
        api["KST_SetVelocityParams"]("123", 100, 200)
    library.SCC_SetVelParams.assert_not_called()
    library.SCC_EnableLastMsgTimer.assert_not_called()


@pytest.mark.parametrize("missing", ["SCC_RequestVelParams", "SCC_RequestStatusBits"])
def test_no_reply_never_uses_cached_parameters_or_idle_status(
    library, missing: str
) -> None:
    api = runpy.run_path(
        str(Path(thorlabs.__file__).with_name("kcube_steppermotor.py"))
    )
    library.SCC_PollingDuration.return_value = 250
    getattr(library, missing).side_effect = None
    library.SCC_GetStatusBits.return_value = 0
    acceleration = None if missing == "SCC_RequestVelParams" else 100
    with pytest.raises(TimeoutError):
        api["KST_SetVelocityParams"]("123", 120, acceleration)
    library.SCC_GetVelParams.assert_not_called()
    library.SCC_GetStatusBits.assert_not_called()
    library.SCC_SetVelParams.assert_not_called()
    library.SCC_StopPolling.assert_called_once_with(b"123")
    library.SCC_StartPolling.assert_called_once_with(b"123", 250)
    assert not library.clock.enabled


def test_uninitialized_parameters_are_never_written(library) -> None:
    api = runpy.run_path(str(Path(thorlabs.__file__).with_name("kcube_inertial.py")))
    with pytest.raises(RuntimeError, match="Invalid KIM"):
        api["KIM_SetVelocityParams"]("123", 2, 120, 200)
    library.KIM_SetDriveOPParameters.assert_not_called()
