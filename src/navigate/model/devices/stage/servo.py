"""Optional, explicitly commissioned stage servo-profile operations."""

from abc import ABC, abstractmethod
from typing import Any


class StageServoSettings(ABC):
    """Opt-in settings capability, independent of motion and position telemetry.

    Implementations serialize complete read/verify/write transactions on the
    shared hardware connection. Reads never move or configure hardware. Writes
    require an idle controller, a fresh revision and an explicit operation;
    acquisition ownership must exclude them. Unsupported axes are reported, not
    assigned invented settings. Stop must not depend on profile verification.
    """

    @abstractmethod
    def verify_servo_profile(self) -> None:
        """Reject unverified commissioned settings before motion or acquisition."""

    def finish_hardware_home(self) -> None:
        """Finish optional homing cleanup before shutdown; default devices have none."""

    @abstractmethod
    def servo_settings(self, request: dict[str, Any]) -> dict[str, Any]:
        """Read settings or perform one reviewed, revision-bound operation.

        Parameters
        ----------
        request : dict
            Operation (read, export, approve, use_profile, save_preset or restore),
            axis, preset, expected revision and operation-specific file paths.
            Optional homing providers also accept home, home_status, home_stop,
            and home_recover with a session token. Homing must return promptly
            and retain ownership until stop and settings restoration are verified.

        Returns
        -------
        dict
            Detached status, available operations and confirmed profile binding.
        """
