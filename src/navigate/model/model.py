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

# Standard Library Imports
import threading
import logging
import multiprocessing
import time
import os
from typing import TYPE_CHECKING, Tuple, Any, Dict, List, Optional, Union
import argparse
import json

# Third Party Imports
import numpy as np

# Local Imports
from navigate.model.concurrency.concurrency_tools import SharedNDArray
from navigate.model.stack_acquisition import RelativeStackPlan, freeze_relative_stack
from navigate.model.devices.camera.format import (
    CameraImageFormat,
    CameraSettingCapability,
)
from navigate.model.devices.laser.software import (
    SoftwareControlledLaser,
    blank_laser_illumination,
)
from navigate.model.devices.laser.settings.base import LaserControlError, LaserMode
from navigate.model.features.autofocus import Autofocus
from navigate.model.features.adaptive_optics import TonyWilson
from navigate.model.features.image_writer import ImageWriter
from navigate.model.features.auto_tile_scan import CalculateFocusRange  # noqa
from navigate.model.features.common_features import (
    Snap,  # noqa
    ZStackAcquisition,
    ASIZStackAcquisition,
    FindTissueSimple2D,
    PrepareNextChannel,
    LoopByCount,
    StackPause,
    MoveToNextPositionInMultiPositionTable,
    WaitToContinue,
)
from navigate.model.features.remove_empty_tiles import (
    DetectTissueInStackAndRecord,
    RemoveEmptyPositions,
)
from navigate.model.features.feature_container import load_features
from navigate.model.features.restful_features import IlastikSegmentation
from navigate.model.features.volume_search import VolumeSearch
from navigate.model.features.feature_related_functions import (
    convert_str_to_feature_list,
    convert_feature_list_to_str,
    SharedList,
    load_dynamic_parameter_functions,
)
from navigate.model.utils.threads import ThreadWithWarning
from navigate.log_files.log_functions import log_setup
from navigate.tools.common_dict_tools import update_stage_dict
from navigate.tools.common_functions import load_module_from_file, VariableWithLock
from navigate.tools.file_functions import load_yaml_file, save_yaml_file
from navigate.model.microscope import Microscope
from navigate.model.resolution_change import (
    _ResolutionChangeTask,
    _ResolutionRecovery,
)
from navigate.config.config import get_navigate_path
from navigate.model.plugins_model import PluginsModel
from navigate.model.stage_position_monitor import (
    StagePositionMonitor,
    suspend_stage_polling,
)

if TYPE_CHECKING:
    from navigate.model.slab_acquisition import SlabAcquisitionService

# Logger Setup
p = __name__.split(".")[1]


