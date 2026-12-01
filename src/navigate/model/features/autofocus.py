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


# Standard Library Imports
from queue import Empty, Full, Queue
import threading
from typing import Optional

# Third Party Imports
import numpy as np
from scipy.optimize import curve_fit
from scipy.stats import linregress
from scipy.interpolate import UnivariateSpline

# Local imports
from navigate.model.features.base import FeatureBase
from navigate.model.features.feature_container import load_features
from navigate.config.configuration_schema import CollectionSpec, SettingSpec
from navigate.model.analysis.image_contrast import fast_normalized_dct_shannon_entropy
from navigate.model.utils.exceptions import UserVisibleException
from navigate.model.autofocus_reference import (
    AutofocusStageReference,
    record_autofocus_calibration,
)


def plan_autofocus_positions(center, scan_range, step_size):
    """Return the exact autofocus positions for one scan.

    Parameters
    ----------
    center : float
        Position around which the scan is constructed.
    scan_range : float
        Requested scan range.
    step_size : float
        Distance between measurements.

    Returns
    -------
    tuple[float, ...]
        Ordered positions used by autofocus.
    """
    frame_count = int(scan_range // step_size) + 1
    first_position = center - (frame_count // 2) * step_size
    return tuple(first_position + index * step_size for index in range(frame_count))


def _format_position(position):
    """Format a stage position without obscuring a bounds violation."""
    value = repr(float(position))
    if "e" not in value.lower() and value.endswith(".0"):
        return value[:-2]
    return value


def autofocus_bounds_error(scan_name, positions, minimum, maximum, device_ref):
    """Describe an autofocus trajectory that exceeds enabled stage limits.

    Parameters
    ----------
    scan_name : str
        User-facing scan name, such as ``"coarse"`` or ``"fine"``.
    positions : Sequence[float]
        Exact ordered stage targets.
    minimum : float
        Configured lower stage limit.
    maximum : float
        Configured upper stage limit.
    device_ref : str
        Selected stage-axis reference.

    Returns
    -------
    str or None
        An actionable diagnostic, or ``None`` when every position is allowed.
    """
    if not positions:
        return None
    requested_minimum = min(positions)
    requested_maximum = max(positions)
    if requested_minimum >= minimum and requested_maximum <= maximum:
        return None

    stage_name = "focus-stage" if device_ref == "f" else f"{device_ref}-stage"
    return (
        f"The requested {scan_name} scan "
        f"({_format_position(requested_minimum)} to "
        f"{_format_position(requested_maximum)} µm) exceeds the {stage_name} "
        f"limits ({_format_position(minimum)} to {_format_position(maximum)} µm)."
    )


def power_tent(x, x_offset, y_offset, amplitude, sigma, alpha):
    """Power tent function.

    Used for fitting the response curve of the autofocus routine.

    Parameters
    ----------
    x : float
        x value
    x_offset : float
        x offset
    y_offset : float
        y offset
    amplitude : float
        amplitude
    sigma : float
        sigma
    alpha : float
        alpha

    Returns
    -------
    function : float
        Power tent function
    """
    function = y_offset + amplitude * (1 - np.abs(sigma * (x - x_offset)) ** alpha)
    return function


class Autofocus(FeatureBase):
    """Autofocus Data Process

    This function is called by the data thread. It will get the data from the
    autofocus_frame_queue and calculate the entropy of the image. The entropy
    is then compared to the maximum entropy and the position is saved if it is
    higher. The autofocus_pos_queue is then filled with the next position to
    move to. If the autofocus_pos_queue is empty, the autofocus is finished.
    """

    description = "Autofocus and Defocus calibration"

    parameter_schema = {
        "device": SettingSpec(
            str,
            default="stage",
            label="Device",
            help_text="Device group used for autofocus movement.",
            choices=("stage",),
            required=True,
        ),
        "device_ref": SettingSpec(
            str,
            default="f",
            label="Device Reference",
            help_text="Stage/device axis used for autofocus movement.",
            dynamic_source="stage_axes",
            required=True,
        ),
        "target_channel": SettingSpec(
            str,
            default=None,
            label="Target Channel",
            help_text="Optional channel selected for autofocus.",
            dynamic_source="channels",
        ),
        "calibration_action": SettingSpec(
            str,
            default=None,
            label="Calibration Action",
            help_text="Optional autofocus calibration action.",
            dynamic_source="autofocus_calibration_actions",
        ),
        "reference_channel": SettingSpec(
            str,
            default=None,
            label="Reference Channel",
            help_text="Optional reference channel for calibration-aware autofocus.",
            dynamic_source="channels",
        ),
        "set_defocus_for_all_flag": SettingSpec(
            bool,
            default=False,
            label="Set Defocus For All",
            choices=(False,),
            help_text="Apply computed defocus values to all channels.",
        ),
        "scan_settings": CollectionSpec(
            item_schema={
                "coarse_selected": SettingSpec(
                    bool,
                    default=True,
                    label="Coarse",
                    help_text="Run the coarse autofocus scan.",
                ),
                "coarse_range": SettingSpec(
                    float,
                    default=500,
                    label="Coarse Range",
                    help_text="Total travel range for the coarse autofocus scan.",
                    minimum=0,
                    step=1,
                    required=True,
                ),
                "coarse_step_size": SettingSpec(
                    float,
                    default=50,
                    label="Coarse Step",
                    help_text="Step size for the coarse autofocus scan.",
                    minimum=0,
                    step=1,
                    required=True,
                ),
                "fine_selected": SettingSpec(
                    bool,
                    default=True,
                    label="Fine",
                    help_text="Run the fine autofocus scan.",
                ),
                "fine_range": SettingSpec(
                    float,
                    default=50,
                    label="Fine Range",
                    help_text="Total travel range for the fine autofocus scan.",
                    minimum=0,
                    step=1,
                    required=True,
                ),
                "fine_step_size": SettingSpec(
                    float,
                    default=5,
                    label="Fine Step",
                    help_text="Step size for the fine autofocus scan.",
                    minimum=0,
                    step=1,
                    required=True,
                ),
            },
            storage="single_mapping",
            label="Scan Settings",
            help_text="Optional autofocus scan settings mapping.",
            none_option_label="Use system default",
        ),
    }

    def __init__(
        self,
        model,
        device="stage",
        device_ref="f",
        target_channel=None,
        calibration_action=None,
        reference_channel=None,
        set_defocus_for_all_flag=False,
        scan_settings=None,
    ):
        """Initialize the Autofocus class.

        Parameters
        ----------
        model : Model
            Model object
        device : str
            Device name
        device_ref : str
            Device reference
        set_defocus_for_all_flag : bool
            Flag to set defocus for all channels
        """
        #: Model: Model object
        self.model = model

        #: float: Maximum entropy
        self.max_entropy = None

        #: int: Frame id
        self.f_frame_id = None

        #: int: Number of frames
        self.frame_num = None

        #: float: Initial position
        self.init_pos = None

        #: float: Focus position
        self.f_pos = None

        #: float: Focus position
        self.focus_pos = None

        #: int: Target frame id
        self.target_frame_id = None

        #: int: Number of frames
        self.get_frames_num = None

        #: list: Plot data
        self.plot_data = None

        #: int: Total frame number
        self.total_frame_num = None

        #: float: Fine step size
        self.fine_step_size = None

        #: float: Fine position offset
        self.fine_pos_offset = None

        #: float: Coarse step size
        self.coarse_step_size = None

        #: int: Coarse steps
        self.coarse_steps = None

        #: tuple: Ordered coarse scan positions
        self.coarse_positions = ()

        #: tuple: Ordered fine scan positions
        self.fine_positions = ()

        #: int: Signal id
        self.signal_id = None

        #: Queue: Autofocus frame queue
        self.autofocus_frame_queue = Queue()

        #: Queue: Autofocus position queue
        self.autofocus_pos_queue = Queue()

        #: str: Target channel key
        self.target_channel = target_channel

        #: str: Optional calibration action
        self.calibration_action = calibration_action

        #: str: Optional reference channel key
        self.reference_channel = reference_channel

        #: bool: Flag to set defocus for all channels
        self.set_defocus_for_all_flag = set_defocus_for_all_flag

        #: dict: Configuration table
        self.config_table = {
            "signal": {
                "init": self.pre_func_signal,
                "main": self.in_func_signal,
                "end": self.end_func_signal,
            },
            "data": {
                "init": self.pre_func_data,
                "main": self.in_func_data,
                "end": self.end_func_data,
            },
            "node": {"node_type": "multi-step", "device_related": True},
        }

        #: str: Device name
        self.device = device

        #: str: Device reference
        self.device_ref = device_ref

        #: bool: Whether scan settings have been frozen for this acquisition.
        self._scan_settings_frozen = False
        #: threading.Event: Final analysis is ready for the signal worker.
        self._result_ready = threading.Event()
        #: threading.Event: Signal-side final motion/publication has finished.
        self._finalization_done = threading.Event()
        #: bool: Whether final analysis accepted a focus estimate.
        self._result_accepted = False
        #: Optional[float]: Accepted focus estimate from the data worker.
        self._result_focus = None
        #: Optional[float]: Last completed final focus move on the signal worker.
        self._final_move_position = None
        #: bool: Whether the completed result has been applied and published.
        self._result_published = False
        #: bool: Stage calibration offsets already applied on the model worker.
        self._calibration_applied = False
        #: Optional[str]: Channel actually selected at the beginning of this scan.
        self._focused_channel = None
        #: Optional[Microscope]: Microscope that supplied the autofocus images.
        self._focused_microscope = None
        if scan_settings is not None:
            self._apply_scan_settings(scan_settings)

    def run(self):
        """Run the Autofocusing Routine

        Returns
        -------
        dict
            Autofocus parameters.
        """
        self._freeze_scan_settings()
        bounds_error = self.get_initial_scan_bounds_error()
        if bounds_error:
            if hasattr(self.model, "logger"):
                self.model.logger.warning(bounds_error)
            if hasattr(self.model, "event_queue"):
                self.model.event_queue.put(("warning", bounds_error))
            if hasattr(self.model, "show_img_pipe"):
                self.model.show_img_pipe.send("stop")
            if hasattr(self.model, "is_acquiring"):
                self.model.is_acquiring = False
            return

        frame_num = self.get_autofocus_frame_num()
        if frame_num < 1:
            return

        # Opens correct shutter and puts all signals to false
        self.model.prepare_acquisition()

        # load Autofocus
        autofocus_node = {
            "name": Autofocus,
            "args": (
                self.device,
                self.device_ref,
                self.target_channel,
                self.calibration_action,
                self.reference_channel,
                self.set_defocus_for_all_flag,
                self._get_frozen_scan_settings(),
            ),
        }

        feature_list = [autofocus_node]

        if (
            self.calibration_action == "capture_reference"
            and self.set_defocus_for_all_flag
        ):
            for channel_id in self.model.active_microscope.available_channels:
                channel_key = f"channel_{channel_id}"
                if channel_key != self.reference_channel:
                    feature_list.append(
                        {
                            "name": Autofocus,
                            "args": (
                                self.device,
                                self.device_ref,
                                channel_key,
                                "populate_defocus",
                                self.reference_channel,
                                False,
                                self._get_frozen_scan_settings(),
                            ),
                        }
                    )

        self.model.signal_container, self.model.data_container = load_features(
            self.model, feature_list
        )

        self.model.signal_thread = threading.Thread(
            target=self.model.run_acquisition,
            name="Autofocus Signal",
        )

        self.model.data_thread = threading.Thread(
            target=self.model.run_data_process,
            args=((frame_num + 1) * len(feature_list),),
            name="Autofocus Data",
        )

        # Start Threads
        self.model.signal_thread.start()
        self.model.data_thread.start()

    def get_autofocus_frame_num(self):
        """Calculate how many frames are needed to get the best focus position.

        Returns
        -------
        int
            Number of frames to be processed.
        """
        self._freeze_scan_settings()
        frames = 0
        if self.coarse_selected:
            frames = len(
                plan_autofocus_positions(
                    0,
                    self.coarse_range,
                    self.coarse_step_size,
                )
            )
        if self.fine_selected:
            frames += len(
                plan_autofocus_positions(
                    0,
                    self.fine_range,
                    self.fine_step_size,
                )
            )
        return frames

    def _freeze_scan_settings(self):
        """Snapshot motion-defining settings for one autofocus acquisition."""
        if self._scan_settings_frozen:
            return
        settings = self.model.configuration["experiment"]["AutoFocusParameters"][
            self.model.active_microscope_name
        ][self.device][self.device_ref]
        self._apply_scan_settings(settings)

    def _apply_scan_settings(self, settings):
        """Apply a motion-settings snapshot to this autofocus instance."""
        self.coarse_selected = bool(settings["coarse_selected"])
        self.coarse_range = float(settings["coarse_range"])
        self.coarse_step_size = float(settings["coarse_step_size"])
        self.fine_selected = bool(settings["fine_selected"])
        self.fine_range = float(settings["fine_range"])
        self.fine_step_size = float(settings["fine_step_size"])
        self._scan_settings_frozen = True

        if self.coarse_step_size == 0 or self.coarse_range == 0:
            self.coarse_selected = False
        else:
            self.coarse_range = (
                -1 * self.coarse_range if self.coarse_range < 0 else self.coarse_range
            )
            self.coarse_step_size = (
                -1 * self.coarse_step_size
                if self.coarse_step_size < 0
                else self.coarse_step_size
            )

        if self.fine_step_size == 0 or self.fine_range == 0:
            self.fine_selected = False
        else:
            self.fine_range = (
                -1 * self.fine_range if self.fine_range < 0 else self.fine_range
            )
            self.fine_step_size = (
                -1 * self.fine_step_size
                if self.fine_step_size < 0
                else self.fine_step_size
            )

    def _get_frozen_scan_settings(self):
        """Return a serializable copy of the frozen motion settings."""
        self._freeze_scan_settings()
        return {
            "coarse_selected": self.coarse_selected,
            "coarse_range": self.coarse_range,
            "coarse_step_size": self.coarse_step_size,
            "fine_selected": self.fine_selected,
            "fine_range": self.fine_range,
            "fine_step_size": self.fine_step_size,
        }

    def _stage_scan_bounds_error(self, scan_name, positions):
        """Return a stage-bounds diagnostic for an exact scan trajectory."""
        if self.device != "stage":
            return None
        stage = self.model.active_microscope.stages.get(self.device_ref)
        if stage is None or not stage.stage_limits:
            return None
        return autofocus_bounds_error(
            scan_name,
            positions,
            getattr(stage, f"{self.device_ref}_min"),
            getattr(stage, f"{self.device_ref}_max"),
            self.device_ref,
        )

    def get_initial_scan_bounds_error(self):
        """Validate the scan whose center is knowable before acquisition."""
        if self.device != "stage":
            return None
        self._freeze_scan_settings()
        center = float(
            self.model.configuration["experiment"]["StageParameters"][self.device_ref]
        )
        if self.coarse_selected:
            positions = plan_autofocus_positions(
                center,
                self.coarse_range,
                self.coarse_step_size,
            )
            return self._stage_scan_bounds_error("coarse", positions)
        if self.fine_selected:
            positions = plan_autofocus_positions(
                center,
                self.fine_range,
                self.fine_step_size,
            )
            return self._stage_scan_bounds_error("fine", positions)
        if not self.coarse_selected and not self.fine_selected:
            return (
                "Coarse/Fine settings error!\n\n"
                "Select at least one mode: Coarse or Fine.\n"
                "Please ensure the range and step size are greater than zero."
            )
        return None

    @staticmethod
    def get_steps(ranges, step_size):
        """Calculate number of steps for autofocusing routine.

        Parameters
        ----------
        ranges : float
            Distance to be traveled during the autofocusing routine
        step_size : float
            Step size for autofocusing routine

        Returns
        -------
        steps : float
            Number of steps for the stack
        pos_offset : float
            Need to figure out.
        """
        steps = len(plan_autofocus_positions(0, ranges, step_size))
        pos_offset = (steps // 2) * step_size + step_size
        return steps, pos_offset

    def prepare_selected_channel(self) -> None:
        """Prepare the requested autofocus channel or advance to the next channel."""
        if self.target_channel:
            self.model.active_microscope.prepare_channel(self.target_channel)
        else:
            self.model.active_microscope.prepare_next_channel()

    def _move_stage_or_raise(self, position: float) -> None:
        """Move the selected autofocus stage or fail before frame queueing."""
        moved = self.model.move_stage(
            {f"{self.device_ref}_abs": position}, wait_until_done=True
        )
        if not moved:
            stage_name = (
                "focus stage" if self.device_ref == "f" else f"{self.device_ref} stage"
            )
            raise UserVisibleException(
                f"Autofocus could not move the {stage_name} to "
                f"{_format_position(position)} µm. The scan was stopped."
            )
        self.model.logger.debug(
            f"*** Autofocus move stage: ({self.device_ref}, {position})"
        )

    def pre_func_signal(self) -> None:
        """Prepare the autofocus routine."""
        self._result_ready.clear()
        self._finalization_done.clear()
        self.model._autofocus_finalization_event = self._finalization_done
        self._result_accepted = False
        self._result_focus = None
        self._final_move_position = None
        self._result_published = False
        self._calibration_applied = False
        self._focused_microscope = self.model.active_microscope
        self._focused_microscope.autofocus_stage_reference = None
        if self.calibration_action == "capture_reference":
            self._focused_microscope._autofocus_calibration_reference = None
        self.prepare_selected_channel()
        channel_id = self._focused_microscope.current_channel
        self._focused_channel = self.target_channel or (
            f"channel_{channel_id}" if channel_id else None
        )
        self._freeze_scan_settings()
        if self.device == "stage":
            self.focus_pos = self.model.configuration["experiment"]["StageParameters"][
                self.device_ref
            ]
        else:
            self.focus_pos = 0
        self.total_frame_num = self.get_autofocus_frame_num()  # Total frame num
        self.coarse_steps, self.init_pos = 0, 0
        self.coarse_positions = ()
        self.fine_positions = ()

        if self.fine_selected:
            self.fine_positions = plan_autofocus_positions(
                self.focus_pos,
                self.fine_range,
                self.fine_step_size,
            )
            self.init_pos = self.fine_positions[0] - self.fine_step_size

        if self.coarse_selected:
            self.coarse_positions = plan_autofocus_positions(
                self.focus_pos,
                self.coarse_range,
                self.coarse_step_size,
            )
            self.coarse_steps = len(self.coarse_positions)
            self.init_pos = self.coarse_positions[0] - self.coarse_step_size
            bounds_error = self._stage_scan_bounds_error(
                "coarse", self.coarse_positions
            )
        else:
            bounds_error = self._stage_scan_bounds_error("fine", self.fine_positions)
        if bounds_error:
            raise UserVisibleException(bounds_error)
        self.signal_id = 0

    def _wait_for_focus_position(self):
        """Wait for a calculated focus position until acquisition is stopped.

        Returns
        -------
        float or None
            Calculated focus position, or ``None`` after a stop request.
        """
        while not self.model.stop_acquisition:
            self._process_inline_frames()
            if self.model.stop_acquisition:
                return None
            try:
                return self.autofocus_pos_queue.get(timeout=0.1)
            except Empty:
                pass
        return None

    def _process_inline_frames(self) -> None:
        """Process pending camera frames when this acquisition has no data worker.

        Inline acquisitions leave the newest triggered frame pending until the
        following signal iteration. Autofocus must consume that frame before
        waiting for analysis that only this worker can perform.
        """
        if (
            not getattr(self.model, "is_data_thread_on", True)
            and getattr(self.model, "available_image_count", 0) > 0
        ):
            self.model.grab_image(
                getattr(getattr(self.model, "image_writer", None), "save_image", None)
            )

    def in_func_signal(self):
        """Run the autofocus routine."""

        if self.signal_id < self.coarse_steps:
            self.init_pos = self.coarse_positions[self.signal_id]
            if self.device == "stage":
                self._move_stage_or_raise(self.init_pos)
            elif self.device == "remote_focus":
                self.model.active_microscope.move_remote_focus(self.init_pos)
                self.model.logger.debug(
                    f"*** Autofocus move remote focus: {self.init_pos}"
                )
            self.autofocus_frame_queue.put(
                (self.model.frame_id, self.coarse_steps - self.signal_id, self.init_pos)
            )

        elif self.signal_id < self.total_frame_num:
            if self.signal_id and self.signal_id == self.coarse_steps:
                focus_position = self._wait_for_focus_position()
                if focus_position is None:
                    return None
                self.fine_positions = plan_autofocus_positions(
                    focus_position,
                    self.fine_range,
                    self.fine_step_size,
                )
                bounds_error = self._stage_scan_bounds_error(
                    "fine", self.fine_positions
                )
                if bounds_error:
                    raise UserVisibleException(bounds_error)
            fine_index = self.signal_id - self.coarse_steps
            self.init_pos = self.fine_positions[fine_index]
            if self.device == "stage":
                self._move_stage_or_raise(self.init_pos)
            elif self.device == "remote_focus":
                self.model.active_microscope.move_remote_focus(self.init_pos)
                self.model.logger.debug(
                    f"*** Autofocus move remote focus: {self.init_pos}"
                )
            self.autofocus_frame_queue.put(
                (
                    self.model.frame_id,
                    self.total_frame_num - self.signal_id,
                    self.init_pos,
                )
            )

        else:
            focus_position = self._wait_for_focus_position()
            if focus_position is None:
                return None
            self.init_pos = focus_position
            if self.device == "stage":
                self._move_stage_or_raise(self.init_pos)
            elif self.device == "remote_focus":
                self.model.active_microscope.move_remote_focus(self.init_pos)
                self.model.logger.debug(
                    f"*** Autofocus move remote focus: {self.init_pos}"
                )
            self._final_move_position = self.init_pos

        self.signal_id += 1
        return self.init_pos if self.signal_id > self.total_frame_num else None

    def end_func_signal(self) -> bool:
        """Apply the accepted result before a following feature can use its origin.

        The final camera frame has already been triggered when this method runs.
        Waiting here keeps analysis and calibration metadata ordered without
        performing hardware I/O on the data or Tk thread.
        """
        if self.signal_id <= self.total_frame_num:
            return False
        try:
            return self._finish_signal_result()
        finally:
            if not self._result_published:
                self._focused_microscope.autofocus_stage_reference = None
            self._finalization_done.set()

    def _finish_signal_result(self) -> bool:
        """Wait cooperatively for analysis, then complete the stage handoff."""
        if self._result_published:
            return True
        while not self._result_ready.is_set():
            self._process_inline_frames()
            if self.model.stop_acquisition:
                return True
            self._result_ready.wait(timeout=0.1)
        if self.model.stop_acquisition:
            return True
        if not self._result_accepted:
            raise UserVisibleException(
                "Autofocus did not produce an accepted focus position. "
                "The acquisition was stopped."
            )
        if self.model.active_microscope is not self._focused_microscope:
            raise UserVisibleException("The microscope changed during autofocus")
        focus_position = self._result_focus
        if focus_position is None or not np.isfinite(focus_position):
            raise UserVisibleException("Autofocus returned a nonfinite focus position")
        if self.device == "stage":
            bounds_error = self._stage_scan_bounds_error("final", (focus_position,))
            if bounds_error:
                raise UserVisibleException(bounds_error)
        if focus_position != self._final_move_position:
            if self.device == "stage":
                self._move_stage_or_raise(focus_position)
            elif self.device == "remote_focus":
                self.model.active_microscope.move_remote_focus(focus_position)
            self._final_move_position = focus_position
        if self.model.stop_acquisition:
            return True
        if self.device == "stage" and self._focused_channel is not None:
            reference = AutofocusStageReference(
                self._focused_microscope.microscope_name,
                self.device_ref,
                self._focused_channel,
                focus_position,
            )
            try:
                self._calibration_applied = record_autofocus_calibration(
                    self._focused_microscope,
                    reference,
                    self.calibration_action,
                    self.model.configuration["experiment"]["MicroscopeState"][
                        "channels"
                    ],
                )
            except ValueError as error:
                raise UserVisibleException(str(error)) from error
            self._focused_microscope.autofocus_stage_reference = reference
        self._publish_completed_result(focus_position)
        self._result_published = True
        return True

    def pre_func_data(self):
        """Prepare the autofocus routine."""
        # Initialize the autofocus data
        self.max_entropy = 0
        self.f_frame_id = -1

        # Need to calculate DCTS value, but the image frame isn't ready
        self.frame_num = 10  # any value but not 1
        self.f_pos = 0
        self.target_frame_id = 0  # frame id in the buffer with best focus
        self.get_frames_num = 0
        self.plot_data = []
        self.total_frame_num = self.get_autofocus_frame_num()

    def in_func_data(self, frame_ids=[]):
        """Run the autofocus routine.

        Parameters
        ----------
        frame_ids : list
            List of frame ids to be processed.

        Returns
        -------
        frame_ids : list
            List of frame ids to be processed.
        """
        # self.get_frames_num += len(frame_ids)
        if self.get_frames_num == self.total_frame_num:
            self.get_frames_num += len(frame_ids)
        while True:
            try:
                if self.f_frame_id < 0:
                    (
                        self.f_frame_id,
                        self.frame_num,
                        self.f_pos,
                    ) = self.autofocus_frame_queue.get_nowait()
                if self.f_frame_id not in frame_ids:
                    break
            except Exception:
                break

            self.get_frames_num += 1

            entropy = fast_normalized_dct_shannon_entropy(
                input_array=self.model.data_buffer[self.f_frame_id],
                psf_support_diameter_xy=3,
            )

            self.model.logger.debug(
                f"Appending plot data for frame {self.f_frame_id} focus: {self.f_pos}, "
                f"entropy: {entropy[0]}"
            )
            self.plot_data.append([self.f_pos, entropy[0]])
            progress_snapshot = [
                [float(position), float(metric)] for position, metric in self.plot_data
            ]
            progress_queue = getattr(self.model, "autofocus_progress_queue", None)
            if progress_queue is not None:
                try:
                    progress_queue.put_nowait(progress_snapshot)
                except Full:
                    try:
                        progress_queue.get_nowait()
                    except Empty:
                        pass
                    try:
                        progress_queue.put_nowait(progress_snapshot)
                    except Full:
                        self.model.logger.debug(
                            "Dropping an autofocus progress snapshot after a "
                            "concurrent queue update."
                        )
            # Need to initialize entropy above for the first iteration of the autofocus
            # routine. Need to initialize entropy_vector above for the first iteration
            # of the autofocus routine. Then need to append each measurement to the
            # entropy_vector.  First column will be the focus position, second column
            # would be the DCT entropy value.

            # Find Maximum Focus Position
            if entropy > self.max_entropy:
                self.max_entropy = entropy
                self.focus_pos = self.f_pos
                self.target_frame_id = self.f_frame_id

            if self.frame_num == 1:
                self.frame_num = 10  # any value but not 1
                self.model.logger.info(
                    f"***********max shannon entropy: {self.max_entropy}, "
                    f"{self.focus_pos}"
                )
                # find out the focus
                self.autofocus_pos_queue.put(self.focus_pos)
                # return [self.target_frame_id]
                if frame_ids.index(self.f_frame_id) < len(frame_ids) - 1:
                    self.get_frames_num += 1

            self.f_frame_id = -1

        if self.get_frames_num > self.total_frame_num:
            return frame_ids

    def end_func_data(self) -> bool:
        """Make the accepted analysis result available to the signal worker.

        Returns
        -------
        bool
            True if the autofocus routine is finished.
        """
        if self.get_frames_num <= self.total_frame_num:
            return False
        if self._result_ready.is_set():
            return True
        try:
            self._result_focus = self._analyze_completed_data()
            self._result_accepted = self._result_focus is not None
        finally:
            # Unblock the signal worker on an analysis failure as well as success.
            self._result_ready.set()
        return True

    def _analyze_completed_data(self) -> Optional[float]:
        """Return the accepted final focus estimate, or reject a weak peak."""

        # Send the data for plotting via the event queue
        self.model.event_queue.put(("autofocus", [self.plot_data, False, True]))

        # Get current autofocus settings.
        microscope_name = self.model.configuration["experiment"]["MicroscopeState"][
            "microscope_name"
        ]
        settings = self.model.configuration["experiment"]["AutoFocusParameters"][
            microscope_name
        ][self.device][self.device_ref]

        # Evaluate data by fitting it to an inverse power tent.
        if settings.get("robust_fit", False):
            fit_data, fit_focus_position, r_squared = self.robust_autofocus()

            # If the fit is good, use the fit focus position, else use the max entropy
            if r_squared > 0.9:
                self.focus_pos = fit_focus_position
                # Overlay as a line without clearing
                self.model.event_queue.put(("autofocus", [fit_data, True, False]))
                self.model.logger.info(
                    f"Robust Focus Estimate: {self.focus_pos}, " f"R^2: {r_squared}"
                )
            else:
                print("Robust Focus Estimate Failed. R^2: %s" % r_squared)
                self.model.logger.info(
                    f"Robust Focus Estimate Failed. R^2: {r_squared}"
                )

        # Perform spline fit for peak estimation if enabled
        if settings.get("spline_fit", False):
            fit_data, fit_focus_position, r_squared = self.spline_autofocus()
            self.focus_pos = fit_focus_position
            self.model.event_queue.put(("autofocus", [fit_data, True, False]))
            self.model.logger.info(
                f"Spline Focus Estimate: {self.focus_pos}, R^2: {r_squared}"
            )

        # Test significance of the autofocus peak relative to noise floor
        if settings.get("test_significance", False):
            vals = np.asarray(self.plot_data)[:, 1]
            mu, sigma = float(vals.mean()), float(vals.std())
            peak = float(vals.max())
            if peak <= mu + 2 * sigma:
                self.model.logger.warning(
                    f"Autofocus significance test failed: peak {peak:.3f} <= "
                    f"mean+2σ {mu+2*sigma:.3f}"
                )
                return None

        return float(self.focus_pos)

    def _publish_completed_result(self, focus_position: float) -> None:
        """Publish settings and calibration metadata after successful final motion.

        Parameters
        ----------
        focus_position : float
            Accepted focus coordinate reached by the signal worker.
        """

        # Update the configuration with the new focus position
        if self.device == "stage":
            self.model.configuration["experiment"]["StageParameters"][
                self.device_ref
            ] = focus_position

            # Tell the controller to update the view
            stage_position = dict(
                map(
                    lambda axis: (
                        f"{axis}_abs",
                        self.model.configuration["experiment"]["StageParameters"][axis],
                    ),
                    ["x", "y", "z", "f", "theta"],
                )
            )
            self.model.event_queue.put(("update_stage", stage_position))

        elif self.device == "remote_focus":
            # update offset of the waveform_constants configuration dict
            zoom = self.model.configuration["experiment"]["MicroscopeState"]["zoom"]
            remote_focus_constants = self.model.configuration["waveform_constants"][
                "remote_focus_constants"
            ][self.model.active_microscope_name][zoom]
            for laser in remote_focus_constants.keys():
                remote_focus_constants[laser]["offset"] = (
                    float(remote_focus_constants[laser]["offset"]) + focus_position
                )

        if self.target_channel:
            self.model.event_queue.put(
                (
                    "autofocus_complete",
                    {
                        "channel": self.target_channel,
                        "focus_position": focus_position,
                        "device": self.device,
                        "device_ref": self.device_ref,
                        "calibration_action": self.calibration_action,
                        "reference_channel": self.reference_channel,
                        "set_defocus_for_all_flag": self.set_defocus_for_all_flag,
                        "calibration_applied": self._calibration_applied,
                    },
                )
            )

    def robust_autofocus(self):
        """Robust autofocus routine.

        TODO: Current values for amplitude, sigma, and alpha are hard-coded. Fitting
        is unfortunately unstable.

        Returns
        -------
        fit_data : list
            Autofocus data
        focus_position : float
            Focus position
        r_squared : float
            R-Squared value
        """

        # Convert plot data to numpy array
        x_data = np.asarray(self.plot_data)[:, 0]
        y_data = np.asarray(self.plot_data)[:, 1]

        # Provide starting conditions for the fit.
        x_offset = np.argmax(y_data)
        y_offset = np.min(y_data)
        amplitude = 1
        sigma = 1
        alpha = 0.01

        # Fit the data
        start_vals = [x_offset, y_offset, amplitude, sigma, alpha]
        tent, _ = curve_fit(power_tent, x_data, y_data, p0=start_vals)
        y_fit = power_tent(x_data, *tent)
        focus_value = np.argmax(y_fit)
        focus_position = x_data[focus_value]

        # Calculate the R-Squared value
        _, _, r_value, _, _ = linregress(y_data, y_fit)
        r_squared = r_value**2

        fit_data = []
        for i in range(len(x_data)):
            fit_data.append([x_data[i], y_fit[i]])

        return fit_data, focus_position, r_squared

    def spline_autofocus(self, num: int = 1000, s: float = 1):
        """Estimate the autofocus peak using a smoothing spline.

        Fits a `scipy.interpolate.UnivariateSpline` to the current autofocus
        scatter data stored in `self.plot_data` ([x, y] pairs), evaluates the
        fitted curve on a fine grid for plotting, and returns the estimated peak
        position along with an R^2 value computed on the original samples.

        Parameters
        ----------
        num : int, default=1000
            Number of evenly spaced evaluation points over the observed x-range
            used to generate the spline overlay for plotting.
        s : float, default=1
            Smoothing factor passed to `UnivariateSpline`. Use `s=0` for an
            interpolating spline; higher values increase smoothing.

        Returns
        -------
        fit_data : list[list[float]]
            Dense spline curve as a list of [x, y] pairs with length `num`,
            suitable for overlay plotting.
        focus_position : float or None
            x-position of the maximum of the dense spline curve. `None` if no data.
        r_squared : float
            Coefficient of determination (R^2) of the spline evaluated at the
            original sample x-values. Returns `0.0` if total variance is zero.

        Notes
        -----
        - Input data are sorted by x before fitting for stability.
        - The spline degree `k` is chosen adaptively as `min(3, max(1, n-1))`
          where `n` is the number of samples.
        - If no data are available, the function returns `([], None, 0.0)`.

        See Also
        --------
        robust_autofocus
            Inverse power tent fit used as an alternative robust peak estimator.
        """
        arr = np.asarray(self.plot_data, dtype=float)
        if arr.size == 0:
            return [], None, 0.0

        # Sort by x to keep spline stable
        idx = np.argsort(arr[:, 0], kind="mergesort")
        x_data = arr[idx, 0]
        y_data = arr[idx, 1]

        # Guard: need enough points for cubic spline (k=3)
        k = 3
        k = min(k, max(1, len(x_data) - 1))
        spline = UnivariateSpline(x_data, y_data, s=s, k=k)

        # Fine grid evaluation
        x_min, x_max = float(x_data.min()), float(x_data.max())
        x_fine = np.linspace(x_min, x_max, num)
        y_fine = spline(x_fine)

        # Peak and R^2 on original samples
        peak_idx = int(np.argmax(y_fine))
        focus_position = float(x_fine[peak_idx])
        y_pred = spline(x_data)
        ss_res = float(np.sum((y_data - y_pred) ** 2))
        ss_tot = float(np.sum((y_data - np.mean(y_data)) ** 2))
        r_squared = 0.0 if ss_tot == 0.0 else 1.0 - ss_res / ss_tot

        fit_data = np.stack([x_fine, y_fine], axis=1).tolist()
        return fit_data, focus_position, r_squared
