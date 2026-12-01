# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.
# Redistribution and use in source and binary forms, with or without
# modification, are permitted for academic and research use only (subject to the
# limitations in the disclaimer below) provided that the following conditions are met:

#      * Redistributions of source code must retain the above copyright notice,
#      this list of conditions and the following disclaimer.

#      * Redistributions in binary form must reproduce the above copyright
#      notice, this list of conditions and the following disclaimer in the
#      documentation and/or other materials provided with the distribution.

#      * Neither the name of the copyright holders nor the names of its
#      contributors may be used to endorse or promote products derived from this
#      software without specific prior written permission.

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
#

# Standard library imports
import time
import ast
from functools import reduce
from threading import Lock
from typing import TYPE_CHECKING
import logging
from multiprocessing.managers import ListProxy
import json

# Third party imports

# Local application imports
from .image_writer import ImageWriter
from navigate.config.configuration_schema import CollectionSpec, SettingSpec
from navigate.model.features.base import FeatureBase
from navigate.model.autofocus_reference import (
    AutofocusStageReference,
    resolve_autofocus_focus,
)
from navigate.tools.common_functions import VariableWithLock
from navigate.model.waveforms import remote_focus_ramp
from navigate.tools.stack_geometry import (
    StackAxis,
    StackGeometry,
    StackReference,
    focus_position,
    stack_position,
)
from navigate.model.stack_acquisition import RelativeStackPlan
from navigate.model.utils.exceptions import UserVisibleException
from navigate.tools.stack_progress import StackProgressPlan, StackProgressTracker

if TYPE_CHECKING:
    from navigate.model.model import Model

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


THETA_MOVE_EPSILON = 1e-9


def stage_move_requires_pause(
    delta_distances: list[float],
    stage_distance_threshold: float,
    theta_delta: float = 0.0,
) -> bool:
    """Return True when a stage move should pause camera frame reads."""
    return any(
        abs(distance) > stage_distance_threshold for distance in delta_distances
    ) or (abs(theta_delta) > THETA_MOVE_EPSILON)


class Snap(FeatureBase):
    """Snap class for capturing data frames using a microscope.

    This class provides functionality to capture data frames using a microscope
    and log information about the camera and frame IDs.

    Notes
    -----
    - This class is used to capture data frames using a microscope and log
      relevant information, such as the active camera and frame IDs.

    - The `Snap` class is typically used for capturing individual frames during
      microscopy experiments.

    - The data capture process involves capturing frames and logging
      camera-related information.

    - The `config_table` attribute is used to define the configuration for the
      data capture process, specifically the main data capture function.
    """

    parameter_schema = {
        "saving_flag": SettingSpec(
            bool,
            default=False,
            label="Save Frames",
            help_text="Mark snapped frames to be written by the active image writer.",
        ),
    }

    def __init__(self, model, saving_flag=False):
        """Initialize the Snap class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for data capture.
        """
        #: MicroscopeModel: The microscope model associated with the data capture.
        self.model = model

        #: bool: Saving each frames
        self.saving_flag = saving_flag

        #: dict: A dictionary defining the configuration for the data capture process.
        self.config_table = {
            "signal": {"main": self.signal_func},
            "data": {"main": self.data_func},
        }

    def signal_func(self) -> bool:
        """Mark saving flags in the signal function"""
        if self.saving_flag:
            self.model.mark_saving_flags([self.model.frame_id])
        return True

    def data_func(self, frame_ids: list) -> bool:
        """Capture data frames and log camera information.

        This method captures data frames using the microscope and logs information
        about the active camera and the provided frame IDs.

        Parameters
        ----------
        frame_ids : list
            A list of frame IDs for which data frames should be captured.

        Returns
        -------
        bool
            A boolean value indicating the success of the data capture process.
        """
        logger.info(f"the camera is:{self.model.active_microscope_name}, {frame_ids}")
        return True


class WaitForExternalTrigger(FeatureBase):
    """WaitForExternalTrigger class to time features using external input.

    This class waits for either an external trigger (or the timeout) before continuing
    on to the next feature block in the list. Useful when combined with LoopByCount
    when each iteration may depend on some external event happening.

    Notes
    -----
    - This class pauses the data thread while waiting for the trigger to avoid
      camera timeout issues.

    - Only digital triggers are handeled at this time: use the PFI inputs on the DAQ.
    """

    parameter_schema = {
        "trigger_channel": SettingSpec(
            str,
            default="/PCIe-6738/PFI4",
            label="Trigger Channel",
            help_text="DAQ digital input channel that will receive the external trigger.",
            required=True,
        ),
        "timeout": SettingSpec(
            float,
            default=-1,
            label="Timeout",
            help_text="Maximum wait time in seconds. Negative values wait forever.",
            step=0.1,
            required=True,
        ),
    }

    def __init__(self, model, trigger_channel="/PCIe-6738/PFI4", timeout=-1):
        """Initialize the WaitForExternalTrigger class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for synchronization.
        trigger_channel : str
            The name of the DAQ PFI digital input.
        timeout : float
            Continue on anyway if timeout is reached. timeout < 0 will
            run forever.
        """
        self.model = model

        self.wait_interval = 0.001  # sec

        self.task = None
        self.trigger_channel = trigger_channel
        self.timeout = timeout

        self.config_table = {
            "signal": {
                "main": self.signal_func,
            }
        }

    def signal_func(self):

        # Pause the data thread to prevent camera timeout
        self.model.pause_data_thread()

        result = self.model.active_microscope.daq.wait_for_external_trigger(
            self.trigger_channel, self.wait_interval, self.timeout
        )

        # Resume the data thread
        self.model.resume_data_thread()

        return result


class ProjectionMode(FeatureBase):

    parameter_schema = {
        "axis": SettingSpec(
            str,
            default="z",
            label="Stage Axis",
            help_text="Stage axis used for projection-mode scanning.",
            required=True,
        ),
        "galvo_num": SettingSpec(
            int,
            default=0,
            label="Galvo Number",
            help_text="Index of the galvo used for shear control.",
            minimum=0,
            step=1,
            required=True,
        ),
        "enable": SettingSpec(
            bool,
            default=True,
            label="Enable",
            help_text="Turn projection mode on or off.",
        ),
        "z_range": SettingSpec(
            float,
            default=None,
            label="Z Range",
            help_text="Optional scan range override. Leave empty to use current settings.",
            minimum=0,
            step=0.1,
        ),
        "shear_amp": SettingSpec(
            float,
            default=None,
            label="Shear Amplitude",
            help_text="Optional shear amplitude override. Leave empty to use current settings.",
            step=0.1,
        ),
    }

    def __init__(
        self, model, axis="z", galvo_num=0, enable=True, z_range=None, shear_amp=None
    ):

        self.model = model

        self.enable = enable

        self.z_range = z_range
        self.shear_amp = shear_amp

        self.microscope_state = None
        self.waveform_constants = None

        self.galvo_stage = model.active_microscope.stages[axis]
        self.shear_galvo = model.active_microscope.galvo[f"galvo_{galvo_num}"]

        self.galvo_num = galvo_num

        self.exposure_times = None
        self.sweep_times = None
        self.channels = None

        self.current_channel_in_list = 0

        self.config_table = {"signal": {"main": self.toggle_projection_mode}}

    def toggle_projection_mode(self):

        self.microscope_state = self.model.configuration["experiment"][
            "MicroscopeState"
        ]
        self.waveform_constants = self.model.configuration["waveform_constants"]

        self.exposure_times, self.sweep_times = (
            self.model.active_microscope.get_exposure_sweep_times()
        )

        if self.enable:
            self.setup_projection()
        else:
            self.disable_projection()

        return True

    def setup_projection(self):

        self.microscope_state["waveform_template"] = "Confocal-Projection"

        self.channels = self.microscope_state["selected_channels"]

        remote_focus_delay = (
            float(self.waveform_constants["other_constants"]["remote_focus_delay"])
            / 1000
        )
        remote_focus_ramp_falling = (
            float(
                self.waveform_constants["other_constants"]["remote_focus_ramp_falling"]
            )
            / 1000
        )

        z_range = (
            self.microscope_state["scanrange"] if self.z_range is None else self.z_range
        )
        shear_amp = (
            self.microscope_state["shear_amp"]
            if self.shear_amp is None
            else self.shear_amp
        )

        waveform_dict = {}
        for channel_key in self.microscope_state["channels"].keys():

            channel = self.microscope_state["channels"][channel_key]

            if channel["is_selected"]:

                waveform_dict[channel_key] = remote_focus_ramp(
                    sample_rate=self.galvo_stage.sample_rate,
                    exposure_time=self.exposure_times[channel_key],
                    sweep_time=self.sweep_times[channel_key],
                    remote_focus_delay=remote_focus_delay,
                    fall=remote_focus_ramp_falling,
                    camera_delay=self.galvo_stage.camera_delay,
                    amplitude=eval(
                        self.galvo_stage.volts_per_micron, {"x": 0.5 * (z_range)}
                    ),
                )

        self.galvo_stage.update_waveform(waveform_dict)

        self.set_shear_amplitude(shear_amp)

    def set_shear_amplitude(self, amp):

        self.waveform_constants["galvo_constants"][f"Galvo {self.galvo_num}"][
            self.microscope_state["microscope_name"]
        ][self.microscope_state["zoom"]]["amplitude"] = amp

        self.shear_galvo.adjust(self.exposure_times, self.sweep_times)

    def disable_projection(self):

        self.microscope_state["waveform_template"] = "Default"

        self.galvo_stage.waveform_dict = {}

        self.set_shear_amplitude(0)

        # self.galvo_stage.ao_task = None

        self.galvo_stage.switch_mode(
            "normal",
            # exposure_times = self.exposure_times,
            # sweep_times = self.sweep_times
        )


