# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for the full license.

"""Zaber ASCII stages using the optional Zaber Motion Library."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import logging
import math
import os
from pathlib import Path
import time
from multiprocessing.managers import ListProxy
from threading import RLock
from typing import Any
from weakref import WeakSet

from navigate.config.configuration_schema import SettingSpec
from navigate.model.devices.device_types import SerialDevice
from navigate.model.devices.stage.base import StageBase
from navigate.model.devices.stage.motion import (
    MotionSetting,
    StageMotionSettings,
    motion_units,
)
from navigate.model.devices.stage.readback import StagePositionReadback
from navigate.model.devices.stage.servo import StageServoSettings
from navigate.model.devices.stage.zaber_servo import ZaberServoProfiles

logger = logging.getLogger(__name__)


class ZaberController:
    """Own one serial connection and its shared transaction lock.

    Import the vendor library only when connecting, so the configurator and
    Virtual Devices mode do not require the optional dependency.
    """

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 1.0) -> None:
        """Connect and identify peripherals without changing controller settings.

        Parameters
        ----------
        port : str
            Serial port, for example ``COM4``.
        baudrate : int
            Configured controller baud rate.
        timeout : float
            Positive response timeout in seconds, with a one-second minimum.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Zaber timeout must be finite and positive.")
        try:
            from zaber_motion import DeviceDbFailedException, Library, Units
            from zaber_motion.ascii import AxisType, Connection
        except ImportError as error:
            raise ImportError(
                "Zaber stages require 'pip install navigate-micro[zaber]'."
            ) from error

        #: RLock: Shared by commands, stop, and position monitoring on this port.
        self.lock = RLock()
        #: dict: Per-axis revisions invalidate waits after stop or a newer move.
        self.motion_versions: dict[tuple[int, int], int] = {}
        #: object or None: Retained slab owner, protected by the transaction lock.
        self.slab_owner: object | None = None
        #: WeakSet: All wrapper profiles guard this physical connection's moves.
        self.servo_managers: WeakSet[ZaberServoProfiles] = WeakSet()
        #: str or None: Failed preset transaction requires explicit reconciliation.
        self.servo_operation_error: str | None = None
        #: tuple or None: Device/output requiring explicit preset reconciliation.
        self.servo_operation_axis: tuple[int, int] | None = None
        #: int: Invalidates reviewed settings across all wrappers after mutations.
        self.servo_revision = 0
        #: ZaberHardwareHome or None: Shared homing progress and retained cleanup.
        self.home_session = None
        self.units = Units
        self.axis_type = AxisType
        self._closed = False
        # The vendor database source is process-wide, so configure it once via
        # the process environment rather than per-microscope hardware settings.
        database = os.environ.get("NAVIGATE_ZABER_DEVICE_DB")
        if database:
            from zaber_motion import DeviceDbSourceType

            path = Path(database).expanduser().resolve(strict=True)
            if not path.is_file():
                raise ValueError("NAVIGATE_ZABER_DEVICE_DB must name a database file")
            Library.set_device_db_source(DeviceDbSourceType.FILE, str(path))
        Library.enable_device_db_store()
        self.connection = Connection.open_serial_port(port, baudrate, direct=True)
        try:
            # Navigate's legacy 250 ms serial default is too short for some SDK
            # requests. Preserve at least the vendor's 1000 ms default.
            self.connection.default_request_timeout = max(
                1000, math.ceil(timeout * 1000)
            )
            self.devices = {
                device.device_address: device
                for device in self.connection.detect_devices()
            }
            if not self.devices:
                raise RuntimeError(f"No Zaber ASCII devices found on {port}.")
        except Exception as error:
            try:
                self.close()
            except Exception:
                logger.exception("Failed to close Zaber connection after startup error")
            if isinstance(error, DeviceDbFailedException):
                raise RuntimeError(
                    "Zaber device database unavailable. Connect once with internet "
                    "access to populate the cache, or set NAVIGATE_ZABER_DEVICE_DB "
                    "to an extracted devices-public-v2.sqlite file before launch."
                ) from error
            raise

    def close(self) -> None:
        """Close the physical connection once, after the last lease is released."""
        with self.lock:
            self.require_motion_owner(None)
            if not self._closed:
                self.connection.close()
                self._closed = True

    def require_motion_owner(self, owner: object | None) -> None:
        """Reject foreign writes/close while homing or a slab owns the connection.

        The caller must hold ``lock`` through the associated transaction.
        """
        if self.home_session is not None and self.home_session.active:
            raise RuntimeError(
                "Zaber hardware homing owns the controller; stop or recover it first"
            )
        if self.slab_owner is not None and self.slab_owner is not owner:
            raise RuntimeError(
                "Zaber slab session owns the controller; finish recovery first."
            )

    def verify_servo_profiles(self) -> None:
        """Verify every active owner's commissioned profile under the port lock."""
        with self.lock:
            if self.home_session is not None and self.home_session.active:
                raise RuntimeError(
                    "Finish Zaber hardware homing before acquisition or motion"
                )
            if self.servo_operation_error:
                raise RuntimeError(self.servo_operation_error)
            for manager in self.servo_managers:
                if not manager.stage._closed:
                    manager.verify()


