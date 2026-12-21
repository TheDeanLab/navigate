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
import threading
import math
import re
import time
import logging

import serial

# Third Party Imports
from serial import SerialException
from serial import SerialTimeoutException
from serial import EIGHTBITS
from serial import PARITY_NONE
from serial import STOPBITS_ONE
from serial.tools import list_ports

# Local Imports
from navigate.model.devices.APIs.asi.asi_scan import ASIScanMixin
from navigate.model.devices.APIs.asi.scan_protocol import ScanError, number_assignment

# Logging setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)

#: float: Minimum wait time between serial commands [seconds]
WAIT_TIME = 0.05


class ASIException(Exception):
    """
    Exception raised when error code from ASI Console is received.

    Attributes:
        - command: error code received from ASI Console
    """

    def __init__(self, code: str) -> None:
        """Initialize the ASIException class
        Parameters
        ----------
        code : str
            Error code received from ASI Console
        """

        #: dict: Dictionary of error codes and their corresponding error messages
        self.error_codes = {
            ":N-1": "Unknown Command (Not Issued in ASI stage(TG-1000/MS2000/MFC2000))",
            ":N-2": "Unrecognized Axis Parameter (valid axes are dependent on the "
            "controller)",
            ":N-3": "Missing parameters (command received requires an axis parameter "
            "such as x=1234)",
            ":N-4": "Parameter Out of Range",
            ":N-5": "Operation failed",
            ":N-6": "Undefined Error (command is incorrect, but the controller does "
            "not know exactly why.",
            ":N-7": "Invalid Card Address",
            ":N-21": "Serial Command halted by the HALT command",
        }
        #: str: Error code received from ASI Console
        self.code = code

        #: str: Error message
        try:
            self.message = self.error_codes[code]
        except KeyError:
            # if the exception is not a standard ASI Error Code:
            self.message = code

        # Gets the proper message based on error code received.
        super().__init__(self.message)
        # Sends message to base exception constructor for python purposes

    def __str__(self) -> str:
        """Overrides base Exception string to be displayed
        in traceback"""
        return f"{self.code} -> {self.message}"