class WaitToContinue(FeatureBase):
    """WaitToContinue class for synchronizing signal and data acquisition.

    This feature is used to synchronize signal and data acquisition processes, allowing
    the faster one to wait until the other one ends.

    Notes
    -----
    - This class is used to synchronize signal and data acquisition processes in a
      controlled manner. It ensures that the faster process waits for the slower one to
      complete, improving synchronization during microscopy experiments.

    - The synchronization process involves using locks to control when the signal and
      data acquisition processes are allowed to proceed.

    - The `config_table` attribute defines the configuration for each stage of the
      synchronization process, including initialization, main execution, and cleanup
      steps.

    - The `first_enter_node` attribute tracks which process (signal or data) enters the
      node first to determine synchronization order.

    - The `WaitToContinue` class helps maintain order and synchronization between signal
      and data acquisition nodes in microscopy experiments.
    """

    def __init__(self, model):
        """Initialize the WaitToContinue class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for synchronization.
        """
        #: MicroscopeModel: The microscope model associated with the synchronization.
        self.model = model

        #: Lock: A lock for the signal acquisition process.
        self.pause_signal_lock = Lock()

        #: Lock: A lock for the data acquisition process.
        self.pause_data_lock = Lock()

        #: VariableWithLock: A variable to track which process enters the node first.
        self.first_enter_node = VariableWithLock(str)

        #: dict: A dictionary defining the configuration for the synchronization
        self.config_table = {
            "signal": {
                "init": self.pre_signal_func,
                "main": self.signal_func,
                "cleanup": self.cleanup,
            },
            "data": {
                "init": self.pre_data_func,
                "main": self.data_func,
                "cleanup": self.cleanup,
            },
        }

    def pre_signal_func(self):
        """Prepare for the signal acquisition stage and synchronize with data
        acquisition.

        This method prepares for the signal acquisition stage and synchronizes with
        the data acquisition process, ensuring that the slower process proceeds first.
        """
        with self.first_enter_node as first_enter_node:
            if first_enter_node.value == "":
                logger.debug("*** wait to continue enters signal " "first!")
                first_enter_node.value = "signal"
                if not self.pause_signal_lock.locked():
                    self.pause_signal_lock.acquire()
                if self.pause_data_lock.locked():
                    self.pause_data_lock.release()

    def signal_func(self):
        """Synchronize signal acquisition and release locks.

        This method synchronizes the signal acquisition process with data acquisition
        and releases any locks held.

        Returns
        -------
        bool
           A boolean value indicating the success of the synchronization process.
        """
        logger.debug(f"--wait to continue: {self.model.frame_id}")
        if self.pause_signal_lock.locked():
            self.pause_signal_lock.acquire()
        elif self.pause_data_lock.locked():
            self.pause_data_lock.release()
        self.first_enter_node.value = ""
        logger.debug(f"--wait to continue is done!: {self.model.frame_id}")
        return True

    def pre_data_func(self):
        """Prepare for the data acquisition stage and synchronize with signal
        acquisition.

        This method prepares for the data acquisition stage and synchronizes with the
        signal acquisition process, ensuring that the slower process proceeds first.
        """
        with self.first_enter_node as first_enter_node:
            if first_enter_node.value == "":
                logger.debug("*** wait to continue enters data " "node first!")
                first_enter_node.value = "data"
                if not self.pause_data_lock.locked():
                    self.pause_data_lock.acquire()
                if self.pause_signal_lock.locked():
                    self.pause_signal_lock.release()

    def data_func(self, frame_ids):
        """Synchronize data acquisition and release locks.

        This method synchronizes the data acquisition process with signal acquisition
        and releases any locks held.

        Parameters
        ----------
        frame_ids : list
            A list of frame IDs for which data acquisition should be performed.

        Returns
        -------
        bool
            A boolean value indicating the success of the synchronization process.
        """
        logger.debug(f"**wait to continue? {frame_ids}")
        if self.pause_data_lock.locked():
            self.pause_data_lock.acquire()
        elif self.pause_signal_lock.locked():
            self.pause_signal_lock.release()
        self.first_enter_node.value = ""
        logger.debug(f"**wait to continue is done! {frame_ids}")
        return True

    def cleanup(self):
        """Release any remaining locks during cleanup.

        This method releases any locks that may still be held during cleanup.
        """
        if self.pause_signal_lock.locked():
            self.pause_signal_lock.release()
        if self.pause_data_lock.locked():
            self.pause_data_lock.release()


class LoopByCount(FeatureBase):
    """LoopByCount class for controlling signal and data acquisition loops.

    This class provides functionality to control signal and data acquisition loops by
    specifying the number of steps or frames to execute.

    Notes
    -----
    - This class is used to control signal and data acquisition loops by specifying the
      number of steps or frames to execute. It allows for flexible control of the
      acquisition process.

    - The `steps` parameter can be an integer specifying the number of steps/frames
      directly or a string representing a configuration reference to determine the loop
      count dynamically.

    - The loop control process involves tracking the remaining steps/frames and deciding
      whether to continue the loop or exit based on the remaining count.

    - The `LoopByCount` class is useful for controlling the number of acquisitions
      during microscopy experiments, either by specifying a fixed count or by
      dynamically determining it from configuration references.
    """

    parameter_schema = {
        "steps": SettingSpec(
            str,
            default=1,
            label="Number of loops",
            help_text=(
                "Loop count: an Integer value, or one of [channels, timepoints, positions]"
            ),
            required=True,
        ),
        "step_by_frame": SettingSpec(
            bool,
            default=False,
            label="Step By Frame",
            help_text="Count received frames instead of feature-node executions.",
        ),
        "is_nested": SettingSpec(
            bool,
            default=False,
            label="Nested Loop",
            help_text="If this loop is nested within another loop.",
        ),
    }

    def __init__(self, model, steps=1, step_by_frame=False, is_nested=False):
        """Initialize the LoopByCount class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for loop control.
        steps : int or str, optional
            The number of steps or a configuration reference to determine the loop
            count. Default is 1.
        step_by_frame : bool
            Count by number of frames received/ the number of entering this node.
        is_nested : bool
            The flag indicates whether the loop is nested within another loop.
        """
        #: MicroscopeModel: The microscope model associated with the loop control.
        self.model = model

        #: bool: A boolean value indicating whether to step by frame or by step.
        self.step_by_frame = step_by_frame

        #: int: The remaining number of steps or frames.
        self.steps = steps

        #: bool: Flags indicate if nested loops
        self.is_nested = is_nested

        #: int: The remaining number of steps.
        self.signals = 1

        #: int: The remaining number of frames.
        self.data_frames = 1

        #: bool: Initialization flag
        self.initialized = VariableWithLock(bool)
        self.initialized.value = False

        #: int: signal/data end num
        self.end_count = VariableWithLock(int)
        self.end_count.value = 0

        #: dict: A dictionary defining the configuration for the loop control process.
        self.config_table = {
            "signal": {
                "init": self.pre_func,
                "main": self.signal_func,
            },
            "data": {"init": self.pre_func, "main": self.data_func},
        }

    def pre_func(self):
        """Initialize loop parameters"""
        if self.initialized.value:
            return

        with self.initialized as initialized:
            if initialized.value:
                return

            steps = self.get_steps()

            self.signals = steps
            self.data_frames = steps
            initialized.value = True

            logger.debug(f"LoopByCount-initialize: {self.signals}, {self.data_frames}")

    def signal_func(self):
        """Control the signal acquisition loop and update the remaining steps.

        This method controls the signal acquisition loop by decrementing the remaining
        steps. It determines whether to continue the loop or exit based on the
        remaining count.

        Returns
        -------
        bool
            A boolean value indicating whether to continue the loop.
        """
        self.signals -= 1
        if self.signals <= 0:
            if self.is_nested:
                self.synchronize("signal")
            return False
        return True

    def data_func(self, frame_ids):
        """Control the data acquisition loop and update the remaining frames or steps.

        This method controls the data acquisition loop by decrementing the remaining
        frames or steps. It determines whether to continue the loop or exit based on
        the remaining count.

        Parameters
        ----------
        frame_ids : list
            A list of frame IDs for which data acquisition should be performed.

        Returns
        -------
        bool
            A boolean value indicating whether to continue the loop.
        """
        if self.step_by_frame:
            self.data_frames -= len(frame_ids)
        else:
            self.data_frames -= 1
        if self.data_frames <= 0:
            if self.is_nested:
                self.synchronize("data")
            return False
        return True

    def get_steps(self):
        """Get number of steps

        Returns
        --------
        int
            Number of steps.
        """
        steps = self.steps

        if type(steps) is int:
            return steps
        if steps == "channels":
            return len(self.model.active_microscope.available_channels)
        elif steps == "positions":
            return len(self.model.configuration["multi_positions"]) - 1
        elif steps == "timepoints":
            return self.model.configuration["experiment"]["MicroscopeState"].get(
                "timepoints", 1
            )
        else:
            try:
                parameters = steps.split(".")
                config_ref = reduce((lambda pre, n: f"{pre}['{n}']"), parameters, "")
                steps = eval(f"self.model.configuration{config_ref}")
            except:  # noqa
                return 1

            if type(steps) in [list, ListProxy]:
                return len(steps)
            else:
                return int(steps)

    def synchronize(self, thread_name):
        """Synchronize signal and data function

        Parameters
        ----------
        thread_name : bool
            Signal or Data
        """
        logger.debug(f"LoopByCount-Synchronize {thread_name}")
        with self.end_count as end_count:
            if end_count.value == 1:
                self.initialized.value = False
                end_count.value += 1
                return
            end_count.value += 1

        while self.end_count.value < 2:
            time.sleep(0.001)

        self.end_count.value = 0

        logger.debug(f"LoopByCount-Synchronize {thread_name} ends.")


