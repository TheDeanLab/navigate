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
import logging
import os
from abc import ABC, abstractmethod
from typing import Any, Optional

import numpy as np

# Third Party Imports
import tifffile

# Local Imports
from navigate.config import get_navigate_path
from navigate.config.configuration_schema import SettingSpec
from navigate.model.devices.camera.format import (
    CameraExposureTiming,
    CameraImageFormat,
    CameraSettingCapability,
)
from navigate.model.devices.camera.frame_receipts import FrameReceiptCapabilities
from navigate.model.frame_pipeline import FrameBatch, FrameReceipt, FrameStream
from navigate.tools.decorators import log_initialization

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


@log_initialization
class CameraBase(ABC):
    """Abstract base class for cameras.

    This class provides the interface and common functionality for controlling
    cameras with navigate.
    """

    #: bool: Whether acquisition must confirm exposure timing before planning.
    requires_exposure_confirmation = False

    #: bool: Whether capture must use one exposure configured before camera start.
    requires_idle_exposure = False

    #: float: Minimum software-trigger spacing, in seconds, confirmed before arm.
    #: Drivers may update this cached value for the selected exposure, ROI and
    #: format. SyntheticDAQ applies a 5% margin and respects waveform duration.
    #: Reading this capability must not perform hardware I/O.
    minimum_frame_interval: float = 0.0

    #: float: Compatibility floor for software-trigger pacing, in seconds.
    #: Drivers with validated faster triggering may lower this floor (including
    #: to zero) while supplying minimum_frame_interval. Unknown cameras retain
    #: the legacy 10 ms floor; the slowest active camera governs shared pacing.
    software_trigger_minimum_delay: float = 0.01

    configuration_schema = {
        "flip_x": SettingSpec(
            bool,
            default=False,
            label="Flip X",
            required=False,
            help_text=(
                "Mirror acquired images horizontally before displaying or saving them."
            ),
        ),
        "flip_y": SettingSpec(
            bool,
            default=False,
            label="Flip Y",
            required=False,
            help_text=(
                "Mirror acquired images vertically before displaying or saving them."
            ),
        ),
        "pixel_size_in_microns": SettingSpec(
            float,
            default=6.5,
            label="Pixel Size (µm)",
            help_text=(
                "Physical size of one camera pixel in micrometres. "
                "Use the manufacturer-specified sensor pixel size."
            ),
            minimum=0.0,
            step=0.1,
            required=False,
        ),
    }

    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        *args: Optional[Any],
        **kwargs: Optional[Any],
    ) -> None:
        """Initialize CameraBase class.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope

        Raises
        ------
        NameError
            If microscope name is not in configuration
        """
        if microscope_name not in configuration["configuration"]["microscopes"].keys():
            logger.error(f"Microscope {microscope_name} does not exist.")
            raise NameError(f"Microscope {microscope_name} does not exist.")

        #: str: Name of microscope in configuration
        self.microscope_name = microscope_name

        #: dict: Global configuration of the microscope
        self.configuration = configuration

        #: object: Hardware device to connect to
        self.camera_controller = device_connection

        #: dict: Camera parameters
        self.camera_parameters = self.configuration["configuration"]["microscopes"][
            microscope_name
        ]["camera"]

        #: bool: Whether the camera is currently acquiring
        self.is_acquiring = False

        # Initialize Pixel Information

        #: int: Minimum image width
        self.min_image_width = 4

        #: int: Minimum image height
        self.min_image_height = 4

        #: int: Minimum step size for image width.
        self.step_image_width = 4

        #: int: Minimum step size for image height.
        self.step_image_height = 4

        #: int: Number of pixels in the x direction
        self.x_pixels = 2048

        #: int: Number of pixels in the y direction
        self.y_pixels = 2048

        #: float: minimum exposure time
        self.minimum_exposure_time = 0.001
        self.camera_parameters.setdefault("x_pixels", 2048)
        self.camera_parameters.setdefault("y_pixels", 2048)

        if "pixel_size_in_microns" not in self.camera_parameters:
            self.camera_parameters["pixel_size_in_microns"] = 6.5

        # Supported modes, not all cameras support all modes
        self.camera_parameters["supported_sensor_modes"] = ["Normal", "Light-Sheet"]
        self.camera_parameters["supported_readout_directions"] = [
            "Top-to-Bottom",
            "Bottom-to-Top",
            "Bidirectional",
            "Rev. Bidirectional",
        ]
        self.camera_parameters["supported_trigger_sources"] = ["External"]
        self.camera_parameters["cooling"] = self.camera_parameters.get("cooling", False)

        # Initialize offset and variance maps, if present
        #: np.ndarray: Offset map
        #: np.ndarray: Variance map
        self._offset, self._variance = None, None
        self.get_offset_variance_maps()

    def request_acquisition_stop(self) -> None:
        """Cancel acquisition waits before worker joins, without freeing buffers.

        Backends with pending software commands override this nonblocking hook.
        Final device cleanup remains in close_image_series().
        """

    def get_output_trigger_capabilities(self) -> dict:
        """Return an unavailable timing-output panel for unsupported adapters."""
        return {"supported": False, "connectors": {}, "shared": {}}

    def set_output_triggers(self, settings: dict) -> dict:
        """Reject output settings unless the adapter implements them."""
        raise ValueError("This camera does not support timing-output configuration.")

    def get_advanced_setting_capabilities(self) -> dict[str, CameraSettingCapability]:
        """Return current capabilities without changing camera settings.

        Returns
        -------
        dict[str, CameraSettingCapability]
            Safe fallback for legacy and third-party drivers. Hardware-specific
            adapters override this to report the settings they can apply.
        """
        return {
            "bit_depth": CameraSettingCapability(current_value=self.get_bit_depth()),
            **{
                name: CameraSettingCapability()
                for name in ("scan_speed", "defect_correction", "hot_pixel_correction")
            },
        }

    def get_advanced_setting(self, name: str) -> Any:
        """Return a confirmed setting value, or None for unsupported settings."""
        return (
            self.get_advanced_setting_capabilities()
            .get(name, CameraSettingCapability())
            .current_value
        )

    def set_advanced_setting(self, name: str, value: Any) -> Any:
        """Apply a named idle setting; unsupported adapters reject writes."""
        if name == "bit_depth":
            return self.set_bit_depth(value)
        raise ValueError(f"Unsupported camera setting: {name}")

    def snapshot_advanced_settings(self, setting: Optional[str] = None) -> dict:
        """Capture confirmed settings for an idle model transaction.

        Parameters
        ----------
        setting : str, optional
            Named setting being changed, for mode-specific dependencies.
        """
        return {
            name: capability.current_value
            for name, capability in self.get_advanced_setting_capabilities().items()
            if capability.current_value is not None
        }

    def get_camera_geometry(self) -> dict:
        """Return confirmed mode-dependent ROI limits, if the adapter provides them."""
        return {}

    def validate_advanced_settings(self, previous: dict) -> None:
        """Confirm adapter-specific dependencies after capability refresh.

        Parameters
        ----------
        previous : dict
            Pre-change snapshot identifying dependencies that must remain
            readable. The base adapter has no additional dependencies.
        """
        pass

    def restore_advanced_settings(self, previous: dict) -> None:
        """Restore a transaction snapshot and verify every saved value."""
        for name, value in previous.items():
            if self.get_advanced_setting(name) != value:
                self.set_advanced_setting(name, value)
        if any(
            self.get_advanced_setting(name) != value for name, value in previous.items()
        ):
            raise RuntimeError("Camera restoration readback failed.")

    def get_bit_depth(self) -> Optional[int]:
        """Return meaningful output bits, or None when the driver cannot query them."""
        return None

    def set_bit_depth(self, bit_depth: int) -> int:
        """Apply and read back camera output precision while acquisition is idle.

        Parameters
        ----------
        bit_depth : int
            Requested meaningful output bits.

        Returns
        -------
        int
            Confirmed effective depth, supplied by supporting adapters.

        Raises
        ------
        NotImplementedError
            This driver has not implemented independent bit-depth control.
        """
        raise NotImplementedError(
            "This camera driver does not support bit-depth control."
        )

    def get_image_format(self) -> CameraImageFormat:
        """Return the legacy uint16 array contract without assuming sensor depth."""
        return CameraImageFormat()

    def get_frame_receipt_capabilities(self) -> FrameReceiptCapabilities:
        """Report optional receipt and stable-copy support without guessing."""
        return FrameReceiptCapabilities()

    def arm_frame_receipts(self, stream: FrameStream) -> None:
        """Bind an explicit stream before starting a supported camera capture."""
        raise NotImplementedError(
            "This camera adapter does not support frame receipts."
        )

    def disarm_frame_receipts(self) -> None:
        """Return a stopped supported camera to its legacy frame interface."""
        raise NotImplementedError(
            "This camera adapter does not support frame receipts."
        )

    def get_frame_receipts(self, timeout_ms: int = 0) -> FrameBatch:
        """Poll immutable frame identities and explicit acquisition issues."""
        raise NotImplementedError(
            "This camera adapter does not support frame receipts."
        )

    def copy_frame(self, receipt: FrameReceipt, target: Any) -> None:
        """Copy a verified generation into caller-owned storage, when supported."""
        raise NotImplementedError(
            "This camera adapter has no qualified stable-copy path."
        )

    def __str__(self) -> str:
        """Return string representation of CameraBase."""
        return "CameraBase"

    @abstractmethod
    def get_new_frame(self) -> list[int]:
        """Get a new frame from the camera.

        This abstract method must be implemented by all subclasses.


        Returns
        -------
        frame_ids : list[int]
            New frame ids from the camera.
        """
        return []

    @abstractmethod
    def initialize_image_series(
        self, data_buffer: Optional[list] = None, number_of_frames: int = 100
    ) -> None:
        """Initialize image series and attach the given data_buffer,
        which serves as the destination for incoming images.

        This abstract method must be implemented by all subclasses.

        Parameters
        ----------
        data_buffer :
            List of SharedNDArrays of shape=(self.img_height,
            self.img_width) and dtype="uint16"
            Default is None.
        number_of_frames : int
            Number of frames.  Default is 100.
        """
        self.is_acquiring = True

    @abstractmethod
    def close_image_series(self) -> None:
        """Close image series.

        This abstract method must be implemented by all subclasses.
        """
        self.is_acquiring = False

    @abstractmethod
    def set_line_interval(self, line_interval_time: float) -> bool:
        """Set the camera line interval time.

        This abstract method must be implemented by all subclasses.

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        return True

    @abstractmethod
    def set_exposure_time(self, exposure_time: float) -> bool:
        """Set the camera exposure time."""
        return True

    def confirm_exposure_timing(
        self, exposure_time: float, shutter_width: Optional[int] = None
    ) -> CameraExposureTiming:
        """Confirm requested sweep seconds while idle, restoring hardware afterward.

        Only adapters opting into ``requires_exposure_confirmation`` implement
        this method. ``shutter_width`` supplies Light-Sheet slit width in rows.
        """
        raise NotImplementedError("This camera does not confirm exposure timing.")

    def get_exposure_time(self) -> Optional[float]:
        """Return confirmed row exposure seconds, or None when unavailable."""
        return None

    def get_offset_variance_maps(self) -> Any:
        """Get offset and variance maps from file.

        Returns
        -------
        offset : np.ndarray
            Offset map.
        variance : np.ndarray
            Variance map.

        Raises
        ------
        FileNotFoundError
            If offset or variance map is not found.
        """
        serial_number = self.camera_parameters["hardware"]["serial_number"]
        map_path = os.path.join(get_navigate_path(), "camera_maps")

        def load_map(filename_base: str) -> Optional[np.ndarray]:
            for ext in [".tiff", ".tif"]:
                file_path = os.path.join(map_path, f"{filename_base}{ext}")
                if os.path.exists(file_path):
                    return tifffile.imread(file_path)
            return None

        self._offset = load_map(f"{serial_number}_off")
        self._variance = load_map(f"{serial_number}_var")

        if self._offset is None or self._variance is None:
            logger.info(f"{str(self)}, Offset or variance map not found in {map_path}")
            self._offset, self._variance = None, None

        return self._offset, self._variance

    @property
    def offset(self) -> Any:
        """Return offset map. If not present, load from file.

        Returns
        -------
        offset : np.ndarray
            Offset map.
        """
        if self._offset is None:
            self.get_offset_variance_maps()
        return self._offset

    @property
    def variance(self) -> Any:
        """Return variance map. If not present, load from file.

        Returns
        -------
        variance : np.ndarray
            Variance map.
        """

        if self._variance is None:
            self.get_offset_variance_maps()
        return self._variance

    @abstractmethod
    def set_readout_direction(self, mode: str) -> None:
        """Set HamamatsuOrca readout direction.

        Parameters
        ----------
        mode : str
            'Top-to-Bottom', 'Bottom-to-Top', 'bytrigger', or 'diverge'.
        """
        logger.info(f"Camera readout direction set to: {mode}.")

    @abstractmethod
    def calculate_light_sheet_exposure_time(
        self, full_chip_exposure_time: float, shutter_width: int
    ) -> tuple[float, float, float]:
        """Convert normal mode exposure time to light-sheet mode exposure time.
        Calculate the parameters for an acquisition

        Parameters
        ----------
        full_chip_exposure_time : float
            Normal mode exposure time in seconds.
        shutter_width : int
            Width of light-sheet rolling shutter.

        Returns
        -------
        exposure_time : float
            Light-sheet mode exposure time (s).
        camera_line_interval : float
            HamamatsuOrca line interval duration (s).
        full_chip_exposure time : float
            Full chip exposure time (s).
        """

        camera_line_interval = full_chip_exposure_time / (
            shutter_width + self.y_pixels - 1
        )

        self.camera_parameters["line_interval"] = camera_line_interval

        exposure_time = camera_line_interval * shutter_width
        return exposure_time, camera_line_interval, full_chip_exposure_time

    def close_camera(self) -> None:
        """Close camera."""
        pass

    def get_line_interval(self) -> Optional[float]:
        """Return stored camera line interval.

        Returns
        -------
        line_interval : float
            line interval duration (s).
        """
        return self.camera_parameters.get("line_interval", None)

    @abstractmethod
    def set_ROI(
        self,
        roi_width: int = 2048,
        roi_height: int = 2048,
        center_x: int = 1024,
        center_y: int = 1024,
    ) -> bool:
        """Change the size of the active region on the camera.

        Parameters
        ----------
        roi_width : int
            Width of active camera region.
        roi_height : int
            Height of active camera region.
        center_x : int
            X position of the center of view
        center_y : int
            Y position of the center of view

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        return True

    @abstractmethod
    def set_binning(self, binning: str = "1x1") -> bool:
        """Set the camera binning mode.

        Parameters
        ----------
        binning : str
            Desired binning properties (e.g., '1x1', '2x2', '4x4', '1x2', '2x4')

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        return True

    def set_ROI_and_binning(
        self,
        roi_width: int = 2048,
        roi_height: int = 2048,
        center_x: int = 1024,
        center_y: int = 1024,
        binning: str = "1x1",
    ) -> bool:
        """Change the size of the active region on the camera and set the binning mode.

        Parameters
        ----------
        roi_width : int
            Width of active camera region.
        roi_height : int
            Height of active camera region.
        center_x : int
            X position of the center of view
        center_y : int
            Y position of the center of view
        binning : str
            Desired binning properties (e.g., '1x1', '2x2', '4x4', '8x8', '16x16',
            '1x2', '2x4')

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        # Set ROI
        result = self.set_ROI(roi_width, roi_height, center_x, center_y)
        if not result:
            return False

        # Set Binning
        result = self.set_binning(binning)
        return result

    @abstractmethod
    def set_trigger_mode(self, trigger_source: str = "External") -> None:
        """Set the camera trigger source to external or internal free run mode.

        This abstract method must be implemented by all subclasses.

        Parameters
        ----------
        trigger_source : str
            Trigger source. Options are 'External' or 'Internal'.
        """
        pass

    @abstractmethod
    def set_sensor_mode(self, mode: str) -> None:
        """Set camera sensor mode.

        Parameters
        ----------
        mode : str
            Sensor mode. Options are 'Normal' or 'Light-Sheet'.
        """
        pass

    def set_cooling(self, cooling: str = "Off") -> None:
        """Set camera cooling mode.

        Parameters
        ----------
        cooling : str
            Cooling mode. Options are 'On' or 'Off'.
        """
        if self.camera_parameters["cooling"] is False:
            logger.warning(f"{str(self)} does not support cooling.")
            return

    def get_temperature(self) -> Optional[float]:
        """Get camera cooling temperature.

        Returns
        -------
        temperature : float
            Cooling temperature in Celsius.
        """
        if self.camera_parameters["cooling"] is False:
            logger.warning(f"{str(self)} does not support cooling.")
            return None

    def generate_new_frame(self) -> None:
        pass