class Model:
    """Navigate Model Class

    Model for Model-View-Controller Software Architecture."""

    _stack_progress_token: "tuple[int, str] | None"
    _slab_service: "SlabAcquisitionService | None"

    def __init__(
        self,
        args: argparse.Namespace,
        configuration: Optional[Dict[str, Any]] = None,
        event_queue: multiprocessing.Queue = None,
        log_queue: Optional[multiprocessing.Queue] = None,
        autofocus_progress_queue: multiprocessing.Queue = None,
        stage_position_queue: "multiprocessing.Queue | None" = None,
        stack_progress_queue: "multiprocessing.Queue[Any] | None" = None,
        slab_preview_queue: "multiprocessing.Queue[Any] | None" = None,
    ) -> None:
        """Initialize the Model.

        Parameters
        ----------
        args : argparse.Namespace
            Command line arguments.
        configuration : Optional[Dict[str, Any]]
            Configuration dictionary. Defaults to None.
        event_queue : multiprocessing.Queue
            Event queue. Receives events from the controller.
        log_queue : Optional[multiprocessing.Queue]
            Log queue. Receives log messages from the controller.
        autofocus_progress_queue : multiprocessing.Queue
            Single-slot queue for replaceable autofocus progress snapshots.
        stage_position_queue : multiprocessing.Queue
            Single-slot queue for idle stage readbacks.
        stack_progress_queue : multiprocessing.Queue
            Single-slot queue for received stack-frame progress.
        slab_preview_queue : multiprocessing.Queue
            Disposable single-slot camera thumbnails, separate from saved pixels.
        """
        # Set up logging
        log_setup("logging.yml", queue=log_queue)

        #: object: Logger object.
        self.logger = logging.getLogger(p)

        #: dict: Configuration dictionary.
        self.configuration = configuration

        # Plugins
        plugins = PluginsModel()
        plugin_devices, plugin_acquisition_modes = plugins.load_plugins()

        #: dict: Dictionary of plugin acquisition modes
        self.plugin_acquisition_modes = plugin_acquisition_modes

        # Devices
        devices_dict = {"__plugins__": plugin_devices}

        #: dict: Dictionary of virtual microscopes.
        self.virtual_microscopes = {}

        #: dict: Dictionary of physical microscopes.
        self.microscopes = {}
        for microscope_name in configuration["configuration"]["microscopes"].keys():
            self.microscopes[microscope_name] = Microscope(
                microscope_name, configuration, devices_dict, args.synthetic_hardware
            )
            self.microscopes[microscope_name].output_event_queue = event_queue
        # register device commands if there is any.

        #: str: Name of the active microscope.
        self.active_microscope = None

        #: str: Name of the active microscope.
        self.active_microscope_name = None
        self.get_active_microscope()

        #: str: Imaging mode.
        self.imaging_mode = None

        #: int: Number of images acquired.
        self.image_count = 0

        #: int: Number of acquisitions.
        self.acquisition_count = 0

        #: int: Total number of acquisitions.
        self.total_acquisition_count = None

        #: int: Total number of images.
        self.total_image_count = None

        #: float: Current exposure time in milliseconds
        self.current_exposure_time = 0  # milliseconds

        #: float: Pre-exposure time in milliseconds
        self.pre_exposure_time = 0  # milliseconds

        #: int: Number of timeouts before aborting acquisition.
        self.camera_wait_iterations = 20  # Thread waits this * 500 ms before it ends

        #: float: Time before acquisition.
        self.start_time = None

        #: List[SharedNDArray]: Data buffer for image frames.
        self.data_buffer = None

        #: int: Number of active pixels in the x-dimension.
        self.img_width = int(
            self.configuration["experiment"]["CameraParameters"]["img_x_pixels"]
        )

        #: int: Number of active pixels in the y-dimension.
        self.img_height = int(
            self.configuration["experiment"]["CameraParameters"]["img_y_pixels"]
        )

        #: str: Binning mode.
        self.binning = "1x1"

        #: array: stage positions.
        self.data_buffer_positions = None

        #: array: saving flags for a frame
        self.data_buffer_saving_flags = None

        #: bool: Is the model acquiring?
        self.is_acquiring = False
        #: Optional[SlabAcquisitionService]: Lazily created slab worker owner.
        self._slab_service = None
        #: Optional[RelativeStackPlan]: References frozen for a relative acquisition.
        self._relative_stack_plan: RelativeStackPlan | None = None

        #: float: Current focus position.
        self.f_position = None

        #: float: Autofocus maximum entropy.
        self.max_entropy = None

        #: float: Autofocus maximum entropy position.
        self.focus_pos = None

        # Threads
        #: threading.Thread: Signal thread.
        self.signal_thread = None

        #: threading.Thread: Data thread.
        self.data_thread = None

        #: multiprocessing.connection.Connection: Show image pipe.
        self.show_img_pipe = None

        # Plot Pipe handler
        #: multiprocessing.connection.Connection: Plot pipe.
        self.plot_pipe = None

        # waveform queue
        #: multiprocessing.Queue: Waveform queue.
        self.event_queue = event_queue

        #: multiprocessing.Queue: Replaceable autofocus plotting snapshots.
        self.autofocus_progress_queue = autofocus_progress_queue
        #: Optional transport for stack animation; no stage reads are requested.
        self.stack_progress_queue = stack_progress_queue
        self.slab_preview_queue = slab_preview_queue
        if slab_preview_queue is not None:
            slab_preview_queue.cancel_join_thread()
        self._stack_progress_token = None

        # frame signal id
        #: int: Frame ID.
        self.frame_id = 0

        #: bool: Inject a feature list?
        self.injected_flag = VariableWithLock(bool)  # autofocus

        #: bool: Is the model live?
        self.is_live = False  # need to clear up data buffer after acquisition

        #: bool: Is the model saving the data?
        self.is_save = False  # save data

        #: bool: Stop signal and data threads?
        self.stop_acquisition = False  # stop signal and data threads

        #: bool: Stop signal thread?
        self.stop_send_signal = False  # stop signal thread

        # Resolution changes outlive the proxy call so Stop Stage can reach the model.
        self._resolution_change_lock = threading.Lock()
        self._resolution_change_counter = 0
        self._resolution_change_task = None
        self._resolution_recovery = None

        #: bool: Signal side completed a finite acquisition.
        self.signal_acquisition_complete = False

        #: event: Pause data event.
        self.pause_data_event = threading.Event()

        #: threading.Lock: Pause data ready lock.
        self.pause_data_ready_lock = threading.Lock()

        #: bool: Submit a request to pause the data thread?
        self.ask_to_pause_data_thread = False

        #: bool: Is there a data thread?
        self.is_data_thread_on = False

        #: int: Available image frames
        self.available_image_count = 0

        #: int: Number of frames in the data buffer.
        self.number_of_frames = self.configuration["experiment"]["CameraParameters"][
            "databuffer_size"
        ]
        self.update_data_buffer(self.img_width, self.img_height)

        self.data_buffer_positions = SharedNDArray(
            shape=(self.number_of_frames, 5), dtype=float
        )  # x, y, z, theta, f

        #: ImageWriter: Image writer.
        self.image_writer = None

        #: bool: Flag to indicate if model is ASIModel
        self.asi = False

        #: list: add on feature in customized mode
        self.addon_feature = None

        #: list: List of features.
        self.feature_list = []

        # threshold and tile
        self.feature_list.append([{"name": FindTissueSimple2D}])

        # Ilastik segmentation
        self.feature_list.append([{"name": IlastikSegmentation}])

        # volume search
        self.feature_list.append(
            [
                {
                    "name": VolumeSearch,
                    "args": ("Nanoscale", "N/A", True, False, 0.1),
                }
            ]
        )
        self.feature_list.append(
            [
                (
                    (
                        {"name": PrepareNextChannel},
                        {
                            "name": LoopByCount,
                            "args": ("channels",),
                        },
                    ),
                    {
                        "name": LoopByCount,
                        "args": ("experiment.MicroscopeState.timepoints",),
                    },
                )
            ]
        )

        self.feature_list.append(
            [
                # {"name": MoveToNextPositionInMultiPositionTable},
                # {"name": CalculateFocusRange},
                {"name": PrepareNextChannel},
                (
                    {"name": MoveToNextPositionInMultiPositionTable},
                    {"name": Autofocus},
                    {
                        "name": ZStackAcquisition,
                        "args": (
                            True,
                            True,
                        ),
                    },
                    {"name": WaitToContinue},
                    {
                        "name": LoopByCount,
                        "args": ("positions",),
                    },
                ),
            ]
        )

        records = SharedList([], "records")
        self.feature_list.append(
            [
                {"name": PrepareNextChannel},
                (
                    {"name": MoveToNextPositionInMultiPositionTable},
                    # {"name": CalculateFocusRange},
                    {
                        "name": DetectTissueInStackAndRecord,
                        "args": (
                            5,
                            0.75,
                            records,
                        ),
                    },
                    {
                        "name": LoopByCount,
                        "args": ("positions",),
                    },
                ),
                {"name": RemoveEmptyPositions, "args": (records,)},
            ]
        )

        self.acquisition_modes_feature_setting = {
            "single": [
                (
                    {"name": PrepareNextChannel},
                    {
                        "name": LoopByCount,
                        "args": ("channels",),
                    },
                )
            ],
            "live": [
                (
                    {"name": PrepareNextChannel},
                    {
                        "name": LoopByCount,
                        "args": ("channels",),
                    },
                )
            ],
            "z-stack": [
                (
                    {"name": ZStackAcquisition},
                    {"name": StackPause},
                    {
                        "name": LoopByCount,
                        "args": ("experiment.MicroscopeState.timepoints",),
                    },
                )
            ],
            "customized": [],
        }
        # append plugin acquisition mode
        for mode in self.plugin_acquisition_modes:
            self.acquisition_modes_feature_setting[mode] = (
                self.plugin_acquisition_modes[mode].feature_list
            )

        self.load_feature_records()

        #: StagePositionMonitor: Optional idle telemetry, started after GUI setup.
        self._stage_position_monitor = (
            StagePositionMonitor(self, stage_position_queue)
            if stage_position_queue is not None
            else None
        )

    def start_stage_position_monitor(self) -> None:
        """Start idle telemetry after the application is ready."""
        if self._stage_position_monitor is not None:
            self._stage_position_monitor.start()

    @suspend_stage_polling
    def stage_motion_settings(self, request: dict[str, Any]) -> dict[str, Any]:
        """Read or explicitly apply motion settings with idle polling suspended."""
        from navigate.model.stage_motion_settings import stage_motion_settings

        return stage_motion_settings(self, request)

    @suspend_stage_polling
    def stage_servo_settings(self, request: dict[str, Any]) -> dict[str, Any]:
        """Route idle servo operations on existing stage connections.

        Parameters
        ----------
        request : dict
            Selection, operation and fresh settings revision from the popup.

        Returns
        -------
        dict
            Confirmed settings or an actionable error; never starts motion.
        """
        from navigate.model.stage_servo_settings import stage_servo_settings

        return stage_servo_settings(self, request)

    @suspend_stage_polling
    def laser_advanced_settings(self, request: dict) -> dict:
        """Read or change laser settings while acquisition is idle.

        Parameters
        ----------
        request : dict
            Microscope, laser wavelength key, request_id, and optional mode and
            identity from a previous successful read.

        Returns
        -------
        dict
            Identity-tagged readbacks, connection status and any error. This
            method performs hardware I/O and must be called on a model worker.
        """
        result = {
            "microscope": request.get("microscope"),
            "laser": request.get("laser"),
            "request_id": request.get("request_id"),
            "identity": None,
            "connection": "unavailable",
            "error": None,
        }
        microscope = self.microscopes.get(result["microscope"])
        laser = getattr(microscope, "laser", {}).get(result["laser"])
        if laser is None:
            result["error"] = "Laser is unavailable. Refresh the selection."
            return result
        if not isinstance(laser, SoftwareControlledLaser):
            result["connection"] = "not_configured"
            return result
        result["identity"] = laser.settings_identity
        scopes = (
            *self.microscopes.values(),
            *getattr(self, "virtual_microscopes", {}).values(),
        )
        if self.is_acquiring or any(
            getattr(getattr(scope, "camera", None), "is_acquiring", False)
            for scope in scopes
        ):
            result.update(
                connection="busy",
                error="Stop acquisition to read or change laser settings.",
            )
            return result
        if "mode" in request:
            if request.get("identity") != laser.settings_identity:
                result["error"] = "The laser connection changed. Refresh settings."
                return result
            try:
                if LaserMode(request["mode"]) not in laser.available_modes():
                    raise LaserControlError(
                        "Mode is unsupported or incompatible with serial power."
                    )
                # Closing the shutter precedes any mode command, including CW.
                # Keep it closed on success and on partially applied failures.
                blank_laser_illumination(microscope.shutter, microscope.laser.values())
                laser.set_modulation_mode(request["mode"])
            except Exception as error:
                result["error"] = str(error)
            finally:
                # Old channel confirmations must not survive a mode transaction.
                laser.invalidate_power()
                state = self.configuration["experiment"]["MicroscopeState"]
                channels = (
                    state.get("channels", {})
                    if state.get("microscope_name") == result["microscope"]
                    else getattr(microscope, "channels", {})
                )
                for key, channel in channels.items():
                    index = channel.get("laser_index", -1)
                    if (
                        0 <= index < len(microscope.laser_wavelength)
                        and str(microscope.laser_wavelength[index]) == result["laser"]
                    ):
                        microscope._publish_laser_power(
                            key, microscope.describe_laser_power(channel)
                        )
        try:
            result.update(laser.advanced_settings_snapshot())
        except Exception as error:
            result["error"] = result["error"] or str(error)
        return result

    @suspend_stage_polling
    def camera_advanced_settings(self, request: dict) -> dict:
        """Read or apply an identity-tagged idle camera setting.

        Parameters
        ----------
        request : dict
            Microscope, request_id, and optional identity/bit_depth to apply.

        Returns
        -------
        dict
            Confirmed capability, error and any replacement active image buffer.
        """
        name = request["microscope"]
        camera = self.microscopes[name].camera
        identity = (id(getattr(camera, "camera_controller", None) or camera),)
        result = dict(
            microscope=name,
            request_id=request["request_id"],
            identity=identity,
            error=None,
            data_buffer=None,
        )
        writing = "bit_depth" in request or "setting" in request
        busy = self.is_acquiring or any(
            m.camera.is_acquiring for m in self.microscopes.values()
        )
        blocked = getattr(self, "_camera_format_errors", {})
        invalid_request = None
        if writing and request.get("identity") != identity:
            invalid_request = "The camera connection changed. Refresh settings."
        elif "bit_depth" in request and "setting" in request:
            invalid_request = "Request only one camera setting at a time."
        if busy or identity in blocked or invalid_request:
            reason = blocked.get(
                identity,
                (
                    "Stop acquisition to change camera settings."
                    if busy
                    else invalid_request
                ),
            )
            result["capability"] = CameraSettingCapability(
                current_value=(
                    None if identity in blocked else camera.get_image_format().bit_depth
                ),
                reason=reason,
            )
            result["capabilities"] = {
                key: CameraSettingCapability(reason=reason)
                for key in (
                    "scan_speed",
                    "defect_correction",
                    "hot_pixel_correction",
                    "sensor_mode",
                )
            }
            result["capabilities"]["bit_depth"] = result["capability"]
            if writing:
                result["error"] = reason
            return result
        if request.get("setting") == "output_triggers":
            # Keep output writes independent of legacy bit-depth probing and buffers.
            result["outputs_only"] = True
            try:
                self._prepared_camera_token = None
                confirmed = camera.set_output_triggers(request.get("value"))
                self.configuration["experiment"]["CameraParameters"][name][
                    "output_triggers"
                ] = confirmed
            except Exception as error:
                result["error"] = str(error)
            try:
                result["output_triggers"] = camera.get_output_trigger_capabilities()
            except Exception as error:
                result["output_triggers"] = {"supported": False, "reason": str(error)}
            return result
        try:
            capabilities = camera.get_advanced_setting_capabilities()
            capability = capabilities["bit_depth"]
            if "setting" in request:
                capabilities = self._apply_advanced_camera_setting(
                    camera, name, identity, request, result, capabilities, blocked
                )
                capability = capabilities["bit_depth"]
            if "bit_depth" in request:
                if request.get("identity") != identity:
                    raise RuntimeError(
                        "The camera connection changed. Refresh settings."
                    )
                depth = CameraImageFormat.for_bit_depth(request["bit_depth"]).bit_depth
                if not capability.writable or depth not in capability.choices:
                    raise ValueError(
                        capability.reason or "Unsupported camera bit depth."
                    )
                previous = capability.current_value
                if previous is None:
                    raise RuntimeError("Cannot confirm the previous camera bit depth.")
                self._prepared_camera_token = None
                try:
                    camera.set_bit_depth(depth)
                    capabilities = camera.get_advanced_setting_capabilities()
                    capability = capabilities["bit_depth"]
                    if (
                        capability.current_value != depth
                        or camera.get_image_format().bit_depth != depth
                    ):
                        raise RuntimeError("Camera bit-depth readback did not match.")
                    selected = self.configuration["experiment"]["MicroscopeState"][
                        "microscope_name"
                    ]
                    if name == selected:
                        parameters = self.configuration["experiment"][
                            "CameraParameters"
                        ][name]
                        result["data_buffer"] = self.get_data_buffer(
                            parameters["img_x_pixels"], parameters["img_y_pixels"], name
                        )
                except Exception:
                    try:
                        camera.set_bit_depth(previous)
                        if (
                            camera.get_advanced_setting_capabilities()[
                                "bit_depth"
                            ].current_value
                            != previous
                        ):
                            raise RuntimeError("Rollback readback failed")
                    except Exception as rollback_error:
                        blocked[identity] = (
                            "Camera restoration failed. Reconnect before acquiring."
                        )
                        self._camera_format_errors = blocked
                        raise RuntimeError(blocked[identity]) from rollback_error
                    raise
                self.configuration["experiment"]["CameraParameters"][name][
                    "bit_depth"
                ] = depth
            result["capability"] = capability
            result["capabilities"] = capabilities
        except Exception as error:
            result["error"] = str(error)
            try:
                result["capabilities"] = camera.get_advanced_setting_capabilities()
                result["capability"] = result["capabilities"]["bit_depth"]
            except Exception:
                result["capability"] = CameraSettingCapability(reason=str(error))
            if identity in blocked:
                result["capability"] = CameraSettingCapability(reason=blocked[identity])
                result["capabilities"] = {
                    key: CameraSettingCapability(reason=blocked[identity])
                    for key in (
                        "bit_depth",
                        "scan_speed",
                        "defect_correction",
                        "hot_pixel_correction",
                        "sensor_mode",
                    )
                }
        # Output discovery has its own response: it never performs bit-depth probes.
        try:
            result["output_triggers"] = camera.get_output_trigger_capabilities()
        except Exception as error:
            result["output_triggers"] = {"supported": False, "reason": str(error)}
        return result

    def _apply_advanced_camera_setting(
        self,
        camera,
        name: str,
        identity: tuple,
        request: dict,
        result: dict,
        capabilities: dict,
        blocked: dict,
    ) -> dict:
        """Apply one named setting and restore dependencies if buffer setup fails."""
        if request.get("identity") != identity:
            raise RuntimeError("The camera connection changed. Refresh settings.")
        setting, value = request["setting"], request.get("value")
        capability = capabilities.get(setting, CameraSettingCapability())
        if (
            isinstance(value, bool)
            or not capability.writable
            or value not in capability.choices
        ):
            raise ValueError(capability.reason or "Unsupported camera setting.")
        if capability.current_value is None:
            raise RuntimeError("Cannot confirm the previous camera setting.")
        previous = camera.snapshot_advanced_settings(setting)
        self._prepared_camera_token = None
        try:
            if (
                camera.set_advanced_setting(setting, value) != value
                or camera.get_advanced_setting(setting) != value
            ):
                raise RuntimeError("Camera setting readback did not match.")
            refreshed_capabilities = camera.get_advanced_setting_capabilities()
            # Legacy precision discovery may probe a different native format.
            # Reconfirm named-transaction dependencies after its final rollback.
            camera.validate_advanced_settings(previous)
            geometry = (
                camera.get_camera_geometry() if setting == "sensor_mode" else None
            )
            selected = self.configuration["experiment"]["MicroscopeState"][
                "microscope_name"
            ]
            if name == selected:
                parameters = self.configuration["experiment"]["CameraParameters"][name]
                result["data_buffer"] = self.get_data_buffer(
                    parameters["img_x_pixels"], parameters["img_y_pixels"], name
                )
        except Exception:
            try:
                camera.restore_advanced_settings(previous)
            except Exception as rollback_error:
                blocked[identity] = (
                    "Camera restoration failed. Reconnect before acquiring."
                )
                self._camera_format_errors = blocked
                raise RuntimeError(blocked[identity]) from rollback_error
            raise
        if geometry is not None:
            result["geometry"] = geometry
        parameters = self.configuration["experiment"]["CameraParameters"][name]
        # A scan/mode change can alter precision and correction availability.
        # Persist readback for every previously selected dependent setting.
        for key, refreshed in refreshed_capabilities.items():
            if key == "sensor_mode":
                # This field is pending main-tab intent, not physical readback.
                # A newer selection may arrive while the SDK call is in flight.
                # Return actual mode in capabilities without overwriting intent.
                continue
            if key == setting or key in parameters:
                if refreshed.current_value is not None:
                    parameters[key] = refreshed.current_value
        result["timing"] = {
            key: value
            for key in (
                "readout_time",
                "minimum_exposure_time",
                "maximum_exposure_time",
                "exposure_time_step",
            )
            for value in (getattr(camera, key, None),)
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and np.isfinite(value)
        }
        if "readout_time" in result["timing"]:
            parameters["readout_time"] = result["timing"]["readout_time"] * 1000
        return refreshed_capabilities

    def get_camera_settings_metadata(self, microscope_name: str = None) -> dict:
        """Return settings captured during idle preparation without querying SDKs."""
        name = microscope_name or self.active_microscope_name
        # Auxiliary acquisition prepares the shared camera again on its virtual
        # microscope; that final snapshot supersedes physical buffer preparation.
        microscope = self.virtual_microscopes.get(name)
        if microscope is None:
            microscope = self.microscopes[name]
        return dict(getattr(microscope, "_camera_settings_metadata", {}))

    def get_laser_settings_metadata(
        self, microscope_name: Optional[str] = None, cursor: tuple[str, int] = ("", 0)
    ) -> tuple[tuple[str, int], list[dict]]:
        """Read new acquisition laser records without accessing hardware.

        Parameters
        ----------
        microscope_name : str, optional
            Microscope whose images are being written.
        cursor : tuple, optional
            Acquisition identifier and number of records already written.

        Returns
        -------
        tuple[tuple, list[dict]]
            Updated cursor and new requested/confirmed channel records.
        """
        from navigate.model.metadata_sources.laser_metadata import LaserMetadata

        name = microscope_name or self.active_microscope_name
        microscope = self.virtual_microscopes.get(name)
        if microscope is None:
            microscope = self.microscopes.get(name)
        metadata = getattr(microscope, "laser_metadata", None)
        if not isinstance(metadata, LaserMetadata):
            return cursor, []
        start = cursor[1] if cursor[0] == metadata.acquisition_id else 0
        end, records = metadata.read_since(start)
        return (metadata.acquisition_id, end), records

    @suspend_stage_polling
    def prepare_camera_buffers(
        self, microscope_name: str, additional: tuple = ()
    ) -> dict:
        """Apply idle camera modes and saved depths before allocating buffers.

        Parameters
        ----------
        microscope_name : str
            Main acquisition microscope.
        additional : tuple
            Additional microscopes that will receive independent image rings.

        Returns
        -------
        dict
            Main microscope identity and negotiated shared image buffer.
        """
        Model._require_slab_idle(self)
        if self.is_acquiring or any(
            m.camera.is_acquiring for m in self.microscopes.values()
        ):
            raise RuntimeError("Stop acquisition before preparing camera buffers.")
        if self.active_microscope_name != microscope_name:
            raise RuntimeError("Wait for the microscope change before acquiring.")
        self._prepared_camera_token = None
        retired = [
            name
            for name in getattr(self, "virtual_microscopes", {})
            if name not in additional
        ]
        for name in dict.fromkeys((microscope_name, *additional)):
            microscope = self.microscopes[name]
            camera = microscope.camera
            identity = (id(getattr(camera, "camera_controller", None) or camera),)
            if identity in getattr(self, "_camera_format_errors", {}):
                raise RuntimeError(self._camera_format_errors[identity])
            microscope._buffer_image_format = microscope.configure_camera()
        parameters = self.configuration["experiment"]["CameraParameters"][
            microscope_name
        ]
        data = self.get_data_buffer(
            parameters["img_x_pixels"], parameters["img_y_pixels"], microscope_name
        )
        for name in retired:
            pipe = getattr(self, f"{name}_show_img_pipe", None)
            if pipe is not None:
                pipe.send("stop")
            self.destroy_virtual_microscope(name)
        self._camera_capture_sequence = getattr(self, "_camera_capture_sequence", 0) + 1
        self._prepared_camera_token = (self._camera_capture_sequence, microscope_name)
        return {
            "microscope": microscope_name,
            "data_buffer": data,
            "capture_token": self._prepared_camera_token,
            "retired": retired,
        }

    @suspend_stage_polling
    def start_prepared_capture(self, token: tuple, command: str, *args: Any) -> bool:
        """Start only if no Stop or setting change invalidated preparation.

        Parameters
        ----------
        token : tuple
            Generation and microscope returned by prepare_camera_buffers.
        command : str
            Capture command.
        *args : Any
            Arguments for the capture command.

        Returns
        -------
        bool
            False when preparation was canceled before this serialized RPC.
        """
        Model._require_slab_idle(self)
        name = self.configuration["experiment"]["MicroscopeState"]["microscope_name"]
        if (
            token is None
            or token != getattr(self, "_prepared_camera_token", None)
            or token[1] != name
        ):
            return False
        self._prepared_camera_token = None
        self._stack_progress_token = token if command == "acquire" else None
        try:
            self.run_command(command, *args)
        except Exception:
            self._stack_progress_token = None
            raise
        return True

    @suspend_stage_polling
    def cancel_prepared_capture(self) -> None:
        """Invalidate pending capture and release waiting auxiliary displays."""
        Model._require_slab_idle(self)
        self._prepared_camera_token = None
        for name in getattr(self, "virtual_microscopes", {}):
            pipe = getattr(self, f"{name}_show_img_pipe", None)
            if pipe is not None:
                pipe.send("stop")

    def get_camera_image_format(
        self, microscope_name: Optional[str] = None
    ) -> CameraImageFormat:
        """Return the array format supplied by the selected camera adapter.

        Parameters
        ----------
        microscope_name : str, optional
            Microscope to query; defaults to the active microscope.

        Returns
        -------
        CameraImageFormat
            Adapter's confirmed array contract, independent of transport packing.
        """
        microscope = (
            self.active_microscope
            if microscope_name is None
            else self.microscopes[microscope_name]
        )
        return microscope.camera.get_image_format()

    def update_data_buffer(
        self,
        img_width: int = 512,
        img_height: int = 512,
        microscope_name: Optional[str] = None,
    ) -> None:
        """Update the Data Buffer

        Parameters
        ----------
        img_width : int
            Number of active pixels in the x-dimension.
        img_height : int
            Number of active pixels in the y-dimension.
        microscope_name : str, optional
            Camera owning the requested format, defaulting to the active microscope.

        Returns
        -------
        None
            Completes after the data buffer is resized and reinitialized.
        """
        Model._require_slab_idle(self)
        if self.is_acquiring or any(
            microscope.camera.is_acquiring for microscope in self.microscopes.values()
        ):
            raise RuntimeError("Stop acquisition before replacing camera buffers.")
        microscope_name = microscope_name or self.active_microscope_name
        image_format = self.get_camera_image_format(microscope_name)
        # ROI/binning calculations and saved experiments can contain integral floats.
        img_width, img_height = int(img_width), int(img_height)
        # Allocate first: allocation failure must leave the old mappings usable.
        data_buffer = [
            SharedNDArray(shape=(img_height, img_width), dtype=image_format.dtype)
            for _ in range(self.number_of_frames)
        ]
        for microscope in self.microscopes.values():
            microscope.update_data_buffer(
                data_buffer,
                self.number_of_frames,
            )
        previous = self.data_buffer
        self.data_buffer = data_buffer
        self.img_width = img_width
        self.img_height = img_height
        self.binning = self.configuration["experiment"]["CameraParameters"][
            microscope_name
        ]["binning"]
        if previous is not None:
            for frame in previous:
                frame.shared_memory.close()
                frame.shared_memory.unlink()

    def get_data_buffer(
        self,
        img_width: int = 512,
        img_height: int = 512,
        microscope_name: Optional[str] = None,
    ) -> List[SharedNDArray]:
        """Get the data buffer.

        If the number of active pixels in x and y changes, updates the data buffer and
        returns newly sized buffer.

        Parameters
        ----------
        img_height : int
            Number of active pixels in the x-dimension.
        img_width : int
            Number of active pixels in the y-dimension.
        microscope_name : str, optional
            Camera owning the requested format, defaulting to the active microscope.

        Returns
        -------
        data_buffer : List[SharedNDArray]
            Shared memory object.
        """
        microscope_name = microscope_name or self.active_microscope_name
        if (
            self.data_buffer is None
            or len(self.data_buffer) != self.number_of_frames
            or self.data_buffer[0].dtype
            != np.dtype(self.get_camera_image_format(microscope_name).dtype)
            or img_width != self.img_width
            or img_height != self.img_height
            or self.configuration["experiment"]["CameraParameters"][microscope_name][
                "binning"
            ]
            != self.binning
        ):
            self.update_data_buffer(img_width, img_height, microscope_name)
        return self.data_buffer

    def create_pipe(self, pipe_name: str) -> multiprocessing.Pipe:
        """Create a data pipe.

        Creates a pair of connection objects connected by a pipe which by default is
        duplex (two-way)

        Parameters
        ----------
        pipe_name : str
            Name of pipe to create.

        Returns
        -------
        multiprocessing.Pipe
            The writable end of the newly created duplex pipe.
        """
        self.release_pipe(pipe_name)
        end1, end2 = multiprocessing.Pipe()
        setattr(self, pipe_name, end2)
        return end1

    def release_pipe(self, pipe_name: str) -> None:
        """Close a data pipe.

        Parameters
        ----------
        pipe_name : str
            Name of pipe to close.

        Returns
        -------
        None
            Always returns None.
        """
        if hasattr(self, pipe_name):
            pipe = getattr(self, pipe_name)
            if pipe:
                pipe.close()
            delattr(self, pipe_name)

    @suspend_stage_polling
    def get_active_microscope(self) -> Microscope:
        """Get the active microscope.

        Returns
        -------
        microscope : Microscope
            Active microscope.
        """
        Model._require_slab_idle(self)

        self.active_microscope_name = self.configuration["experiment"][
            "MicroscopeState"
        ]["microscope_name"]
        self.active_microscope = self.microscopes[self.active_microscope_name]
        return self.active_microscope

    def get_offset_variance_maps(self) -> Tuple[np.ndarray, np.ndarray]:
        """Get the offset variance maps.

        Returns
        -------
        offset_variance_maps : Tuple[np.ndarray, np.ndarray]
            Offset variance maps.
        """

        return self.active_microscope.camera.get_offset_variance_maps()

    def _require_slab_idle(self) -> None:
        """Reject direct RPC mutations while a slab owns shared devices."""
        slab = getattr(self, "_slab_service", None)
        if slab is not None and slab.busy:
            raise RuntimeError(
                "A slab owns the devices; stop it and verify cleanup first"
            )

    def _run_slab_command(self, command: str, settings: Any = None) -> dict[str, Any]:
        """Route slab work outside the legacy per-frame acquisition engine."""
        from navigate.model.slab_acquisition import SlabAcquisitionService

        service = getattr(self, "_slab_service", None)
        if service is None:

            def emit(payload: dict[str, Any]) -> None:
                self.event_queue.put_nowait(("slab_status", payload))

            def active_changed(active: bool) -> None:
                self.is_acquiring = active

            def camera_readiness(period_ns: int, exposure_ns: int) -> dict[str, Any]:
                camera = getattr(self.active_microscope, "camera", None)
                read = getattr(camera, "get_slab_readiness", None)
                if read is None:
                    return {
                        "software_ready": False,
                        "physical_ready": False,
                        "blockers": ["Active camera does not provide slab readbacks"],
                    }
                return read(
                    frame_period_ns=period_ns, exposure_time_ns=exposure_ns
                ).to_dict()

            def instrument_configuration() -> dict[str, Any]:
                from navigate.config.slab_instrument import plain

                name = self.active_microscope_name
                configuration = self.configuration["configuration"]["microscopes"][name]
                return {
                    "microscope": name,
                    "profile": plain(configuration.get("continuous_slab")),
                    "pair_profile": plain(configuration.get("continuous_slab_pair")),
                    "bindings": plain(
                        {
                            "camera": configuration["camera"]["hardware"],
                            "stage": configuration["stage"],
                            "daq": configuration["daq"],
                        }
                    ),
                }

            def physical_backend(settings: dict[str, Any]) -> Any:
                from navigate.model.physical_sweep import PhysicalEncoderBackend
                from navigate.config.slab_instrument import SlabInstrument
                from navigate.model.slab_device_interfaces import resolve_slab_stage

                microscope = self.active_microscope
                stage = resolve_slab_stage(
                    microscope.stages, SlabInstrument.from_dict(settings["instrument"])
                )
                monitor = getattr(self, "_stage_position_monitor", None)
                suspension = []

                def suspend_polling() -> None:
                    if monitor is not None and not suspension:
                        context = monitor.suspended()
                        context.__enter__()
                        suspension.append(context)

                def resume_polling() -> None:
                    if suspension:
                        suspension.pop().__exit__(None, None, None)

                backend_type = PhysicalEncoderBackend
                native_options = {}
                if settings.get("path_mode") in ("interleaved", "path_a", "path_b"):
                    from navigate.model.physical_pair import PhysicalPairBackend

                    backend_type = PhysicalPairBackend
                    native_options["path_mode"] = settings["path_mode"]
                    native_options["native_raster"] = (
                        settings.get("scan_execution") == "native"
                    )
                    native_options["other_cameras"] = [
                        other.camera
                        for other in self.microscopes.values()
                        if other is not microscope
                        and other.camera is not microscope.camera
                    ]
                elif settings.get("scan_execution") == "native":
                    from navigate.model.physical_native_raster import (
                        PhysicalNativeRasterBackend,
                    )

                    backend_type = PhysicalNativeRasterBackend
                    native_options["line_sync_confirmed"] = (
                        settings.get("native_sync_confirmed") is True
                    )
                return backend_type(
                    **native_options,
                    instrument=settings["instrument"],
                    operating_point=settings["operating_point"],
                    settling_time_ms=settings.get("settling_time_ms", 0.0),
                    camera=microscope.camera,
                    stage=stage,
                    daq=microscope.daq,
                    scope_only=settings.get("scope_only") is True,
                    controller_exclusive=True,
                    suspend_polling=suspend_polling,
                    resume_polling=resume_polling,
                )

            service = SlabAcquisitionService(
                emit=emit,
                active_changed=active_changed,
                camera_readiness=camera_readiness,
                physical_backend_factory=physical_backend,
                instrument_configuration=instrument_configuration,
                preview_queue=getattr(self, "slab_preview_queue", None),
            )
            self._slab_service = service
        if command in (
            "slab_preview",
            "slab_acquire",
            "slab_calibration",
            "slab_reference",
        ):
            if service.busy:
                raise RuntimeError("A slab is active or requires recovery")
            scopes = (
                *self.microscopes.values(),
                *getattr(self, "virtual_microscopes", {}).values(),
            )
            task = getattr(self, "_resolution_change_task", None)
            if (
                self.is_acquiring
                or getattr(self, "_prepared_camera_token", None) is not None
                or (
                    task is not None
                    and task.worker is not None
                    and task.worker.is_alive()
                )
                or any(
                    getattr(getattr(scope, "camera", None), "is_acquiring", False)
                    for scope in scopes
                )
            ):
                raise RuntimeError("Stop acquisition and finish device changes first")
        if command == "slab_reference":
            if settings.get("microscope") != self.active_microscope_name:
                raise ValueError("Microscope changed. Reopen Continuous Slab first")
            return service.capture_reference(
                settings, lambda: self.get_stage_position(require_fresh=True)
            )
        if command == "slab_calibration":
            return service.import_calibration(settings)
        if command == "slab_preview":
            return service.preview(settings)
        if command == "slab_acquire":
            return service.start(settings)
        if command == "slab_cancel":
            return service.cancel()
        if command == "slab_recover":
            return service.recover()
        return service.query_status()

    @suspend_stage_polling
    def run_command(
        self, command: str, *args: List[Union[str, int]], **kwargs: Dict[str, Any]
    ) -> Any:
        """Receives commands from the controller.

        Parameters
        ----------
        command : str
            Type of command to run.
        *args : List[Union[str, int]]
            List of arguments to pass to the command.
        **kwargs : Dict[str, Any]
            Dictionary of keyword arguments to pass to the command.

        Returns
        -------
        Any
            Slab commands return detached status dictionaries; legacy commands
            return None.
        """
        logging.info(f"Received command: {command}, {args}, {kwargs}")
        if getattr(self, "_pixel_size_calibrating", False) and command not in (
            "stop",
            "pixel_size_calibration_cancel",
            "terminate",
        ):
            raise RuntimeError(
                "Finish optical calibration before changing acquisition settings."
            )
        if command == "pixel_size_calibration_cancel":
            self.stop_acquisition = True
            self.stop_stage()
            return self.run_command("stop")
        if command in (
            "slab_preview",
            "slab_acquire",
            "slab_cancel",
            "slab_recover",
            "slab_status",
            "slab_calibration",
            "slab_reference",
        ):
            settings = args[0] if args else None
            try:
                return self._run_slab_command(command, settings)
            except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
                service = getattr(self, "_slab_service", None)
                if service is None:
                    raise
                return service.failure(command, exc, settings)
        slab = getattr(self, "_slab_service", None)
        if slab is not None and slab.busy:
            if command == "stop":
                return slab.cancel()
            if command != "terminate":
                raise RuntimeError(
                    "Stop the slab and complete cleanup before other work"
                )
        if command == "terminate":
            self.terminate()
            return
        if command == "pixel_size_calibration_validate":
            from navigate.model.features.pixel_size_calibration import (
                validate_pixel_size_calibration,
            )

            validate_pixel_size_calibration(self, args[0])
            return True
        if not self.data_buffer:
            logging.debug("Shared Memory Not Set Up.")
            return

        if command == "pixel_size_calibration":
            from navigate.model.features.pixel_size_calibration import (
                start_pixel_size_calibration,
            )

            start_pixel_size_calibration(self, args[0])

        elif command == "acquire":
            """Begin an acquisition."""
            if (
                self.configuration is not None
                and self.configuration["experiment"]["MicroscopeState"]["image_mode"]
                == "continuous-slab"
            ):
                raise RuntimeError(
                    "Continuous Slab requires its frozen preview workflow"
                )
            self.is_acquiring = True
            self.imaging_mode = self.configuration["experiment"]["MicroscopeState"][
                "image_mode"
            ]
            self.active_microscope.set_stage_position_cache_policy(self.imaging_mode)
            self.is_save = self.configuration["experiment"]["MicroscopeState"][
                "is_save"
            ]
            if len(self.configuration["multi_positions"]) < 2:
                self.configuration["experiment"]["MicroscopeState"][
                    "is_multiposition"
                ] = False

            # Calculate waveforms, turn on lasers, etc.
            r = self.prepare_acquisition()
            if not r:
                self.show_img_pipe.send("stop")
                self.event_queue.put(
                    (
                        "warning",
                        "Acquisition aborted because of camera ROI setting failed.\n"
                        "Please do not use center ROI for the Ximea Camera.",
                    )
                )
                return

            # load features
            if self.imaging_mode == "customized":
                if self.addon_feature is None:
                    self.addon_feature = self.acquisition_modes_feature_setting[
                        "single"
                    ]
                self.signal_container, self.data_container = load_features(
                    self, self.addon_feature
                )
                self.data_buffer_saving_flags = [False] * self.number_of_frames
            else:

                # Retrieve the features, then initialize signal and data containers.
                self.signal_container, self.data_container = load_features(
                    self, self.acquisition_modes_feature_setting[self.imaging_mode]
                )
                self.data_buffer_saving_flags = None

            if self.imaging_mode == "live":
                self.signal_thread = ThreadWithWarning(
                    target=self.run_live_acquisition,
                    warning_queue=self.event_queue,
                    logger=self.logger,
                )
            else:
                if self.imaging_mode == "z-stack":
                    speed_mode = self.configuration["experiment"][
                        "MicroscopeState"
                    ].get("speed", "Auto")
                    self.is_data_thread_on = speed_mode == "Auto"
                self.signal_thread = ThreadWithWarning(
                    target=self.run_acquisition,
                    warning_queue=self.event_queue,
                    logger=self.logger,
                )

            self.signal_thread.name = f"{self.imaging_mode} signal"

            # Z-stack will be in here.
            if self.is_save and self.imaging_mode != "live":
                saving_config = {}
                plugin_obj = self.plugin_acquisition_modes.get(self.imaging_mode, None)
                if plugin_obj and hasattr(plugin_obj, "update_saving_config"):
                    saving_config = getattr(plugin_obj, "update_saving_config")(self)

                self.image_writer = ImageWriter(
                    model=self,
                    saving_flags=self.data_buffer_saving_flags,
                    saving_config=saving_config,
                )

                self.data_thread = threading.Thread(
                    target=self.run_data_process,
                    kwargs={"data_func": self.image_writer.save_image},
                )
            else:
                self.is_save = False
                self.data_thread = threading.Thread(target=self.run_data_process)
            self.data_thread.name = f"{self.imaging_mode} Data"
            self.signal_thread.start()
            if self.is_data_thread_on:
                self.data_thread.start()

            # TODO: virtual microscopes only work with data thread on currently.
            for m in self.virtual_microscopes:
                image_writer = (
                    ImageWriter(
                        model=self,
                        data_buffer=self.virtual_microscopes[m].data_buffer,
                        microscope_name=m,
                        sub_dir=m,
                        saving_flags=self.data_buffer_saving_flags,
                        saving_config=saving_config,
                    )
                    if self.is_save
                    else None
                )
                if image_writer:
                    self.virtual_microscopes[m].image_writer = image_writer

                threading.Thread(
                    target=self.simplified_data_process,
                    args=(
                        self.virtual_microscopes[m],
                        getattr(self, f"{m}_show_img_pipe"),
                        image_writer.save_image if image_writer else None,
                    ),
                ).start()

        elif command == "update_setting":
            """
            Called by the controller
            Passes the string 'resolution' and a dictionary
            consisting of the resolution_mode, the zoom, and the laser_info.
            e.g., self.resolution_info['waveform_constants'][self.resolution][self.mag]
            """
            if args[0] == "resolution":
                self._start_resolution_setting_update()
                return
            self._update_setting(args[0])

        elif command == "autofocus":
            """Autofocus Routine

            Parameters
            ----------
            Args[0]: device name
            Args[1]: device reference
            """
            if self.is_acquiring and self.imaging_mode == "live":
                with self.injected_flag as injected_flag:
                    if hasattr(self, "signal_container"):
                        self.signal_container.cleanup()
                    if hasattr(self, "data_container"):
                        self.data_container.cleanup()
                    self.signal_container, self.data_container = load_features(
                        self,
                        [{"name": Autofocus, "args": args}],
                    )
                    injected_flag.value = True

            elif not self.is_acquiring:
                self.is_acquiring = True
                self.imaging_mode = "autofocus"
                autofocus = Autofocus(self, *args)
                autofocus.run()

        elif command == "flatten_mirror":
            self.update_mirror(coef=[], flatten=True)
        elif command == "zero_mirror":
            self.active_microscope.mirror.zero_flatness()
        elif command == "set_mirror":
            coefficients = list(
                self.configuration["experiment"]["MirrorParameters"]["modes"].values()
            )
            self.update_mirror(coef=coefficients)
        elif command == "save_wcs_file":
            self.active_microscope.mirror.save_wcs_file(path=args[0])
        elif command == "set_mirror_from_wcs":
            coefficients = self.active_microscope.mirror.set_from_wcs_file(path=args[0])
            self.update_mirror(coef=coefficients)
        elif command == "tony_wilson":
            # tony_wilson = TonyWilson(self)
            # tony_wilson.run(*args)
            self.configuration["experiment"]["MicroscopeState"][
                "image_mode"
            ] = "customized"
            self.addon_feature = [{"name": PrepareNextChannel}, {"name": TonyWilson}]
            self.run_command("acquire")

        elif command == "load_feature":
            """
            args[0]: int, args[0]-1 is the id of features
                   : 0 no features
                   : str, name of feature, case sensitive
            """
            if hasattr(self, "signal_container"):
                delattr(self, "signal_container")
                delattr(self, "data_container")

            if type(args[0]) is int:
                self.addon_feature = None
                if args[0] != 0:
                    if len(args) == 2:
                        self.feature_list[args[0] - 1] = convert_str_to_feature_list(
                            args[1]
                        )

                    self.addon_feature = self.feature_list[args[0] - 1]
                    load_dynamic_parameter_functions(
                        self.addon_feature,
                        f"{get_navigate_path()}/feature_lists/feature_parameter_setting",
                    )
                    if self.addon_feature:
                        self.signal_container, self.data_container = load_features(
                            self, self.addon_feature
                        )
            elif type(args[0]) is str:
                try:
                    if len(args) > 1:
                        self.addon_feature = [
                            {"name": globals()[args[0]], "args": (args[1],)}
                        ]
                        self.signal_container, self.data_container = load_features(
                            self, self.addon_feature
                        )
                    else:
                        self.addon_feature = [{"name": globals()[args[0]]}]
                        self.signal_container, self.data_container = load_features(
                            self, self.addon_feature
                        )
                except KeyError:
                    self.logger.debug(f"Attempted to load an unknown feature: {args}.")
        elif command == "stage_limits":
            for microscope_name in self.microscopes:
                self.microscopes[microscope_name].update_stage_limits(args[0])
        elif command == "stop":
            """
            Called when user halts the acquisition
            """
            self._prepared_camera_token = None
            self.stop_acquisition = True

            if hasattr(self, "signal_container"):
                self.signal_container.end_flag = True
            if self.signal_thread:
                self.signal_thread.join()
            if self.is_data_thread_on and self.data_thread:
                self.resume_data_thread()
                self.data_thread.join()

            self.end_acquisition()
            self.stop_stage()

        elif command == "resolution_recovery":
            task_id, choice = args
            if choice == "keep":
                self._keep_resolution_position(task_id)
            elif choice == "return":
                self._start_resolution_return(task_id)
            else:
                self.event_queue.put(
                    ("warning", f"Unknown resolution recovery choice: {choice}")
                )

        elif command == "terminate":
            self.terminate()

        # elif command == "change_camera":
        #     new_camera = list(self.active_microscope.cameras.values())[args[0]]
        #     print(f"Using new camera >> {
        #     new_camera.camera_controller._serial_number}")
        #     self.active_microscope.camera = new_camera

        elif command == "exit":
            for camera in self.active_microscope.cameras.values():
                camera.camera_controller.dev_close()
        elif command in [
            "set_camera_cooling_state",
            "get_camera_temperature",
            "stop_refresh_camera_temperature",
        ]:
            self.microscopes[args[0]].run_command(command, *args[1:], **kwargs)
        else:
            self.active_microscope.run_command(command, *args)

    # main function to update mirror/set experiment mode values
    def update_mirror(self, coef: list = [], flatten: bool = False) -> None:
        """Update the mirror.

        Parameters
        ----------
        coef : list
            The list of coefficients. Default is [].
        flatten : bool
            Flatten the mirror? Default is False.
        """
        Model._require_slab_idle(self)
        if coef:
            self.active_microscope.mirror.display_modes(coef)
        elif flatten:
            self.active_microscope.mirror.flat()

        mirror_img = self.active_microscope.mirror.mirror_controller.get_wavefront_pix()

        self.event_queue.put(
            ("mirror_update", {"mirror_img": mirror_img, "coefs": coef})
        )

        # print(self.configuration['experiment']['MirrorParameters']['modes'])

    @suspend_stage_polling
    def move_stage(
        self,
        pos_dict: Dict[str, Any],
        wait_until_done: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Moves the stages.

        Updates the stage dictionary, moves to the desired position, and reports
        the position.

        Parameters
        ----------
        pos_dict : Dict[str, Any]
            Dictionary of stage positions.
        wait_until_done : bool
            Checks "on target state" after command and waits until done.
        cancel_event : Optional[threading.Event], optional
            Cooperative cancellation signal forwarded to the active microscope. The
            caller remains responsible for issuing a hardware stage stop.

        Returns
        -------
        success : bool
            Was the move successful?
        """
        Model._require_slab_idle(self)
        try:
            r = self.active_microscope.move_stage(
                pos_dict, wait_until_done, cancel_event=cancel_event
            )
            self.logger.info(
                f"Stage moved to:, {pos_dict}, " f"Wait until done: {wait_until_done}"
            )
        except Exception as e:
            self.logger.debug(f"Stage move failed: {e}")
            return False
        return r

    def get_stage_position(self, *, require_fresh: bool = False) -> Dict[str, Any]:
        """Get the position of the stage.

        Parameters
        ----------
        require_fresh : bool, optional
            Require complete device replies instead of using the acquisition cache.

        Returns
        -------
        ret_pos_dict : dict
            Dictionary of stage positions.
        """
        Model._require_slab_idle(self)
        if require_fresh:
            if self.active_microscope is None:
                raise RuntimeError("A microscope must be loaded before reading stages")
            return self.active_microscope.get_stage_position(require_fresh=True)
        return self.active_microscope.get_stage_position()

    @suspend_stage_polling
    def query_select_microscope(self, *args: List[Any]) -> Dict[str, Any]:
        """Query the selected stage."""
        Model._require_slab_idle(self)
        microscope_name = args[0]
        self.microscopes[microscope_name].stop_stage()
        ret_pos_dict = self.microscopes[microscope_name].get_stage_position()
        return ret_pos_dict

    @suspend_stage_polling
    def update_stage_limits(self, microscope_name: str) -> None:
        """Update stage limits

        Parameters
        ----------
        microscope_name : str
            Microscope name
        """
        Model._require_slab_idle(self)
        microscope = self.microscopes[microscope_name]
        microscope.update_stage_limits(
            self.configuration["experiment"]["StageParameters"]["limits"]
        )

    @suspend_stage_polling
    def stop_stage(self, *, cancel_resolution_change: bool = True) -> None:
        """Stop stage motion and publish the actual stopped position.

        Parameters
        ----------
        cancel_resolution_change : bool, optional
            Cancel an active resolution-change task before stopping hardware. Internal
            position refreshes at the successful end of a change pass ``False``.

        Notes
        -----
        When a resolution change is active, cancellation is recorded before any
        hardware stop call. Former, target, and active microscope configurations share
        one device-ID set so each physical stage receives one best-effort stop attempt.
        """
        slab = getattr(self, "_slab_service", None)
        if slab is not None and slab.busy:
            slab.cancel()
            return
        task = getattr(self, "_resolution_change_task", None)
        if cancel_resolution_change and task is not None:
            lock = getattr(self, "_resolution_change_lock", None)
            if lock is None:
                task.stop_complete_event.clear()
                task.cancel_event.set()
                task.state = "cancel_requested"
            else:
                with lock:
                    task.stop_complete_event.clear()
                    task.cancel_event.set()
                    task.state = "cancel_requested"

        microscope_names = [self.active_microscope_name]
        if cancel_resolution_change and task is not None:
            microscope_names = [
                task.former_microscope_name,
                task.target_microscope_name,
                self.active_microscope_name,
            ]

        stopped_stage_ids = set()
        stop_errors = []
        for microscope_name in dict.fromkeys(microscope_names):
            try:
                stop_errors.extend(
                    self.microscopes[microscope_name].stop_stage(stopped_stage_ids)
                )
            except Exception as e:
                self.logger.exception(
                    "Failed while stopping stages for %s", microscope_name
                )
                stop_errors.append(f"{type(e).__name__}: {e}")

        if cancel_resolution_change and task is not None:
            task.stop_errors.extend(stop_errors)

        try:
            try:
                ret_pos_dict = self.get_stage_position()
            except Exception as e:
                self.logger.exception("Failed to read stage position after stopping")
                error = f"{type(e).__name__}: {e}"
                if cancel_resolution_change and task is not None:
                    task.stop_errors.append(error)
                self.event_queue.put(
                    (
                        "warning",
                        f"Stages were stopped, but position readback failed: {e}",
                    )
                )
                return
            update_stage_dict(self, ret_pos_dict)
            self.event_queue.put(("update_stage", ret_pos_dict))
            if cancel_resolution_change and task is not None:
                task.stopped_position = ret_pos_dict
        finally:
            if cancel_resolution_change and task is not None:
                task.stop_complete_event.set()

    @suspend_stage_polling
    def end_acquisition(self) -> None:
        """End the acquisition.

        Sets the current channel to 0, clears the signal and data containers,
        disconnects buffer in live mode and closes the shutters."""
        Model._require_slab_idle(self)
        if getattr(self, "_pixel_size_calibrating", False):
            self.stop_acquisition = True
            signal_thread = getattr(self, "signal_thread", None)
            if (
                signal_thread is not None
                and signal_thread is not threading.current_thread()
                and signal_thread.is_alive()
            ):
                # A camera failure can arrive while a stage/DAQ call is still
                # running. Keep ownership until that worker has stopped.
                signal_thread.join()
        self.is_acquiring = False
        self._relative_stack_plan = None
        self._stack_progress_token = None

        def close_writer(writer: ImageWriter) -> None:
            try:
                writer.close()
            except Exception as error:
                self.stop_acquisition = True
                self.logger.exception("Unable to close acquisition output")
                self.event_queue.put(
                    ("warning", f"Unable to close acquisition output: {error}")
                )

        try:
            try:
                self.active_microscope.end_acquisition()
                for microscope_name in self.virtual_microscopes:
                    self.virtual_microscopes[microscope_name].end_acquisition()
                    if hasattr(
                        self.virtual_microscopes[microscope_name], "image_writer"
                    ):
                        close_writer(
                            self.virtual_microscopes[microscope_name].image_writer
                        )

                plugin_obj = self.plugin_acquisition_modes.get(self.imaging_mode, None)
                if plugin_obj and hasattr(plugin_obj, "end_acquisition_model"):
                    getattr(plugin_obj, "end_acquisition_model")(self)
            except Exception as error:
                if getattr(self, "_pixel_size_calibrating", False):
                    self._pixel_size_calibration_error = (
                        f"Unable to finish calibration cleanup: {error}"
                    )
                raise
            finally:
                # Feature cleanup reports the calibration outcome and releases
                # its signal/data handshake even if hardware teardown fails.
                if hasattr(self, "signal_container"):
                    self.signal_container.cleanup()
                    delattr(self, "signal_container")
                if hasattr(self, "data_container"):
                    self.data_container.cleanup()
                    delattr(self, "data_container")
                if self.image_writer is not None:
                    close_writer(self.image_writer)
        except Exception as error:
            if getattr(self, "_pixel_size_calibrating", False):
                self.event_queue.put(
                    ("warning", f"Unable to finish calibration cleanup: {error}")
                )
            raise
        finally:
            self._pixel_size_calibrating = False
            self._pixel_size_calibration_frame_ready = None

            #: obj: Add on feature.
            self.addon_feature = None

    def run_data_process(
        self, num_of_frames: Optional[int] = 0, data_func: Optional[callable] = None
    ) -> None:
        """Run the data process.

        This function is the structure of the data thread.

        So long as the acquisition is not stopped, it will keep acquiring frames. If
        it expects a frame, but does not receive one, it will wait for a certain number
        of iterations before aborting the acquisition. If it receives a frame,
        it will count it, send it to the controller for display, and run the data_func
        function on the acquired data. If the data_func is not provided, it will
        simply display the image. If the number of frames to acquire is specified, it
        will stop acquiring frames when the specified number is reached.

        Parameters
        ----------
        num_of_frames : Optional[int]
            Number of frames to acquire. Default is 0.
        data_func : Optional[callable]
            Function to run on the acquired data. Default is None.
        Returns
        -------
        None
            Terminates when acquisition ends or errors occur.
        """
        # number of waits before aborting acquisition
        wait_num = self.camera_wait_iterations
        acquired_frame_num = 0

        # whether acquire a specific number of frames.
        count_frame = num_of_frames > 0

        # Frame rate tracking for GUI update (~10 Hz max)
        frame_rate_update_interval_ns = 100_000_000  # 100ms = 10 Hz
        last_frame_rate_update_ns = time.perf_counter_ns()
        accumulated_durations_ns = []

        # main data acquisition loop
        while not self.stop_acquisition or self._should_drain_signal_completed_frames():
            if self.ask_to_pause_data_thread:
                self.pause_data_ready_lock.release()
                self.pause_data_event.clear()
                self.pause_data_event.wait()
                wait_num = self.camera_wait_iterations
            frame_ready = getattr(self, "_pixel_size_calibration_frame_ready", None)
            if frame_ready is not None and not frame_ready.wait(0.05):
                # Calibration deliberately waits for stage motion and settling
                # between frames. Count camera retries only after that wait.
                wait_num = self.camera_wait_iterations
                continue
            start_time = time.perf_counter_ns()
            frame_ids = self.active_microscope.camera.get_new_frame()

            # if there is at least one frame available, proceed. Else, wait and retry
            if not frame_ids:
                self.logger.debug(
                    "Frame acquisition delayed. Attempt "
                    f"{self.camera_wait_iterations - wait_num + 1}/"
                    f"{self.camera_wait_iterations}. Remaining: {wait_num}. "
                    f"Expected cause: External trigger not received."
                )
                wait_num -= 1

                # poll_frame() can return immediately instead of blocking for
                # timeout_ms if the camera backend reports "no acquisition active"
                # rather than "still waiting for data" (e.g. PVCAM before an
                # external trigger has arrived). Without a sleep here, the retry
                # budget below can be exhausted in well under a millisecond,
                # leaving no real time for the trigger to actually arrive.
                time.sleep(0.1)

                # If no frames received within the wait limit, abort acquisition
                if wait_num <= 0:
                    error_statement = (
                        "CAMERA TIMEOUT ERROR: Acquisition aborted.\n\n"
                        "The camera failed to deliver a frame within the expected "
                        "time window. "
                        "This typically indicates:\n"
                        "  • Missing or misconfigured external trigger signal\n"
                        "  • Data acquisition card (DAQ) not properly configured\n"
                        "  • Camera trigger settings mismatch\n\n"
                        "Please verify:\n"
                        "  1. External trigger cable is connected\n"
                        "  2. DAQ trigger output is configured and active\n"
                        "  3. Camera trigger mode matches DAQ output settings"
                    )
                    self.event_queue.put(("warning", error_statement))
                    self.logger.debug(error_statement)
                    break
                continue

            # If more than one frame is received, adjust duration accordingly
            duration = (time.perf_counter_ns() - start_time) / len(frame_ids)
            self.logger.performance(
                json.dumps(
                    {
                        "kind": "Acquire Image",
                        "duration_ns": duration,
                        "timestamp": time.time(),
                    }
                )
            )

            # Accumulate duration for frame rate calculation
            accumulated_durations_ns.append(duration)

            # Send frame rate to GUI at ~10 Hz max
            current_time_ns = time.perf_counter_ns()
            if (
                current_time_ns - last_frame_rate_update_ns
                >= frame_rate_update_interval_ns
            ):
                if accumulated_durations_ns:
                    avg_duration_ns = sum(accumulated_durations_ns) / len(
                        accumulated_durations_ns
                    )
                    if avg_duration_ns > 0:
                        frame_rate = 1e9 / avg_duration_ns
                        self.event_queue.put(("frame_rate", frame_rate))
                    accumulated_durations_ns.clear()
                last_frame_rate_update_ns = current_time_ns

            acquired_frame_num += len(frame_ids)

            # reset wait_num
            wait_num = self.camera_wait_iterations

            # ImageWriter to save images
            if data_func:
                data_func(frame_ids)

            if hasattr(self, "data_container") and not self.data_container.end_flag:
                if self.data_container.is_closed:
                    self.logger.info("Data container is closed.")
                    self.stop_acquisition = True
                    break

                self.data_container.run(frame_ids)

            # show image
            self.logger.info(f"Sending image to the controller: {frame_ids[-1]}")
            self.show_img_pipe.send(frame_ids[-1])

            if count_frame and acquired_frame_num >= num_of_frames:
                self.logger.info("Loop stop condition met.")
                self.stop_acquisition = True

        self.logger.info("Data thread stopped.")
        self.logger.info(f"Received frames in total: {acquired_frame_num}")

        # release the lock when the data thread ends
        if self.pause_data_ready_lock.locked():
            self.pause_data_ready_lock.release()

        # The GUI can query capabilities as soon as it sees stop. Finish camera
        # cleanup first, but release the GUI even if cleanup itself fails.
        try:
            self.end_acquisition()
        finally:
            self.show_img_pipe.send("stop")

    def _should_drain_signal_completed_frames(self) -> bool:
        """Return True when finite acquisition data should drain after signal stop."""

        if not self.signal_acquisition_complete or self.imaging_mode == "live":
            return False

        data_container = getattr(self, "data_container", None)
        if data_container is None or getattr(data_container, "root", None) is None:
            return False

        return not data_container.end_flag and not data_container.is_closed

    def pause_data_thread(self) -> None:
        """Pause the data thread.

        Function is called when user pauses the acquisition.

        Returns
        -------
        None
            Execution pauses until resume_data_thread() is called.
        """
        if not self.is_data_thread_on:
            return
        self.pause_data_ready_lock.acquire()
        self.ask_to_pause_data_thread = True
        self.pause_data_ready_lock.acquire()

    def resume_data_thread(self) -> None:
        """Resume the data thread.

        Function is called when the user resumes the acquisition.

        Returns
        -------
        None
            Execution continues after pause.
        """
        if not self.is_data_thread_on:
            return
        self.ask_to_pause_data_thread = False
        self.pause_data_event.set()
        if self.pause_data_ready_lock.locked():
            self.pause_data_ready_lock.release()

    def simplified_data_process(
        self,
        microscope: Microscope,
        show_img_pipe: multiprocessing.Pipe,
        data_func: callable = None,
    ) -> None:
        """Run the data process.

        Parameters
        ----------
        microscope : Microscope
            Instance of the Microscope object.
        show_img_pipe : multiprocessing.Pipe
            The pipe for delivering images to the Controller.
        data_func : callable
            Function to run on the acquired data.

        Returns
        -------
        None
            Terminates when acquisition stops.
        """

        acquired_frame_num = 0

        while not self.stop_acquisition:
            frame_ids = (
                microscope.camera.get_new_frame()
            )  # This is the 500 ms wait for Hamamatsu
            self.logger.info(
                f"Running data process, getting frames {frame_ids} from "
                f"{microscope.microscope_name}"
            )
            # if there is at least one frame available
            if not frame_ids:
                continue

            # Leave it here for now to work with the current ImageWriter workflow
            # Will move it feature container later
            if data_func:
                data_func(frame_ids)

            # show image
            self.logger.info(
                f"Navigate Model - Sent through pipe{frame_ids[0]} -- "
                f"{microscope.microscope_name}"
            )
            show_img_pipe.send(frame_ids[-1])
            acquired_frame_num += len(frame_ids)

        show_img_pipe.send("stop")
        self.logger.info("Data thread stopped.")
        self.logger.info(f"Received frames in total: {acquired_frame_num}")

    @suspend_stage_polling
    def prepare_acquisition(self, turn_off_flags: bool = True) -> bool:
        """Prepare the acquisition.

        This function is called when the user starts the acquisition, sets flags,
        calculates all the waveforms, sets the Camera Sensor Mode, initializes the
        data buffer and starts the cameras, and opens Shutters.

        Parameters
        ----------
        turn_off_flags : bool
            Turn off the flags.

        Returns
        -------
        bool
            Was the preparation successful?
        """
        Model._require_slab_idle(self)
        relative_prepared = False
        if turn_off_flags:
            self._relative_stack_plan = None
            state = (
                self.configuration["experiment"]["MicroscopeState"]
                if self.configuration is not None
                else {}
            )
            if (
                self.imaging_mode == "customized"
                and state.get("stack_position_mode", "absolute") == "relative"
            ):
                self.is_acquiring = False
                raise ValueError("Customized acquisitions require Absolute stack mode")
            if (
                self.imaging_mode == "z-stack"
                and state.get("stack_position_mode", "absolute") == "relative"
            ):
                try:
                    self._relative_stack_plan = freeze_relative_stack(self)
                    relative_prepared = True
                except Exception:
                    self.is_acquiring = False
                    raise
        # turn off flags
        if turn_off_flags:
            self.stop_acquisition = False
            self.stop_send_signal = False
            self.signal_acquisition_complete = False
            self.injected_flag.value = False
            self.is_live = False
            self.available_image_count = 0
            self.is_data_thread_on = True
            scopes = [
                self.active_microscope,
                *self.microscopes.values(),
                *self.virtual_microscopes.values(),
            ]
            for scope in {id(scope): scope for scope in scopes}.values():
                begin = getattr(scope, "begin_laser_acquisition", None)
                if callable(begin):
                    begin()

        plugin_obj = self.plugin_acquisition_modes.get(self.imaging_mode, None)
        if plugin_obj and hasattr(plugin_obj, "prepare_acquisition_model"):
            getattr(plugin_obj, "prepare_acquisition_model")(self)

        for m in self.virtual_microscopes:
            self.virtual_microscopes[m].prepare_acquisition()

        # Confirm stage position and software are in agreement.
        if not relative_prepared:
            self.stop_stage()

        # prepare active microscope
        waveform_dict = self.active_microscope.prepare_acquisition()
        if waveform_dict is None:
            return False

        self.event_queue.put(("waveform", waveform_dict))

        self.frame_id = 0
        return True

    def snap_image(self) -> None:
        """Acquire an image after updating the waveforms.

        Can be used in acquisitions where changing waveforms are required,
        but there is additional overhead due to the need to write the
        waveforms into the buffers of the DAQ cards.

        Returns
        -------
        None
            Completes after the image is captured and buffered.
        """
        if hasattr(self, "signal_container"):
            self.signal_container.run()
            if self.signal_container.is_closed:
                self.stop_acquisition = True
                return

        # Stash current position, channel, timepoint. Do this here, because signal
        # container functions can inject changes to the stage. NOTE: This line is
        # wildly expensive when get_stage_position() does not cache results.
        start_time = time.perf_counter_ns()
        stage_pos = self.get_stage_position()
        self.data_buffer_positions[self.frame_id][0] = stage_pos.get("x_pos", 0)
        self.data_buffer_positions[self.frame_id][1] = stage_pos.get("y_pos", 0)
        self.data_buffer_positions[self.frame_id][2] = stage_pos.get("z_pos", 0)
        self.data_buffer_positions[self.frame_id][3] = stage_pos.get("theta_pos", 0)
        self.data_buffer_positions[self.frame_id][4] = stage_pos.get("f_pos", 0)
        self.logger.performance(
            json.dumps(
                {
                    "kind": "Stage Position",
                    "duration_ns": time.perf_counter_ns() - start_time,
                    "timestamp": time.time(),
                }
            )
        )

        # Run the acquisition
        start_time = time.perf_counter_ns()
        try:
            frame_ready = getattr(self, "_pixel_size_calibration_frame_ready", None)
            if frame_ready is not None:
                if self.stop_acquisition:
                    return
                frame_ready.set()
            self.active_microscope.turn_on_laser()
            self.active_microscope.daq.run_acquisition(
                wait_until_done=self.is_data_thread_on
            )
            if not self.is_data_thread_on:
                if self.available_image_count > 0:
                    self.grab_image(getattr(self.image_writer, "save_image", None))
                self.active_microscope.daq.wait_acquisition_done()
        except:  # noqa
            self.active_microscope.turn_off_lasers()
            self.stop_acquisition = True
            self.event_queue.put(
                (
                    "warning",
                    "An error happened. Please read the log files for details!",
                )
            )
            return
        finally:
            # Ensure the laser is turned off
            self.active_microscope.turn_off_lasers()

        self.logger.performance(
            json.dumps(
                {
                    "kind": "DAQ Triggers",
                    "duration_ns": time.perf_counter_ns() - start_time,
                    "timestamp": time.time(),
                }
            )
        )

        self.available_image_count += 1

        if hasattr(self, "signal_container"):
            self.signal_container.run(wait_response=True)

        self.frame_id = (self.frame_id + 1) % self.number_of_frames

    def grab_image(self, data_func: Optional[callable] = None) -> None:
        """Grab one image from the camera.

        Parameters
        ----------
        data_func : Optional[callable]
            Function to run on the acquired data. Default is None.
        """
        wait_num = self.camera_wait_iterations

        while not self.stop_acquisition:
            frame_ids = self.active_microscope.camera.get_new_frame()
            self.logger.info(f"Running data process, getting frames {frame_ids}")
            # if there is at least one frame available
            if not frame_ids:
                self.logger.debug(
                    f"Frame not received. Waiting {wait_num}"
                    f"/{self.camera_wait_iterations} iterations"
                )
                wait_num -= 1
                if wait_num <= 0:
                    error_statement = (
                        "Acquisition aborted due to camera time out "
                        "error. Please verify that the external "
                        "trigger is connected and configured properly."
                    )

                    self.logger.debug(error_statement)
                    print(error_statement)
                    break
                continue

            wait_num = self.camera_wait_iterations

            # ImageWriter to save images
            if data_func:
                data_func(frame_ids)

            if hasattr(self, "data_container") and not self.data_container.end_flag:
                if self.data_container.is_closed:
                    self.logger.info("Data container is closed.")
                    self.stop_acquisition = True
                    break

                self.data_container.run(frame_ids)

            # show image
            self.logger.info(f"Image delivered to controller: {frame_ids[0]}")
            self.show_img_pipe.send(frame_ids[-1])

            self.available_image_count -= len(frame_ids)

            break

    def run_live_acquisition(self) -> None:
        """Stream live image to the GUI.

        Recalculates the waveforms for each image, thereby allowing people to adjust
        acquisition parameters in real-time.

        Returns
        -------
        None
            Terminates when live acquisition is stopped.
        """
        self.stop_acquisition = False
        while not self.stop_acquisition and not self.stop_send_signal:
            self.run_acquisition()
            if self.injected_flag.value:
                self.reset_feature_list()
            elif hasattr(self, "signal_container"):
                self.signal_container.reset()

        # Update the stage position.
        # Allows the user to externally move the stage in the continuous mode.
        self.get_stage_position()

    def run_acquisition(self) -> None:
        """Run acquisition along with a feature list one time.

        Returns
        -------
        None
            Completes after acquisition pass ends.
        """
        if not hasattr(self, "signal_container"):
            self.snap_image()
            return

        while (
            not self.signal_container.end_flag
            and not self.stop_send_signal
            and not self.stop_acquisition
        ):
            self.snap_image()
            if not hasattr(self, "signal_container"):
                return
            if self.signal_container.is_closed:
                self.logger.info("Signal container is closed.")
                self.stop_acquisition = True
                return
        if not self.is_data_thread_on:
            if self.available_image_count > 0:
                self.grab_image(getattr(self.image_writer, "save_image", None))
        if self.imaging_mode != "live":
            if not self.stop_acquisition and not self.stop_send_signal:
                self.signal_acquisition_complete = True
            self.stop_acquisition = True

        if not self.is_data_thread_on:
            try:
                self.end_acquisition()
            finally:
                self.show_img_pipe.send("stop")

    def reset_feature_list(self) -> None:
        """Reset live mode feature list."""
        with self.injected_flag as injected_flag:
            # wait for the data thread to end
            waiting_num = 30
            while (
                hasattr(self, "data_container")
                and not self.data_container.end_flag
                and waiting_num > 0
            ):
                if self.stop_acquisition:
                    return
                time.sleep(0.01)
                waiting_num -= 1
            if hasattr(self, "signal_container"):
                self.signal_container.cleanup()
            if hasattr(self, "data_container"):
                self.data_container.cleanup()
            self.signal_container, self.data_container = load_features(
                self,
                [
                    (
                        {"name": PrepareNextChannel},
                        {
                            "name": LoopByCount,
                            "args": ("channels",),
                        },
                    )
                ],
            )
            injected_flag.value = False
            self.event_queue.put(("autofocus_sequence_complete", None))

    def _begin_resolution_change(
        self, resolution_value: str
    ) -> Optional[_ResolutionChangeTask]:
        """Create the single active model-owned resolution task."""
        with self._resolution_change_lock:
            if self._resolution_change_task is not None:
                self.event_queue.put(
                    ("warning", "A resolution change is already in progress.")
                )
                return None
            self._resolution_change_counter += 1
            self._resolution_recovery = None
            task = _ResolutionChangeTask(
                task_id=self._resolution_change_counter,
                resolution_value=resolution_value,
                former_microscope_name=self.active_microscope_name,
                target_microscope_name=resolution_value,
            )
            self._resolution_change_task = task
            return task

    def _finish_resolution_change(
        self, task: _ResolutionChangeTask, succeeded: bool
    ) -> None:
        """Record terminal task state and release the active-task slot."""
        cancelled = task.cancel_event.is_set()
        task.state = "cancelled" if cancelled else "completed"
        if cancelled:
            # Recovery is safe only after every stop attempt and readback finishes.
            task.stop_complete_event.wait()
            return_allowed = self._is_resolution_return_position_valid(task)
            if task.previous_position is not None:
                self._resolution_recovery = _ResolutionRecovery(
                    task_id=task.task_id,
                    microscope_name=self.active_microscope_name,
                    previous_position=dict(task.previous_position),
                    return_allowed=return_allowed,
                )
            self.event_queue.put(
                (
                    "resolution_change_cancelled",
                    {
                        "task_id": task.task_id,
                        "microscope_name": self.active_microscope_name,
                        "zoom": self.configuration["experiment"]["MicroscopeState"][
                            "zoom"
                        ],
                        "previous_position": task.previous_position,
                        "stopped_position": task.stopped_position,
                        "return_allowed": return_allowed,
                        "errors": list(task.stop_errors),
                    },
                )
            )
        elif not succeeded:
            self.event_queue.put(("warning", "Resolution change did not complete."))
        with self._resolution_change_lock:
            if self._resolution_change_task is task:
                self._resolution_change_task = None

    def _is_resolution_return_position_valid(self, task: _ResolutionChangeTask) -> bool:
        """Return whether every saved axis passes active stage limits."""
        if (
            task.previous_position is None
            or task.stopped_position is None
            or task.stop_errors
        ):
            return False

        validated_axes = set()
        requested_axes = {
            key[: key.index("_")] for key in task.previous_position.keys()
        }
        for stage, axes in self.active_microscope.stages_list:
            position = {
                key: value
                for key, value in task.previous_position.items()
                if key[: key.index("_")] in axes
            }
            if not position or not hasattr(stage, "verify_abs_position"):
                continue
            try:
                verified = stage.verify_abs_position(position, is_strict=True)
            except Exception:
                self.logger.exception(
                    "Failed to validate the saved resolution-change position"
                )
                return False
            if len(verified) != len(position):
                return False
            validated_axes.update(verified.keys())
        return validated_axes == requested_axes

    def _keep_resolution_position(self, task_id: int) -> None:
        """Discard the matching recovery snapshot without moving stages."""
        with self._resolution_change_lock:
            recovery = self._resolution_recovery
            if recovery is not None and recovery.task_id == task_id:
                self._resolution_recovery = None

        # tell the GUI to update to the current stage position
        self.stop_stage(cancel_resolution_change=False)

    def _start_resolution_return(self, task_id: int) -> bool:
        """Start a model-owned return to a validated recovery position."""
        with self._resolution_change_lock:
            recovery = self._resolution_recovery
            if (
                recovery is None
                or recovery.task_id != task_id
                or not recovery.return_allowed
                or recovery.microscope_name != self.active_microscope_name
                or self._resolution_change_task is not None
            ):
                self.event_queue.put(
                    ("warning", "The saved resolution-change position is unavailable.")
                )
                self.event_queue.put(
                    (
                        "resolution_return_complete",
                        {
                            "task_id": task_id,
                            "succeeded": False,
                            "cancelled": False,
                        },
                    )
                )
                return False

            self._resolution_change_counter += 1
            task = _ResolutionChangeTask(
                task_id=self._resolution_change_counter,
                resolution_value=self.active_microscope_name,
                former_microscope_name=self.active_microscope_name,
                target_microscope_name=self.active_microscope_name,
                state="returning",
                previous_position=dict(recovery.previous_position),
            )
            self._resolution_change_task = task
            self._resolution_recovery = None

        worker = ThreadWithWarning(
            target=lambda: self._run_resolution_return(task, recovery),
            warning_queue=self.event_queue,
            logger=self.logger,
        )
        worker.name = "Resolution Position Return"
        task.worker = worker
        worker.start()
        return True

    @suspend_stage_polling
    def _run_resolution_return(
        self,
        task: _ResolutionChangeTask,
        recovery: _ResolutionRecovery,
    ) -> None:
        """Run and finalize one cancellable recovery movement."""
        succeeded = False
        try:
            if not task.cancel_event.is_set():
                succeeded = self.move_stage(
                    dict(recovery.previous_position),
                    wait_until_done=True,
                    cancel_event=task.cancel_event,
                )
            if succeeded and not task.cancel_event.is_set():
                self.stop_stage(cancel_resolution_change=False)
        except Exception as e:
            self.logger.exception(
                "Failed to return stages after resolution cancellation"
            )
            task.stop_errors.append(f"{type(e).__name__}: {e}")
            self.event_queue.put(
                ("warning", f"Could not return stages to the previous position: {e}")
            )
        finally:
            cancelled = task.cancel_event.is_set()
            task.state = "cancelled" if cancelled else "completed"
            with self._resolution_change_lock:
                if self._resolution_change_task is task:
                    self._resolution_change_task = None
            self.event_queue.put(
                (
                    "resolution_return_complete",
                    {
                        "task_id": recovery.task_id,
                        "succeeded": succeeded and not cancelled,
                        "cancelled": cancelled,
                    },
                )
            )

    def _perform_resolution_change(self, task: _ResolutionChangeTask) -> bool:
        """Run the physical resolution change for a tracked task."""
        return self._change_resolution(
            task.resolution_value, cancel_event=task.cancel_event, task=task
        )

    def _start_resolution_setting_update(self) -> bool:
        """Start a manual resolution update without occupying the proxy call."""
        resolution_value = self.configuration["experiment"]["MicroscopeState"][
            "microscope_name"
        ]
        task = self._begin_resolution_change(resolution_value)
        if task is None:
            return False
        worker = ThreadWithWarning(
            target=lambda: self._update_setting("resolution", task),
            warning_queue=self.event_queue,
            logger=self.logger,
        )
        worker.name = "Resolution Change"
        task.worker = worker
        worker.start()
        return True

    @suspend_stage_polling
    def _update_setting(
        self,
        setting: str,
        resolution_task: Optional[_ResolutionChangeTask] = None,
    ) -> None:
        """Apply a waveform or resolution setting update."""
        reboot = False
        succeeded = False
        microscope_name = self.configuration["experiment"]["MicroscopeState"][
            "microscope_name"
        ]
        try:
            if self.is_acquiring:
                self.stop_send_signal = True
                self.signal_thread.join()
                if setting == "channel":
                    self.active_microscope.request_laser_power_feedback()
                if microscope_name != self.active_microscope_name:
                    self.pause_data_thread()
                    self.active_microscope.end_acquisition()
                    reboot = True
                self.active_microscope.current_channel = 0

            if setting == "resolution":
                if resolution_task is None:
                    succeeded = self.change_resolution(microscope_name) is not False
                else:
                    succeeded = self._perform_resolution_change(resolution_task)
                if not succeeded:
                    self.stop_acquisition = True
                    self.stop_send_signal = True
                    if reboot:
                        self.resume_data_thread()
                    return

            if reboot:
                waveform_dict = self.active_microscope.prepare_acquisition()
                self.resume_data_thread()
            else:
                waveform_dict = self.active_microscope.calculate_all_waveform()

            self.event_queue.put(("waveform", waveform_dict))

            if self.is_acquiring:
                self.signal_container, self.data_container = load_features(
                    self, self.acquisition_modes_feature_setting[self.imaging_mode]
                )
                self.stop_send_signal = False
                self.signal_thread = ThreadWithWarning(
                    target=self.run_live_acquisition,
                    warning_queue=self.event_queue,
                    logger=self.logger,
                )
                self.signal_thread.name = "Waveform Popup Signal"
                self.signal_thread.start()
            succeeded = True
        finally:
            if resolution_task is not None:
                self._finish_resolution_change(resolution_task, succeeded)

    @suspend_stage_polling
    def change_resolution(self, resolution_value: str) -> bool:
        """Switch resolution mode of the microscope.

        Parameters
        ----------
        resolution_value : str
            Resolution mode.

        Returns
        -------
        bool
            ``True`` when microscope, zoom, and stage updates complete. ``False``
            when a move fails or an internal resolution task is cancelled.

        Notes
        -----
        Manual GUI changes use a model-owned worker around this operation. Callers
        that require cancellation should use the existing resolution command rather
        than starting a second movement lifecycle.
        """
        Model._require_slab_idle(self)
        return self._change_resolution(resolution_value)

    @suspend_stage_polling
    def _change_resolution(
        self,
        resolution_value: str,
        cancel_event: Optional[threading.Event] = None,
        task: Optional[_ResolutionChangeTask] = None,
    ) -> bool:
        """Apply microscope and stage changes with cooperative cancellation."""
        Model._require_slab_idle(self)
        self.active_microscope.central_focus = None

        former_microscope = (
            task.former_microscope_name
            if task is not None
            else self.active_microscope_name
        )
        if cancel_event is not None and cancel_event.is_set():
            return False

        if resolution_value != self.active_microscope_name:
            self.get_active_microscope()
            if task is not None:
                task.previous_position = {
                    key.replace("_pos", "_abs"): value
                    for key, value in self.get_stage_position().items()
                }
            if cancel_event is not None and cancel_event.is_set():
                return False
            if not self.active_microscope.move_stage_offset(
                former_microscope, cancel_event=cancel_event
            ):
                return False

        # update zoom if possible
        try:
            if cancel_event is not None and cancel_event.is_set():
                return False
            curr_zoom = self.active_microscope.zoom.zoomvalue
            zoom_value = self.configuration["experiment"]["MicroscopeState"]["zoom"]
            self.active_microscope.zoom.set_zoom(zoom_value)
            if cancel_event is not None and cancel_event.is_set():
                return False
            self.logger.info(
                f"Change zoom of {self.active_microscope_name} to {zoom_value}"
            )

            offsets = self.active_microscope.zoom.stage_offsets
            solvent = self.configuration["experiment"]["Saving"]["solvent"]
            if (
                offsets is not None
                and curr_zoom is not None
                and self.active_microscope_name == former_microscope
                and solvent in offsets.keys()
            ):
                if task is not None and task.previous_position is None:
                    task.previous_position = {
                        key.replace("_pos", "_abs"): value
                        for key, value in self.get_stage_position().items()
                    }
                # stop stages
                self.active_microscope.stop_stage()
                curr_pos = self.get_stage_position()
                shift_pos = {}
                for axis, mags in offsets[solvent].items():
                    shift_pos[f"{axis}_abs"] = curr_pos[f"{axis}_pos"] + float(
                        mags[curr_zoom][zoom_value]
                    )
                if not self.move_stage(
                    shift_pos,
                    wait_until_done=True,
                    cancel_event=cancel_event,
                ):
                    return False
            if cancel_event is not None and cancel_event.is_set():
                return False
            # stop stages and update GUI
            self.stop_stage(cancel_resolution_change=False)
            return True

        except ValueError as e:
            self.logger.debug(
                f"Error changing microscope resolution:"
                f".{self.active_microscope_name} - {e}"
            )
            return False
        finally:
            self.active_microscope.ask_stage_for_position = True

    def get_camera_line_interval_and_exposure_time(
        self, exposure_time: float, number_of_pixel: int
    ) -> Tuple[float, float, float]:
        """Get camera line interval time, light sheet exposure, and full chip exposure
        times.

        Parameters
        ----------
        exposure_time : float
            camera global exposure time
        number_of_pixel: int
            number of pixel in light sheet mode

        Returns
        -------
        camera_times : Tuple[float, float, float]

            - camera_exposure_time : float
                camera exposure time (s)
            - camera_line_interval : float
                camera line interval (s)
            - full_chip_exposure_time : float
                Updated full chip exposure time (s).
        """
        Model._require_slab_idle(self)
        return self.active_microscope.camera.calculate_light_sheet_exposure_time(
            exposure_time, number_of_pixel
        )

    def load_images(self, filenames: Optional[list[str]] = None) -> None:
        """Load/Unload images to the Synthetic Camera

        Parameters
        ----------
        filenames : Optional[list[str]]
            The list of filenames to load.
        """
        # File selection does not acquire frames. ROI/binning are applied later
        # by prepare_acquisition, so do not attach a potentially resized ring yet.
        self.active_microscope.camera.initialize_image_series(
            number_of_frames=self.number_of_frames
        )
        try:
            self.active_microscope.camera.load_images(filenames)
        finally:
            self.active_microscope.camera.close_image_series()

    def update_ilastik_setting(
        self,
        display_segmentation: Optional[bool] = False,
        mark_position: Optional[bool] = True,
        target_labels: Optional[list[int]] = [1],
    ) -> None:
        """Update the ilastik setting.

        Parameters
        ----------
        display_segmentation : Optional[bool]
            Display segmentation. Default is False.
        mark_position : Optional[bool]
            Mark position. Default is True.
        target_labels : Optional[list[int]]
            Target labels. Default is [1].
        """
        #: bool: Display segmentation.
        self.display_ilastik_segmentation = display_segmentation

        #: bool: Mark position.
        self.mark_ilastik_position = mark_position

        #: list: Target labels.
        self.ilastik_target_labels = target_labels

    def get_microscope_info(self) -> Dict[str, Any]:
        """Return Microscopes device information.

        Returns
        -------
        microscope_info : Dict[str, Any]
            Microscope device information.
        """
        microscope_info = {}
        for microscope_name in self.microscopes:
            microscope_info[microscope_name] = self.microscopes[microscope_name].info
        return microscope_info

    def launch_virtual_microscope(
        self, microscope_name: str, microscope_config: Dict[str, Any]
    ) -> List[SharedNDArray]:
        """Launch a virtual microscope.

        Parameters
        ----------
        microscope_name : str
            Name of microscope.
        microscope_config : dict
            Configuration of microscope.

        Returns
        -------
        data_buffer : list
            List of data buffer.
        """
        Model._require_slab_idle(self)
        img_height = self.configuration["experiment"]["CameraParameters"][
            microscope_name
        ]["img_y_pixels"]
        img_width = self.configuration["experiment"]["CameraParameters"][
            microscope_name
        ]["img_x_pixels"]

        # create data buffer
        image_format = self.get_camera_image_format(microscope_name)
        data_buffer = [
            SharedNDArray(shape=(img_height, img_width), dtype=image_format.dtype)
            for _ in range(self.number_of_frames)
        ]

        # create virtual microscope
        from navigate.model.devices import (
            SyntheticDAQ,
            SyntheticCamera,  # noqa: F401
            SyntheticGalvo,
            SyntheticFilterWheel,  # noqa: F401
            SyntheticShutter,  # noqa: F401
            SyntheticRemoteFocus,  # noqa: F401
            SyntheticStage,
            SyntheticZoom,  # noqa: F401
            SyntheticMirror,  # noqa: F401
        )

        microscope = Microscope(
            microscope_name, self.configuration, {}, False, is_virtual=True
        )
        microscope.daq = SyntheticDAQ(self.configuration)
        microscope.laser_wavelength = self.microscopes[microscope_name].laser_wavelength
        microscope.laser = self.microscopes[microscope_name].laser
        microscope.camera = self.microscopes[microscope_name].camera

        # TODO: lasers
        temp = {
            "zoom": "SyntheticZoom",
            "shutter": "SyntheticShutter",
            "remote_focus": "SyntheticRemoteFocus",
            "mirror": "SyntheticMirror",
        }

        for k in microscope_config:
            if k.startswith("stage"):
                axis = k[len("stage_") :]
                if microscope_config[k] == "":
                    microscope.stages[axis] = SyntheticStage(
                        microscope_name, None, self.configuration
                    )
                else:
                    microscope.stages[axis] = self.microscopes[microscope_name].stages[
                        axis
                    ]
            elif k.startswith("galvo"):
                if microscope_config[k] == "":
                    microscope.galvo[k] = SyntheticGalvo(
                        microscope_name, None, self.configuration
                    )
                else:
                    microscope.galvo[k] = self.microscopes[microscope_name].galvo[k]
            elif k.startswith("filter"):
                if microscope_config[k] == "":
                    idx = int(k[k.rfind("_") + 1 :])
                    microscope.filter_wheel[k] = SyntheticFilterWheel(
                        microscope_name, None, self.configuration, idx
                    )
            else:
                if microscope_config[k] == "":
                    exec(
                        f"microscope.{k} = {temp[k]}('{microscope_name}', None, "
                        f"self.configuration)"
                    )
                else:
                    setattr(
                        microscope, k, getattr(self.microscopes[microscope_name], k)
                    )

        microscope._buffer_image_format = image_format

        # connect virtual microscope with data_buffer
        microscope.update_data_buffer(data_buffer, self.number_of_frames)

        # add microscope to self.virtual_microscopes
        self.virtual_microscopes[microscope_name] = microscope
        return data_buffer

    def destroy_virtual_microscope(self, microscope_name: str) -> None:
        """Destroy a virtual microscope.

        Parameters
        ----------
        microscope_name : str
            Name of microscope.
        """
        Model._require_slab_idle(self)
        data_buffer = self.virtual_microscopes[microscope_name].data_buffer
        del self.virtual_microscopes[microscope_name]
        # delete shared_buffer
        for i in range(self.number_of_frames):
            data_buffer[i].shared_memory.close()
            data_buffer[i].shared_memory.unlink()
        del data_buffer

    def terminate(self) -> None:
        """Terminate the model."""
        from navigate.model.devices.stage.servo import StageServoSettings

        slab = getattr(self, "_slab_service", None)
        if slab is not None:
            slab.cancel()
            if not slab.join(timeout=5.0):
                raise RuntimeError("Slab cleanup is unresolved; devices remain owned")
        for scope in (*self.microscopes.values(), *self.virtual_microscopes.values()):
            for stage in {id(s): s for s in scope.stages.values()}.values():
                if isinstance(stage, StageServoSettings):
                    stage.finish_hardware_home()
        monitor = getattr(self, "_stage_position_monitor", None)
        if monitor is not None:
            monitor.close()
        task = getattr(self, "_resolution_change_task", None)
        if task is not None and task.worker is not None and task.worker.is_alive():
            self.stop_stage()
            if task.worker is not threading.current_thread():
                task.worker.join()
        self.active_microscope.terminate()
        for microscope_name in self.virtual_microscopes:
            self.virtual_microscopes[microscope_name].terminate()

    def load_feature_list_from_file(self, filename: str, features: list[str]) -> None:
        """Append feature list from the file

        Parameters
        ----------
        filename: str
            filename of the feature list.
        features: list[str]
            list of feature names to load from the file.
        """
        module = load_module_from_file(filename[filename.rindex("/") + 1 :], filename)
        for name in features:
            feature = getattr(module, name)
            self.feature_list.append(feature())

    def load_feature_list_from_str(self, feature_list_str: str) -> None:
        """Append feature list from feature_list_str

        Parameters
        ----------
        feature_list_str: str
            the str of a feature list
        """
        self.feature_list.append(convert_str_to_feature_list(feature_list_str))

    def load_feature_records(self) -> None:
        """Load installed feature lists from system folder

        Note
        ----
            System folder can be found at '..../.navigate/feature_lists'
        """
        feature_lists_path = get_navigate_path() + "/feature_lists"
        if not os.path.exists(feature_lists_path):
            os.makedirs(feature_lists_path)
            return
        # get __sequence.yml
        feature_records = load_yaml_file(f"{feature_lists_path}/__sequence.yml")
        if feature_records is None:
            feature_records = []
        # add non-added feature lists
        feature_list_files = [
            temp
            for temp in os.listdir(feature_lists_path)
            if (temp.endswith(".yml") or temp.endswith(".yaml"))
            and os.path.isfile(os.path.join(feature_lists_path, temp))
        ]
        for item in feature_list_files:
            if item == "__sequence.yml":
                continue
            temp = load_yaml_file(f"{feature_lists_path}/{item}")
            if temp is None:
                continue
            add_flag = True
            for feature in feature_records:
                if feature["feature_list_name"] == temp["feature_list_name"]:
                    add_flag = False
                    break
            if add_flag:
                feature_records.append(
                    {
                        "feature_list_name": temp["feature_list_name"],
                        "yaml_file_name": item,
                    }
                )

        i = 0
        while i < len(feature_records):
            temp = feature_records[i]
            if not os.path.exists(f"{feature_lists_path}/{temp['yaml_file_name']}"):
                del feature_records[i]
                continue
            item = load_yaml_file(f"{feature_lists_path}/{temp['yaml_file_name']}")
            if item is None:
                del feature_records[i]
                continue

            if item["module_name"]:
                try:
                    module = load_module_from_file(
                        item["module_name"], item["filename"]
                    )
                    feature = getattr(module, item["module_name"])
                except FileNotFoundError:
                    del feature_records[i]
                    continue
                self.feature_list.append(feature())
            elif item["feature_list"]:
                feature = convert_str_to_feature_list(item["feature_list"])
                self.feature_list.append(feature)
            else:
                del feature_records[i]
                continue
            i += 1
        save_yaml_file(feature_lists_path, feature_records, "__sequence.yml")

    def get_feature_list(self, idx: int) -> str:
        """Get feature list str by index

        Parameters
        ----------
        idx: int
            index of the feature list

        Returns
        -------
        feature_list_str: str

            - Any empty string if the feature is not found
            - The name of the feature if it is found
        """
        if 0 < idx <= len(self.feature_list):
            return convert_feature_list_to_str(self.feature_list[idx - 1])
        return ""

    def mark_saving_flags(self, frame_ids: list):
        """Mark saving flags for the ImageWriter

        Parameters
        ----------
        frame_ids: list
            a list of frame ids
        """
        if not self.data_buffer_saving_flags:
            return
        for id in frame_ids:
            self.data_buffer_saving_flags[id] = True


class ASIModel(Model):
    """ASI Model class.

    This class is used to control microscopes equipped with the Tiger Controller as
    the DAQ object. Assumes that only one microscope object will be enabled. Tiger
    Controller performs all hardware operations, such as galvos, voice coils,
    analog and digital triggering, etc. Requires a different software architecture
    for control than NI-based daq systems.

    """

    def __init__(
        self,
        args: argparse.Namespace,
        configuration: Optional[Dict[str, Any]] = None,
        event_queue: multiprocessing.Queue = None,
        log_queue: Optional[multiprocessing.Queue] = None,
        autofocus_progress_queue: multiprocessing.Queue = None,
        stage_position_queue: "multiprocessing.Queue | None" = None,
        stack_progress_queue: "multiprocessing.Queue[Any] | None" = None,
        slab_preview_queue: "multiprocessing.Queue[Any] | None" = None,
    ) -> None:
        """Initialize the ASI Model.

        Parameters
        ----------
        args : argparse.Namespace
            Command line arguments.
        configuration : Optional[Dict[str, Any]]
            Configuration dictionary. Default is None.
        event_queue : multiprocessing.Queue
            Event queue for communication with the controller. Default is None.
        log_queue : multiprocessing.Queue
            Log queue for logging messages. Default is None.
        autofocus_progress_queue : multiprocessing.Queue
            Single-slot queue for replaceable autofocus progress snapshots.
        stage_position_queue : multiprocessing.Queue
            Single-slot queue for idle stage readbacks.
        stack_progress_queue : multiprocessing.Queue
            Single-slot queue for received stack-frame progress.
        slab_preview_queue : multiprocessing.Queue
            Disposable single-slot camera thumbnails, separate from saved pixels.
        """
        super().__init__(
            args,
            configuration,
            event_queue,
            log_queue,
            autofocus_progress_queue,
            stage_position_queue,
            stack_progress_queue,
            slab_preview_queue,
        )

        self.acquisition_modes_feature_setting["z-stack"] = [
            (
                {"name": ASIZStackAcquisition},
                {"name": StackPause},
                {
                    "name": LoopByCount,
                    "args": ("experiment.MicroscopeState.timepoints",),
                },
            )
        ]
        # write_idx is initialized to -1 because increment is done at the beginning
        # of a loop, so the first value used to write the positions is 0
        self.write_idx = -1

        self.asi = True
        # Because software is only consulted between stacks, all positions of the
        # stack must be preallocated in order to save correctly. With buffer size
        # being 100 (number_of_frames), this allocates for 2000 positions, assuming a
        # maximum stack of 2000 frames. Every 100 positions corresponds to the buffer,
        # and images are saved with the correct position by incrementing a write_idx
        # in snap_zstack, and incrementing read_idx in image_writer
        self.data_buffer_positions = SharedNDArray(
            shape=(self.number_of_frames * 20, 5), dtype=float
        )  # x, y, z, theta, f

        self.logger.info("ASIModel initialized.")

    @suspend_stage_polling
    def prepare_acquisition(self, turn_off_flags: bool = True) -> bool:
        Model._require_slab_idle(self)
        result = super().prepare_acquisition(turn_off_flags)
        self.active_microscope.daq.zstack = self.imaging_mode == "z-stack"
        self.active_microscope.daq.single = self.imaging_mode == "single"
        return result

    def run_live_acquisition(self) -> None:
        """Stream live image to the GUI.

        Recalculates the waveforms for each image, thereby allowing people to adjust
        acquisition parameters in real-time.

        Returns
        -------
        None
            Terminates when live acquisition is stopped.
        """
        self.stop_acquisition = False
        self.run_acquisition()
        while not self.stop_acquisition and not self.stop_send_signal:
            if self.injected_flag.value:
                self.reset_feature_list()
            elif hasattr(self, "signal_container"):
                self.signal_container.reset()

        # Update the stage position.
        # Allows the user to externally move the stage in the continuous mode.
        self.get_stage_position()

    def run_acquisition(self) -> None:
        """Run acquisition along with a feature list one time.

        Returns
        -------
        None
            Completes after acquisition pass ends.
        """
        if not hasattr(self, "signal_container"):
            self.snap_zstack()
            return

        # The data_thread is grabbing images from the camera.
        # We can initialize the data_thread to grab a certain number of images.
        # Data thread directly hands the images to the ImageWriter, which saves them
        # to disk.

        # Within the run_data_process, which is inside of the data_thread, we call
        # the data_container.

        # The signal thread is running this function iteratively.

        # Launch the signal and data containers, and let them terminate the
        # acquisition when we have received the right number of frames.

        while (
            not self.signal_container.end_flag
            and not self.stop_send_signal
            and not self.stop_acquisition
        ):
            self.logger.debug("in loop")
            self.snap_zstack()
            if not hasattr(self, "signal_container"):
                return
            if self.signal_container.is_closed:
                self.logger.info("Signal container is closed.")
                self.stop_acquisition = True
                return
        if self.imaging_mode != "live":
            if not self.stop_acquisition and not self.stop_send_signal:
                self.signal_acquisition_complete = True
            self.stop_acquisition = True

    def snap_zstack(self) -> None:
        """Acquire a z-stack after updating the waveforms.

        Can be used in acquisitions where changing waveforms are required,
        but there is additional overhead due to the need to write the
        waveforms into the Tiger Controller.

        Returns
        -------
        None
            Completes after the image is captured and buffered.
        """
        if hasattr(self, "signal_container"):
            self.signal_container.run()
            if self.signal_container.is_closed:
                self.stop_acquisition = True
                return

        # Stash current position, channel, timepoint. Do this here, because signal
        # container functions can inject changes to the stage. NOTE: This line is
        # wildly expensive when get_stage_position() does not cache results.
        stage_pos = self.get_stage_position()
        self.logger.info("stage_pos: %s", stage_pos)
        z_steps = self.configuration["experiment"]["MicroscopeState"]["number_z_steps"]
        if self.imaging_mode == "z-stack" and self.is_save:
            z_step_size = self.configuration["experiment"]["MicroscopeState"][
                "step_size"
            ]
            for i in range(z_steps):
                idx = (self.frame_id + i) % self.number_of_frames
                if idx == 0:
                    self.write_idx = (self.write_idx + 1) % 20
                    self.logger.info(
                        "data_buffer_positions write_idx: %s", self.write_idx
                    )
                # if there are more frames than the buffer size when pre-allocating
                # z-stack positions, increment self.write_idx to indicate the
                # positions are being written in the "next" buffer
                pos_idx = self.write_idx * self.number_of_frames + idx
                self.data_buffer_positions[pos_idx][0] = stage_pos.get("x_pos", 0)
                self.data_buffer_positions[pos_idx][1] = stage_pos.get("y_pos", 0)
                self.data_buffer_positions[pos_idx][2] = (
                    stage_pos.get("z_pos", 0) + i * z_step_size
                )
                self.data_buffer_positions[pos_idx][3] = stage_pos.get("theta_pos", 0)
                self.data_buffer_positions[pos_idx][4] = stage_pos.get("f_pos", 0)
        else:
            self.data_buffer_positions[self.frame_id][0] = stage_pos.get("x_pos", 0)
            self.data_buffer_positions[self.frame_id][1] = stage_pos.get("y_pos", 0)
            self.data_buffer_positions[self.frame_id][2] = stage_pos.get("z_pos", 0)
            self.data_buffer_positions[self.frame_id][3] = stage_pos.get("theta_pos", 0)
            self.data_buffer_positions[self.frame_id][4] = stage_pos.get("f_pos", 0)

        # Run the acquisition
        try:
            frame_ready = getattr(self, "_pixel_size_calibration_frame_ready", None)
            if frame_ready is not None:
                if self.stop_acquisition:
                    return
                frame_ready.set()
            self.active_microscope.daq.run_acquisition()
            self.logger.info("ASIModel: Acquisition started.")
        except:  # noqa
            self.active_microscope.daq.stop_acquisition()
            if frame_ready is not None or self.active_microscope.current_channel == 0:
                self.stop_acquisition = True
                self.event_queue.put(
                    (
                        "warning",
                        "An error happened. Please read the log files for details!",
                    )
                )
                return
            self.active_microscope.daq.prepare_acquisition(
                f"channel_{self.active_microscope.current_channel}"
            )
            self.active_microscope.daq.run_acquisition()

        if hasattr(self, "signal_container"):
            self.signal_container.run(wait_response=True)

        if self.imaging_mode == "z-stack" and self.is_save:
            frames_advanced = z_steps
        else:
            frames_advanced = 1
        self.frame_id = (self.frame_id + frames_advanced) % self.number_of_frames