class PrepareNextChannel(FeatureBase):
    """PrepareNextChannel class for preparing microscopes for the next imaging channel.

    This class provides functionality to prepare multiple microscopes, including virtual
    microscopes and the primary microscope, for the next imaging channel during
    microscopy experiments.

    Notes
    -----
    - This class is used to prepare multiple microscopes for the next imaging
      channel, ensuring that both virtual microscopes and the primary microscope are
      ready for the next step in microscopy experiments.

    - The `PrepareNextChannel` class is typically used to manage the preparation of
      microscopes before transitioning to a new imaging channel.

    - The channel preparation process involves calling the `prepare_next_channel()`
      method for each virtual microscope and the active microscope.

    - The `config_table` attribute is used to define the configuration for the
      channel preparation process, specifically the main preparation function.
    """

    def __init__(self, model: "Model", *, apply_defocus: bool = True) -> None:
        """Initialize the PrepareNextChannel class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for channel preparation.
        apply_defocus : bool, optional
            Apply automatic focus offsets on the active microscope. Virtual
            microscopes retain their independent channel preparation.
        """
        #: MicroscopeModel: Microscope model associated with the channel preparation.
        self.model = model
        #: bool: Whether active-microscope preparation owns channel focus.
        self.apply_defocus = apply_defocus

        #: dict: A dictionary defining the configuration for the channel preparation
        self.config_table = {"signal": {"main": self.signal_func}}

    def signal_func(self) -> bool:
        """Prepare virtual and active microscopes for the next imaging channel.

        This method prepares virtual microscopes, if any, followed by the active
        microscope for the next imaging channel.

        Returns
        -------
        bool
            A boolean value indicating the success of the channel preparation process.
        """
        # prepare virtual microscopes before the primary microscope
        for microscope_name in self.model.virtual_microscopes:
            self.model.virtual_microscopes[microscope_name].prepare_next_channel()

        if self.apply_defocus:
            self.model.active_microscope.prepare_next_channel()
        else:
            self.model.active_microscope.prepare_next_channel(apply_defocus=False)

        return True


class MoveToNextPositionInMultiPositionTable(FeatureBase):
    """MoveToNextPositionInMultiPositionTable class for advancing in a multi-position
    table.

    This class provides functionality to move to the next position in a multi-position
    table and control the data thread accordingly.

    Notes
    -----
    - This class is used to advance to the next position in a multi-position table,
      controlling the data thread based on stage distance thresholds.

    - The `MoveToNextPositionInMultiPositionTable` class is typically used to automate
      position changes during microscopy experiments, ensuring proper data thread
      management.

    - The position control process involves moving to the next position in the table,
      pausing the data thread if necessary, and resuming it after the movement.

    - The `config_table` attribute defines the configuration for the position control
      process, including signal acquisition and cleanup steps.
    """

    parameter_schema = {
        "resolution_value": SettingSpec(
            str,
            default=None,
            label="Resolution",
            help_text="Microscope/resolution name for the source multi-position table.",
            dynamic_source="microscopes",
        ),
        "zoom_value": SettingSpec(
            str,
            default=None,
            label="Zoom",
            help_text="Zoom value for the source multi-position table.",
            dynamic_source="zoom_values",
            depends_on="resolution_value",
        ),
        "offset": CollectionSpec(
            item_schema={},
            storage="single_mapping",
            label="Offset",
            help_text="Optional stage offsets keyed by axis.",
            dynamic_source="stage_axes",
        ),
    }

    def __init__(self, model, resolution_value=None, zoom_value=None, offset=None):
        """Initialize the MoveToNextPositionInMultiPositionTable class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for position control.
        resolution_value : str
            The resolution/microscope name of the current multiposition table
        zoom_value : str
            The zoom name. For example "1x", "2x", ...
        offset : dict
            The position offsets keyed by axis name.
        """
        #: MicroscopeModel: The microscope model associated with position control.
        self.model = model

        #: dict: A dictionary defining the configuration for the position control
        self.config_table = {
            "signal": {
                "init": self.pre_signal_func,
                "main": self.signal_func,
                "cleanup": self.cleanup,
            },
            "node": {"device_related": True},
        }

        #: int: The current index of the position being acquired in the multi-position
        self.pre_z = None

        #: int: The current index of the position being acquired in the multi-position
        self.current_idx = 0

        #: dict: A dictionary defining the configuration for the position control
        self.multiposition_table = []

        #: int: The total number of positions in the multi-position table.
        self.position_count = 0

        #: int: The stage distance threshold for pausing the data thread.
        self.stage_distance_threshold = 1000

        #: str: The microscope name/resolution name
        self.resolution_value = resolution_value

        #: str: The zoom value
        self.zoom_value = zoom_value

        #: dict: stage offset table
        self.offset = offset

        #: bool: The flag indicates whether this node is initialized
        self.initialized = False

    def normalize_stage_offset(self):
        """Normalize optional stage offsets into an axis-keyed float mapping."""
        offset = self.offset
        axes_num = len(self.stage_axes)
        if type(offset) is str:
            try:
                offset = ast.literal_eval(offset)
            except (SyntaxError, ValueError):
                offset = {}
        if not offset:
            offset = {}

        if isinstance(offset, dict):
            normalized_offset = {}
            for axis in self.stage_axes:
                try:
                    normalized_offset[axis] = float(offset.get(axis, 0))
                except (ValueError, TypeError):
                    normalized_offset[axis] = 0
            self.offset = normalized_offset
            return

        if type(offset) is not list:
            offset = [0] * axes_num

        if len(offset) < axes_num:
            offset[len(offset) : axes_num] = [0] * (axes_num - len(offset))
        self.offset = {}
        for i, axis in enumerate(self.stage_axes):
            try:
                self.offset[axis] = float(offset[i])
            except (ValueError, TypeError):
                self.offset[axis] = 0

    def pre_signal_func(self):
        """Calculate stage offset if applicable."""
        if self.initialized:
            return
        self.initialized = True

        # the first row will be headers
        self.multiposition_table = self.model.configuration["multi_positions"][1:]
        headers = self.model.configuration["multi_positions"][0]

        #: list: The list of stage axes (e.g., X, Y, Z, THETA, F)
        self.stage_axes = list(self.model.active_microscope.stages.keys())

        #: list: The list of axes indices corresponding to the stage axes in the
        #: multi-position table.
        self.axes_index = [headers.index(axis.upper()) for axis in self.stage_axes]
        self.position_count = len(self.multiposition_table)
        self.normalize_stage_offset()

        curr_resolution = self.model.active_microscope_name
        curr_zoom = self.model.active_microscope.zoom.zoomvalue
        if not self.resolution_value or not self.zoom_value:
            return
        if curr_resolution == self.resolution_value and curr_zoom == self.zoom_value:
            return
        # calculate offset
        if curr_resolution != self.resolution_value:
            stage_offset = self.model.configuration["configuration"]["microscopes"][
                self.resolution_value
            ]["stage"]
            curr_stage_offset = self.model.configuration["configuration"][
                "microscopes"
            ][curr_resolution]["stage"]
            for axis in self.stage_axes:
                self.offset[axis] = (
                    self.offset[axis]
                    + curr_stage_offset.get(axis + "_offset", 0)
                    - stage_offset.get(axis + "_offset", 0)
                )
        else:
            solvent = self.model.configuration["experiment"]["Saving"]["solvent"]
            stage_solvent_offsets = self.model.active_microscope.zoom.stage_offsets
            if solvent in stage_solvent_offsets.keys():
                stage_offset = stage_solvent_offsets[solvent]
                for axis in self.stage_axes:
                    if axis not in stage_offset.keys():
                        continue
                    try:
                        self.offset[axis] = self.offset[axis] + float(
                            stage_offset[axis][self.zoom_value][curr_zoom]
                        )
                    except (ValueError, KeyError):
                        print(
                            f"*** Offsets from {self.zoom_value} to {curr_zoom} are "
                            f"not implemented! There is not enough information in the "
                            f"configuration.yaml file!"
                        )
        logger.debug(f"Using stage offset {self.offset}")

    def signal_func(self):
        """Move to the next position in the multi-position table and control the data
        thread.

        This method advances to the next position in the multi-position table,
        controls the data thread based on stage distance thresholds, and updates
        position-related information.

        Returns
        -------
        bool
            A boolean value indicating whether to continue the position control process.
        """
        logger.debug(
            f"multi-position current idx: {self.current_idx}, {self.position_count}"
        )
        if self.current_idx >= self.position_count:
            return False
        # add offset
        pos_dict = {
            axis: (
                self.multiposition_table[self.current_idx][self.axes_index[i]]
                + self.offset[axis]
            )
            for i, axis in enumerate(self.stage_axes)
        }
        # pause data thread if necessary
        if self.current_idx == 0:
            temp = self.model.get_stage_position()
            pre_stage_pos = dict(
                map(
                    lambda k: (k, temp[f"{k}_pos"]),
                    self.stage_axes,
                )
            )
        else:
            pre_stage_pos = {
                axis: (
                    self.multiposition_table[self.current_idx - 1][self.axes_index[i]]
                    + self.offset[axis]
                )
                for i, axis in enumerate(self.stage_axes)
            }
        delta_distances = [
            abs(pos_dict[axis] - pre_stage_pos[axis]) for axis in self.stage_axes
        ]
        theta_delta = 0.0
        if "theta" in pos_dict and "theta" in pre_stage_pos:
            theta_delta = pos_dict["theta"] - pre_stage_pos["theta"]
        should_pause_data_thread = stage_move_requires_pause(
            delta_distances,
            self.stage_distance_threshold,
            theta_delta,
        )
        if should_pause_data_thread:
            self.model.pause_data_thread()

        self.current_idx += 1
        # Make sure to go back to the beginning if using LoopByCount
        if self.current_idx == self.position_count:
            self.current_idx = 0

        abs_pos_dict = dict(map(lambda k: (f"{k}_abs", pos_dict[k]), pos_dict.keys()))
        logger.debug(f"MoveToNextPositionInMultiPosition: " f"{pos_dict}")
        self.model.move_stage(abs_pos_dict, wait_until_done=True)

        logger.debug("MoveToNextPositionInMultiPosition: move done")

        # resume data thread
        if should_pause_data_thread:
            self.model.resume_data_thread()
        self.model.active_microscope.central_focus = None
        if self.pre_z != pos_dict["z"]:
            self.pre_z = pos_dict["z"]
            return True

    def cleanup(self):
        """Cleanup method to resume the data thread.

        This method is responsible for resuming the data thread after position control.
        """
        self.model.resume_data_thread()


