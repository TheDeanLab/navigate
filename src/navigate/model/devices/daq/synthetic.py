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


# Standard Imports
import logging
import time
from threading import Lock
from typing import Any

# Third Party Imports

# Local Imports
from navigate.model.devices.daq.base import DAQBase
from navigate.tools.decorators import log_initialization

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


@log_initialization
class SyntheticDAQ(DAQBase):
    """SyntheticDAQ class for Data Acquisition (DAQ)."""

    def __init__(self, configuration: dict[str, Any]) -> None:
        """Initialize the Synthetic DAQ.

        Parameters
        ----------
        configuration : Dict[str, Any]
            Configuration dictionary.
        """
        super().__init__(configuration)

        #: dict: Configuration dictionary.
        self.configuration = configuration

        #: dict: Camera object.
        self.camera = {}

        #: Lock: Lock for waiting to run.
        self.wait_to_run_lock = Lock()

        #: dict: Analog output tasks.
        self.analog_outputs = {}

        #: bool: Flag for updating analog task.
        self.is_updating_analog_task = False

        #: str: Trigger mode. Self-trigger or external-trigger.
        self.trigger_mode = "self-trigger"

        #: str | None: Channel selected by prepare_acquisition.
        self.current_channel_key: str | None = None

    def __str__(self) -> str:
        """String representation of the class."""
        return "SyntheticDAQ"

    def prepare_acquisition(self, channel_key: str) -> None:
        """Prepare the acquisition.

        Parameters
        ----------
        channel_key : str
            Channel key for current channel.
        """
        self.current_channel_key = channel_key
        self.is_updating_analog_task = False
        if self.wait_to_run_lock.locked():
            self.wait_to_run_lock.release()

    def run_acquisition(self, wait_until_done=True) -> None:
        """Run DAQ Acquisition.

        Run the tasks for triggering, analog and counter outputs.
        The master trigger initiates all other tasks via a shared trigger
        For this to work, all analog output and counter tasks have to be started so that
        they are waiting for the trigger signal.

        Parameters
        ----------
        wait_until_done : bool, optional
            Wait until acquisition is done, by default True.
        """
        # wait if writing analog tasks
        if self.is_updating_analog_task:
            self.wait_to_run_lock.acquire()
            self.wait_to_run_lock.release()
        if wait_until_done:
            self.wait_acquisition_done()

    def wait_acquisition_done(self) -> None:
        """Trigger cameras and wait for the active channel's exposure/readout.

        A real software-triggered camera must finish its sweep before the model
        changes channel settings or issues another trigger. The 10 ms fallback
        keeps standalone synthetic use working before waveforms are calculated.
        """
        if self.trigger_mode == "self-trigger":
            for microscope_name in self.camera:
                self.camera[microscope_name].generate_new_frame()
        active = [
            camera
            for camera in self.camera.values()
            if getattr(camera, "is_acquiring", False)
        ]
        minimum_delay = max(
            (
                getattr(camera, "software_trigger_minimum_delay", 0.01)
                for camera in active
            ),
            default=0.01,
        )
        sweep_time = (self.sweep_times or {}).get(
            self.current_channel_key, minimum_delay
        )
        # USB transport may need longer than a light-sheet sensor sweep. Keep
        # that dead time out of the illumination waveform itself. The margin
        # avoids firing exactly on a device's minimum-ready boundary.
        frame_period = max(
            (
                getattr(camera, "minimum_frame_interval", 0.0)
                for camera in self.camera.values()
                if getattr(camera, "is_acquiring", False)
            ),
            default=0.0,
        )
        time.sleep(max(minimum_delay, sweep_time, frame_period * 1.05))

    def stop_acquisition(self) -> None:
        """Stop Acquisition."""
        pass

    def add_camera(self, microscope_name: str, camera: object) -> None:
        """Connect camera with daq: only in syntheticDAQ.

        Parameters
        ----------
        microscope_name : str
            Name of microscope.
        camera : navigate.model.devices.camera.base.CameraBase
            Camera object.
        """
        self.camera[microscope_name] = camera

    def update_analog_task(self, board_name: str) -> bool:
        """Update the analog task.

        Parameters
        ----------
        board_name : str
            Name of board.

        Returns
        -------
        bool
            True if task is updated, False otherwise.
        """
        # can't update an analog task while updating one.
        if self.is_updating_analog_task:
            return False

        self.wait_to_run_lock.acquire()
        self.is_updating_analog_task = True

        self.is_updating_analog_task = False
        self.wait_to_run_lock.release()
        return True
