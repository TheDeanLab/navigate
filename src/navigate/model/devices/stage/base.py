# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted for academic and research use only (subject to the
# limitations in the disclaimer below) provided that the following conditions are met:
#
#      * Redistributions of source code must retain the above copyright notice,
#      this list of conditions and the following disclaimer.
#
#      * Redistributions in binary form must reproduce the above copyright
#      notice, this list of conditions and the following disclaimer in the
#      documentation and/or other materials provided with the distribution.
#
#      * Neither the name of the copyright holders nor the names of its
#      contributors may be used to endorse or promote products derived from this
#      software without specific prior written permission.
#
# NO EXPRESS OR IMPLIED LICENSES TO ANY PARTY'S PATENT RIGHTS ARE GRANTED BY
# THIS LICENSE. THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND
# CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
# PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR
# CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
# EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
# PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR
# BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER
# IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

# Standard Imports
import logging
from multiprocessing.managers import ListProxy
from typing import Any
from abc import ABC, abstractmethod

# Third Party Imports

# Local Imports
from navigate.tools.decorators import log_initialization
from navigate.config.configuration_schema import SettingSpec

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


@log_initialization
class StageBase(ABC):
    """Stage Parent Class"""

    configuration_schema = {
        "axes": SettingSpec(
            str,
            default="",
            label="Axes",
            help_text="Comma-separated software axes provided by this stage.",
            required=True,
        ),
        "axes_mapping": SettingSpec(
            str,
            default="",
            label="Axes Mapping",
            help_text="Controller-axis mapping corresponding to the configured axes.",
            required=False,
        ),
        "joystick_axes": SettingSpec(
            str,
            default="",
            label="Joystick Axes",
            help_text="Stage axes controlled by the joystick, saved as a list.",
            required=False,
        ),
        "coupled_axes": SettingSpec(
            str,
            default="",
            label="Coupled Axes",
            help_text=(
                "Enter comma-separated leader:follower pairs for axes that move "
                "together, for example: x:x1, y:y1."
            ),
            required=False,
        ),
    }

    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        device_id: int = 0,
    ) -> None:
        """Initialize the stage.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope
        device_id : int
            Device ID. Default is 0.
        """
        #: Any: Device connection object.
        self.device_connection = device_connection

        stage_configuration = configuration["configuration"]["microscopes"][
            microscope_name
        ]["stage"]
        if isinstance(stage_configuration["hardware"], (list, ListProxy)):

            #: list: List of stage axes available.
            self.axes = list(stage_configuration["hardware"][device_id]["axes"])

            device_axes = stage_configuration["hardware"][device_id].get(
                "axes_mapping", []
            )

            #: int: Feedback alignment value for the stage. Default is None.
            self.stage_feedback = stage_configuration["hardware"][device_id].get(
                "feedback_alignment", None
            )
        else:
            self.axes = list(stage_configuration["hardware"]["axes"])
            device_axes = stage_configuration["hardware"].get("axes_mapping", [])
            self.stage_feedback = stage_configuration["hardware"].get(
                "feedback_alignment", None
            )

        if device_axes is None:
            device_axes = []

        if len(self.axes) > len(device_axes):
            log_string = (
                f"{microscope_name}: Stage axes mapping is not specified in "
                "the configuration file, will use default settings."
            )
            logger.debug(log_string)

        #: dict: Dictionary of stage axes and their corresponding hardware axes.
        self.axes_mapping = dict(zip(self.axes, device_axes))

        """Initial setting for all positions
        self.x_pos, self.y_pos etc are the true axis positions, no matter whether
        the stages are zeroed or not. All units are in microns.
        """
        for ax in self.axes:
            setattr(self, f"{ax}_pos", 0)
            if (
                f"{ax}_min" not in stage_configuration
                or f"{ax}_max" not in stage_configuration
            ):
                logger.warning(f"Stage {ax} limits not set in configuration file.")
            setattr(self, f"{ax}_min", stage_configuration.get(f"{ax}_min", -10000))
            setattr(self, f"{ax}_max", stage_configuration.get(f"{ax}_max", 10000))

        #: bool: Whether the stage has limits enabled or not. Default is True.
        self.stage_limits = True

        #: stage_configuration
        self.stage_configuration = stage_configuration

    def __del__(self) -> None:
        """Destructor for the StageBase class."""
        pass

    def __str__(self) -> str:
        """Return a string representation of the stage."""
        return "StageBase"

    @abstractmethod
    def report_position(self) -> dict[str, float]:
        """Reports the position for all axes, and create position dictionary.

        This abstract method must be implemented by all subclasses.

        Returns
        -------
        position_dict : dict
            Dictionary containing the position of all axes
        """
        pass

    @abstractmethod
    def move_absolute(
        self, move_dictionary: dict[str, float], wait_until_done=False
    ) -> bool:
        """Move the stage to an absolute position.

        This abstract method must be implemented by all subclasses.

        Parameters
        ----------
        move_dictionary : dict
            A dictionary of values required for movement.
            Includes 'x_abs', 'y_abs', etc. for one or more axes.
            Expect values in micrometers, except for theta, which is in degrees.
        wait_until_done : bool, optional
            If True, wait until the move is complete before returning. Default is False.

        Returns
        -------
        bool
            True if the move was successful, False otherwise.
        """
        pass

    @abstractmethod
    def move_axis_absolute(
        self, axis: str, position: float, wait_until_done=False
    ) -> bool:
        """Move a single axis to an absolute position.

        This abstract method must be implemented by all subclasses.

        Parameters
        ----------
        axis : str
            The axis to move (e.g., 'x', 'y', 'z', 'f', 'theta').
        position : float
            The absolute position to move to in micrometers (or degrees for theta).
        wait_until_done : bool, optional
            If True, wait until the move is complete before returning. Default is False.

        Returns
        -------
        bool
            True if the move was successful, False otherwise.
        """
        pass

    @abstractmethod
    def stop(self) -> None:
        """Stop all stage movement abruptly.

        This abstract method must be implemented by all subclasses.

        """
        pass

    def get_position_dict(self) -> dict[str, float]:
        """Return a dictionary with the saved stage positions.

        Returns
        -------
        dict
            Dictionary of stage positions.
        """
        position_dict = {}
        for ax in self.axes:
            ax_str = f"{ax}_pos"
            position_dict[ax_str] = getattr(self, ax_str)
        return position_dict

    def get_abs_position(self, axis: str, axis_abs: float) -> float:
        """Ensure the requested position is within axis bounds and return it.

        Parameters
        ----------
        axis : str
            An axis: x, y, z, f, theta
        axis_abs : float
            Absolute position value

        Returns
        -------
        float
            Position to move the stage to for this axis.
        """
        try:
            # Get all necessary attributes.
            # If we can't, we'll move to the error case (e.g., -1e50).
            axis_min, axis_max = getattr(self, f"{axis}_min"), getattr(
                self, f"{axis}_max"
            )
        except (KeyError, AttributeError) as e:
            # Alert the user, but don't kill the thread
            msg = f"No key {e} in move_dictionary or axis missing from {self.axes}."
            logger.debug(msg)
            print(msg)
            return -1e50

        if not self.stage_limits:
            return axis_abs

        # Check that our position is within the axis bounds, fail if it's not.
        if (axis_min > axis_abs) or (axis_max < axis_abs):
            log_string = (
                f"Absolute movement stopped: {axis} limit would be reached!"
                f"{axis_abs} is not in the range {axis_min} to {axis_max}."
            )
            logger.info(log_string)
            print(log_string)
            # Return a ridiculous value to make it clear we've failed.
            # This is to avoid returning a duck type.
            return -1e50
        return axis_abs

    def verify_abs_position(self, move_dictionary: dict, is_strict=False) -> dict:
        """Ensure the requested moving positions are within axes bounds

        Parameters
        ----------
        move_dictionary : dict
            A dictionary of values required for movement.
            Includes 'x_abs', 'y_abs', etc. for one or more axes.
            Expect values in micrometers, except for theta, which is in degrees.
        is_strict : bool, optional
            If True, return an empty dict if any axis is out of bounds.

        Returns
        -------
        dict
            a verified moving dict {axis: abs_position}
        """
        abs_pos_dict = {}
        result_flag = True
        for axis in self.axes_mapping.keys():
            if f"{axis}_abs" not in move_dictionary:
                continue
            axis_abs = move_dictionary[f"{axis}_abs"]
            axis_min = getattr(self, f"{axis}_min")
            axis_max = getattr(self, f"{axis}_max")

            if self.stage_limits and ((axis_abs < axis_min) or (axis_abs > axis_max)):
                log_string = (
                    f"Absolute movement stopped: {axis} limit would be reached!"
                    f"{axis_abs} is not in the range {axis_min} to {axis_max}."
                )
                logger.info(log_string)
                print(log_string)
                result_flag = False
            else:
                abs_pos_dict[axis] = axis_abs

        if is_strict and not result_flag:
            return {}
        return abs_pos_dict

    def update_limits(self) -> None:
        for ax in self.axes:
            setattr(
                self, f"{ax}_min", self.stage_configuration.get(f"{ax}_min", -10000)
            )
            setattr(self, f"{ax}_max", self.stage_configuration.get(f"{ax}_max", 10000))

    def close(self) -> None:
        """Close the stage."""
        pass