class StackPause(FeatureBase):
    """StackPause class for pausing stack acquisition.

    This class provides functionality to pause stack acquisition for a specified
    number of timepoints or based on a defined pause time. It manages the data thread
    accordingly.

    Notes
    -----
    - This class is used to pause stack acquisition for a specified number of timepoints
      or based on a defined pause time during microscopy experiments.

    - The `StackPause` class allows for flexible control of stack acquisition pauses,
      ensuring synchronization with data acquisition.

    - The stack pause control process involves managing the data thread, calculating
      pause times, and handling stack acquisition pauses.

    - The `config_table` attribute defines the configuration for the stack pause control
      process, specifically the main pause function.
    """

    parameter_schema = {
        "pause_num": SettingSpec(
            str,
            default="experiment.MicroscopeState.timepoints",
            label="Pause Count",
            help_text="Number of stack pauses, or a configuration reference to the count.",
            required=True,
        ),
    }

    def __init__(self, model, pause_num="experiment.MicroscopeState.timepoints"):
        """Initialize the StackPause class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for stack acquisition control.

        pause_num : int or str, optional
            The number of timepoints to pause stack acquisition or a configuration
            reference to determine the pause count dynamically. Default is
            "experiment.MicroscopeState.timepoints".
        """
        self.model = model
        self.pause_num = pause_num
        if type(pause_num) is str:
            try:
                parameters = pause_num.split(".")
                config_ref = reduce((lambda pre, n: f"{pre}['{n}']"), parameters, "")
                exec(f"self.pause_num = int(self.model.configuration{config_ref})")
            except:  # noqa
                self.pause_num = 1
        self.config_table = {"signal": {"main": self.signal_func}}

    def signal_func(self):
        """Pause stack acquisition based on timepoints or pause time and manage the
        data thread.

        This method pauses stack acquisition based on the remaining timepoints or
        defined pause time. It manages the data thread accordingly during the pause.
        """
        self.pause_num -= 1
        if self.pause_num <= 0:
            return
        pause_time = float(
            self.model.configuration["experiment"]["MicroscopeState"]["stack_pause"]
        )
        if pause_time <= 0:
            return
        current_channel = f"channel_{self.model.active_microscope.current_channel}"
        current_exposure_time = (
            float(
                self.model.configuration["experiment"]["MicroscopeState"]["channels"][
                    current_channel
                ]["camera_exposure_time"]
            )
            / 1000.0
        )
        if pause_time < 5 * current_exposure_time:
            time.sleep(pause_time)
        else:
            self.model.pause_data_thread()
            pause_time -= 2 * current_exposure_time
            while pause_time > 0:
                pt = min(pause_time, 0.1)
                time.sleep(pt)
                if self.model.stop_acquisition:
                    self.model.resume_data_thread()
                    return
                pause_time -= 0.1
            self.model.resume_data_thread()