class TigerController(ASIScanMixin):
    """Tiger Controller class"""

    scan_family = "tiger"

    def __init__(self, com_port: str, baud_rate: int, verbose: bool = False) -> None:
        """Initialize the Tiger Controller class


        Parameters
        ----------
        com_port : str
            COM port of the Tiger Controller
        baud_rate : int
            Baud rate of the Tiger Controller
        verbose : bool
            If True, will print out messages to the console

        """
        #: Serial: Serial port object
        self.serial = serial.Serial()

        #: str: COM port of the Tiger Controller
        self.com_port = com_port

        #: int: Baud rate of the Tiger Controller
        self.baud_rate = baud_rate

        #: bool: If True, will print out messages to the console
        self.verbose = verbose

        #: list[str]: Default axes sequence of the Tiger Controller
        self.default_axes_sequence = None
        #: dict: Firmware axis types distinguish motors from piezos and mirrors.
        self.axis_types: dict[str, str] = {}

        #: list[float]: Maximum speeds of the Tiger Controller
        self._max_speeds = None

        #: threading.Event: Event to indicate if it is safe to write to the serial port
        self.safe_to_write = threading.Event()

        #: threading.Event.set(): Set the safe_to_write event
        self.safe_to_write.set()

        #: threading.Lock: Exclusive ownership of a complete command/reply pair.
        self._transaction_lock = threading.Lock()
        self._transaction_admission_lock = threading.Lock()
        self._transaction_waiters = 0
        #: int | None: Thread awaiting the reply to its command.
        self._transaction_owner: int | None = None
        super().__init__(self.serial)

        #: float: Last time a command was sent to the Tiger Controller
        self._last_cmd_send_time = time.perf_counter()

        #: float: Time before control loop starts in order to sync galvos
        self.start_delay = 0.0

    @staticmethod
    def scan_ports() -> list[str]:
        """Scans for available COM ports

        Returns a sorted list of COM ports.

        Returns
        -------
        list[str]
            Sorted list of COM ports
        """
        # ListPortInfo provides natural ordering for both COM10 and ttyUSB10.
        return [port.device for port in sorted(list_ports.comports())]

    def connect_to_serial(
        self,
        rx_size: int = 12800,
        tx_size: int = 12800,
        read_timeout: int = 1,
        write_timeout: int = 1,
    ) -> None:
        """
        Connect to the serial port.

        Parameters
        ----------
        rx_size : int
            Size of the rx buffer
        tx_size : int
            Size of the tx buffer
        read_timeout : int
            Read timeout in seconds
        write_timeout : int
            Write timeout in seconds
        """
        self.serial.port = self.com_port
        self.serial.baudrate = self.baud_rate
        self.serial.parity = PARITY_NONE
        self.serial.bytesize = EIGHTBITS
        self.serial.stopbits = STOPBITS_ONE
        self.serial.xonoff = False
        self.serial.rtscts = False
        self.serial.dsrdtr = False
        self.serial.write_timeout = write_timeout
        self.serial.timeout = read_timeout

        # try to open the serial port
        try:
            self.serial.open()
        except SerialException:
            self.report_to_console(
                f"SerialException: can't connect to {self.com_port} at "
                f"{self.baud_rate}!"
            )

        if self.is_open():
            # PySerial exposes this only on Windows, and requires an open port.
            if hasattr(self.serial, "set_buffer_size"):
                self.serial.set_buffer_size(rx_size, tx_size)

            # clear the rx and tx buffers
            self.serial.reset_input_buffer()
            self.serial.reset_output_buffer()
            # report connection status to user
            self.report_to_console("Connected to the serial port.")
            self.report_to_console(
                f"Serial port = {self.com_port} :: Baud rate = {self.baud_rate}"
            )

            #: list[str]: Default axes sequence of the Tiger Controller
            self.default_axes_sequence = self.get_default_motor_axis_sequence()

    def get_default_motor_axis_sequence(self) -> list[str]:
        """Get the default motor axis sequence from the ASI device

        Returns XYMotor, ZMotor, Theta, and piezo axes. Excludes slave axes,
        filter wheels, and logic cards from the position-query sequence.

        Returns
        -------
        list[str]
            Default motor axis sequence
        """
        self.send_command("BU X")
        response = self.read_response()
        lines = response.split("\r")
        motor_axes, axis_types = [], []
        for line in lines:
            if line.startswith("Motor Axes:"):
                motor_axes = line.split("Motor Axes:")[1].split()
            if line.startswith("Axis Types:"):
                axis_types = line.split("Axis Types:")[1].split()

        if len(motor_axes) == 0 or len(axis_types) == 0:
            raise ASIException(":N-5")

        if len(motor_axes) != len(axis_types):
            raise ASIException(":N-5")

        self.axis_types = dict(zip(motor_axes, axis_types))
        for i in range(len(axis_types) - 1, -1, -1):
            if axis_types[i] not in ["x", "z", "t", "p"]:
                motor_axes.pop(i)
        return motor_axes

    ##### TODO: Modify to accept dictionaries and send a single command for all axes
    def set_feedback_alignment(self, axis: str, aa: float) -> None:
        """Set the stage feedback alignment.

        Adjusts the drive strength by writing to a non-volatile on-board
        potentiometer. Normally done once at the factory (to a very conservative
        value) and never adjusted again. If the AA is off, the stage may be sluggish
        (too low) or it may oscillate, buzz, or sound like it's grinding (too high).
        After changing the AA value the AZERO command should be run until zeroed.

        To optimize stage performance a high AA is desirable, but too high and there
        are big problems. AA can be increased until oscillations occur and then
        decreased by 1 or 2 as described at the page on tuning stages to minimize
        move time.

        Parameters
        ----------
        axis : str
            Stage axis
        aa : float
            Hardware potentiometer value
        """
        self.send_command(f"AA {axis}={aa}\r")
        self.read_response()
        self.send_command(f"AZ {axis}\r")
        self.read_response()

    def set_backlash(self, axis: str, val: float) -> None:
        """Enable/disable stage backlash correction.

        This command sets (or displays) the amount of distance in millimeters of the
        anti-backlash move which absorbs the lash in the axis' gearing at the end of
        commanded moves1). This behind-the-scenes move ensures that the controller
        approaches the final target from the same direction, which improves
        repeatability when using rotary encoders. A value of zero (0) disables the
        anti-backlash algorithm for that axis. The default value depends on motor
        build but is 0.04 for most common 4 TPI leadscrew pitch with rotary encoder,
        0.01 for most common 16 TPI leadscrew pitch, and 0.02 for the x-axis of
        scan-optimized stages. For linear encoders a backlash move is not necessary
        and there is no reason to change the setting from the default value of zero (
        0). Moves with manual input devices (joystick or knobs) do not have any
        anti-backlash move.

        Parameters
        ----------
        axis : str
            Stage axis
        val : float
            Distance of anti-backlash motion [mm]
        """
        self.send_command(f"B {axis}={val:.7f}\r")
        self.read_response()

    def set_finishing_accuracy(self, axis: str, ac: float) -> None:
        """Set the stage finishing accuracy.

        This command sets/displays the Finish Error setting, which controls when the
        motor algorithm routines will turn off. The setting controls the crossover
        position error (in millimeters) between the target and position at which the
        controller will stop attempting to move the stage closer to achieve the ideal
        position=target. This is value also determines the maximum error allowable
        before a move is considered complete. This value is by default set to the
        value of the smallest move step size according to the encoder resolution,
        but many applications do not require such tight landing tolerance.

        Parameters
        ----------
        axis : str
            Stage axis
        ac : float
            Position error [mm]
        """
        self.send_command(f"PC {axis}={ac:.7f}\r")
        self.read_response()

    def set_error(self, axis: str, ac: float) -> None:
        """Set the stage drift error

        This command sets the Drift Error setting. This setting controls the
        crossover position error (in millimeters) between the target and position at
        which the controller considers an axis to be too far out of position when
        resting. When this limit is reached, the controller will re-attempt to move
        the axis back within the Finish Error (PC) limit. The current value for this
        setting can be viewed using the INFO command or by placing a ? after the axis
        name. Entries of zero value, e.g., ERROR X=0 are ignored.

        Parameters
        ----------
        axis : str
            Stage axis
        ac : float
            Position error [mm]
        """
        self.send_command(f"E {axis}={ac:.7f}\r")
        self.read_response()

    ##### END TODO #####

    def disconnect_from_serial(self) -> None:
        """Disconnect from the serial port if it's open."""
        if self.is_open():
            self.serial.close()
            self.report_to_console("Disconnected from the serial port.")

    def is_open(self) -> bool:
        """Returns True if the serial port exists and is open.

        Returns
        -------
        bool
            True if the serial port exists and is open
        """
        # short circuits if serial port is None
        return self.serial and self.serial.is_open

    def report_to_console(self, message: str) -> None:
        """Print message to the output device, usually the console.

        Parameters
        ----------
        message : str
            Message to print to the output device
        """
        # useful if we want to output data to something other than the console
        # (ui element etc)
        if self.verbose:
            print(message)

    def _begin_transaction(self) -> None:
        """Reserve the serial connection until this thread consumes its reply."""
        with self._transaction_admission_lock:
            self._transaction_waiters += 1
        try:
            self._transaction_lock.acquire()
        finally:
            with self._transaction_admission_lock:
                self._transaction_waiters -= 1
        self._transaction_owner = threading.get_ident()
        self.safe_to_write.clear()

    def try_position_readback(self, axes: list[str]) -> "dict[str, float] | None":
        """Attempt one bounded WHERE transaction without delaying queued commands.

        Parameters
        ----------
        axes : list[str]
            Physical axes to read together, in the controller's known order.

        Returns
        -------
        dict or None
            Confirmed coordinates in ASI units, or None for a busy connection or
            unsupported timeout/axis configuration. Invalid replies raise instead
            of returning cached coordinates. Existing serial timeouts are preserved.
        """
        if not self.default_axes_sequence or not axes:
            return None
        ordered = [axis for axis in self.default_axes_sequence if axis in axes]
        if set(ordered) != set(axes):
            return None
        with self._transaction_admission_lock:
            if self._transaction_waiters or not self._transaction_lock.acquire(False):
                return None
        self._transaction_owner = threading.get_ident()
        self.safe_to_write.clear()
        try:
            # Never alter the timeout of a connection shared with other devices.
            # One read plus one write is bounded by two seconds with these limits.
            for timeout in (self.serial.timeout, self.serial.write_timeout):
                if not isinstance(timeout, (int, float)) or not 0 < timeout <= 1:
                    return None
            self.serial.reset_input_buffer()
            command = f"WHERE {' '.join(ordered)}\r".encode("ascii")
            if self.serial.write(command) != len(command):
                raise ASIException("Incomplete position query write")
            response = self.serial.read_until(b"\n", 256)
            if not response.endswith(b"\n"):
                raise ASIException("Incomplete position query reply")
            fields = response.decode("ascii").split()
            if len(fields) != len(ordered) + 1 or fields[0] != ":A":
                raise ASIException("Invalid position query reply")
            positions = dict(zip(ordered, map(float, fields[1:])))
            if not all(math.isfinite(value) for value in positions.values()):
                raise ASIException("Nonfinite position query reply")
            return positions
        finally:
            self._end_transaction()

    def _end_transaction(self) -> None:
        """Release a completed or failed transaction, including waiting callers."""
        self._transaction_owner = None
        self.safe_to_write.set()
        self._transaction_lock.release()

    def send_command(self, cmd: str, *, strict: bool = False) -> None:
        """Send a serial command to the device.

        Parameters
        ----------
        cmd : str
            Serial command to send to the device
        strict : bool, optional
            Propagate write timeouts for checked illumination operations.

        Notes
        -----
        The calling thread must consume the reply with ``read_response`` before
        sending another command. An Event cannot enforce this ownership: waking
        multiple waiters lets them all pass ``wait`` before one clears it.
        """
        self._begin_transaction()
        try:
            # Buffer operations belong to the transaction, too: they must not
            # discard another thread's pending response.
            try:
                self._guard_scan_mutation(cmd)
            except ScanError as error:
                # Preserve the exception contract of legacy stage/device callers.
                raise ASIException(str(error)) from error
            self.serial.read_all()
            self.serial.reset_input_buffer()
            self.serial.reset_output_buffer()
            self.report_to_console(cmd)
            command = bytes(f"{cmd}\r", encoding="ascii")
            try:
                self.serial.write(command)
            except SerialTimeoutException as e:
                if strict:
                    raise
                print(f"Tiger Controller -- SerialTimeoutException: {e}")
        except BaseException:
            self._end_transaction()
            raise

    def read_response(self) -> str:
        """Read a line from the serial response.

        Returns
        -------
        str
            Response from the serial port
        """
        # Preserve standalone reads while preventing them from consuming a
        # response owned by another thread.
        if self._transaction_owner != threading.get_ident():
            self._begin_transaction()
        try:
            response = self.serial.readline()
        finally:
            self._end_transaction()

        try:
            response = response.decode(encoding="ascii")
        except UnicodeDecodeError:
            """
            Low-Frequency Serial Communication error:
            utf-8' codec can't decode byte 0x8c in position 0:
            invalid start byte
            """
            return ""

        # Remove leading and trailing empty spaces
        response = response.strip()
        self.report_to_console(f"Received Response: {response}")
        if response.startswith(":N"):
            logger.error(f"{str(self)}, Error code received: {response}")
            raise ASIException(response)
        return response  # in case we want to read the response

    def moverel(self, x: int = 0, y: int = 0, z: int = 0) -> None:
        """Move the stage with a relative move on multiple axes.

        Parameters
        ----------
        x : int
            Relative move on the x-axis
        y : int
            Relative move on the y-axis
        z : int
            Relative move on the z-axis
        """
        self.send_command(f"MOVREL X={x} Y={y} Z={z}\r")
        self.read_response()

    def moverel_axis(self, axis: str, distance: float) -> None:
        """Move the stage with a relative move on one axis

        Parameters
        ----------
        axis : str
            Stage axis
        distance : float
            Relative move distance
        """
        self.send_command(f"MOVREL {axis}={round(distance, 6)}\r")
        self.read_response()

    def move(self, pos_dict) -> None:
        """Move the stage with an absolute move on multiple axes

        Parameters
        ----------
        pos_dict : dict
            Dictionary of the form {axis: position}
        """
        pos_str = " ".join(
            [f"{axis}={round(pos, 6)}" for axis, pos in pos_dict.items()]
        )
        self.send_command(f"MOVE {pos_str}\r")
        self.read_response()

    def move_axis(self, axis: str, distance: float) -> None:
        """Move the stage with an absolute move on one axis

        Parameters
        ----------
        axis : str
            Stage axis
        distance : float
            Absolute move distance
        """
        self.send_command(f"MOVE {axis}={round(distance, 6)}\r")
        self.read_response()

    def set_max_speed(self, axis: str, speed: float) -> None:
        """Set the speed on a specific axis. Speed is in mm/s.

        Parameters
        ----------
        axis : str
            Stage axis
        speed : float
            Speed in mm/s
        """
        self.send_command(f"SPEED {axis}={speed}\r")
        self.read_response()

    def get_axis_position(self, axis: str) -> int:
        """Return the position of the stage in ASI units (tenths of microns).

        Parameters
        ----------
        axis : str
            Stage axis
        Returns
        -------
        int
            Position of the stage in ASI units
        """
        self.send_command(f"WHERE {axis}\r")
        response = self.read_response()
        # try:
        pos = float(response.split(" ")[1])
        # except:
        #     pos = float('Inf')
        return pos

    def get_axis_position_um(self, axis: str) -> float:
        """Return the position of the stage in microns.

        Parameters
        ----------
        axis : str
            Stage axis
        Returns
        -------
        float
            Position of the stage in microns
        """
        self.send_command(f"WHERE {axis}\r")
        response = self.read_response()
        return float(response.split(" ")[1]) / 10.0

    def get_position(self, axes: list[str]) -> dict:
        """Return current stage position in ASI units.

        If default axes sequence has gotten from the ASI device,
        then it will ask the device all the position in one command,
        else it will ask each axis position one by one.

        WATCH OUT! This will return the positions in the order
        of the underlying hardware no matter what order the axes
        are passed in.

        See https://asiimaging.com/docs/products/serial_commands#commandwhere_w

        Parameters
        ----------
        axes : list[str]
            List of axes to query

        Returns
        -------
        dictionary:
             {axis: position}
        """
        if self.default_axes_sequence:
            cmd = f"WHERE {' '.join(axes)}\r"
            self.send_command(cmd)
            response = self.read_response()

            # return response.split(" ")[1:-1]
            pos = response.split(" ")
            axes_seq = list(
                filter(
                    lambda axis: axis if axis in axes else False,
                    self.default_axes_sequence,
                )
            )
            # return {axis: float(pos[1 + i]) for i, axis in enumerate(axes_seq)}
            axis_dict = {}
            for i, axis in enumerate(axes_seq):
                try:
                    axis_dict[axis] = float(pos[1 + i])
                except (ValueError, IndexError):
                    # Report position failed. Don't crash, we can try again.
                    pass
            return axis_dict
        else:
            result = {}
            for axis in axes:
                result[axis] = self.get_axis_position(axis)
            return result

    # Utility Functions

    def is_axis_busy(self, axis: str) -> bool:
        """Returns True if the axis is busy.

        Parameters
        ----------
        axis : str
            Stage axis
        Returns
        -------
        bool
            True if the axis is busy
        """
        self.send_command(f"RS {axis}?\r")
        res = self.read_response()
        return "B" in res

    def is_device_busy(self) -> bool:
        """Returns True if any axis is busy.

        Returns
        -------
        bool
            True if any axis is busy
        """
        self.send_command("/")
        res = self.read_response()
        return "B" in res

    def wait_for_device(self, timeout: float = 1.75) -> None:
        """Waits for the all motors to stop moving.

        timeout : float
            Timeout in seconds. Default is 1.75 seconds.
        """
        if self.verbose:
            print("Waiting for device...")
        busy = self.is_device_busy()
        waiting_time = 0.0

        while busy:
            waiting_time += WAIT_TIME
            if waiting_time >= timeout:
                break
            time.sleep(WAIT_TIME)
            busy = self.is_device_busy()

        if self.verbose:
            print(f"Waited {waiting_time:.2f} s")

    def stop(self) -> None:
        """Stop all stage movement immediately"""

        self.send_command("HALT")
        self.read_response()
        if self.verbose:
            print("ASI Stages stopped successfully")

    def velocity_limits(self, motor: str) -> "tuple[float, float | None, str]":
        """Read one speed increment and any previously measured speed ceiling.

        The ASI maximum-speed probe changes settings. Only use results already
        obtained at startup. MFC's legacy cache uses a different scale.
        """
        step, maximum, note = 0.000001, None, ""
        if self._max_speeds and self.scan_family != "mfc":
            axes = [a for a in self.default_axes_sequence if a != "P"]
            if len(axes) == len(self._max_speeds) and motor in axes:
                maximum = self._max_speeds[axes.index(motor)]
        try:
            info = self._scan_exchange(f"INFO {motor}", multiline=True)
        except ScanError as error:
            if not str(error).startswith(":N"):
                raise
            return step, maximum, note
        # Keep the full increment until the final SPEED command. Rounding each
        # step to six places accumulates error over thousands of encoder counts.
        speed = re.search(r"Run Speed\s*:\s*(\d+(?:\.\d+)?)\s*\[S\]", info)
        counts = re.search(r"vmax_enc\*(\d+)\s*:\s*(\d+)", info)
        if speed and counts and int(counts[2]) and float(speed[1]) > 0:
            run_speed, ticks = float(speed[1]), int(counts[2])
            step = run_speed / ticks
            # INFO often prints fewer digits than SPEED?. Prefer the servo
            # timing and encoder scale when they agree with that display.
            loop = re.search(r"Servo Lp Time\s*:\s*(\d+(?:\.\d+)?)\s*ms", info)
            encoder = re.search(r"Enc Cnts/mm\s*:\s*(\d+(?:\.\d+)?)", info)
            if loop and encoder:
                scale = float(loop[1]) * float(encoder[1]) * int(counts[1])
                decimals = len(speed[1].partition(".")[2])
                if scale > 0 and round(1000 * ticks / scale, decimals) == run_speed:
                    step = 1000 / scale
        limit = re.search(r"Limits Status:\s*([UL])\b", info)
        if limit:
            side = "upper" if limit[1] == "U" else "lower"
            note = f"{motor} {side} limit active."
        return step, maximum, note

    def set_speed(self, speed_dict: dict) -> None:
        """Set speed

        Parameters
        ----------
        speed_dict : dict
            Dictionary of the form {axis: speed}
        """
        axes = " ".join([f"{x}={round(v, 6)}" for x, v in speed_dict.items()])
        self.send_command(f"S {axes}")
        self.read_response()

    def set_speed_as_percent_max(self, pct: float) -> None:
        """Set speed as a percentage of the maximum speed

        Parameters
        ----------
        pct : float
            Percentage of the maximum speed
        """
        local_axes_sequence = [
            axis for axis in self.default_axes_sequence if axis != "P"
        ]
        if local_axes_sequence is None:
            logger.error(
                f"{str(self)}, Default axes sequence is not set. Cannot set speed."
            )
            raise ASIException(
                "Unable to query system for axis sequence. Cannot set speed."
            )
        if self._max_speeds is None:
            # First, set the speed crazy high
            self.send_command(
                f"SPEED {' '.join([f'{ax}=1000' for ax in local_axes_sequence])}\r"  #
                # noqa
            )
            self.read_response()

            # Next query the maximum speed
            self.send_command(
                f"SPEED {' '.join([f'{ax}?' for ax in local_axes_sequence])}\r"
            )
            res = self.read_response()
            self._max_speeds = [float(x.split("=")[1]) for x in res.split()[1:]]

        # Now set to pct
        self.send_command(
            f"SPEED {' '.join([f'{ax}={pct*speed:.7f}' for ax, speed in zip(local_axes_sequence, self._max_speeds)])}\r"  # noqa
        )
        self.read_response()

    def get_speed(self, axis: str) -> float:
        """Get speed

        Parameters
        ----------
        axis : str
            Stage axis
        """
        self.send_command(f"SPEED {axis}?")
        response = self.read_response()
        try:
            return number_assignment(response, axis)
        except ScanError as error:
            raise ASIException(str(error)) from error

    def get_encoder_counts_per_mm(self, axis: str) -> float:
        """Get encoder counts pre mm of axis

        Parameters
        ----------
        axis : str
            Stage axis

        Returns
        -------
        float
            Encoder counts per mm of axis
        """

        self.send_command(f"CNTS {axis}?")
        response = self.read_response()
        try:
            return number_assignment(response, axis)
        except ScanError as error:
            raise ASIException(str(error)) from error

    def is_moving(self) -> bool:
        """Check to see if the stage is moving.

        Sends the command / which is equivalent to STATUS

        Gets response:
        N - there are no motors running from a serial command
        B - there is a motor running from a serial command

        Returns
        -------
        response: Bool
            True if any axis is moving. False if not.
        """

        # Calculate duration of time since last command.
        time_since_last_cmd = time.perf_counter() - self._last_cmd_send_time

        # Wait 50 milliseconds before pinging controller again.
        sleep_time = WAIT_TIME - time_since_last_cmd
        if sleep_time > 0:
            time.sleep(sleep_time)

        self.send_command("/")
        response = self.read_response().rstrip().rstrip("\r\n")
        if response == "ACK":
            self.send_command("/")
            response = self.read_response().rstrip().rstrip("\r\n")
        if response == "B":
            return True
        elif response == "N":
            return False
        else:
            print("WARNING: WAIT UNTIL DONE RECEIVED NO RESPONSE")
            return False

    # Basic Serial Commands for Filter Wheels

    def send_filter_wheel_command(self, cmd: str) -> None:
        """Send a serial command to the filter wheel.

        Parameters
        ----------
        cmd : str
            Serial command to send to the filter wheel
        """

        # send the serial command to the controller
        self.send_command(f"{cmd}\n")
        # print(f"Sent Command: {command.decode(encoding='ascii')}")

    def select_filter_wheel(self, filter_wheel_number: int = 0) -> None:
        """
        Select the filter wheel, e.g., 0, 1...

        Sets the current filter wheel for subsequent commands. Prompt shows currently
        selected wheel, e.g., 0> is result of FW 0 command. If the selected wheel is
        HOMED and ready to go, the FW command returns the selected wheel as normal. If
        the wheel is not ready for any reason, the response ERR is returned. Example:

        0> FW 1 1 Normal – switch to FW 1
        1> FW 0 ERR FW 0 not ready
        0> Although FW 0 not ready – can still change FW 0 parameters.

        Parameters
        ----------
        filter_wheel_number : int
            The filter wheel number to select.
        """
        self.send_filter_wheel_command(f"FW {filter_wheel_number}")
        self.read_response()

    def move_filter_wheel(self, filter_wheel_position: int = 0) -> None:
        """Move Filter Wheel

        Move to filter position n , where n is a valid filter position.

        Parameters
        ----------
        filter_wheel_position : int
            The position to move the filter wheel to.
        """
        assert filter_wheel_position in range(8)
        self.send_filter_wheel_command(f"MP {filter_wheel_position}")
        self.read_response()

    def move_filter_wheel_to_home(self) -> None:
        """Move the Filter Wheel to Home Position

        Causes current wheel to seek its home position.
        """
        self.send_filter_wheel_command("HO")
        self.read_response()

    def change_filter_wheel_speed(self, speed: int = 0) -> None:
        """Change the Filter Wheel Speed

        Selects a consistent set of preset acceleration and speed parameters.
        Supported in version 2.4 and later.

        Parameters
        ----------
        speed : int
            Speed of the filter wheel, using one of the following values:
        - 0: Default - directly set and saved AU, AD, and VR parameters are used.
        - 1: Slowest and smoothest switching speed.
        - 2 to 8: Intermediate switching speeds.
        - 9: Fastest but least reliable switching speed.
        """
        self.send_filter_wheel_command(f"SV {speed}")
        self.read_response()

    def halt_filter_wheel(self) -> None:
        """Halt filter wheel"""
        self.send_filter_wheel_command("HA")
        self.read_response()

    def move_dichroic(self, dichroic_id: str, dichroic_position: int = 0) -> None:
        """Move Dichroic Slider.

        Move to dichroic position n , where n is a valid filter position.
        The Motorized C60 Cube Slider from ASI has 4 positions.

        Parameters
        ----------
        dichroic_id : str
            The ID of the dichroic in the Tiger Controller. e.g., "T"
        dichroic_position : int
            The position to move the dichroic to.
        """
        self.send_filter_wheel_command(f"MOVE {dichroic_id}={dichroic_position}")
        self.read_response()

    def square_wave(self, on_time: int, delay_time: int) -> None:
        """Square wave modulation.

        For testing only. Can be used to implement precise laser control.

        Parameters
        ----------
        on_time : int
            On time in quarter milliseconds
        delay_time : int
            Delay time in quarter milliseconds
        """
        commands = [
            "CCA X=0",
            "M E=2",
            "CCA Y=15",
            f"CCA Z={delay_time}",
            "CCB X=68 Y=192 Z=0",
            "M E=3",
            "CCA Y=5",
            "CCB X=1 Y=66",
            "M E=4",
            "CCA Y=14",
            f"CCA Z={on_time}",
            "CCB X=3 Y=192 Z=0",
            "M E=33",
            "CCA Z=1",
            "M E=34",
            "CCA Z=2",
            "M E=35",
            "CCA Z=3",
            "M E=36",
            "CCA Z=4",
            "M E=1",
            "CCA Z=1",
        ]
        for command in commands:
            # Send data
            self.send_command(f"{command}\r")
            self.read_response()

    def logic_card_on(self, axis: str):
        """Turn on the logic card output

        Parameters
        ----------
        axis : str
            The axis of the logic card output
        """
        axis = int(axis) + 32
        self.send_command(f"6 M E = {axis}\r")
        self.read_response()
        # CCA Y=2 sets this axis as an output
        self.send_command("6 CCA Y=2 Z=64\r")
        self.read_response()

    def command_checked(self, command: str) -> None:
        """Require an acknowledgement for an illumination blanking command.

        Parameters
        ----------
        command : str
            ASI command that returns an :A acknowledgement on success.
        """
        self.send_command(command, strict=True)
        response = self.read_response()
        if not response or response.split()[0] != ":A":
            raise ASIException(f"Missing ASI acknowledgement: {response!r}")

    def logic_card_off_checked(self, axis: str) -> None:
        """Blank a logic output only after acknowledging both commands."""
        self.command_checked(f"6 M E = {int(axis) + 32}\r")
        self.command_checked("6 CCA Z=0\r")

    def logic_card_off(self, axis: str):
        """Turn off the logic card output

        Parameters
        ----------
        axis : str
            The axis of the logic card output
        """
        axis = int(axis) + 32
        self.send_command(f"6 M E = {axis}\r")
        self.read_response()
        self.send_command("6 CCA Z=0\r")
        self.read_response()

    def logic_cell_on(self, axis: str):
        """Turn on internal logic cell

        Parameters
        ----------
        axis : str
            The axis of the internal logic cell
        """
        self.send_command(f"6 M E = {axis}\r")
        self.read_response()
        self.send_command("6 CCA Z=1\r")
        self.read_response()

    def logic_cell_off(self, axis: str):
        """Turn off internal logic cell

        Parameters
        ----------
        axis : str
            The axis of the internal logic cell
        """
        self.send_command(f"6 M E = {axis}\r")
        self.read_response()
        self.send_command("6 CCA Z=0\r")
        self.read_response()

    def single_axis_waveform(
        self,
        axis: str,
        waveform: int = 0,
        amplitude: int = 1000,
        offset: int = 500,
        period: int = 10,
        rise_time: int = 0,
    ) -> None:
        """Programs the analog waveforms using SAA, SAO, SAP, and SAF
        Default waveform is a sawtooth with amplitude 1V, offset 0.5V,
        and period 10 ms.

        Parameters
        ----------
        axis: str
            Tiger Controller axis
        waveform: int
            Waveform pattern: https://asiimaging.com/docs/commands/sap
            Bit 7 set (+128) means the waveform is triggered externally
        amplitude: int
            amplitude of the waveform in mV
        offset: int
            sets the center position of the waveform in mV
        period: int
            sets the period of the waveform in ms
        rise_time: int
            for Variable Triangle (132), sets rise time of waveform
        """
        # Convert Navigate amplitude and offset to TG-1000 conventions.
        if waveform % 128 == 3:
            offset = 0.5 * (offset + amplitude)

        amplitude = amplitude * 2

        logger.info(
            "waveform=%s amplitude=%s axis=%s offset=%s period=%s",
            waveform,
            amplitude,
            axis,
            offset,
            period,
        )
        if self.verbose:
            print(
                "waveform=%s amplitude=%s axis=%s offset=%s period=%s",
                waveform,
                amplitude,
                axis,
                offset,
                period,
            )

        self.send_command(f"SAP {axis}={round(waveform)}")
        self.read_response()
        self.send_command(f"SAA {axis}={round(amplitude)}")
        self.read_response()
        self.send_command(f"SAO {axis}={round(offset)}")
        self.read_response()
        self.send_command(f"SAF {axis}={round(period)}")
        self.read_response()
        if waveform == 132:
            self.send_command(f"OS {axis}={round(rise_time)}")
            self.read_response()

    def single_axis_mode(self, axis: str, mode: int) -> None:
        """Sets the single-axis mode according to the integer code.

        0: stops waveforms if they are running
        1: starts generating the waveform pattern
        2: waveform only runs for one cycle, then waits for another trigger
        3: starts this waveform and restarts the other waveform on the same card
        4: starts generating the waveform, free running after the trigger

        Parameters
        ----------
        axis: str
            Laser axis
        mode: int
            Integer code.
        """
        self.send_command(f"SAM {axis}={mode}")
        self.read_response()

    def setup_control_loop(
        self,
        delays: list[float],
        camera_delay: float,
        remote_focus_delay: float,
        exposure_time: float,
        sweep_time: float,
        analog_outputs: dict,
        num_cycles=0,
    ) -> None:
        """
        Sets up the control loop for triggering the remote focus, Galvo/s, and Camera
        Trigger

        If/Else statements: Used to handle either single or multiple galvo cases

        Parameters
        ----------
        delays: list[float]
            One or two floats that are the delays for the galvos triggering
        camera_delay: float
            Delay in ms for the camera to turn on relative to the master trigger
        remote_focus_delay: float
            Delay in ms for the remote focus to turn on relative to the master trigger
        exposure_time: float
            Camera exposure time
        sweep_time: float
            The time in ms between each iteration of the master trigger
        analog_outputs: dict
            Dictionary that includes the device and the output axis on the DAC4 card,
            as specified in config
        num_cycles: int
            Number of cycles to run the loop. 0 for infinite
        """
        # TODO: Investigate if these axis outputs are shared amongst units.
        # Reference values for ttls that correspond to outputs A-C
        ttls = {"A": 42, "B": 44, "C": 46, "H": 42, "I": 44, "J": 46}

        start_delay = int(delays[0] * 4)  # Unit conversion from ms to 1/4 ms

        # If/Else to handle either 1 or two galvos
        if len(delays) > 1:
            galvo2_delay = int((delays[0] - delays[1]) * 4)
            galvo1_axis = analog_outputs["galvo 0"]
            galvo2_axis = analog_outputs["galvo 1"]
        elif len(delays) == 1:
            galvo1_axis = analog_outputs["galvo 0"]
            galvo2_delay = 0
        else:
            galvo2_delay = 0
        remote_focus_axis = analog_outputs["remote_focus"]
        logger.info(f"Exposure time: {exposure_time}")
        logger.info(f"Sweep time: {sweep_time}")
        if self.verbose:
            print(f"Exposure time: {exposure_time}")
            print(f"Sweep time: {sweep_time}")
        cycle_time = sweep_time * num_cycles

        # Convert all time values to 1/4 ms
        exposure_time = int(exposure_time * 4)
        sweep_time = (
            int(sweep_time * 4) - 2
        )  # Hardcoded -2 to account for delays within controller
        cycle_time = int(cycle_time * 4)
        num_cycles = int(num_cycles)
        # Dynamic delay processing. Instead of having each delay handled separately,
        # to save some cell space delays are programmed based on some simple
        # calculation logic. Cell 6 is the direct output for the logical loop,
        # and cell 12 is the post-delay output. So whichever delay is longer
        # (accounting for hardware delays), will get input from 12. Additionally,
        # delay is calculated as a shifted difference between the higher and lower delay
        backplane_time = (
            3.75  # ms time for a signal to travel the backplane (hardware specific)
        )
        if remote_focus_delay > camera_delay + backplane_time:
            camera_output = 6
            remote_focus_output = 12
            start_delay += int((camera_delay + backplane_time) * 4)
            difference_delay = int(
                (remote_focus_delay - (camera_delay + backplane_time)) * 4
            )
        elif remote_focus_delay < camera_delay + backplane_time:
            camera_output = 12
            remote_focus_output = 6
            start_delay += int(remote_focus_delay * 4)
            difference_delay = int(
                ((camera_delay + backplane_time) - remote_focus_delay) * 4
            )
        else:
            camera_output = 6
            remote_focus_output = 6
            start_delay += int((camera_delay + backplane_time) * 4)
            difference_delay = 0
        self.start_delay = start_delay / 4000  # Store for reference
        commands = [
            # Resets programmable logic cell configurations to constant cells
            # This handles configuring cell 1 and cell 8
            "6 CCA X=0",
            # Cell 2, a one-shot triggered by the rising edge of Cell 1
            "6 m e = 2",
            "6 cca y = 8 z = 10",
            "6 ccb x = 1 y = 192",
            # Cell 3 synchronizes the loop after galvo initialization.
            # Delay time is based on the start delay variable (in 1/4 ms)
            "6 m e = 3",
            f"6 cca y = 9 z = {start_delay}",
            "6 ccb x = 1 y = 192",
            # Stop sending Stage trigger signal
            "6 m e = 35",
            "6 cca z = 0",
            # Cell 4, JK flop used for toggling on and off state of the loop
            # Cells 3 and 8 serve as the inputs of this cell
            "6 m e = 4",
            "6 cca y = 13",
            "6 ccb x = 3 y = 8 z = 192",
            # Cell 5, AND cell used to check if the loop is still operating
            # Cell inputs are the output of cell 4 and the inverse of cell 7 (64+7)
            "6 m e = 5",
            "6 cca y = 5",
            "6 ccb x = 4 y = 71",
            # Cell 6, a one-shot triggered by the rising edge of Cell 5
            "6 m e = 6",
            f"6 cca y = 8 z = {exposure_time}",
            "6 ccb x = 5 y = 192",
            # Cell 7, delay cell that waits for the sweep time until retriggering.
            # Used for the main loop. Timing is dependent on the sweep_time variable
            "6 m e = 7",
            f"6 cca y = 9 z = {sweep_time}",
            "6 ccb x = 6 y = 192",
            # Cell 9, delay used to sync the phase of the Galvos
            # This is because the Tiger Controller can not arbitrarily start waveforms
            "6 m e = 9",
            f"6 cca y = 9 z = {galvo2_delay}",
            "6 ccb x = 2 y = 192",
            # Cell 10, a one-shot triggered by the rising edge of Cell 9
            "6 m e = 10",
            "6 cca y = 8 z = 10",
            "6 ccb x = 9 y = 192",
            # Cell 11, delay cell used to sync up the camera trigger and remote focus
            # output based on configuration
            "6 m e = 11",
            f"6 cca y = 9 z = {difference_delay}",
            "6 ccb x = 6 y = 192",
            # Cell 12, a one-shot triggered by the rising edge of Cell 11
            "6 m e = 12",
            "6 cca y = 8 z = 40",
            "6 ccb x = 11 y = 192",
            # Routes the output of the remote focus trigger to the TTL output from the
            # PLC
            f"6 m e = {ttls[remote_focus_axis]}",
            f"6 cca y = 2 z = {remote_focus_output}",
            # Sets the camera signal output to the first physical PLC output
            "6 m e = 33",
            f"6 cca z = {camera_output}",
        ]
        logger.info("Number of cycles: %d", num_cycles)
        logger.info("Cycle time (ms): %d", cycle_time / 4)
        # If Single or Z-stack mode, set up the number of cycles to run
        if num_cycles > 0:
            commands[7:15] = [
                # Set PLC axis 4 to be an input to receive stage sync signal
                "6 m e = 36",
                "6 cca y = 0",
                # Cell 4, One-shot that stays high for num_cycles clock cycles
                # Trigger: cell 3; clock: inverse of PLC axis 4 (36+64).
                "6 m e = 4",
                f"6 cca y = 14 z = {num_cycles}",
                "6 ccb x = 3 y = 100",
                # Cell 5, AND cell used to check if the loop is still operating
                # Inputs: cell 4 and inverse of PLC axis 4 (36+64).
                # Triggers with every stage sync signal
                "6 m e = 5",
                "6 cca y = 5",
                "6 ccb x = 4 y = 100",
                # Send Trigger to stage
                "6 m e = 35",
                "6 cca z = 7",
            ]

        # Creates object to hold galvo commands
        galvo_commands = []
        # Single Galvo case, just sets up the first Galvo
        if len(delays) == 1:
            galvo_commands = [
                # Sets the output of Cell 2 as the input to the TTL corresponding to
                # the first Galvo pair
                f"6 m e = {ttls[galvo1_axis]}",
                "6 cca y = 2 z = 2",
            ]
        # Multiple Galvo case, has the first set of commands and the commands for the
        # second Galvo
        elif len(delays) > 1:
            galvo_commands = [
                # Sets the output of Cell 2 as the input to the TTL corresponding to
                # the first Galvo pair
                f"6 m e = {ttls[galvo1_axis]}",
                "6 cca y = 2 z = 2",
                # Sets the output of Cell 10 as the input to the TTL corresponding to
                # the second Galvo pair
                f"6 m e = {ttls[galvo2_axis]}",
                "6 cca y = 2 z = 10",
            ]

        # TODO: Evaluate if commands can be combined to reduce the number of commands
        #  sent to reduce latency
        # Runs the main setup commands, followed by the Galvo specific commands
        for command in commands:
            self.send_command(f"{command}\r")
            self.read_response()
        for command in galvo_commands:
            self.send_command(f"{command}\r")
            self.read_response()

    def setup_laser(self, axis: str) -> None:
        """Sets up a laser to be triggered by the control loop"""
        axis = int(axis) + 32

        self.send_command(f"6 m e = {axis}\r")
        self.read_response()
        self.send_command("6 cca y = 2 z = 6")
        self.read_response()

    def wait_for_loop(self) -> None:
        """Waits for one z-stack to be imaged before returning"""
        time.sleep(self.start_delay)
        logger.debug("Waiting for loop to finish...")
        bit4 = 1
        while bit4 == 1:
            self.send_command("6 rdadc z?")
            # returns 16-bit integer indicating state of all 16 cells,
            # where the 4th least significant bit gives the value of cell 4
            response = self.read_response()
            try:
                result = int(response.split(" ")[1])
            except (ValueError, IndexError):
                logger.debug("Couldn't read logic cell state, trying again...")
                continue
            bit4 = result >> 3 & 1
            time.sleep(WAIT_TIME)  # sleep for 50 ms before checking again
        return

    def get_axis_addr(self) -> dict:
        """Return a dictionary mapping axis names to their addresses.

        Returns
        -------
        dict[str, int]
            Dictionary mapping axis names (str) to their addresses (int).
        """
        self.send_command("BU X")
        response = self.read_response()
        # Extract relevant lines
        lines = response.strip().splitlines()
        axes = lines[1].split(":")[1].split()
        addrs = lines[3].split(":")[1].split()

        # Build dictionary
        axis_addr = {axis: int(addr) for axis, addr in zip(axes, addrs)}

        logger.info(axis_addr)
        return axis_addr

    def setup_z_stage(self, axis: str, addr: int, step_size: float) -> None:
        """Sets up the z-stage to be triggered by the control loop

        Parameters
        ----------
        axis : str
            The axis of the z-stage
        addr : int
            The controller address associated with the z-stage axis.
        step_size : float
            The step size used for z-stage movements during the control loop.
        """
        commands = [
            "rm y=3",
            f"{addr} ttl x=2 y=2",
            f"{addr} rt y=10",
            f"{addr} r {axis} = -{step_size}",
            f"{addr} r {axis} = {step_size}",
        ]
        for command in commands:
            self.send_command(f"{command}\r")
            self.read_response()
