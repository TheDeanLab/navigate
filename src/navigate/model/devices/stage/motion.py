"""Optional per-axis controls for ordinary stage moves."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
import math
from typing import Callable


@dataclass(frozen=True)
class MotionSetting:
    """One device setting, valid only inside the controller transaction.

    The caller sends units, optional notes and confirmation text to the GUI.
    The model retains all I/O and validation, including conversion to the
    nearest value representable on a discrete controller.
    """

    unit: str
    read: Callable[[], float]
    write: Callable[[float], None]
    note: str = ""
    warning: str = ""
    integer: bool = False
    simulated: bool = False
    minimum: float | None = None
    maximum: float | None = None
    normalize: Callable[[float], float] = float
    readback_matches: Callable[[float, float], bool] | None = None

    def validate(self, value: float) -> None:
        """Reject invalid input before any field in the row is written."""
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError("Enter a finite, positive value")
        if self.integer and not float(value).is_integer():
            raise ValueError(f"Enter whole {self.unit}")
        if self.minimum is not None and value < self.minimum:
            raise ValueError(f"Minimum is {self.minimum:g} {self.unit}")
        if self.maximum is not None and value > self.maximum:
            raise ValueError(f"Maximum is {self.maximum:g} {self.unit}")


class StageMotionSettings(ABC):
    """Expose only settings the device can both read and change."""

    @abstractmethod
    def motion_settings(
        self, axis: str
    ) -> AbstractContextManager[dict[str, MotionSetting]]:
        """Reserve the shared controller through read, write and verification.

        Parameters
        ----------
        axis : str
            Logical axis on this stage.

        Returns
        -------
        context manager
            Supported velocity and acceleration controls in controller units.
            Missing fields stay disabled. Entering never changes hardware.
        """


def motion_units(axis: str) -> tuple[str, str]:
    """Return velocity and acceleration units for linear or rotary axes."""
    return ("°/s", "°/s²") if axis == "theta" else ("mm/s", "mm/s²")


def command_fields(
    commands: tuple[str, str],
    units: tuple[str, str],
    read: Callable[[str], float],
    write: Callable[[str, float], None],
) -> dict[str, MotionSetting]:
    """Bind a controller's velocity and acceleration commands to one axis."""
    return {
        name: MotionSetting(unit, partial(read, cmd), partial(write, cmd))
        for name, cmd, unit in zip(("velocity", "acceleration"), commands, units)
    }