class ZStackAcquisition(FeatureBase):
    """ZStackAcquisition class for controlling z-stack acquisition in microscopy.

    This class provides functionality to control z-stack acquisition, including managing
    z and focus positions, acquiring image data, and handling multi-channel
    acquisitions.

    Notes
    -----
    - This class is used to control z-stack acquisition during microscopy experiments,
      allowing for position cycling, multi-channel acquisitions, and image saving.

    - The z-stack acquisition process involves initializing parameters, controlling
      position and focus movements, handling data acquisition, and managing data threads.

    - The `config_table` attribute defines the configuration for the z-stack acquisition
      process, including signal acquisition, data handling, and node type.
    """

    _stack_progress: "StackProgressTracker | None"

    parameter_schema = {
        "get_origin": SettingSpec(
            bool,
            default=False,
            label="Get Origin",
            help_text="Record the current z/f positions as the stack origin.",
        ),
        "saving_flag": SettingSpec(
            bool,
            default=False,
            label="Save Stack",
            help_text=(
                "Write stack frames while this feature runs (saves another copy of "
                "images if 'Save' is selected in navigate)."
            ),
        ),
        "saving_dir": SettingSpec(
            str,
            default="z-stack",
            label="Saving Directory",
            help_text="Subdirectory name used for saved z-stack images.",
            required=True,
        ),
        "force_multiposition": SettingSpec(
            bool,
            default=False,
            label="Force Multiposition",
            help_text="Use multiposition-stack behavior even for a single position.",
        ),
    }

    def __init__(
        self,
        model,
        get_origin=False,
        saving_flag=False,
        saving_dir="z-stack",
        force_multiposition=False,
    ):
        """Initialize the ZStackAcquisition class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for z-stack acquisition control.
        get_origin : bool, optional
            Flag to determine whether to get the z and focus origin positions.
            Default is False.
        saving_flag : bool, optional
            Flag to enable image saving during z-stack acquisition. Default is False.
        saving_dir : str, optional
            The subdirectory for saving z-stack images. The default is "z-stack".

        """
        #: MicroscopeModel: The microscope model associated with z-stack acquisition.
        self.model = model

        #: int: The current channel being acquired in the z-stack
        self.current_channel_in_list = None

        #: bool: Flag to determine whether to get the z and focus origin positions.
        self.get_origin = get_origin

        #: int: The number of z steps in the z-stack.
        self.number_z_steps = 0

        #: float: The start z position for the z-stack.
        self.start_z_position = 0

        #: float: The z stack distance for the z-stack.
        self.z_stack_distance: float = 0.0

        #: float: The focus stack distance for the z-stack.
        self.f_stack_distance: float = 0.0

        #: float: The z position of the channel being acquired in the z-stack
        self.restore_z = None

        #: float: The f position of the channel being acquired in the z-stack
        self.restore_f = None

        #: float: The start focus position for the z-stack.
        self.start_focus = 0

        #: float: The z step size for the z-stack.
        self.z_step_size = 0

        #: float: The z stack distance for the z-stack.
        self.focus_step_size = 0

        #: dict: A dictionary defining the multi-position table for z-stack acquisition.
        self.positions = {}

        #: list: The list of stage axes (e.g., X, Y, Z, THETA, F)
        self.position_headers = []

        #: list: A list of each header position in the multi-position table.
        self.axes_index = []

        #: dict: A dictionary defining the current position in the multi-position table.
        self.current_position = None

        #: int: The current index of the position being acquired in the multi-position
        self.current_position_idx = 0

        #: int: The z position of the channel being acquired in the z-stack
        self.current_z_position = 0

        #: int: The f position of the channel being acquired in the z-stack
        self.current_focus_position = 0

        #: bool: Flag to determine whether to move to a new position
        self.need_to_move_new_position = True

        #: bool: Flag to determine whether to move the z position
        self.need_to_move_z_position = True

        #: bool: Flag to determine whether to pause the data thread.
        self.should_pause_data_thread = None

        # TODO: distance > 1000 should not be hardcoded and somehow related to
        #  different kinds of stage devices.
        #: int: The stage distance threshold for pausing the data thread.
        self.stage_distance_threshold = 1000

        #: dict: A dictionary of the previous position in the multi-position table.
        self.pre_position = None

        #: int: The number of times the z position has been moved
        self.z_position_moved_time = 0

        #: dict: A dictionary defining the defocus values between channels
        self.defocus = None

        #: float: Defocus of the first selected channel in the stack.
        self.first_channel_defocus = 0.0

        #: str: The stack cycling mode for z-stack acquisition.
        self.stack_cycling_mode = "per_stack"

        #: int: The number of channels in the z-stack.
        self.channels = 1

        #: bool: Force multiposition
        self.force_multiposition = force_multiposition

        #: int: The number of frames received by the data thread.
        self.received_frames = None
        #: Optional display tracker; never performs hardware I/O.
        self._stack_progress = None
        self._stack_progress_initialized = False

        # TODO: This does not include timepoints.
        #: int: The number of frames anticipated by the data thread.
        self.total_frames = None

        #: int: The number of timepoints in the z-stack acquisition.
        self.timepoints = None

        #: ImageWriter: An image writer object for saving z-stack images.
        self.image_writer = None
        if saving_flag:
            self.image_writer = ImageWriter(model, sub_dir=saving_dir)

        # The generic stack supplies an absolute focus target for every frame.
        self.prepare_next_channel = PrepareNextChannel(model, apply_defocus=False)

        #: dict: A dictionary defining the configuration for the z-stack acquisition
        self.config_table = {
            "signal": {
                "init": self.pre_signal_func,  # Run this once.
                "main": self.signal_func,  # Run every cycle.
                "end": self.signal_end,  # Run at the end of the acquisition.
            },
            "data": {
                "init": self.pre_data_func,  # Run this once.
                "main": self.in_data_func,  # Run every cycle.
                "end": self.end_data_func,  # Run every cycle.
                "cleanup": self.cleanup_data_func,  # run at the end, regardless
                # of outcome.
            },
            "node": {"node_type": "multi-step", "device_related": True},
        }

        logger.info(
            "ZStackAcquisition: Initialized.",
        )

    def get_microscope_state(self, microscope_state: dict) -> None:
        """Get the microscope state from the configuration.

        Parameters
        ----------
        microscope_state : dict
            The microscope state configuration dictionary.
        """
        self.timepoints = microscope_state["timepoints"]
        self.stack_cycling_mode = microscope_state["stack_cycling_mode"]

        self.stage_axes = list(self.model.active_microscope.stages.keys())
        # primary z and f axes, secondary stack settings
        self.primary_z_axis = microscope_state.get("primary_z_axis", "z")
        self.primary_f_axis = microscope_state.get("primary_f_axis", "f")
        self.secondary_stack_settings = microscope_state.get(
            "secondary_stack_settings", {}
        )
        self.tiling_axes = list(
            set(self.stage_axes)
            - set([self.primary_z_axis, self.primary_f_axis])
            - set(self.secondary_stack_settings.keys())
        )

        # get available channels
        self.channels = len(
            list(
                filter(
                    lambda channel: channel["is_selected"],
                    microscope_state["channels"].values(),
                )
            )
        )
        self.current_channel_in_list = 0

    def get_z_stack_parameters(self, microscope_state: dict) -> None:
        """Get z-stack parameters from the configuration.

        Parameters
        ----------
        microscope_state : dict
            The microscope state configuration dictionary.
        """
        geometry = StackAxis.from_legacy_z(microscope_state)
        self.number_z_steps = geometry.count
        self.start_z_position = geometry.start
        self.z_step_size = geometry.step
        self.z_stack_distance = geometry.distance

    def get_f_stack_parameters(self, microscope_state: dict) -> None:
        """Get focus stack parameters from the configuration.

        Parameters
        ----------
        microscope_state : dict
            The microscope state configuration dictionary.
        """
        geometry = StackAxis.focus_ramp(
            float(microscope_state["start_focus"]),
            float(microscope_state["end_focus"]),
            self.number_z_steps,
        )
        self.start_focus = geometry.start
        self.focus_step_size = geometry.step
        self.f_stack_distance = geometry.distance

    def _z_target(self, index: int = 0) -> float:
        """Resolve the current Z target while honoring legacy feature attributes."""
        return stack_position(
            self.start_z_position,
            self.current_position[self.primary_z_axis],
            self.z_step_size,
            index,
        )

    def _focus_target_for_channel(self, channel_index: int) -> float:
        """Return the absolute focus target for a channel at the current stack step."""
        defocus = self.defocus[channel_index] if self.defocus is not None else 0.0
        return focus_position(
            self.start_focus,
            self.current_position[self.primary_f_axis],
            self.focus_step_size,
            self.z_position_moved_time,
            self.first_channel_defocus,
            defocus,
        )

    def pre_signal_func(self) -> None:
        """Initialize z-stack acquisition parameters before the signal stage.

        This method initializes z-stack acquisition parameters, including position,
        focus, and data thread management, before the signal stage.
        """
        microscope_state = self.model.configuration["experiment"]["MicroscopeState"]
        plan = getattr(self.model, "_relative_stack_plan", None)
        if isinstance(plan, RelativeStackPlan):
            if (
                microscope_state["microscope_name"] != plan.microscope_name
                or microscope_state.get("primary_z_axis", "z") != plan.z_axis
                or microscope_state.get("primary_f_axis", "f") != plan.f_axis
            ):
                raise ValueError(
                    "The microscope or stack axes changed during a relative acquisition"
                )
            microscope_state = microscope_state.copy()
            microscope_state.update(plan.legacy_fields())
            microscope_state["is_multiposition"] = bool(plan.positions)
        self.get_microscope_state(microscope_state)
        self.get_z_stack_parameters(microscope_state)
        self.get_f_stack_parameters(microscope_state)

        # restore z, f
        pos_dict = self.model.get_stage_position()
        self.restore_z = pos_dict[f"{self.primary_z_axis}_pos"]
        self.restore_f = pos_dict[f"{self.primary_f_axis}_pos"]
        self._last_focus_position = self.restore_f
        reference = getattr(
            self.model.active_microscope, "autofocus_stage_reference", None
        )
        self._restore_autofocus_reference = (
            reference if isinstance(reference, AutofocusStageReference) else None
        )
        self.pre_position = {
            axis: float(pos_dict[f"{axis}_pos"]) for axis in self.stage_axes
        }

        # position: x, y, z, theta, f
        # If multiposition, get the header to know which stage is which, and then
        # identify the number of positions to iterate through.
        if bool(microscope_state["is_multiposition"]) or self.force_multiposition:
            if isinstance(plan, RelativeStackPlan) and plan.positions:
                self.position_headers, self.positions = plan.headers, plan.positions
            else:
                self.position_headers = self.model.configuration["multi_positions"][0]
                self.positions = self.model.configuration["multi_positions"][1:]
        else:
            # If not multiposition, use the current position
            self.position_headers = [axis.upper() for axis in self.stage_axes]
            self.positions = [
                [float(pos_dict[f"{axis}_pos"]) for axis in self.stage_axes]
            ]

            current_focus = float(pos_dict[f"{self.primary_f_axis}_pos"])
            if self.get_origin or (
                "stack_focus_origin" not in microscope_state
                and not isinstance(plan, RelativeStackPlan)
            ):
                current_focus = resolve_autofocus_focus(
                    self.model.active_microscope,
                    self.primary_f_axis,
                    current_focus,
                    microscope_state["channels"],
                )
            reference = StackReference.for_single_position(
                microscope_state,
                float(pos_dict[f"{self.primary_z_axis}_pos"]),
                current_focus,
                use_current=self.get_origin,
            )
            if isinstance(plan, RelativeStackPlan):
                reference = StackReference(
                    plan.reference.z,
                    reference.focus if self.get_origin else plan.reference.focus,
                )
            self.positions[0][self.stage_axes.index(self.primary_z_axis)] = reference.z
            self.positions[0][
                self.stage_axes.index(self.primary_f_axis)
            ] = reference.focus

        self.axes_index = [
            self.position_headers.index(axis.upper()) for axis in self.stage_axes
        ]

        # Set up the next channel down here to ensure defocus isn't merged into
        # restore f_pos, positions
        self.model.active_microscope.central_focus = None
        self.model.active_microscope.current_channel = 0
        for microscope_name in self.model.virtual_microscopes:
            self.model.virtual_microscopes[microscope_name].current_channel = 0

        # PREPARE NEXT CHANNEL as a feature...
        self.prepare_next_channel.signal_func()

        logger.info(
            f"ZStackAcquisition: Positions {self.positions}, "
            f"Timepoints {self.timepoints}, "
            f"Starting Focus {self.start_focus}, "
            f"Starting Z-Position {self.start_z_position}"
        )
        self.current_position_idx = 0
        self.current_position = dict(
            zip(self.stage_axes, [self.positions[0][i] for i in self.axes_index])
        )
        self.z_position_moved_time = 0
        self.need_to_move_new_position = True
        self.need_to_move_z_position = True
        self.should_pause_data_thread = False

        self.defocus = [
            float(v["defocus"])
            for v in microscope_state["channels"].values()
            if v["is_selected"]
        ]
        self.first_channel_defocus = self.defocus[0] if self.defocus else 0.0

        if not self._stack_progress_initialized:
            self._stack_progress_initialized = True
            output = getattr(self.model, "stack_progress_queue", None)
            token = getattr(self.model, "_stack_progress_token", None)
            if (
                output is not None
                and token is not None
                and getattr(self.model, "imaging_mode", None) == "z-stack"
            ):
                try:
                    zi = self.position_headers.index(self.primary_z_axis.upper())
                    fi = self.position_headers.index(self.primary_f_axis.upper())
                    progress_plan = StackProgressPlan(
                        token,
                        StackGeometry.from_legacy_state(microscope_state),
                        tuple(
                            StackReference(float(row[zi]), float(row[fi]))
                            for row in self.positions
                        ),
                        tuple(
                            key
                            for key, channel in microscope_state["channels"].items()
                            if channel["is_selected"]
                        ),
                        tuple(self.defocus),
                        self.stack_cycling_mode,
                        int(microscope_state["timepoints"]),
                        self.primary_z_axis,
                        self.primary_f_axis,
                        isinstance(plan, RelativeStackPlan),
                    )
                    self._stack_progress = StackProgressTracker(progress_plan, output)
                except Exception:
                    logger.exception("Unable to initialize optional stack progress")

    def signal_func(self):
        """Control z-stack acquisition, move positions, and manage data threads.

        This method controls the z-stack acquisition process, including moving positions
        and focus, managing data threads, and handling data acquisition during the
        signal stage.

        Returns
        -------
        bool
            A boolean value indicating whether to continue the z-stack acquisition
            process.
        """
        logger.info("ZStackAcquisition: signal_func called.")
        if self.model.stop_acquisition:
            return False
        data_thread_is_paused = False

        # move stage X, Y, Theta
        if self.need_to_move_new_position:
            if len(self.positions) > 1:
                self.model.event_queue.put(
                    ("highlight_position", self.current_position_idx)
                )
            self.need_to_move_new_position = False
            if self.current_position_idx > 0:
                self.pre_position = self.current_position
            self.current_position = dict(
                zip(
                    self.stage_axes,
                    [
                        self.positions[self.current_position_idx][i]
                        for i in self.axes_index
                    ],
                )
            )

            # calculate first z, f position
            self.current_z_position = self._z_target()
            self.current_focus_position = self._focus_target_for_channel(
                self.current_channel_in_list
            )

            pos_dict = dict(
                map(
                    lambda ax: (
                        f"{ax}_abs",
                        self.current_position[ax],
                    ),
                    self.tiling_axes,
                )
            )

            if self.current_position_idx > 0:
                delta_distances = [
                    self.current_position[axis] - self.pre_position[axis]
                    for axis in self.tiling_axes
                    if axis != "theta"
                ]
                delta_distances.append(
                    self.current_position[self.primary_z_axis]
                    - self.pre_position[self.primary_z_axis]
                    + self.z_stack_distance
                )
                delta_distances.append(
                    self.current_position[self.primary_f_axis]
                    - self.pre_position[self.primary_f_axis]
                    + self.f_stack_distance
                )
            else:
                axes_num = (
                    len(self.tiling_axes)
                    + 2
                    - (1 if "theta" in self.tiling_axes else 0)
                )
                delta_distances = [0] * axes_num

            # displacement = [delta_z, delta_f, delta_x, delta_y]
            # Check the distance between the current position and previous position,
            # if it is too far, then we can call self.model.pause_data_thread() and
            # self.model.resume_data_thread() after the stage has completed the move
            # to the next position.

            theta_delta = 0.0
            if "theta" in self.tiling_axes and self.pre_position is not None:
                theta_delta = self.current_position["theta"] - self.pre_position.get(
                    "theta", self.current_position["theta"]
                )
            self.should_pause_data_thread = stage_move_requires_pause(
                delta_distances,
                self.stage_distance_threshold,
                theta_delta,
            )
            if self.should_pause_data_thread:
                self.model.pause_data_thread()
                data_thread_is_paused = True

            if not self.model.move_stage(pos_dict, wait_until_done=True):
                if data_thread_is_paused:
                    self.model.resume_data_thread()
                self.should_pause_data_thread = False
                raise UserVisibleException(
                    "The stack could not reach the next sample position. "
                    "Acquisition stopped before exposure."
                )

        # Every exposure has an explicit focus target, including channel changes
        # at the same Z. Channel preparation does not move the active focus axis.
        stack_pos = {f"{self.primary_f_axis}_abs": self.current_focus_position}
        if self.need_to_move_z_position:
            stack_pos[f"{self.primary_z_axis}_abs"] = self.current_z_position
            for axis, offset in self.secondary_stack_settings.items():
                stack_pos[f"{axis}_abs"] = self.current_z_position + offset

        focus_delta = self.current_focus_position - self._last_focus_position
        self.should_pause_data_thread = (
            self.should_pause_data_thread
            or stage_move_requires_pause(
                [focus_delta],
                self.stage_distance_threshold,
                focus_delta if self.primary_f_axis == "theta" else 0.0,
            )
        )

        if self.should_pause_data_thread and not data_thread_is_paused:
            self.model.pause_data_thread()
            data_thread_is_paused = True
        start_time = time.perf_counter_ns()
        try:
            if not self.model.move_stage(stack_pos, wait_until_done=True):
                raise UserVisibleException(
                    f"The stack could not reach its Z/focus target {stack_pos}. "
                    "Acquisition stopped before exposure."
                )
            self._last_focus_position = self.current_focus_position
        finally:
            if data_thread_is_paused:
                self.model.resume_data_thread()
            self.should_pause_data_thread = False
            logger.performance(
                json.dumps(
                    {
                        "kind": "Z/F Move",
                        "duration_ns": time.perf_counter_ns() - start_time,
                        "timestamp": time.time(),
                    }
                )
            )

        self.model.mark_saving_flags([self.model.frame_id])

        return True

    def signal_end(self) -> bool:
        """Handle the end of the signal stage and position cycling.

        This method handles the end of the signal stage, including position cycling and
        channel updates for multichannel acquisitions.

        Returns
        -------
        bool
            A boolean value indicating whether to end the current node.
        """

        # end this node
        if self.model.stop_acquisition:
            return True

        if self.stack_cycling_mode != "per_stack":
            # update the channel for each z position in 'per_slice'
            self.update_channel()
            self.current_focus_position = self._focus_target_for_channel(
                self.current_channel_in_list
            )
            self.need_to_move_z_position = self.current_channel_in_list == 0

        # in 'per_slice', move to the next z position if all the channels have been
        # acquired
        if self.need_to_move_z_position:
            # next z, f position
            # update z position moved time
            self.z_position_moved_time += 1
            self.current_z_position = self._z_target(self.z_position_moved_time)
            self.current_focus_position = self._focus_target_for_channel(
                self.current_channel_in_list
            )

        # decide whether to move X, Y, Theta
        if self.z_position_moved_time >= self.number_z_steps:
            self.z_position_moved_time = 0
            # calculate first z, f position
            self.current_z_position = self._z_target()
            self.current_focus_position = self._focus_target_for_channel(
                self.current_channel_in_list
            )
            if (
                self.z_stack_distance > self.stage_distance_threshold
                or self.f_stack_distance > self.stage_distance_threshold
            ):
                self.should_pause_data_thread = True

            # after running through a z-stack, update channel
            if self.stack_cycling_mode == "per_stack":
                self.update_channel()
                self.current_focus_position = self._focus_target_for_channel(
                    self.current_channel_in_list
                )
                # if run through all the channels, move to the next position
                if self.current_channel_in_list == 0:
                    self.need_to_move_new_position = True
            else:
                self.need_to_move_new_position = True

            if self.need_to_move_new_position:
                # move to the next position
                self.current_position_idx += 1

        if self.current_position_idx >= len(self.positions):
            self.current_position_idx = 0
            # restore z, f, and secondary z if any
            stack_pos = [
                (f"{self.primary_z_axis}_abs", self.restore_z),
                (f"{self.primary_f_axis}_abs", self.restore_f),
            ]
            for axis, offset in self.secondary_stack_settings.items():
                stack_pos.append((f"{axis}_abs", self.restore_z + offset))
            # A returned single-position autofocus origin still belongs to its
            # measured channel on the next acquisition. Republish provenance only
            # after the entire original sample position has been reached.
            restore_reference = self._restore_autofocus_reference
            if (
                len(self.positions) != 1
                or any(
                    self.current_position[axis] != self.pre_position[axis]
                    for axis in self.tiling_axes
                )
                or any(
                    self.restore_z + offset != self.pre_position[axis]
                    for axis, offset in self.secondary_stack_settings.items()
                )
            ):
                restore_reference = None
            restored = self.model.move_stage(
                dict(stack_pos),
                wait_until_done=(
                    restore_reference is not None or not self.model.is_data_thread_on
                ),
            )  # Update position
            if not restored:
                raise UserVisibleException(
                    "The stack could not restore its starting Z/focus position."
                )
            if restore_reference is not None and not self.model.stop_acquisition:
                self.model.active_microscope.autofocus_stage_reference = (
                    restore_reference
                )

            if not self.model.is_data_thread_on:
                self.model.grab_image(
                    getattr(self.model.image_writer, "save_image", None)
                )
            return True

        return False

    def update_channel(self) -> None:
        """Update the active channel during multichannel acquisition.

        This method updates the active channel for multichannel acquisitions, allowing
        cycling through channels.
        """
        self.current_channel_in_list = (
            self.current_channel_in_list + 1
        ) % self.channels
        # not update DAQ tasks if there is a NI Galvo stage
        self.prepare_next_channel.signal_func()

    def pre_data_func(self) -> None:
        """Initialize data-related parameters before data acquisition.

        This method initializes data-related parameters before data acquisition,
        including the count of received and expected frames.
        """

        self.received_frames = 0
        self.total_frames = self.channels * self.number_z_steps * len(self.positions)

    def in_data_func(self, frame_ids: list) -> None:
        """Handle incoming data frames during data acquisition.

        This method handles incoming data frames during data acquisition, updating the
        count of received frames and saving images if enabled.

        Parameters
        ----------
        frame_ids : list
            A list of frame IDs received during data acquisition.

        """
        self.received_frames += len(frame_ids)
        if self.image_writer is not None:
            self.image_writer.save_image(frame_ids)
        if self._stack_progress is not None:
            try:
                self._stack_progress.advance(len(frame_ids))
            except Exception:
                self._stack_progress = None
                logger.exception("Disabling failed optional stack progress")

    def end_data_func(self) -> bool:
        """Check if all expected data frames have been received.

        This method checks whether all expected data frames have been received during
        data acquisition.

        Returns
        -------
        bool
            A boolean value indicating whether all expected data frames have been
            received.
        """

        return self.received_frames >= self.total_frames

    def cleanup_data_func(self) -> None:
        """Perform cleanup actions after data acquisition if image saving is enabled.

        This method performs cleanup actions after data acquisition, such as cleaning up
         image writing, if image saving is enabled.
        """
        if self.image_writer:
            self.image_writer.cleanup()


