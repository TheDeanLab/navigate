# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.

# Redistribution and use in source and binary forms, with or without
# modification, are permitted for academic and research use only
# (subject to the limitations in the disclaimer below)
# provided that the following conditions are met:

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

#  Standard Imports
import os
import logging
import shutil
import time
import json
from typing import TYPE_CHECKING, Optional
from datetime import datetime
from urllib.parse import quote

# Third Party Imports
import numpy as np
from tifffile import imwrite as tiff_write

# Local imports
import navigate
from navigate.model import data_sources
from navigate.model.concurrency.concurrency_tools import SharedNDArray

if TYPE_CHECKING:
    from navigate.model.frame_pipeline import FrameStream
    from navigate.model.features.indexed_frame_writer import IndexedFrameWriter

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


class ImageWriter:
    """Class for saving acquired data to disk."""

    @staticmethod
    def create_indexed_writer(
        path: str,
        stream: "FrameStream",
        bounds: tuple[int, int, int, int],
        image_shape: tuple[int, int],
        dtype: str,
    ) -> "IndexedFrameWriter":
        """Create opt-in raw Zarr storage for explicitly identified owned frames.

        Parameters
        ----------
        path : str
            New local directory for one stream attempt; existing paths fail.
        stream : FrameStream
            Acquisition, sweep, attempt, and camera identity.
        bounds : tuple of int
            Destination bounds in position, channel, timepoint, z order.
        image_shape : tuple of int
            Confirmed camera image shape in row, column order.
        dtype : str
            Confirmed native pixel dtype.

        Returns
        -------
        IndexedFrameWriter
            Owned-frame sink with explicit destinations and a checkpoint ledger
            contract. This raw format does not claim OME-Zarr/BDV compatibility.
        """
        from navigate.model.features.indexed_frame_writer import IndexedFrameWriter

        return IndexedFrameWriter(path, stream, bounds, image_shape, dtype)

    def __init__(
        self,
        model: "navigate.model.Model",
        microscope_name: str = None,
        data_buffer: list[SharedNDArray] = None,
        sub_dir: str = "",
        image_name: Optional[str] = None,
        saving_flags: Optional[list[bool]] = None,
        saving_config: Optional[dict] = None,
    ):
        """Class for saving acquired data to disk.

        Parameters
        ----------
        model : navigate.model.model.Model
            Navigate Model class for controlling hardware/acquisition.
        data_buffer: [SharedNDArray]
            data_buffer will use model's default data_buffer if it's not specified
        sub_dir : str
            Sub-directory of self.model.configuration['experiment']
            ['Saving']['save_directory'] indicating where to save data
        image_name : Optional[str]
            Name of the image to be saved. If None, a name will be generated
        saving_flags : Optional[list[bool]]
            A list of flags indicating whether to save each frame.
        saving_config : Optional[dict]
            Dictionary of saving configuration
        """

        #: str: Name of the microscope.
        if saving_config is None:
            saving_config = {}

        self.microscope_name = microscope_name

        #: navigate.model.model.Model: Navigate Model class for controlling
        # hardware/acquisition.
        self.model = model

        #: [SharedNDArray]: Data buffer for saving data.
        self.data_buffer = (
            self.model.data_buffer if data_buffer is None else data_buffer
        )

        #: int : Number of frames in the experiment.
        self.number_of_frames = self.model.number_of_frames

        #: array : Array of saving flags
        self.saving_flags = saving_flags

        #: str : Directory for saving data to disk.
        self.save_directory = ""

        #: np.ndarray : Maximum intensity projection image.
        self.mip = None

        #: str : Directory for saving maximum intensity projection images.
        self.mip_directory = ""

        #: str : Sub-directory for saving data to disk.
        self.sub_dir = sub_dir

        #: int : Current time point for saving data.
        self.current_time_point = 0

        #: dict : Dictionary of functions to call for each configuration.
        self.config_table = {
            "signal": {},
            "data": {"main": self.save_image, "cleanup": self.close},
        }

        #: bool: Is 32 vs 64-bit file format.
        self.big_tiff = False

        #: dict: Saving config
        self.saving_config = saving_config

        #: DataSource: Data source
        self.data_source = None

        #: dict: Per-output cursors for format-independent laser metadata.
        self._laser_metadata_cursors: dict[str, tuple] = {}

        # camera flip flags
        if self.microscope_name is None:
            self.microscope_name = self.model.active_microscope_name
        camera_config = self.model.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["camera"]
        self.flip_flags = {
            "x": camera_config.get("flip_x", False),
            "y": camera_config.get("flip_y", False),
        }

        #: int: Disk space check interval in seconds.
        self.disk_space_check_interval = 60

        #: int: Minimum disk space required in bytes.
        self.min_disk_space = 10 * 1024 * 1024 * 1024  # 10 GB

        #: float: Time of last disk space check
        self.last_disk_space_check = 0

        #: bool: Flag to indicate if initialized before
        self.initialized = False
        # initialize saving
        self.initialize_saving(sub_dir, image_name)

        #: bool: Flag to indicate if Model is ASIModel
        self.asi = self.model.asi

        #: bool: Flag to indicate is imaging mode is z-stack
        self.z_stack = self.model.imaging_mode == "z-stack"
        #: int: data_buffer_positions buffer index (e.g. 0 indicates first 100 images)
        if self.asi and self.z_stack:
            self.read_idx = -1
        else:
            self.read_idx = 0

    def save_image(self, frame_ids):
        """Save the data to disk.

        Parameters
        ----------
        frame_ids : list[int]
            Index into self.model.data_buffer.
        """
        # SetCameraParameters pauses the data loop after its current batch has
        # finished, then publishes the new confirmed snapshot before resuming.
        # Read that snapshot once at the batch boundary; never query the camera
        # or label an old file with newly requested GUI settings.
        if frame_ids:
            try:
                self._write_laser_metadata()
                settings = self._read_camera_settings()
                if settings != self._camera_settings:
                    self._start_camera_settings_segment(settings)
            except Exception as error:
                self.model.stop_acquisition = True
                self.model.event_queue.put(
                    ("warning", f"Error - ImageWriter settings metadata: {error}")
                )
                logger.exception("Unable to save acquisition settings metadata")
                try:
                    self.close()
                except Exception:
                    logger.exception(
                        "Unable to flush metadata while closing the image writer"
                    )
                return

        for idx in frame_ids:
            if self.asi and self.z_stack and idx == 0:
                self.read_idx = (self.read_idx + 1) % 20
                logger.info("data_buffer_positions read_idx: %s", self.read_idx)
            if (idx < 0) or (idx > (self.number_of_frames - 1)):
                msg = f"Received invalid index {idx}. Skipping this frame."
                logger.debug(f"Received invalid index: {msg}.")
                continue

            # Check disk space at regular intervals to prevent running out of space
            if (
                time.time() - self.last_disk_space_check
                > self.disk_space_check_interval
            ):
                _, _, free = shutil.disk_usage(self.save_directory)
                logger.info(f"Free Disk Space: {free / 1024 / 1024 / 1024} GB")
                if free < self.min_disk_space:
                    logger.warning("Insufficient Disk Space. Acquisition Terminated")
                    self.close()
                    self.model.stop_acquisition = True
                    self.model.event_queue.put(
                        ("warning", "Insufficient Disk Space. Acquisition Terminated")
                    )
                    return
                self.last_disk_space_check = time.time()

            # check the saving flag
            if self.saving_flags:
                if not self.saving_flags[idx]:
                    continue
                self.saving_flags[idx] = False

            # Identify channel, z, time, and position indices
            c_idx, z_idx, t_idx, p_idx = self.data_source._cztp_indices(
                self.data_source._current_frame, self.data_source.metadata.per_stack
            )

            if c_idx == 0 and z_idx == 0:
                # Initialize MIP array with same number of channels as the data
                self.mip = np.zeros(
                    (
                        int(self.data_source.shape_c),
                        int(self.data_source.shape_y),
                        int(self.data_source.shape_x),
                    ),
                    dtype=self.data_source.dtype,
                )

            # flip image if necessary
            if self.flip_flags["x"] and self.flip_flags["y"]:
                image = self.data_buffer[idx][::-1, ::-1]
            elif self.flip_flags["x"]:
                image = self.data_buffer[idx][:, ::-1]
            elif self.flip_flags["y"]:
                image = self.data_buffer[idx][::-1, :]
            else:
                image = self.data_buffer[idx]
            # Save data to disk
            try:
                start_time = time.time()
                pos_idx = self.read_idx * self.number_of_frames + idx
                self.data_source.write(
                    image,
                    x=self.model.data_buffer_positions[pos_idx][0],
                    y=self.model.data_buffer_positions[pos_idx][1],
                    z=self.model.data_buffer_positions[pos_idx][2],
                    theta=self.model.data_buffer_positions[pos_idx][3],
                    f=self.model.data_buffer_positions[pos_idx][4],
                )
                logger.info(
                    f"C: {c_idx}, Z:{z_idx}, T:{t_idx}, P:{p_idx}, Write Time:"
                    f" {time.time() - start_time}"
                )

                # Update MIP
                self.mip[c_idx, :, :] = np.maximum(self.mip[c_idx, :, :], image)

                # Save the MIP
                if (c_idx == self.data_source.shape_c - 1) and (
                    z_idx == self.data_source.shape_z - 1
                ):
                    self.save_mip(p_idx, t_idx)
            except Exception as e:
                from traceback import format_exc

                # Close the image, stop the acquisition, log error, and notify user.
                self.close()
                self.model.stop_acquisition = True
                self.model.event_queue.put(
                    ("warning", f"Error - ImageWriter: {format_exc()}")
                )
                logger.debug(f"Error - ImageWriter: {e}")
                return

    def save_mip(self, p_idx: int, t_idx: int) -> None:
        """Save the maximum intensity projection image to disk as an 8-bit tiff."""
        for c_save_idx in range(self.data_source.shape_c):

            p = str(p_idx).zfill(4)
            c = str(c_save_idx).zfill(2)
            t = str(t_idx).zfill(6)
            mip_name = f"P{p}_CH{c}_{t}.tiff"

            # Scale to 8-bit for display
            mip = self.mip[c_save_idx, :, :]
            min_val = mip.min()
            max_val = mip.max()
            if max_val > min_val:
                mip_8bit = ((mip - min_val) / (max_val - min_val) * 255).astype(
                    np.uint8
                )
            else:
                mip_8bit = np.zeros_like(mip, dtype=np.uint8)

            tiff_write(
                os.path.join(self.mip_directory, mip_name),
                mip_8bit,
            )

    def generate_image_name(self, current_channel, ext=".tif"):
        """Generates a string for the filename, e.g., CH00_000000.tif.

        Parameters
        ----------
        current_channel : int
            Index into self.model.configuration['experiment']
            ['MicroscopeState']['channels']
            of saved color channel.

        ext : str
            File extension, e.g., '.tif'

        Returns
        -------
        str
            File name, e.g., CH00_000000.tif
        """
        image_name = (
            "CH0"
            + str(current_channel)
            + "_"
            + str(self.current_time_point).zfill(6)
            + ext
        )
        self.current_time_point += 1
        return image_name

    def close(self) -> None:
        """Close the data source we are writing to."""
        if getattr(self, "_closed", False):
            return
        try:
            self._write_laser_metadata()
        finally:
            self._closed = True
            if self.data_source is not None:
                self.data_source.close()

    def _write_laser_metadata(self) -> None:
        """Append pending setting records, including failures, to a JSONL sidecar."""
        if getattr(self, "_closed", False):
            return
        reader = getattr(self.model, "get_laser_settings_metadata", None)
        if not callable(reader) or not self.save_directory:
            return
        path = os.path.join(
            self.save_directory,
            f"laser-settings-{quote(self.microscope_name, safe='')}.jsonl",
        )
        cursor = self._laser_metadata_cursors.get(path, ("", 0))
        result = reader(self.microscope_name, cursor)
        # Legacy plugins and lightweight models may not expose laser metadata.
        if not isinstance(result, tuple) or len(result) != 2:
            return
        next_cursor, records = result
        if records:
            with open(path, "a", encoding="utf-8") as stream:
                for record in records:
                    stream.write(json.dumps(record, allow_nan=False) + "\n")
        self._laser_metadata_cursors[path] = next_cursor

    def calculate_and_check_disk_space(self):
        """Estimate the size of the data that will be written to disk, and confirm
        that sufficient disk space is available. Also evaluates whether
        big-tiff or tiff is needed. Tiff file formats were designed for 32-bit
        operating systems, whereas big-tiff was designed for 64-bit operating systems.

        Uses the confirmed storage dtype, without compression."""

        self.last_disk_space_check = time.time()
        # Return disk usage statistics in bytes
        _, _, free = shutil.disk_usage(self.save_directory)
        logger.info(f"Free Disk Space: {free}")

        # Calculate the size in bytes.
        image_size = self.data_source.nbytes
        logger.info(f"Anticipated Image Size: {image_size}")

        # Confirm that there is enough disk space to save the data.
        if free < image_size:
            logger.debug("Image Writer: Insufficient Disk Space Estimated.")
            self.model.stop_acquisition = True
            self.model.event_queue.put(
                ("warning", "Insufficient Disk Space. Acquisition Terminated")
            )
            return

        # TIFF vs Big-TIFF Comparison
        if (self.file_type == "TIFF") or (self.file_type == "OME-TIFF"):
            if image_size > 2**32:
                self.data_source.set_bigtiff(True)
                logger.info("Big-TIFF Format Selected.")
            else:
                self.data_source.set_bigtiff(False)

    def get_saving_file_name(self, sub_dir="", image_name=None):
        self.sub_dir = sub_dir
        # create the save directory if it doesn't already exist
        self.save_directory = os.path.join(
            self.model.configuration["experiment"]["Saving"]["save_directory"],
            self.sub_dir,
        )
        logger.info(f"Save Directory: {self.save_directory}")
        if not os.path.exists(self.save_directory):
            try:
                os.makedirs(self.save_directory)
                logger.debug(f"Save Directory Created - {self.save_directory}")
            except (PermissionError, OSError, FileNotFoundError):
                logger.debug(f"Unable to Create Save Directory - {self.save_directory}")
                self.model.stop_acquisition = True
                self.model.event_queue.put(
                    "warning",
                    "Unable to Create Save Directory. Acquisition Terminated",
                )
                return
        elif self.initialized:
            # If the directory already exists, add a timestamp to the directory name
            current_time = datetime.now().strftime("%H-%M-%S")
            return self.get_saving_file_name(f"{sub_dir}-{current_time}", image_name)

        # Set up the file name and path in the save directory
        #: str : File type for saving data.
        self.file_type = self.model.configuration["experiment"]["Saving"]["file_type"]
        logger.info(f"Saving Data as File Type: {self.file_type}")

        current_channel = self.model.active_microscope.current_channel
        ext = "." + self.file_type.lower().replace(" ", ".").replace("-", ".")
        if image_name is None:
            image_name = self.generate_image_name(current_channel, ext=ext)
        file_name = os.path.join(self.save_directory, image_name)

        return file_name

    def _read_camera_settings(self) -> dict:
        """Copy the model's confirmed acquisition snapshot without SDK reads."""
        read_settings = getattr(self.model, "get_camera_settings_metadata", None)
        return (
            dict(read_settings(self.microscope_name) or {})
            if callable(read_settings)
            else {}
        )

    def _start_camera_settings_segment(self, settings: dict) -> None:
        """Start an unused numbered directory for a new confirmed snapshot.

        Parameters
        ----------
        settings : dict
            Confirmed camera settings for the next batch, including an empty
            snapshot when settings are unknown.
        """
        while True:
            self._camera_settings_segment += 1
            sub_dir = os.path.join(
                self._camera_settings_base_sub_dir,
                f"camera-settings-{self._camera_settings_segment:03d}",
            )
            path = os.path.join(
                self.model.configuration["experiment"]["Saving"]["save_directory"],
                sub_dir,
            )
            if not os.path.lexists(path):
                break
        self._initialize_saving(sub_dir, self._segment_image_name, settings)

    def initialize_saving(
        self, sub_dir: str = "", image_name: Optional[str] = None
    ) -> None:
        """Initialize an output location and its camera-settings segments.

        Parameters
        ----------
        sub_dir : str
            Output subdirectory within the experiment's save directory.
        image_name : str, optional
            File name to retain in subsequent camera-settings segments.
        """
        self._initialize_saving(sub_dir, image_name, self._read_camera_settings())
        self._camera_settings_base_sub_dir = self.sub_dir
        self._camera_settings_segment = 0
        self._segment_image_name = image_name

    def _initialize_saving(
        self, sub_dir: str, image_name: Optional[str], settings: dict
    ) -> None:
        """Open a fresh data source with the supplied confirmed snapshot.

        Parameters
        ----------
        sub_dir : str
            Output subdirectory within the experiment's save directory.
        image_name : str, optional
            Output file name, or None to generate one.
        settings : dict
            Confirmed camera settings for this output location.
        """

        if self.data_source is not None:
            self.data_source.close()
            self.data_source = None

        self.current_time_point = 0
        self.mip = None

        file_name = self.get_saving_file_name(sub_dir, image_name)

        # create the MIP directory if it doesn't already exist
        self.mip_directory = os.path.join(self.save_directory, "MIP")
        if not os.path.exists(self.mip_directory):
            try:
                os.makedirs(self.mip_directory)
                logger.debug(f"MIP Directory Created - {self.mip_directory}")
            except (PermissionError, OSError, FileNotFoundError):
                logger.debug(f"Unable to Create MIP Directory - {self.mip_directory}")
                self.model.stop_acquisition = True
                self.model.event_queue.put(
                    "warning",
                    "Unable to create MIP Directory. Acquisition Terminated.",
                )
                return

        # Initialize data source, pointing to the new file name
        #: navigate.model.data_sources.DataSource : Data source for saving data to disk.
        self.data_source = data_sources.get_data_source(self.file_type)(
            file_name=file_name,
        )
        self._closed = False

        # Pass experiment and configuration to metadata
        self.data_source.set_metadata_from_configuration_experiment(
            self.model.configuration, self.microscope_name
        )

        self.data_source.set_metadata(self.saving_config)
        image_format = self.model.get_camera_image_format(self.microscope_name)
        if any(
            frame.dtype != np.dtype(image_format.dtype) for frame in self.data_buffer
        ):
            raise ValueError(
                "Saving buffer does not match the confirmed camera format."
            )
        self.data_source.set_image_format(image_format)
        self.data_source.set_camera_settings(settings)
        self._camera_settings = dict(settings)
        self._write_laser_metadata()

        # Make sure that there is enough disk space to save the data.
        self.calculate_and_check_disk_space()

        self.initialized = True