class ZaberStage(
    StageBase,
    SerialDevice,
    StagePositionReadback,
    StageServoSettings,
    StageMotionSettings,
):
    """Map Navigate axes to outputs on a Zaber ASCII controller.

    Positions use micrometres for linear axes and degrees for ``theta``. Startup
    never homes, activates, unparks, or retunes a peripheral. The controller must
    already be configured. Referencing is explicit in Zaber Launcher or the
    optional advanced-stage hardware homing controls.
    """

    use_shared_connection = True

    configuration_schema = {
        "servo_profile": SettingSpec(
            str,
            default="",
            label="Approved Servo Profile",
            help_text="JSON profile selected in Advanced Stage Parameters. A mismatch blocks new motion.",
        ),
        "servo_profile_sha256": SettingSpec(
            str,
            default="",
            label="Servo Profile SHA256",
            help_text="Checksum saved when approving or selecting a servo profile; do not edit manually.",
        ),
        "device_number": SettingSpec(
            int,
            default=1,
            minimum=1,
            maximum=99,
            label="Controller Address",
            help_text="Zaber ASCII device address shown in Zaber Launcher (not its serial number).",
        ),
        "serial_number": SettingSpec(
            str,
            default="",
            label="Controller Serial Number",
            help_text="Optional identity check against the selected controller.",
        ),
        "axes_mapping": SettingSpec(
            str,
            default="",
            label="Axes Mapping",
            help_text="One-based controller outputs, e.g. 1, 2 for axes x, y. Defaults to axis order.",
        ),
        "motion_timeout": SettingSpec(
            float,
            default=60.0,
            exclusive_minimum=0,
            label="Move Timeout (s)",
            help_text="Maximum wait for a blocking move; timed-out axes are stopped.",
        ),
    }

    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        device_id: int = 0,
    ) -> None:
        """Bind software axes to an identified controller.

        Parameters
        ----------
        microscope_name : str
            Microscope configuration to use.
        device_connection : SerialConnectionLease or ZaberController
            Factory lease, or a controller whose lifetime the caller manages.
        configuration : dict
            Navigate configuration, including stage limits in micrometres.
        device_id : int
            Index in the stage hardware list.
        """
        from navigate.model.device_startup_functions import SerialConnectionLease

        self._lease = (
            device_connection
            if isinstance(device_connection, SerialConnectionLease)
            else None
        )
        self._closed = False
        self.controller = (
            self._lease.connection if self._lease is not None else device_connection
        )
        try:
            super().__init__(microscope_name, self.controller, configuration, device_id)
            hardware = self.stage_configuration["hardware"]
            if isinstance(hardware, (list, ListProxy)):
                hardware = hardware[device_id]
            self.device_number = self._positive_integer(
                hardware.get("device_number", 1), "device_number"
            )
            self.motion_timeout = float(hardware.get("motion_timeout", 60.0))
            if not math.isfinite(self.motion_timeout) or self.motion_timeout <= 0:
                raise ValueError("Zaber motion_timeout must be finite and positive.")
            mapping = hardware.get("axes_mapping")
            if not mapping:
                mapping = list(range(1, len(self.axes) + 1))
            if not self.axes or len(set(self.axes)) != len(self.axes):
                raise ValueError("Zaber software axes must be nonempty and unique.")
            if len(mapping) != len(self.axes):
                raise ValueError("Zaber axes_mapping must contain one output per axis.")
            outputs = [
                self._positive_integer(value, "axes_mapping") for value in mapping
            ]
            if len(set(outputs)) != len(outputs):
                raise ValueError(
                    "Zaber axes_mapping must use unique controller outputs."
                )
            self.axes_mapping = dict(zip(self.axes, outputs))
            self._axes = {}
            self._units = {}
            with self.controller.lock:
                device = self.controller.devices.get(self.device_number)
                if device is None:
                    raise ValueError(
                        f"Zaber controller address {self.device_number} not found."
                    )
                serial_number = hardware.get("serial_number")
                if serial_number not in (None, "") and str(serial_number) != str(
                    device.serial_number
                ):
                    raise ValueError(
                        "Zaber controller serial number does not match configuration."
                    )
                for axis, output in self.axes_mapping.items():
                    if output > device.axis_count:
                        raise ValueError(f"Zaber output {output} does not exist.")
                    handle = device.get_axis(output)
                    rotary = axis == "theta"
                    expected_type = (
                        self.controller.axis_type.ROTARY
                        if rotary
                        else self.controller.axis_type.LINEAR
                    )
                    if handle.axis_type != expected_type:
                        raise ValueError(
                            f"Zaber output {output} has incompatible units for {axis}."
                        )
                    self._axes[axis] = handle
                    self._units[axis] = (
                        self.controller.units.ANGLE_DEGREES
                        if rotary
                        else self.controller.units.LENGTH_MICROMETRES
                    )
            self._servo_device_id = device_id
            self._servo_profiles = ZaberServoProfiles(self, hardware)
            self.controller.servo_managers.add(self._servo_profiles)
        except Exception:
            try:
                self.close()
            except Exception:
                logger.exception("Failed to release Zaber lease after startup error")
            raise

    @staticmethod
    def _positive_integer(value: Any, name: str) -> int:
        """Validate an address without silently truncating or accepting broadcasts."""
        if isinstance(value, bool) or str(value).strip() != str(int(value)):
            raise ValueError(f"Zaber {name} must contain positive integers.")
        result = int(value)
        if result <= 0:
            raise ValueError(f"Zaber {name} must contain positive integers.")
        return result

    @classmethod
    def connect(
        cls, port: str, baudrate: int = 115200, timeout: float = 1.0
    ) -> ZaberController:
        """Open a factory-managed connection.

        Parameters
        ----------
        port : str
            Serial port.
        baudrate : int
            Serial communication speed.
        timeout : float
            Response timeout in seconds, with a one-second minimum.

        Returns
        -------
        ZaberController
            Identified devices and their shared transaction lock.
        """
        return ZaberController(port, baudrate, timeout)

    def close(self) -> None:
        """Release this wrapper without disconnecting other microscope owners."""
        with self.controller.lock:
            if not self._closed:
                self.controller.require_motion_owner(None)
                if self._lease is not None:
                    self._lease.close()
                self._closed = True

    def __del__(self) -> None:
        """Release a remaining lease during normal or partial teardown."""
        try:
            self.close()
        except Exception:
            logger.debug("Zaber stage cleanup failed", exc_info=True)

    def _check_open(self) -> None:
        """Reject commands through a released wrapper."""
        if self._closed:
            raise RuntimeError("Zaber stage is closed.")

    @contextmanager
    def motion_settings(self, axis: str) -> Iterator[dict[str, MotionSetting]]:
        """Read and write mapped outputs without changing servo approvals."""
        with self.controller.lock:
            self._check_open()
            self.controller.require_motion_owner(None)
            handle = self._axes[axis]
            settings = handle.settings
            units = self.controller.units
            velocity, acceleration = motion_units(axis)
            rotary = axis == "theta"
            speed_unit = (
                units.ANGULAR_VELOCITY_DEGREES_PER_SECOND
                if rotary
                else units.VELOCITY_MILLIMETRES_PER_SECOND
            )
            accel_unit = (
                units.ANGULAR_ACCELERATION_DEGREES_PER_SECOND_SQUARED
                if rotary
                else units.ACCELERATION_MILLIMETRES_PER_SECOND_SQUARED
            )
            # Older firmware exposes only the combined acceleration/deceleration.
            # Zaber Motion 7 exposes conversion support but lacks has_setting.
            supports = (
                getattr(settings, "has_setting", None)
                or settings.can_convert_native_units
            )
            accel = "motion.accelonly" if supports("motion.accelonly") else "accel"

            def setting(
                name: str, unit: Any, label: str, warning: str = ""
            ) -> MotionSetting:
                minimum = maximum = None
                if name == "maxspeed":
                    minimum = settings.convert_from_native_units(name, 1, unit)
                    if supports("maxspeed.max"):
                        maximum = settings.convert_from_native_units(
                            name, settings.get("maxspeed.max"), unit
                        )

                def normalize(value: float) -> float:
                    native = round(settings.convert_to_native_units(name, value, unit))
                    if native < 1:
                        raise ValueError(f"{name} is below the device resolution")
                    if name != "maxspeed" and native > 2**31 - 1:
                        raise ValueError("Acceleration exceeds the controller range")
                    return settings.convert_from_native_units(name, native, unit)

                def write(value: float) -> None:
                    self._servo_profiles._idle()
                    if self.controller.servo_operation_error:
                        raise RuntimeError(self.controller.servo_operation_error)
                    self.controller.servo_revision += 1
                    for manager in self.controller.servo_managers:
                        manager.last_verification = None
                    settings.set(name, value, unit)

                return MotionSetting(
                    label,
                    lambda: settings.get(name, unit),
                    write,
                    warning=warning,
                    normalize=normalize,
                    minimum=minimum,
                    maximum=maximum,
                )

            warning = "This changes acceleration on the controller."
            if accel == "accel":
                warning += " This firmware also changes deceleration."
            if any(
                not manager.stage._closed
                and manager.stage.device_number == self.device_number
                and self.axes_mapping[axis] in manager.stage.axes_mapping.values()
                and manager.hardware.get("servo_profile")
                for manager in self.controller.servo_managers
            ):
                warning += (
                    " Acceleration is part of an approved servo profile. "
                    "A mismatch blocks motion and acquisition until you restore "
                    "the approved value or validate and approve a new profile."
                )
            yield {
                "velocity": setting("maxspeed", speed_unit, velocity),
                "acceleration": setting(accel, accel_unit, acceleration, warning),
            }

    def servo_settings(self, request: dict[str, Any]) -> dict[str, Any]:
        """Delegate explicit preset operations to the shared-lock settings service."""
        result = self._servo_profiles.execute(request)
        return {**result, "hardware_index": self._servo_device_id}

    def finish_hardware_home(self) -> None:
        """Cancel and join homing before application shutdown; retain failed cleanup."""
        session = self.controller.home_session
        if session is not None and session.active:
            session.cancel.set()
            if session.worker is not None:
                session.worker.join(timeout=15.0)
            if session.active:
                raise RuntimeError(
                    "Zaber homing cleanup is unresolved; recover before shutdown"
                )

    def verify_servo_profile(self) -> None:
        """Verify all shared owners; absent profiles preserve legacy behavior."""
        self.controller.verify_servo_profiles()

    def _read_positions(self) -> dict[str, float]:
        """Read a complete snapshot while the caller holds the connection lock."""
        self._check_open()
        positions = {
            f"{axis}_pos": float(handle.get_position(self._units[axis]))
            for axis, handle in self._axes.items()
        }
        if not all(math.isfinite(value) for value in positions.values()):
            raise RuntimeError("Zaber returned a non-finite position.")
        return positions

    def report_position(self) -> dict[str, float]:
        """Return confirmed positions, raising on failed or incomplete readback.

        Returns
        -------
        dict[str, float]
            Positions in micrometres (degrees for theta).
        """
        with self.controller.lock:
            positions = self._read_positions()
            for name, value in positions.items():
                setattr(self, name, value)
            return positions

    @property
    def position_readback_identity(self) -> object:
        """Return the shared connection for monitor query deduplication."""
        return self.controller

    def read_position_for_monitor(
        self, peers: tuple[StagePositionReadback, ...] = ()
    ) -> dict[str, float] | None:
        """Read positions without blocking admission or modifying stage caches.

        Parameters
        ----------
        peers : tuple
            Other wrappers on the same physical connection.

        Returns
        -------
        dict or None
            Complete physical readback, or None when the connection is busy.
        """
        stages = (self, *peers)
        if any(
            not isinstance(stage, ZaberStage) or stage.controller is not self.controller
            for stage in stages
        ):
            return None
        if not self.controller.lock.acquire(blocking=False):
            return None
        try:
            if self.controller.slab_owner is not None:
                return None
            positions = {}
            readings = {}
            for stage in stages:
                stage._check_open()
                for axis, handle in stage._axes.items():
                    key = stage._motion_key(axis)
                    if key not in readings:
                        value = float(handle.get_position(stage._units[axis]))
                        if not math.isfinite(value):
                            raise RuntimeError("Zaber returned a non-finite position.")
                        readings[key] = value
                    positions[f"{axis}_pos"] = readings[key]
            return positions
        finally:
            self.controller.lock.release()

    def _motion_key(self, axis: str) -> tuple[int, int]:
        """Identify a physical output across all microscope wrappers."""
        return self.device_number, self.axes_mapping[axis]

    def _invalidate_move(self, axis: str) -> int:
        """Advance the output revision while holding the shared lock."""
        key = self._motion_key(axis)
        version = self.controller.motion_versions.get(key, 0) + 1
        self.controller.motion_versions[key] = version
        return version

    def move_axis_absolute(
        self, axis: str, position: float, wait_until_done: bool = False
    ) -> bool:
        """Move one software axis using the standard stage interface.

        Parameters
        ----------
        axis : str
            Configured software axis.
        position : float
            Target in micrometres, or degrees for theta.
        wait_until_done : bool
            Wait for completion with the configured motion timeout.

        Returns
        -------
        bool
            Whether the command was accepted or the requested wait succeeded.
        """
        return self.move_absolute({f"{axis}_abs": position}, wait_until_done)

    def move_absolute(
        self, move_dictionary: dict[str, float], wait_until_done: bool = False
    ) -> bool:
        """Start all requested axes before optionally waiting for completion.

        Parameters
        ----------
        move_dictionary : dict[str, float]
            Software targets such as ``x_abs`` in micrometres (theta in degrees).
        wait_until_done : bool
            Wait for completion while allowing another thread to stop the stage.

        Returns
        -------
        bool
            False on invalid targets, controller errors, interruption, or timeout.
        """
        requested = {
            axis: move_dictionary[f"{axis}_abs"]
            for axis in self.axes_mapping
            if f"{axis}_abs" in move_dictionary
        }
        if not requested or not all(
            math.isfinite(value) for value in requested.values()
        ):
            return False
        targets = self.verify_abs_position(move_dictionary, is_strict=True)
        if not targets:
            return False
        versions = {}
        try:
            with self.controller.lock:
                self._check_open()
                self.controller.require_motion_owner(None)
                self.verify_servo_profile()
                for axis in targets:
                    if not self._axes[axis].is_homed():
                        raise RuntimeError(
                            f"Zaber {axis} is not referenced; use Hardware home axis in "
                            "Advanced Stage Parameters or home it in Zaber Launcher."
                        )
                for axis, target in targets.items():
                    versions[axis] = self._invalidate_move(axis)
                    self._axes[axis].move_absolute(
                        target, self._units[axis], wait_until_idle=False
                    )
            if wait_until_done:
                self._wait_for_move(versions)
            return True
        except Exception as error:
            if isinstance(error, InterruptedError):
                logger.info("Zaber stage move interrupted: %s", error)
            else:
                logger.exception("Zaber stage move failed")
            # Only stop commands belonging to this move, not a newer owner's move.
            with self.controller.lock:
                for axis, version in versions.items():
                    if (
                        self.controller.motion_versions[self._motion_key(axis)]
                        == version
                    ):
                        try:
                            self._invalidate_move(axis)
                            self._axes[axis].stop(wait_until_idle=False)
                        except Exception:
                            logger.exception("Zaber cleanup stop failed for %s", axis)
            return False

    def _wait_for_move(self, versions: dict[str, int]) -> None:
        """Poll bounded transactions, leaving the lock free between polls."""
        deadline = time.monotonic() + self.motion_timeout
        while True:
            with self.controller.lock:
                self._check_open()
                if any(
                    self.controller.motion_versions[self._motion_key(axis)] != version
                    for axis, version in versions.items()
                ):
                    raise InterruptedError("Zaber move was stopped or superseded.")
                busy = [self._axes[axis].is_busy() for axis in versions]
                if not any(busy):
                    for axis in versions:
                        # Already idle: surface faults from the asynchronous move.
                        self._axes[axis].wait_until_idle()
                    return
            if time.monotonic() >= deadline:
                raise TimeoutError("Zaber stage movement timed out.")
            time.sleep(0.01)

    def stop(self) -> None:
        """Stop every mapped output, attempting all axes even after an error."""
        error = None
        with self.controller.lock:
            self._check_open()
            if (
                self.controller.home_session is not None
                and self.controller.home_session.active
            ):
                self.controller.home_session.cancel.set()
                return
            self.controller.require_motion_owner(None)
            for axis, handle in self._axes.items():
                self._invalidate_move(axis)
                try:
                    handle.stop(wait_until_idle=False)
                except Exception as failure:
                    logger.exception("Failed to stop Zaber %s", axis)
                    if error is None:
                        error = failure
        if error is not None:
            raise error