class ASIZStackAcquisition(ZStackAcquisition):
    """ASIZStackAcquisition class for controlling z-stack acquisition with ASI Tiger Controller.

    This class extends the ZStackAcquisition class to provide functionality for
    controlling z-stack acquisition specifically with ASI Tiger Controller, including
    managing z and focus positions, acquiring image data, and handling multi-channel
    acquisitions.

    """

    def __init__(
        self,
        model,
        get_origin=False,
        saving_flag=False,
        saving_dir="z-stack",
        force_multiposition=False,
    ):
        """Initialize the ASIZStackAcquisition class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for z-stack acquisition control.
        get_origin : bool, optional
            Flag to determine whether to get the z and focus origin positions.
            Default is False.
        saving_flag : bool, optional
            Flag to enable image saving during z-stack acquisition. Default is False.
        saving_dir : str, optional
            The subdirectory for saving z-stack images. The default is "z-stack".
        force_multiposition : bool, optional
            Flag to force multiposition even if not configured. Default is False.
        """
        super().__init__(
            model, get_origin, saving_flag, saving_dir, force_multiposition
        )
        # Hardware-driven scans retain their existing channel focus preparation.
        self.prepare_next_channel = PrepareNextChannel(model)
        self.current_pos_dict = None

    def pre_signal_func(self) -> None:
        """Initialize z-stack acquisition parameters before the signal stage.

        This method initializes z-stack acquisition parameters, including position,
        focus, and data thread management, before the signal stage.
        """
        super().pre_signal_func()
        self.current_pos_dict = None

    def signal_func(self):
        """Control z-stack acquisition, move positions, and manage data threads.

        This method controls the z-stack acquisition process, including moving positions
        and focus, managing data threads, and handling data acquisition during the
        signal stage.

        Returns
        -------
        bool
            A boolean value indicating whether to continue the z-stack acquisition
            process.
        """
        if self.model.stop_acquisition:
            return False

        # move stage X, Y, Theta
        if self.need_to_move_new_position:
            self.need_to_move_new_position = False
            if self.current_position_idx > 0:
                self.pre_position = self.current_position
            self.current_position = dict(
                zip(
                    self.stage_axes,
                    [
                        self.positions[self.current_position_idx][i]
                        for i in self.axes_index
                    ],
                )
            )
            pos_dict = dict(
                map(
                    lambda ax: (
                        f"{ax}_abs",
                        self.current_position[ax],
                    ),
                    self.tiling_axes,
                )
            )
        else:
            pos_dict = {}

        # calculate first z, f position
        self.current_z_position = self._z_target()
        self.current_focus_position = self._focus_target_for_channel(
            self.current_channel_in_list
        )
        logger.info("self.start_z_position: %.2f", self.start_z_position)
        logger.info("self.current_z_position: %.2f", self.current_z_position)

        if self.current_position_idx > 0:
            delta_distances = [
                self.current_position[axis] - self.pre_position[axis]
                for axis in self.tiling_axes
                if axis != "theta"
            ]
            delta_distances.append(
                self.current_position[self.primary_z_axis]
                - self.pre_position[self.primary_z_axis]
                + self.z_stack_distance
            )
            delta_distances.append(
                self.current_position[self.primary_f_axis]
                - self.pre_position[self.primary_f_axis]
                + self.f_stack_distance
            )
        else:
            axes_num = (
                len(self.tiling_axes) + 2 - (1 if "theta" in self.tiling_axes else 0)
            )
            delta_distances = [0] * axes_num

        # displacement = [delta_z, delta_f, delta_x, delta_y]
        # Check the distance between the current position and previous position,
        # if it is too far, then we can call self.model.pause_data_thread() and
        # self.model.resume_data_thread() after the stage has completed the move
        # to the next position.
        theta_delta = 0.0
        if "theta" in self.tiling_axes and self.pre_position is not None:
            theta_delta = self.current_position["theta"] - self.pre_position.get(
                "theta", self.current_position["theta"]
            )
        self.should_pause_data_thread = stage_move_requires_pause(
            delta_distances,
            self.stage_distance_threshold,
            theta_delta,
        )
        if self.should_pause_data_thread:
            self.model.pause_data_thread()
            logger.info("Data thread paused.")

        pos_dict[f"{self.primary_z_axis}_abs"] = self.current_z_position
        pos_dict[f"{self.primary_f_axis}_abs"] = self.current_focus_position

        logger.info(
            "Current position - Z: %.2f", self.current_position[self.primary_z_axis]
        )
        self.current_pos_dict = pos_dict

        self.model.move_stage(pos_dict, wait_until_done=True)

        if self.current_position_idx > 0:
            time.sleep(1)  # wait for stage to settle

        if self.should_pause_data_thread:
            self.model.resume_data_thread()
            self.should_pause_data_thread = False

        self.model.mark_saving_flags([self.model.frame_id])

        return True

    def signal_end(self) -> bool:
        """Handle the end of the signal stage and position cycling.

        This method handles the end of the signal stage, including position cycling and
        channel updates for multichannel acquisitions.

        Returns
        -------
        bool
            A boolean value indicating whether to end the current node.
        """

        # end this node
        if self.model.stop_acquisition:
            return True

        # after running through a z-stack, update channel
        if self.stack_cycling_mode == "per_stack":
            self.update_channel()
            if self.channels == 1:
                self.model.active_microscope.daq.stop_acquisition()
            # if run through all the channels, move to the next position
            if self.current_channel_in_list == 0:
                self.need_to_move_new_position = True
        else:
            self.need_to_move_new_position = True

        if self.need_to_move_new_position:
            # move to the next position
            self.current_position_idx += 1
        logger.debug("current_position_idx: %d", self.current_position_idx)
        if self.current_position_idx >= len(self.positions):
            self.current_position_idx = 0
            return True

        return False


