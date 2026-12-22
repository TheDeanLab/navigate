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

# Standard Library imports
from contextlib import contextmanager, nullcontext
import logging
import math
import importlib  # noqa: F401
from multiprocessing.managers import ListProxy
import reprlib
import threading
import time
from math import isfinite
from typing import Any, Dict, Iterator, List, Optional

# Third-party imports
import numpy as np

# Local application imports
from navigate.model.devices.camera.format import CameraImageFormat
from navigate.model.devices.laser.software import (
    SoftwareControlledLaser,
    blank_laser_illumination,
)
from navigate.model.metadata_sources.laser_metadata import LaserMetadata

from navigate.config.device_refs import DEVICE_REFERENCE_FIELDS
from navigate.model.device_startup_functions import load_devices, start_device
from navigate.tools.common_functions import build_ref_name

# Set up logging
p = __name__.split(".")[1]
logger = logging.getLogger(p)


def _is_movement_cancelled(
    cancel_event: Optional[threading.Event],
) -> bool:
    """Return whether cooperative stage cancellation was requested."""
    return cancel_event is not None and cancel_event.is_set()


class Microscope:
    """Microscope Class - Used to control the microscope."""

    def __init__(
        self,
        name: str,
        configuration: Dict[str, Any],
        devices_dict: dict,
        is_synthetic: bool = False,
        is_virtual: bool = False,
    ) -> None:
        """Initialize the microscope.

        Parameters
        ----------
        name : str
            Name of the microscope.
        configuration : Dict[str, Any]
            Configuration dictionary.
        devices_dict : dict
            Dictionary of devices.
        is_synthetic : bool, optional
            Is synthetic, by default False
        is_virtual : bool, optional
            Is virtual, by default False
        """

        # Initialize microscope object
        #: str: Name of the microscope.
        self.microscope_name = name

        #: Queue: Output event queue.
        self.output_event_queue = None

        #: dict: Configuration dictionary.
        self.configuration = configuration

        #: LaserMetadata: Acquisition-local requested and confirmed laser settings.
        self.laser_metadata = LaserMetadata()

        #: SharedNDArray: Buffer for image data.
        self.data_buffer = None

        #: dict: Dictionary of stages.
        self.stages = {}

        #: list: List of stages.
        self.stages_list = []

        #: bool: Ask stage for position.
        self.ask_stage_for_position = True

        #: bool: Cache stage positions for the current imaging mode.
        self.cache_stage_positions: bool = False

        #: obj: Camera object.
        self.camera = None

        #: Any: Shutter device.
        self.shutter = None

        #: dict: Dictionary of lasers.
        self.laser = {}

        #: dict: Dictionary of galvanometers.
        self.galvo = {}

        #: Any: Remote focus device.
        self.remote_focus = None

        #: dict: Dictionary of filter_wheels
        self.filter_wheel = {}

        #: dict: Dictionary of microscope info.
        self.info = {}

        #: int: Current channel.
        self.current_channel = None

        #: int: Current laser index.
        self.current_laser_index = 0

        #: list: List of all channels.
        self.channels = None

        #: list: List of available channels.
        self.available_channels = None

        #: int: Number of images.
        self.number_of_frames = None

        #: float: Central focus position.
        self.central_focus = None

        #: float: Runtime zero-defocus focus position.
        self.zero_defocus_focus = None

        #: float: Focus position at the start of acquisition.
        self.acquisition_focus_restore_position = None

        #: Bool: Is a synthetic microscope.
        self.is_synthetic = is_synthetic

        #: list: List of laser wavelengths.
        self.laser_wavelength = []

        #: dict: Dictionary of returned stage positions.
        self.ret_pos_dict = {}

        #: dict: Dictionary of commands
        self.commands = {}

        #: dict: Dictionary of plugin devices
        self.plugin_devices = {}

        if is_virtual:
            return

        device_ref_dict = {
            name: list(fields)
            for name, fields in DEVICE_REFERENCE_FIELDS.items()
            if name != "stage"
        }

        device_name_dict = {"laser": "wavelength", "filter_wheel": "name"}

        laser_list = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["laser"]

        #: dict: Dictionary of laser configurations.
        self.laser_wavelength = [laser["wavelength"] for laser in laser_list]

        if "__plugins__" not in devices_dict:
            devices_dict["__plugins__"] = {}

        devices_dict = load_devices(
            self.microscope_name,
            configuration,
            is_synthetic,
            devices_dict,
            devices_dict["__plugins__"],
        )
        daq_type = (
            "Synthetic"
            if is_synthetic
            else self.configuration["configuration"]["microscopes"][
                self.microscope_name
            ]["daq"]["hardware"]["type"]
        )
        #: dict: Dictionary of data acquisition devices.
        self.daq = devices_dict["daq"].get(daq_type, None)

        # Load and start all devices
        for device_name in self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ].keys():

            # Optical calibration is metadata, not an instrument driver.
            if device_name == "slab_optical_geometry":
                continue
            # DAQ and stage devices are handled separately; continuous_slab is
            # an acquisition profile, not a device.
            if device_name in [
                "daq",
                "stage",
                "continuous_slab",
                "continuous_slab_pair",
                "slab_optical_geometry",
            ]:
                continue
            is_plugin = False
            device_connection = None
            (
                device_config_list,
                device_name_list,
                is_list,
            ) = self.assemble_device_config_lists(
                device_name=device_name, device_name_dict=device_name_dict
            )
            # new device type
            if device_name not in device_ref_dict:
                if device_name in devices_dict["__plugins__"]:
                    device_ref_dict[device_name] = devices_dict["__plugins__"][
                        device_name
                    ]["ref_list"]
                    is_plugin = True
                else:
                    print(
                        f"Device {device_name} could not be loaded! "
                        f"Please make sure there is no spelling error!"
                    )
                    logger.debug(
                        f"Device {device_name} could not be loaded! "
                        f"Please make sure there is no spelling error!"
                    )
                    continue
            for i, device in enumerate(device_config_list):
                device_ref_name = None
                try:
                    ref_list = [
                        device["hardware"][k] for k in device_ref_dict[device_name]
                    ]
                except Exception as e:
                    logger.error(
                        f"Can't get the device attributes in configuration file: {e}"
                    )

                device_ref_name = build_ref_name("_", *ref_list)
                if (
                    device_name in devices_dict
                    and device_ref_name in devices_dict[device_name]
                ):
                    # get the device
                    device_connection = devices_dict[device_name][device_ref_name]

                if is_plugin:
                    device_plugin_dict = devices_dict.get(device_name, {})
                    try:
                        if device_connection is None:
                            exec(
                                f"device_plugin_dict['{device_ref_name}'] = "
                                "devices_dict["
                                f"'__plugins__']['{device_name}']['load_device']"
                                f"(configuration['configuration']['microscopes']["
                                f"self.microscope_name]['{device_name}']['hardware'], "
                                f"is_synthetic)"
                            )
                            devices_dict[device_name] = device_plugin_dict
                            device_connection = device_plugin_dict[device_ref_name]
                        exec(
                            f"self.plugin_devices['{device_name}'] = devices_dict["
                            f"'__plugins__']['{device_name}']['start_device']"
                            f"(self.microscope_name, device_connection, configuration, "
                            f"is_synthetic)"
                        )
                    except RuntimeError:
                        print(
                            f"Device {device_name} isn't loaded correctly! "
                            f"Please check the spelling and the plugin!"
                        )
                        continue

                    self.info[device_name] = device_ref_name
                    commands_dict = self.plugin_devices[device_name].commands
                    for command in commands_dict:
                        self.commands[command] = (device_name, commands_dict[command])
                    continue

                # LOAD AND START DEVICES
                self.load_and_start_devices(
                    device_name=device_name,
                    is_list=is_list,
                    device_name_list=device_name_list,
                    device_ref_name=device_ref_name,
                    device_connection=device_connection,
                    name=name,
                    i=i,
                    plugin_devices=devices_dict["__plugins__"],
                )

                if device_connection is None and device_ref_name is not None:
                    if device_name not in devices_dict:
                        devices_dict[device_name] = {}

                    devices_dict[device_name][device_ref_name] = (
                        getattr(self, device_name)[device_name_list[i]]
                        if is_list
                        else getattr(self, device_name)
                    )

        # stages
        stage_devices = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["stage"]["hardware"]

        # set the NI Galvo stage flag
        self.configuration["configuration"]["microscopes"][self.microscope_name][
            "stage"
        ]["has_ni_galvo_stage"] = False
        if not isinstance(stage_devices, ListProxy):
            stage_devices = [stage_devices]

        for i, device_config in enumerate(stage_devices):
            device_ref_name = build_ref_name(
                "_", device_config["type"], device_config["serial_number"]
            )
            if device_config["type"] == "NIStage":
                self.configuration["configuration"]["microscopes"][
                    self.microscope_name
                ]["stage"]["has_ni_galvo_stage"] = True

            try:
                stage = start_device(
                    microscope_name=self.microscope_name,
                    configuration=self.configuration,
                    device_category="stage",
                    device_id=i,
                    is_synthetic=is_synthetic,
                    daq_connection=self.daq,
                    plugin_devices=devices_dict["__plugins__"],
                )
            except Exception:
                raise Exception(
                    "Stage not found. "
                    "This often arises when the configuration.yaml file is "
                    "incorrectly specified. Please check the "
                    "configuration.yaml file and try again. Things to "
                    "check include: ",
                    "1. If no stage is physically connected to the "
                    "microscope, one must still be listed in the "
                    "configuration.yaml file. We recommend that you use a"
                    "`SyntheticStage`. "
                    "2. If a stage is physically connected to the "
                    "microscope, make sure that it is corrected defined in "
                    "both the `hardware` and `microscopes` sections of the "
                    "configuration.yaml file. Importantly, name, "
                    "type, and serial numbers must match. "
                    "3. You may be using a stage that is not supported by "
                    "Navigate. Please check the list of supported stages in "
                    "the documentation."
                    f"The stage that failed to load is: {device_ref_name}",
                )
            for axis in device_config["axes"]:
                self.stages[axis] = stage
                self.info[f"stage_{axis}"] = device_ref_name

            self.stages_list.append((stage, list(device_config["axes"])))

        # connect daq and camera in synthetic mode
        if self.daq is not None and type(self.daq).__name__ == "SyntheticDAQ":
            self.daq.add_camera(self.microscope_name, self.camera)
            # set default trigger mode to software if daq is synthetic
            self.configuration["experiment"]["CameraParameters"][self.microscope_name][
                "trigger_source_backup"
            ] = self.configuration["experiment"]["CameraParameters"][
                self.microscope_name
            ].get(
                "trigger_source"
            )
            self.configuration["experiment"]["CameraParameters"][self.microscope_name][
                "trigger_source"
            ] = "Software"

    def update_data_buffer(
        self, data_buffer: List[np.ndarray], number_of_frames: int
    ) -> None:
        """Update the data buffer for the camera.

        Parameters
        ----------
        data_buffer : List[np.ndarray]
            Data buffer for the camera.
        number_of_frames : int
            Number of frames to be acquired.
        """

        if self.camera.is_acquiring:
            self.camera.close_image_series()
        self.data_buffer = data_buffer
        self.number_of_frames = number_of_frames

    def move_stage_offset(
        self,
        former_microscope: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Move the stage to the offset position.

        Parameters
        ----------
        former_microscope : Optional[str], optional
            Name of the former microscope.
        cancel_event : Optional[threading.Event], optional
            Cooperative cancellation signal owned by the calling operation. When set,
            no later stage device is commanded.

        Returns
        -------
        bool
            ``True`` when every requested stage move completes. ``False`` when
            cancellation is requested or a stage reports failure.

        Notes
        -----
        A blocking device call cannot be interrupted by the event alone. Callers must
        also issue the hardware stage stop, after which this method observes the event
        before another device can move.
        """

        if former_microscope:
            former_offset_dict = self.configuration["configuration"]["microscopes"][
                former_microscope
            ]["stage"]
        else:
            former_offset_dict = dict((f"{a}_offset", 0) for a in self.stages)
        self_offset_dict = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["stage"]
        self.ask_stage_for_position = True
        pos_dict = self.get_stage_position()
        success = True
        for stage, axes in self.stages_list:
            if _is_movement_cancelled(cancel_event):
                return False

            # x_abs: current x_pos + current_x_offset - former_x_offset
            pos = {
                axis
                + "_abs": (
                    pos_dict[axis + "_pos"]
                    + self_offset_dict.get(axis + "_offset", 0)
                    - former_offset_dict.get(axis + "_offset", 0)
                )
                for axis in axes
            }
            success = stage.move_absolute(pos, wait_until_done=True) and success
            if _is_movement_cancelled(cancel_event):
                return False
        self.ask_stage_for_position = True
        return success

    def configure_camera(self) -> CameraImageFormat:
        """Apply idle mode, saved scan, geometry, depth and corrections in order.

        Returns
        -------
        CameraImageFormat
            Confirmed normalized format after all mode-dependent settings.
        """
        if self.camera.is_acquiring:
            raise RuntimeError("Stop acquisition before configuring the camera.")
        self._confirmed_exposures = {}
        self.set_camera_trigger_mode()
        self.set_camera_sensor_mode()
        parameters = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]
        if "scan_speed" in parameters:
            value = parameters["scan_speed"]
            scan = self.camera.get_advanced_setting_capabilities().get("scan_speed")
            if (
                scan is not None
                and not scan.writable
                and scan.current_value is not None
                and scan.choices == (scan.current_value,)
            ):
                # A mode with one confirmed effective scan cannot apply an old
                # Area-mode preference (e.g. Quest 2 Light-Sheet raw scan 1).
                value = scan.current_value
            if self.camera.set_advanced_setting("scan_speed", value) != value:
                raise RuntimeError("Saved camera scan speed was not confirmed.")
            parameters["scan_speed"] = value
        if not self.set_camera_roi_and_binning():
            raise RuntimeError("Camera ROI or binning setting failed.")
        if "bit_depth" in parameters:
            depth = parameters["bit_depth"]
            CameraImageFormat.for_bit_depth(depth)
            if self.camera.set_bit_depth(depth) != depth:
                raise RuntimeError("Saved camera bit depth was not confirmed.")
        for name in ("defect_correction", "hot_pixel_correction"):
            if name in parameters:
                value = parameters[name]
                if value == "Unknown":
                    # Unknown means this setting is unsupported by the camera.
                    continue
                if self.camera.set_advanced_setting(name, value) != value:
                    raise RuntimeError(f"Saved camera {name} was not confirmed.")
        read_setting = getattr(self.camera, "get_advanced_setting", lambda name: None)
        self._camera_settings_metadata = {
            name: value
            for name in ("scan_speed", "defect_correction", "hot_pixel_correction")
            for value in (read_setting(name),)
            if value is not None
        }
        if "cooling" in parameters:
            self.camera.set_cooling(parameters["cooling"])
        if "output_triggers" in parameters and not getattr(self, "is_synthetic", False):
            confirmed = self.camera.set_output_triggers(parameters["output_triggers"])
            parameters["output_triggers"] = confirmed
            from navigate.model.devices.camera.hamamatsu_outputs import applicable

            for number, fields in confirmed["connectors"].items():
                for key, value in fields.items():
                    if applicable(key, fields):
                        self._camera_settings_metadata[
                            f"output_trigger_{number}_{key}"
                        ] = value
            for key, value in confirmed.get("shared", {}).items():
                self._camera_settings_metadata[f"output_trigger_{key}"] = value
        return self.camera.get_image_format()

    def prepare_acquisition(self) -> dict:
        """Prepare the acquisition.

        This function prepares the acquisition by identifying which channels are
        selected for imaging, setting the camera region of interest (ROI), setting
        the camera sensor mode, setting the camera binning, initializing the image
        series, calculating all the waveforms required for the acquisition process,
        and opens the shutter.

        Returns
        -------
        waveform : dict/None
            Dictionary of all the waveforms. None if the camera ROI and binning are
            not set successfully.
        """
        from navigate.model.devices.stage.servo import StageServoSettings

        for stage in {id(value): value for value in self.stages.values()}.values():
            if isinstance(stage, StageServoSettings):
                stage.verify_servo_profile()
        self.current_channel = 0
        self.central_focus = None
        self.zero_defocus_focus = None
        self.acquisition_focus_restore_position = None
        self.get_available_channels()

        self.prepare_laser_settings()

        if self.camera.is_acquiring:
            self.camera.close_image_series()
        image_format = self.configure_camera()
        expected = getattr(self, "_buffer_image_format", image_format)
        if image_format != expected:
            raise RuntimeError(
                "Camera format changed after buffer negotiation. Restart acquisition."
            )
        if (
            self.data_buffer is not None
            and len(self.data_buffer)
            and self.data_buffer[0].dtype.name != image_format.dtype
        ):
            raise RuntimeError(
                "Camera buffer dtype does not match the confirmed format."
            )
        logger.debug(f"Running microscope {self.microscope_name}")
        self.report_camera_settings()
        self.confirm_camera_exposures()
        if getattr(self.camera, "requires_idle_exposure", False) is True:
            # Some cameras lock exposure while acquisition is armed. Never stop
            # and restart behind the receiver: doing so could discard unread
            # frames. Use a common confirmed exposure or reject before start.
            selected = [
                channel for channel in self.channels.values() if channel["is_selected"]
            ]
            timings = [self._confirmed_channel_timing(channel) for channel in selected]
            if not timings or any(timing is None for timing in timings):
                raise RuntimeError("Camera requires an idle-confirmed exposure")
            if len({timing.exposure_time for timing in timings}) != 1:
                raise ValueError(
                    "This camera requires the same exposure for all selected "
                    "channels in one acquisition; acquire different exposures "
                    "separately"
                )
            self.set_camera_exposure_time(selected[0])
        waveform = (
            self.calculate_all_waveform()
            if getattr(self.camera, "requires_exposure_confirmation", False) is True
            else None
        )
        # Initialize Image Series - Attaches camera buffer and start imaging
        self.camera.initialize_image_series(self.data_buffer, self.number_of_frames)

        # calculate all the waveform
        self.shutter.open_shutter()

        return waveform if waveform is not None else self.calculate_all_waveform()

    def _exposure_plan_key(self, channel: dict) -> tuple:
        """Identify a requested exposure without changing shared channel intent."""
        parameters = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]
        mode = parameters["sensor_mode"]
        return (
            float(channel["camera_exposure_time"]) / 1000,
            mode,
            int(parameters["number_of_pixels"]) if mode == "Light-Sheet" else None,
        )

    def confirm_camera_exposures(self) -> None:
        """Confirm selected channel timing before capture and waveform planning."""
        self._confirmed_exposures = {}
        self._confirmed_channel_requests = {}
        if getattr(self.camera, "requires_exposure_confirmation", False) is not True:
            return
        if self.camera.is_acquiring:
            raise RuntimeError("Stop acquisition before confirming exposure timing.")
        confirmed = {}
        channels = self.configuration["experiment"]["MicroscopeState"]["channels"]
        for channel in channels.values():
            if channel["is_selected"]:
                key = self._exposure_plan_key(channel)
                if key not in confirmed:
                    confirmed[key] = self.camera.confirm_exposure_timing(key[0], key[2])
        self._confirmed_exposures = confirmed
        self._confirmed_channel_requests = self._channel_exposure_requests()

    def _channel_exposure_requests(self) -> dict:
        """Keep channel identity when checking the prepared waveform inputs."""
        channels = self.configuration["experiment"]["MicroscopeState"]["channels"]
        return {
            name: self._exposure_plan_key(channel)
            for name, channel in channels.items()
            if channel["is_selected"]
        }

    def _confirmed_channel_timing(self, channel: dict) -> Any:
        """Read a prepared timing plan, rejecting changed intent during capture."""
        if getattr(self.camera, "requires_exposure_confirmation", False) is not True:
            return None
        key = self._exposure_plan_key(channel)
        timing = getattr(self, "_confirmed_exposures", {}).get(key)
        if self._channel_exposure_requests() != getattr(
            self, "_confirmed_channel_requests", {}
        ):
            timing = None
        if timing is None and self.camera.is_acquiring:
            raise RuntimeError(
                "Exposure timing changed. Restart acquisition to prepare it."
            )
        return timing

    def get_available_channels(self) -> None:
        """Get the available channels for imaging.

        This function gets the available channels for imaging by identifying which
        channels are selected for imaging in the configuration file.
        """
        self.channels = self.configuration["experiment"]["MicroscopeState"]["channels"]
        self.available_channels = list(
            map(
                lambda c: int(c[len("channel_") :]),
                filter(lambda k: self.channels[k]["is_selected"], self.channels.keys()),
            )
        )

    def report_camera_settings(self) -> None:
        """Log the camera settings.

        This function logs the camera settings for the current acquisition. It logs the
        camera parameters specified in the configuration file for the current
        microscope.
        """
        camera_info = reprlib.Repr()
        camera_info.indent = "---"
        camera_info.maxdict = 20
        camera_info = camera_info.repr(
            dict(
                self.configuration["experiment"]["CameraParameters"][
                    self.microscope_name
                ]
            )
        )
        logger.info(f"Preparing Acquisition. Camera Parameters: {camera_info}")

    def set_camera_trigger_mode(self) -> None:
        """Set the camera trigger mode.

        This function sets the camera trigger source, trigger mode."""
        trigger_source = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ].get("trigger_source", "External")
        self.camera.set_trigger_mode(trigger_source)

    def set_camera_sensor_mode(self) -> None:
        """Set the camera sensor mode.

        This function sets the camera sensor mode based on the camera parameters
        specified in the configuration file. It sets the sensor mode and the readout
        direction for the camera if it is in the light-sheet imaging mode.
        """
        # Set Camera Sensor Mode - Must be done before camera is initialized.
        sensor_mode = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]["sensor_mode"]
        self.camera.set_sensor_mode(sensor_mode)
        if sensor_mode == "Light-Sheet":
            self.camera.set_readout_direction(
                self.configuration["experiment"]["CameraParameters"][
                    self.microscope_name
                ]["readout_direction"]
            )

    def set_camera_roi_and_binning(self) -> bool:
        """Set the camera ROI and binning.

        This function sets the camera region of interest (ROI) based on the camera
        parameters specified in the configuration file. It sets the image width,
        image height, and the center of the image. The camera ROI is used to define
        the area of the image sensor that will be used to capture images during the
        acquisition process. The function also sets the camera binning value.

        Returns
        -------
        bool
            True if the camera ROI and binning are set successfully, False otherwise.
        """

        img_width = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]["x_pixels"]
        img_height = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]["y_pixels"]
        center_x = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]["center_x"]
        center_y = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]["center_y"]
        self.camera.set_ROI(img_width, img_height, center_x, center_y)
        return self.camera.set_ROI_and_binning(
            img_width,
            img_height,
            center_x,
            center_y,
            self.configuration["experiment"]["CameraParameters"][self.microscope_name][
                "binning"
            ],
        )

    def end_acquisition(self) -> None:
        """End the acquisition.

        This function stops the acquisition, which includes stopping the data
        acquisition system, closing the camera image series, closing the shutter,
        and turning off the lasers. It also stops stage motion without commanding
        any stage position changes.

        For ASI daq systems, it also stops the ASI galvos (TG-1000 waveforms in SAM mode
        4 must be manually shut off).

        Each shutdown step is attempted even if another step fails. All failures
        are logged, and the first exception is re-raised after cleanup.
        """
        errors: List[Exception] = []

        @contextmanager
        def cleanup_step(description: str) -> Iterator[None]:
            """Record a shutdown failure while allowing remaining steps to run."""
            try:
                yield
            except Exception as error:
                errors.append(error)
                logger.exception(
                    "Acquisition cleanup failed for %s: %s",
                    self.microscope_name,
                    description,
                )

        with cleanup_step("stop DAQ"):
            self.daq.stop_acquisition()
        for i, k in enumerate(self.galvo):
            with cleanup_step(f"stop galvo {k}"):
                galvo_type = self.configuration["configuration"]["microscopes"][
                    self.microscope_name
                ]["galvo"][i]["hardware"]["type"]
                if galvo_type in ("asi.ASI", "ASI"):
                    self.galvo[k].turn_off()

        with cleanup_step("stop stage"):
            self.stop_stage()
        with cleanup_step("close camera image series"):
            if self.camera.is_acquiring:
                self.camera.close_image_series()
        with cleanup_step("close shutter"):
            self.shutter.close_shutter()
        for k in self.laser:
            with cleanup_step(f"turn off laser {k}"):
                self.laser[k].turn_off()
        self.current_channel = 0
        self.central_focus = None
        self.zero_defocus_focus = None
        self.acquisition_focus_restore_position = None
        if errors:
            raise errors[0]
        logger.info("Acquisition Ended")

    def turn_on_laser(self) -> None:
        """Turn on the current laser."""
        logger.info(
            f"Turning on laser {self.laser_wavelength[self.current_laser_index]}"
        )
        self.laser[str(self.laser_wavelength[self.current_laser_index])].turn_on()

    def turn_off_lasers(self) -> None:
        """Turn off current laser."""
        logger.info(
            f"Turning off laser {self.laser_wavelength[self.current_laser_index]}"
        )
        self.laser[str(self.laser_wavelength[self.current_laser_index])].turn_off()

    def calculate_all_waveform(self) -> dict:
        """Calculate all the waveforms.

        Returns
        -------
        waveform : dict
            Dictionary of all the waveforms.
        """
        exposure_times, sweep_times = self.calculate_exposure_sweep_times()
        camera_waveform = self.daq.calculate_all_waveforms(
            self.microscope_name, exposure_times, sweep_times
        )
        remote_focus_waveform = self.remote_focus.adjust(exposure_times, sweep_times)
        galvo_waveform = [
            self.galvo[k].adjust(exposure_times, sweep_times) for k in self.galvo
        ]

        # calculate waveform for galvo stage
        for stage, _ in self.stages_list:
            if type(stage).__name__ == "GalvoNIStage":
                stage.switch_mode("normal", exposure_times, sweep_times)
        waveform_dict = {
            "camera_waveform": camera_waveform,
            "remote_focus_waveform": remote_focus_waveform,
            "galvo_waveform": galvo_waveform,
        }
        return waveform_dict

    def calculate_exposure_sweep_times(self) -> tuple:
        """Calculate the exposure and sweep times for all channels.

        The `calculate_exposure_sweep_times` function calculates and returns exposure
        times and sweep times for all channels in a microscope configuration. It takes
        the camera's readout time as an input parameter and considers various parameters
        such as camera exposure time, delay percentages, and smoothing to compute these
        times. The function iterates through the channels, performs calculations, and
        returns the results as dictionaries containing exposure times and sweep times
        for each channel.

        Returns
        -------
        exposure_times : dict
            Dictionary of exposure times.
        sweep_times : dict
            Dictionary of sweep times.
        """
        exposure_times = {}
        sweep_times = {}
        microscope_state = self.configuration["experiment"]["MicroscopeState"]
        waveform_constants = self.configuration["waveform_constants"]

        logger.info(f"Microscope state: {repr(dict(microscope_state))}")
        logger.info(f"Waveform constants: {repr(dict(waveform_constants))}")

        camera_delay = (
            float(waveform_constants["other_constants"]["camera_delay"]) / 1000
        )
        camera_settle_duration = (
            self.configuration["configuration"]["microscopes"][self.microscope_name][
                "camera"
            ].get("settle_duration", 0)
            / 1000
        )
        remote_focus_ramp_falling = (
            float(waveform_constants["other_constants"]["remote_focus_ramp_falling"])
            / 1000
        )

        duty_cycle_wait_duration = (
            float(waveform_constants["other_constants"]["remote_focus_settle_duration"])
            / 1000
        )
        ps = float(waveform_constants["other_constants"].get("percent_smoothing", 0.0))

        readout_time = 0
        readout_mode = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]["sensor_mode"]

        if readout_mode == "Normal":
            readout_time = self.camera.calculate_readout_time()
        elif self.configuration["experiment"]["CameraParameters"][self.microscope_name][
            "readout_direction"
        ] in ["Bidirectional", "Rev. Bidirectional"]:
            remote_focus_ramp_falling = 0
        # set readout out time
        self.configuration["experiment"]["CameraParameters"][self.microscope_name][
            "readout_time"
        ] = (readout_time * 1000)

        for channel_key in microscope_state["channels"].keys():
            channel = microscope_state["channels"][channel_key]
            if channel["is_selected"] is True:
                exposure_time = float(channel["camera_exposure_time"]) / 1000
                timing = self._confirmed_channel_timing(channel)

                if timing is not None:
                    exposure_time = timing.sweep_time
                elif readout_mode == "Light-Sheet":
                    (
                        _,
                        _,
                        updated_exposure_time,
                    ) = self.camera.calculate_light_sheet_exposure_time(
                        exposure_time,
                        int(
                            self.configuration["experiment"]["CameraParameters"][
                                self.microscope_name
                            ]["number_of_pixels"]
                        ),
                    )
                    if updated_exposure_time != exposure_time:
                        print(
                            f"*** Notice: The actual exposure time of the camera for "
                            f"{channel_key} is {round(updated_exposure_time*1000, 1)}"
                            f"ms, not {exposure_time*1000}ms!"
                        )
                        exposure_time = updated_exposure_time
                        # update the experiment file
                        channel["camera_exposure_time"] = updated_exposure_time * 1000
                        self.output_event_queue.put(
                            (
                                "exposure_time",
                                (channel_key, channel["camera_exposure_time"]),
                            )
                        )

                sweep_time = (
                    exposure_time
                    + readout_time
                    + camera_delay
                    + max(
                        remote_focus_ramp_falling + duty_cycle_wait_duration,
                        camera_settle_duration,
                        camera_delay,
                    )
                    - camera_delay
                )
                # TODO: should we keep the percent_smoothing?
                if ps > 0:
                    sweep_time = (1 + ps / 100) * sweep_time

                exposure_times[channel_key] = exposure_time + readout_time
                sweep_times[channel_key] = sweep_time

        self.exposure_times = exposure_times
        self.sweep_times = sweep_times

        return exposure_times, sweep_times

    def get_exposure_sweep_times(self) -> tuple:
        """Get the exposure and sweep times for all channels.

        Returns
        -------
        exposure_times : dict
            Dictionary of exposure times.
        sweep_times : dict
            Dictionary of sweep times.

        """
        return self.exposure_times, self.sweep_times

    def prepare_next_channel(self, update_daq_task_flag: bool = True) -> None:
        """Prepare the next channel.

        This function, `prepare_next_channel`, is responsible for configuring various
        hardware components for the next imaging channel in an experimental setup.
        It sequentially selects the next available channel, sets the filter wheel,
        camera exposure time, laser power, and other parameters based on the selected
        channel's configuration. Additionally, it stops data acquisition, prepares the
        data acquisition system for the new channel, and adjusts the focus position as
        necessary, ensuring the hardware is ready for imaging the selected channel.

        Parameters
        ----------
        update_daq_task_flag : bool
            whether to override waveforms in the DAQ (create new tasks)
        """
        curr_channel = self.current_channel
        if self.current_channel == 0:
            self.current_channel = self.available_channels[0]
        else:
            idx = (self.available_channels.index(self.current_channel) + 1) % len(
                self.available_channels
            )
            self.current_channel = self.available_channels[idx]
        if curr_channel == self.current_channel:
            return

        channel_key = f"channel_{self.current_channel}"
        self.prepare_channel(channel_key, update_daq_task_flag)

    def _publish_defocus_reference(self, channel_key: str = None) -> None:
        """Publish the active zero-defocus reference to the GUI."""
        if self.output_event_queue is None:
            return

        if channel_key is None or self.zero_defocus_focus is None:
            self.output_event_queue.put(("defocus_reference", None))
            return

        self.output_event_queue.put(
            (
                "defocus_reference",
                {
                    "channel": channel_key,
                    "focus_position": self.zero_defocus_focus,
                },
            )
        )

    def _clear_zero_defocus_focus(self) -> None:
        """Clear focus state derived from the active zero-defocus reference."""
        had_reference = self.zero_defocus_focus is not None
        self.central_focus = None
        self.zero_defocus_focus = None
        self.acquisition_focus_restore_position = None
        if had_reference:
            self._publish_defocus_reference()

    def _ensure_zero_defocus_focus(self, channel_key: str, channel: dict) -> None:
        """Derive the zero-defocus focus position for this acquisition."""
        if self.zero_defocus_focus is not None:
            return

        current_focus = self.get_stage_position().get("f_pos")
        if current_focus is None:
            return

        channel_defocus = float(channel.get("defocus", 0.0))
        self.acquisition_focus_restore_position = current_focus
        self.zero_defocus_focus = current_focus - channel_defocus
        # Compatibility alias for older call sites.
        self.central_focus = self.zero_defocus_focus
        self._publish_defocus_reference(channel_key)

    def prepare_channel(
        self, channel_key: str, update_daq_task_flag: bool = True
    ) -> None:
        """Prepare a specific channel independent of selected-channel order."""
        if self.channels is None:
            self.get_available_channels()
        self.current_channel = int(channel_key[len("channel_") :])
        channel = self.channels[channel_key]

        # stop daq task first, give daq some rest time for new tasks
        if update_daq_task_flag:
            self.daq.stop_acquisition()

        # Filter Wheel Settings.
        for k in self.filter_wheel:
            self.filter_wheel[k].set_filter(channel[k])

        # Camera Settings
        self.set_camera_exposure_time(channel)

        # Laser Settings
        self.current_laser_index = channel["laser_index"]
        for k in self.laser:
            self.laser[k].turn_off()
        self.apply_laser_power(channel_key, channel)
        logger.info(
            f"{self.laser_wavelength[self.current_laser_index]} "
            f"nm laser power set to {channel['laser_power']}"
        )
        # self.laser[str(self.laser_wavelength[self.current_laser_index])].turn_on()

        # stop daq before writing new waveform
        # When called the first time, throws an error.
        # choose to not update the waveform is very useful when running ZStack
        # if there is a NI Galvo stage in the system.
        if update_daq_task_flag:
            self.daq.prepare_acquisition(channel_key)

        self._ensure_zero_defocus_focus(channel_key, channel)
        if self.zero_defocus_focus is not None:
            self.move_stage(
                {"f_abs": self.zero_defocus_focus + float(channel["defocus"])},
                wait_until_done=True,
                update_focus=False,
            )

    def begin_laser_acquisition(self) -> None:
        """Start metadata history once, before a new acquisition's preparation."""
        self.laser_metadata = LaserMetadata()
        self._laser_mode_prepared = False
        self._laser_feedback_requested = set()

    def request_laser_power_feedback(self) -> None:
        """Republish cached confirmations after an explicit channel edit."""
        self._laser_feedback_requested = set(self.channels.keys())

    def prepare_laser_settings(self) -> None:
        """Prepare settings without discarding history on an acquisition restart."""
        if not isinstance(getattr(self, "laser_metadata", None), LaserMetadata):
            self.begin_laser_acquisition()
        lasers = getattr(self, "laser", {})
        if not lasers:
            return
        managed = [
            laser
            for laser in lasers.values()
            if isinstance(laser, SoftwareControlledLaser)
        ]
        if managed:
            blank_laser_illumination(self.shutter, self.laser.values())
            for laser in managed:
                laser.prepare_acquisition(
                    apply_mode=not getattr(self, "_laser_mode_prepared", False)
                )
            self._laser_mode_prepared = True
        for key, channel in self.channels.items():
            if channel.get("is_selected", False):
                record = self.describe_laser_power(channel)
                self.laser_metadata.record(key, record)
                self._publish_laser_power(key, record)

    def describe_laser_power(self, channel: dict) -> dict:
        """Describe intent without claiming optical measurements or doing I/O."""
        wavelength = self.laser_wavelength[channel["laser_index"]]
        laser = self.laser[str(wavelength)]
        config = getattr(laser, "device_config", None) or {}
        source = config.get("power", {}).get("source", "hardware").lower()
        try:
            percent = float(channel["laser_power"])
            if not isfinite(percent):
                percent = None
        except (KeyError, TypeError, ValueError):
            percent = None
        return {
            "microscope": self.microscope_name,
            "wavelength_nm": wavelength,
            "power_source": source,
            "bench_mode": (
                laser.options.bench_mode
                if isinstance(laser, SoftwareControlledLaser)
                else False
            ),
            "requested_percent": percent,
            "confirmed_setpoint_mw": None,
            "measured_power_mw": None,
            "verification": "pending" if source == "serial" else "unverified_external",
            "mode": (
                laser.prepared_mode
                if isinstance(laser, SoftwareControlledLaser)
                else None
            ),
            "event": "requested",
        }

    def apply_laser_power(self, channel_key: str, channel: dict) -> None:
        """Apply channel power and publish a record only after successful I/O."""
        laser = self.laser[str(self.laser_wavelength[channel["laser_index"]])]
        transaction = (
            laser.transaction()
            if isinstance(laser, SoftwareControlledLaser)
            else nullcontext()
        )
        with transaction:
            record = self.describe_laser_power(channel)
            serial_update = (
                isinstance(laser, SoftwareControlledLaser)
                and laser.options.power_source == "serial"
                and laser.needs_power_update(channel["laser_power"])
            )
            reopen_shutter = False
            try:
                if serial_update:
                    reopen_shutter = self.shutter.state
                    blank_laser_illumination(self.shutter, self.laser.values())
                laser.set_power(channel["laser_power"])
            except Exception as error:
                record.update(event="failed", verification="failed", error=str(error))
                self.laser_metadata.record(channel_key, record)
                self._publish_laser_power(channel_key, record)
                # Prevent even a subsequent accidental turn_on call after failure.
                if isinstance(laser, SoftwareControlledLaser):
                    laser.invalidate_power()
                try:
                    blank_laser_illumination(self.shutter, self.laser.values())
                except Exception:
                    logger.exception("Unable to block illumination after laser failure")
                raise
            if reopen_shutter:
                self.shutter.open_shutter()
            if (
                isinstance(laser, SoftwareControlledLaser)
                and laser.power_metadata is not None
            ):
                record.update(laser.power_metadata)
            record["event"] = "prepared"
            changed = self.laser_metadata.record(channel_key, record)
            feedback = getattr(self, "_laser_feedback_requested", set())
            if changed or channel_key in feedback:
                self._publish_laser_power(channel_key, record)
            feedback.discard(channel_key)

    def _publish_laser_power(self, channel_key: str, record: dict) -> None:
        """Send a plain snapshot to the controller's Tk event pump."""
        if self.output_event_queue is not None:
            self.output_event_queue.put(
                ("laser_power", {"channel": channel_key, **record})
            )

    def set_camera_exposure_time(self, channel: dict) -> None:
        """Set the camera exposure time.

        This function prepares the camera for imaging by setting the camera exposure
        time based on the selected channel's configuration. It also adjusts the
        camera line interval if the sensor mode is set to the Light-Sheet mode.

        Parameters
        ----------
        channel : dict
            Dictionary of channel parameters.
        """
        if getattr(self.camera, "requires_exposure_confirmation", False) is True:
            timing = self._confirmed_channel_timing(channel)
            if timing is None:
                key = self._exposure_plan_key(channel)
                timing = self.camera.confirm_exposure_timing(key[0], key[2])
            if timing.line_interval is not None:
                self.camera.set_line_interval(timing.line_interval)
                if not math.isclose(
                    self.camera.get_line_interval(),
                    timing.line_interval,
                    rel_tol=0,
                    abs_tol=1e-12,
                ):
                    raise RuntimeError("Camera line timing changed after preparation.")
            if self.camera.set_exposure_time(timing.exposure_time) is False:
                raise RuntimeError("Camera rejected the prepared exposure.")
            actual = self.camera.get_exposure_time()
            if (
                isinstance(actual, bool)
                or actual is None
                or not math.isclose(
                    actual, timing.exposure_time, rel_tol=0, abs_tol=1e-12
                )
            ):
                raise RuntimeError("Camera exposure changed after timing preparation.")
            self.current_exposure_time = float(actual)
            return
        self.current_exposure_time = float(channel["camera_exposure_time"]) / 1000
        if (
            self.configuration["experiment"]["CameraParameters"][self.microscope_name][
                "sensor_mode"
            ]
            == "Light-Sheet"
        ):
            (
                self.current_exposure_time,
                camera_line_interval,
                _,
            ) = self.camera.calculate_light_sheet_exposure_time(
                self.current_exposure_time,
                int(
                    self.configuration["experiment"]["CameraParameters"][
                        self.microscope_name
                    ]["number_of_pixels"]
                ),
            )
            self.camera.set_line_interval(camera_line_interval)
            logger.info(f"Camera line interval set to {camera_line_interval}.")
        self.camera.set_exposure_time(self.current_exposure_time)
        logger.info(f"Camera exposure time set to {self.current_exposure_time}.")

    def set_stage_position_cache_policy(self, image_mode: Optional[str] = None) -> None:
        """Set the stage position caching policy.

        Parameters
        ----------
        image_mode : Optional[str], optional
            Imaging mode used to decide whether stage positions are cached. If None,
            the mode is read from the configuration.
        """
        if image_mode is None:
            image_mode = self.configuration["experiment"]["MicroscopeState"][
                "image_mode"
            ]

        self.cache_stage_positions = image_mode in ("z-stack", "customized")
        logger.info(f"Stage position caching: {self.cache_stage_positions} ")

    def move_stage(
        self,
        pos_dict: dict,
        wait_until_done: bool = False,
        update_focus: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Move stage to a position.

        Parameters
        ----------
        pos_dict : dict
            Dictionary of stage positions.
        wait_until_done : bool, optional
            Wait until stage is done moving, by default False
        update_focus : bool, optional
            Update the central focus
        cancel_event : Optional[threading.Event], optional
            Cooperative cancellation signal owned by the calling operation. When set,
            no later stage device is commanded.

        Returns
        -------
        success : bool
            ``True`` if the stage is successfully moved. ``False`` on cancellation or
            device-reported failure.

        Notes
        -----
        A blocking device call cannot be interrupted by the event alone. Callers must
        also issue the hardware stage stop, after which this method observes the event
        before another device can move.
        """

        if _is_movement_cancelled(cancel_event):
            return False

        if self.cache_stage_positions:
            # cache stage positions in z-stack and customized modes.
            self.ask_stage_for_position = False
            for axis_key in pos_dict.keys():
                axis = axis_key[: axis_key.index("_")]
                self.ret_pos_dict[f"{axis}_pos"] = pos_dict[axis_key]
        else:
            self.ask_stage_for_position = True
        if len(pos_dict.keys()) == 1:
            axis_key = list(pos_dict.keys())[0]
            axis = axis_key[: axis_key.index("_")]
            if update_focus and axis == "f":
                self._clear_zero_defocus_focus()
            success = self.stages[axis].move_axis_absolute(
                axis, pos_dict[axis_key], wait_until_done
            )
            return success and not _is_movement_cancelled(cancel_event)

        success = True
        for stage, axes in self.stages_list:
            if _is_movement_cancelled(cancel_event):
                return False
            pos = {
                axis: pos_dict[axis]
                for axis in pos_dict
                if axis[: axis.index("_")] in axes
            }
            if pos:
                success = stage.move_absolute(pos, wait_until_done) and success
                if _is_movement_cancelled(cancel_event):
                    return False

        if update_focus and "f_abs" in pos_dict:
            self._clear_zero_defocus_focus()

        return success

    def stop_stage(self, stopped_stage_ids: Optional[set[int]] = None) -> List[str]:
        """Stop every unique stage device on this microscope.

        Parameters
        ----------
        stopped_stage_ids : Optional[set[int]], optional
            Object IDs of stage devices whose stop has already been attempted. The set
            is updated in place so callers can deduplicate shared devices across
            microscope configurations.

        Returns
        -------
        list[str]
            Error descriptions from failed stop attempts. All remaining unique stages
            are attempted after an error.

        Notes
        -----
        Device IDs are recorded before calling ``stop`` so a failing shared device is
        not repeatedly invoked through another axis or microscope configuration.
        """

        self.ask_stage_for_position = True
        if stopped_stage_ids is None:
            stopped_stage_ids = set()
        errors = []

        for stage, axes in self.stages_list:
            stage_id = id(stage)
            if stage_id in stopped_stage_ids:
                continue
            stopped_stage_ids.add(stage_id)
            try:
                stage.stop()
            except Exception as e:
                logger.exception("Failed to stop stage device")
                errors.append(f"{type(e).__name__}: {e}")

        try:
            position = self.get_stage_position()
        except Exception as e:
            # A failed position refresh must not turn an acknowledged stop into
            # an uncaught exception or publish cached coordinates as fresh.
            logger.exception("Failed to refresh stage position after stop")
            errors.append(f"Position refresh after stop: {type(e).__name__}: {e}")
        else:
            self.central_focus = position.get("f_pos", self.central_focus)
        return errors

    def get_stage_position(self, *, require_fresh: bool = False) -> dict:
        """Get stage position.

        Parameters
        ----------
        require_fresh : bool, optional
            Require a complete, finite reply from every active stage device.
            Bypass the acquisition cache and publish it only after all replies
            validate. Used to anchor relative acquisitions before camera startup.

        Returns
        -------
        stage_position : dict
            Dictionary of stage positions.
        """
        if require_fresh:
            self.ask_stage_for_position = True
            fresh = {}
            for stage, axes in self.stages_list:
                reply = stage.report_position()
                for axis in axes:
                    key = f"{axis}_pos"
                    try:
                        value = float(reply[key])
                        if not isfinite(value):
                            raise ValueError("Nonfinite stage coordinate")
                    except (KeyError, TypeError, ValueError) as error:
                        raise ValueError(
                            f"A fresh, finite {axis} position is required "
                            "for a relative stack"
                        ) from error
                    fresh[key] = value
            self.ret_pos_dict.update(fresh)
            self.ask_stage_for_position = False

        if self.ask_stage_for_position:
            for stage, axes in self.stages_list:
                temp_pos = stage.report_position()
                self.ret_pos_dict.update(temp_pos)
            self.ask_stage_for_position = False

        # Round to 2 decimal places for display purposes
        for key, value in self.ret_pos_dict.items():
            try:
                self.ret_pos_dict[key] = round(value, 2)
            except (TypeError, ValueError, OverflowError) as e:
                logger.error(f"Error rounding {key} position value: {e}")
        return self.ret_pos_dict.copy()

    def move_remote_focus(self, offset: Optional[float] = None) -> None:
        """Move remote focus.

        Parameters
        ----------
        offset : Optional[float], optional
            Offset, by default None
        """
        exposure_times, sweep_times = self.calculate_exposure_sweep_times()
        self.remote_focus.move(exposure_times, sweep_times, offset)

    def update_stage_limits(self, limits_flag: Optional[bool] = None) -> None:
        """Update stage limits.

        Parameters
        ----------
        limits_flag : bool or None, optional
            Enable or disable limits. None refreshes bounds while preserving
            each device's current enforcement state.
        """
        logger.info(f"Stage limits enabled: {limits_flag}")
        self.ask_stage_for_position = True
        stage_configuration = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["stage"]
        for stage, _ in self.stages_list:
            # Saving Advanced Stage parameters replaces the shared mapping.
            # Do not retain a reference to the previous limits dictionary.
            stage.stage_configuration = stage_configuration
            if limits_flag is not None:
                stage.stage_limits = limits_flag
            stage.update_limits()

    def assemble_device_config_lists(
        self, device_name: str, device_name_dict: dict
    ) -> tuple:
        """Assemble device config lists.

        Parameters
        ----------
        device_name : str
            Device name.
        device_name_dict : dict
            Device name dictionary.

        Returns
        -------
        device_config_list : list
            Device configuration list.
        device_name_list : list
            Device name list.
        is_list : bool
            Is list.
        """
        device_config_list = []
        device_name_list = []

        try:
            devices = self.configuration["configuration"]["microscopes"][
                self.microscope_name
            ][device_name]
        except KeyError:
            # if no such device
            return [], [], False

        if isinstance(devices, ListProxy):
            i = 0
            for d in devices:
                device_config_list.append(d)
                if device_name in device_name_dict:
                    device_name_list.append(
                        build_ref_name("_", d[device_name_dict[device_name]])
                    )

                else:
                    device_name_list.append(build_ref_name("_", device_name, i))
                i += 1
            is_list = True

        else:
            device_config_list.append(devices)
            is_list = False

        return device_config_list, device_name_list, is_list

    def load_and_start_devices(
        self,
        device_name: str,
        is_list: bool,
        device_name_list: list,
        device_ref_name: str,
        device_connection: Any,
        name: str,
        i: int,
        plugin_devices: dict,
    ) -> None:
        """Load and start devices.

        Function uses importlib to import the device startup functions and then
        starts the devices. If it is a list, it will start the device at the index i.
        If it is a plugin, it will load the plugin device.

        Parameters
        ----------
        device_name : str
            The name of the device.
        is_list : bool
            Whether the device is a list of devices.
        device_name_list : list
            The list of device names.
        device_ref_name : str
            The reference name of the device.
        device_connection : Any
            The communication instance of the device.
        name : str
            The name of the microscope.
        i : int
            Index.
        plugin_devices : dict
            Plugin Devices

        """

        # Start the devices
        if is_list:
            exec(
                f"self.{device_name}['{device_name_list[i]}'] = "
                f"start_device(name, self.configuration, '{device_name}', "
                f"i, self.is_synthetic, self.daq, plugin_devices)"
            )
            if device_name in device_name_list[i]:
                self.info[device_name_list[i]] = device_ref_name
        else:
            exec(
                f"self.{device_name} = start_device(name, "
                f"self.configuration, '{device_name}', -1, "
                f"self.is_synthetic, self.daq, plugin_devices)"
            )
            self.info[device_name] = device_ref_name

    def terminate(self) -> None:
        """Close hardware explicitly.

        Closes all devices other than plugin devices and deformable mirrors.
        """

        for device in [
            self.camera,
            self.daq,
            self.remote_focus,
            self.shutter,
            self.zoom,
        ]:
            del device

        for key in list(self.filter_wheel.keys()):
            del self.filter_wheel[key]

        for key in list(self.galvo.keys()):
            del self.galvo[key]

        for key in list(self.laser.keys()):
            if isinstance(self.laser[key], SoftwareControlledLaser):
                self.laser[key].close()
            del self.laser[key]

        for stage, _ in self.stages_list:
            del stage

    def run_command(self, command: str, *args) -> None:
        """Run command.

        Parameters
        ----------
        command : str
            Command.
        *args : list
            Variable input arguments.
        """
        logger.info(f"Running Command: {command}, {args}")
        if command == "set_camera_cooling_state":
            if len(args) < 1:
                state = "Off"
            else:
                state = args[0]
                if args[0] not in ("On", "Off"):
                    state = "Off"
            try:
                self.camera.set_cooling(state)
            except Exception as e:
                logger.error(f"Failed to set camera cooling state: {e}")
                self.output_event_queue.put(("camera_temperature", None))
                return
            if state == "On":
                count = 10
            else:
                count = 1
            if getattr(self, "camera_temperature_event", None) is None:
                # Event used to signal when the camera temperature refresh
                # thread should stop.
                self.camera_temperature_event = threading.Event()
            else:
                # stop current thread if it is running
                self.camera_temperature_event.set()
                self.camera_temperature_thread.join()
                self.camera_temperature_event.clear()
            # start a new thread to refresh camera temperature
            self.camera_temperature_thread = threading.Thread(
                target=self._refresh_camera_temperature, args=(count,)
            )
            self.camera_temperature_thread.start()

        elif command == "get_camera_temperature":
            try:
                temperature = self.camera.get_temperature()
                self.output_event_queue.put(("camera_temperature", temperature))
            except Exception as e:
                logger.error(f"Failed to get camera temperature: {e}")
                self.output_event_queue.put(("camera_temperature", None))
        elif command == "stop_refresh_camera_temperature":
            self.stop_refresh_camera_temperature()
        elif command in self.commands:
            result = self.commands[command][1](*args)
            if result:
                device_name = self.commands[command][0]
                self.output_event_queue.put((device_name, result))
        else:
            logger.debug(f"Unknown Command: {command}")

    def _refresh_camera_temperature(self, count: int = 1) -> None:
        """Refresh camera temperature periodically."""
        while not self.camera_temperature_event.is_set() and count > 0:
            try:
                temperature = self.camera.get_temperature()
                self.output_event_queue.put(("camera_temperature", temperature))
            except Exception as e:
                logger.error(f"Failed to get camera temperature: {e}")
                self.output_event_queue.put(("camera_temperature", None))
                return
            time.sleep(1)
            count -= 1

    def stop_refresh_camera_temperature(self) -> None:
        """Stop refreshing camera temperature."""
        if getattr(self, "camera_temperature_event", None):
            self.camera_temperature_event.set()
            camera_temperature_thread = getattr(self, "camera_temperature_thread", None)
            if camera_temperature_thread and camera_temperature_thread.is_alive():
                camera_temperature_thread.join()