class FindTissueSimple2D(FeatureBase):
    """FindTissueSimple2D class for detecting tissue and gridding out the imaging
    space in  2D.

    This class is responsible for detecting tissue, thresholding, and gridding out the
    space for 2D imaging. It processes acquired frames to determine regions of
    interest (tissue), calculates offsets, and generates grid positions for imaging.
    """

    parameter_schema = {
        "overlap": SettingSpec(
            float,
            default=0.1,
            label="Overlap",
            help_text="Fractional overlap between adjacent grid tiles.",
            minimum=0.0,
            maximum=100.0,
            step=0.01,
        ),
        "target_resolution": SettingSpec(
            str,
            default="Nanoscale",
            label="Target Resolution",
            help_text="Microscope/resolution name to use for generated tissue positions.",
            required=True,
            dynamic_source="microscopes",
        ),
        "target_zoom": SettingSpec(
            str,
            default="N/A",
            label="Target Zoom",
            help_text="Zoom value for the target resolution.",
            required=True,
            dynamic_source="zoom_values",
            depends_on="target_resolution",
        ),
    }

    def __init__(
        self,
        model,
        overlap=0.1,
        target_resolution="Nanoscale",
        target_zoom="N/A",
    ):
        """Initialize the FindTissueSimple2D class.

        Parameters
        ----------
        model : MicroscopeModel
            The microscope model object used for tissue detection and gridding.
        overlap : float, optional
            The overlap percentage between grid tiles. Default is 0.1 (10%).
        target_resolution : str, optional
            The target resolution for imaging (e.g., "Nanoscale"). Default is
            "Nanoscale".
        target_zoom : str, optional
            The target zoom level for imaging. Default is "N/A".
        """
        #: MicroscopeModel: The microscope model associated with tissue detection and
        self.model = model

        #: dict: A dictionary defining the configuration for tissue detection and
        self.config_table = {"signal": {}, "data": {"main": self.data_func}}

        #: float: The overlap percentage between grid tiles.
        self.overlap = overlap

        #: str: The target resolution for imaging (e.g., "Nanoscale").
        self.target_resolution = target_resolution

        #: str: The target zoom level for imaging.
        self.target_zoom = target_zoom

    def data_func(self, frame_ids):
        """Process acquired frames for tissue detection, thresholding, and grid
        calculation.

        This method processes acquired frames to detect tissue regions, apply
        thresholding, and calculate grid positions for imaging. It performs the
        following steps:
        - Downsamples the acquired image based on desired magnification change.
        - Applies thresholding using Otsu's method.
        - Calculates the bounding box of the tissue region.
        - Computes offsets for gridding based on acquired and target resolutions.
        - Grids out the 2D imaging space based on the specified overlap percentage.

        Parameters
        ----------
        frame_ids : list
            A list of frame IDs corresponding to acquired frames.
        """

        from skimage import filters
        from skimage.transform import downscale_local_mean
        import numpy as np
        from navigate.tools.multipos_table_tools import (
            compute_tiles_from_bounding_box,
            calc_num_tiles,
        )

        for idx in frame_ids:
            img = self.model.data_buffer[idx]

            # Get current mag
            microscope_name = self.model.configuration["experiment"]["MicroscopeState"][
                "microscope_name"
            ]
            zoom = self.model.configuration["experiment"]["MicroscopeState"]["zoom"]
            curr_pixel_size = self.model.configuration["configuration"]["microscopes"][
                microscope_name
            ]["zoom"][zoom]["pixel_size"]
            # get target pixel size
            pixel_size = self.model.configuration["configuration"]["microscopes"][
                self.target_resolution
            ]["zoom"][self.target_zoom]["pixel_size"]

            # Downsample according to the desired magnification change. Note, we
            # could downsample by whatever we want.
            ds = int(curr_pixel_size / pixel_size)
            ds_img = downscale_local_mean(img, (ds, ds))

            # Threshold
            thresh_img = ds_img > filters.threshold_otsu(img)

            # Find the bounding box
            # In the real-deal, non-transposed image, x increase corresponds to a
            # decrease in row number y increase responds to an increase in row number
            # This means the smallest x coordinate is actually the largest
            x, y = np.where(thresh_img)
            # + 0.5 accounts for center of FOV
            x_start, x_end = -curr_pixel_size * ds * (
                np.max(x) + 0.5
            ), -curr_pixel_size * ds * (np.min(x) + 0.5)
            y_start, y_end = curr_pixel_size * ds * (
                np.min(y) + 0.5
            ), curr_pixel_size * ds * (np.max(y) + 0.5)
            xd, yd = abs(x_start - x_end), y_end - y_start

            # grab z, theta, f starting positions
            z_start = self.model.configuration["experiment"]["StageParameters"]["z"]
            r_start = self.model.configuration["experiment"]["StageParameters"]["theta"]
            if self.target_resolution == "Nanoscale":
                f_start = 0  # very different range of focus values in high-res
            else:
                f_start = self.model.configuration["experiment"]["StageParameters"]["f"]

            # Update x and y start to initialize from the upper-left corner of the
            # current image, since this is how np.where indexed them. The + 0.5 in
            # x_start/y_start calculation shifts their starts back to the center of the
            # field of view.
            curr_fov_x = (
                float(
                    self.model.configuration["experiment"]["CameraParameters"][
                        microscope_name
                    ]["x_pixels"]
                )
                * curr_pixel_size
            )
            curr_fov_y = (
                float(
                    self.model.configuration["experiment"]["CameraParameters"][
                        microscope_name
                    ]["y_pixels"]
                )
                * curr_pixel_size
            )
            x_start += (
                self.model.configuration["experiment"]["StageParameters"]["x"]
                + curr_fov_x / 2
            )
            y_start += (
                self.model.configuration["experiment"]["StageParameters"]["y"]
                - curr_fov_y / 2
            )

            # stage offset
            x_start += float(
                self.model.configuration["configuration"]["microscopes"][
                    self.target_resolution
                ]["stage"]["x_offset"]
            ) - float(
                self.model.configuration["configuration"]["microscopes"][
                    microscope_name
                ]["stage"]["x_offset"]
            )
            y_start += float(
                self.model.configuration["configuration"]["microscopes"][
                    self.target_resolution
                ]["stage"]["y_offset"]
            ) - float(
                self.model.configuration["configuration"]["microscopes"][
                    microscope_name
                ]["stage"]["y_offset"]
            )
            z_start += float(
                self.model.configuration["configuration"]["microscopes"][
                    self.target_resolution
                ]["stage"]["z_offset"]
            ) - float(
                self.model.configuration["configuration"]["microscopes"][
                    microscope_name
                ]["stage"]["z_offset"]
            )
            r_start += float(
                self.model.configuration["configuration"]["microscopes"][
                    self.target_resolution
                ]["stage"]["r_offset"]
            ) - float(
                self.model.configuration["configuration"]["microscopes"][
                    microscope_name
                ]["stage"]["r_offset"]
            )

            # grid out the 2D space
            fov_x = (
                float(
                    self.model.configuration["experiment"]["CameraParameters"][
                        microscope_name
                    ]["x_pixels"]
                )
                * pixel_size
            )
            fov_y = (
                float(
                    self.model.configuration["experiment"]["CameraParameters"][
                        microscope_name
                    ]["y_pixels"]
                )
                * pixel_size
            )
            x_tiles = calc_num_tiles(xd, self.overlap, fov_x)
            y_tiles = calc_num_tiles(yd, self.overlap, fov_y)

            axes, table_values = compute_tiles_from_bounding_box(
                x_start,
                x_tiles,
                fov_x,
                self.overlap,
                y_start,
                y_tiles,
                fov_y,
                self.overlap,
                z_start,
                1,
                0,
                self.overlap,
                r_start,
                1,
                0,
                self.overlap,
                f_start,
                1,
                0,
                self.overlap,
            )

            self.model.event_queue.put(("multiposition", [axes] + table_values))
