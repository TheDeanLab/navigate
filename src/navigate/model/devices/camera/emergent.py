# Copyright (c) 2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""HZ-21000-G software/external capture using counted SDK leases."""

from __future__ import annotations

from contextlib import contextmanager
import math
import os
from threading import Condition, Event
import time
from typing import Any, Iterator

import numpy as np

from navigate.config.configuration_schema import SettingSpec
from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.frame_receipts import (
    CameraReceiptState,
    FrameReceiptCapabilities,
)
from navigate.model.frame_pipeline import FrameBatch, FrameReceipt, FrameStream
from navigate.model.devices.camera.format import (
    CameraExposureTiming,
    CameraImageFormat,
    CameraSettingCapability,
)
from navigate.model.devices.camera.shared_connection import (
    CameraConnectionLease,
    CameraConnectionSpec,
)
from navigate.model.devices.device_types import SharedCameraDevice


class EmergentHZ21000GCamera(CameraBase, SharedCameraDevice):
    """Unbinned Mono8/Mono10 with software or GPI_4 timed-exposure triggers.

    External cadence and electrical correspondence require physical qualification.
    """

    requires_exposure_confirmation = True
    requires_idle_exposure = True
    software_trigger_minimum_delay = 0.0
    configuration_schema = {
        "external_trigger_debounce_count": SettingSpec(
            int,
            default=50,
            minimum=0,
            maximum=65535,
            label="GPI 4 debounce count",
            help_text="Camera filter count; qualify against the physical pulse width.",
        ),
        "pixel_size_in_microns": SettingSpec(
            float,
            default=4.5,
            exclusive_minimum=0.0,
            label="Sensor pixel size (microns)",
            help_text="HZ-21000-G sensor pixel pitch before optical magnification.",
        ),
        "hardware/binding_path": SettingSpec(
            str,
            required=True,
            label="Emergent binding",
            help_text="Absolute path to the compiled _navigate_emergent extension.",
        ),
        "frame_rate_limit_hz": SettingSpec(
            int,
            minimum=0,
            label="Frame rate limit (Hz)",
            help_text="0 selects the highest rate legal for ROI, format and exposure; omit to preserve the camera rate.",
        ),
        "sdk_buffer_count": SettingSpec(
            int, default=4, minimum=2, maximum=64, label="SDK receive buffers"
        ),
        "capture_timeout_margin": SettingSpec(
            float,
            default=2.0,
            exclusive_minimum=0.0,
            label="Capture timeout margin (s)",
        ),
        "frame_counter_bits": SettingSpec(
            int,
            default=64,
            choices=(16, 64),
            label="Frame counter width",
            help_text="Confirm rollover behavior during hardware qualification.",
        ),
    }

    @staticmethod
    def connection_spec(hardware: dict[str, Any]) -> CameraConnectionSpec:
        serial, path = hardware.get("serial_number"), hardware.get("binding_path")
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError("Emergent requires an explicit serial_number string")
        if not isinstance(path, str) or not os.path.isabs(os.path.expanduser(path)):
            raise ValueError("Emergent requires an absolute compiled binding_path")
        path = os.path.realpath(os.path.expanduser(path))
        return CameraConnectionSpec(
            ("emergent", serial), (path, "4.06.01"), (path, serial)
        )

    @staticmethod
    def connect(binding_path: str, serial_number: str) -> Any:
        from navigate.model.devices.APIs.emergent.transport import EmergentConnection

        return EmergentConnection.open(binding_path, serial_number)

    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if not isinstance(device_connection, CameraConnectionLease):
            raise TypeError("Emergent cameras require the shared camera factory")
        self._lease = device_connection
        self._connection = device_connection.connection
        self._owner = device_connection.owner_token
        self._closed = False
        self._claimed = False
        self._cancel = Event()
        self._frame_receipts = CameraReceiptState()
        self._condition = Condition(self._frame_receipts.lock)
        self._trigger_source = "Software"
        self._pending: float | None = None
        self._error: Exception | None = None
        self._buffers: list[np.ndarray] = []
        self._index = 0
        self._last_id: int | None = None
        self.requested = self.delivered = self.failed = 0
        supplied_pixel_size = configuration["configuration"]["microscopes"][
            microscope_name
        ]["camera"].get("pixel_size_in_microns")
        super().__init__(
            microscope_name, self._connection, configuration, *args, **kwargs
        )
        identity = self._connection.identity
        if identity.get("serial_number") != self.camera_parameters["hardware"][
            "serial_number"
        ] or identity.get("model") not in (
            "HZ-21000-G",
            "HZ-21000GM",
            "HZ-21000-G-M",
            "HZ-21000-G-M-E2",
        ):
            raise ValueError(
                "Connected camera does not match the configured HZ-21000-G"
            )
        self.camera_parameters.update(
            supported_sensor_modes=["Normal"],
            supported_readout_directions=[],
            supported_trigger_sources=["Software", "External"],
            supported_binning=["1x1"],
            cooling=False,
        )
        if supplied_pixel_size is None:
            self.camera_parameters["pixel_size_in_microns"] = 4.5
        self._frame_rate_limit = self.camera_parameters.get("frame_rate_limit_hz")
        if self._frame_rate_limit is not None and (
            isinstance(self._frame_rate_limit, bool)
            or not isinstance(self._frame_rate_limit, int)
            or self._frame_rate_limit < 0
        ):
            raise ValueError(
                "Emergent frame_rate_limit_hz must be a nonnegative integer"
            )
        self._pool_count = self.camera_parameters.get("sdk_buffer_count", 4)
        self._margin = float(self.camera_parameters.get("capture_timeout_margin", 2.0))
        self._counter_bits = self.camera_parameters.get("frame_counter_bits", 64)
        if (
            isinstance(self._pool_count, bool)
            or not isinstance(self._pool_count, int)
            or not 2 <= self._pool_count <= 64
            or not math.isfinite(self._margin)
            or self._margin <= 0
            or not isinstance(self._counter_bits, int)
            or self._counter_bits not in (16, 64)
        ):
            raise ValueError(
                "Invalid Emergent buffer, timeout or counter configuration"
            )
        with self._idle():
            self._check_mode()
            geometry = self._geometry()
            self.camera_parameters.update(
                x_pixels=geometry["x_pixels_max"], y_pixels=geometry["y_pixels_max"]
            )
            self.get_image_format()
            self.minimum_exposure_time = self._sdk.describe("Exposure")["minimum"] / 1e6
            self._probe_frame_period()
            if self._frame_rate_limit is not None:
                self._apply_exposure(self.get_exposure_time())

    def __str__(self) -> str:
        return "Emergent HZ-21000-G"

    @property
    def _sdk(self) -> Any:
        return self._connection.sdk

    @contextmanager
    def _idle(self) -> Iterator[None]:
        with self._connection.lock:
            if self._closed or self.is_acquiring or self._claimed:
                raise RuntimeError("Stop Emergent acquisition before changing settings")
            self._connection.claim(self._owner)
            try:
                yield
            finally:
                self._connection.release(self._owner)

    def _check_mode(self) -> None:
        for name in ("BinningHorizontal", "BinningVertical"):
            if self._sdk.describe(name)["available"] and self._sdk.get(name) != 1:
                raise ValueError("Emergent supports only 1x1 binning")
        if self._sdk.describe("ShortExposureMode")["available"] and self._sdk.get(
            "ShortExposureMode"
        ) not in (False, "Off"):
            raise ValueError(
                "Disable ShortExposureMode before using microsecond Exposure"
            )

    def _geometry(self) -> dict[str, int]:
        geometry = {}
        for axis, node in (("x", "Width"), ("y", "Height")):
            info = self._sdk.describe(node)
            # WidthMax/HeightMax are sensor limits, independent of current offset.
            limit_node = node + "Max"
            maximum = (
                self._sdk.get(limit_node)
                if self._sdk.describe(limit_node)["available"]
                else info["maximum"] + self._sdk.get("Offset" + axis.upper())
            )
            for suffix, value in (
                ("min", info["minimum"]),
                ("step", info["increment"]),
                ("max", maximum),
            ):
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise RuntimeError(f"Invalid {node} geometry")
                geometry[f"{axis}_pixels_{suffix}"] = value
        self.x_pixels, self.y_pixels = self._sdk.get("Width"), self._sdk.get("Height")
        self.min_image_width, self.min_image_height = (
            geometry["x_pixels_min"],
            geometry["y_pixels_min"],
        )
        self.step_image_width, self.step_image_height = (
            geometry["x_pixels_step"],
            geometry["y_pixels_step"],
        )
        for axis in ("x", "y"):
            geometry[f"{axis}_offset_step"] = self._sdk.describe(
                "Offset" + axis.upper()
            )["increment"]
        self.camera_parameters.update(geometry)
        return geometry

    def get_camera_geometry(self) -> dict[str, int]:
        with self._connection.lock:
            return self._geometry()

    def get_image_format(self) -> CameraImageFormat:
        with self._connection.lock:
            value = self._sdk.get("PixelFormat")
            if value not in ("Mono8", "Mono10"):
                raise ValueError(
                    f"Unsupported Emergent pixel format {value}; select Mono8 or Mono10"
                )
            return CameraImageFormat.for_bit_depth(int(value[4:]))

    def get_bit_depth(self) -> int:
        return self.get_image_format().bit_depth

    def get_advanced_setting_capabilities(self) -> dict[str, CameraSettingCapability]:
        result = super().get_advanced_setting_capabilities()
        with self._connection.lock:
            info = self._sdk.describe("PixelFormat")
            result["bit_depth"] = CameraSettingCapability(
                self.get_bit_depth(),
                tuple(int(v[4:]) for v in info["choices"] if v in ("Mono8", "Mono10")),
                info["writable"] and not self.is_acquiring,
            )
        return result

    def _snapshot(self) -> dict[str, Any]:
        return {
            name: self._sdk.get(name)
            for name in (
                "PixelFormat",
                "Width",
                "Height",
                "OffsetX",
                "OffsetY",
                "Exposure",
                "FrameRate",
            )
        }

    def _set_if_changed(self, name: str, value: Any) -> None:
        """Avoid expensive redundant format/height writes using fresh readback.

        Parameters
        ----------
        name : str
            PixelFormat or Height; callers hold the connection lock while idle.
        value : Any
            Validated target value. Changed values retain SDK write validation
            and readback verification; no hardware state is cached here.
        """
        if self._sdk.get(name) != value:
            self._sdk.set(name, value)

    def _restore(self, values: dict[str, Any]) -> None:
        try:
            self._sdk.set("FrameRate", self._sdk.describe("FrameRate")["minimum"])
            for name in ("OffsetX", "OffsetY"):
                self._sdk.set(name, 0)
            for name in (
                "PixelFormat",
                "Width",
                "Height",
                "OffsetX",
                "OffsetY",
                "Exposure",
                "FrameRate",
            ):
                if name in ("PixelFormat", "Height"):
                    self._set_if_changed(name, values[name])
                else:
                    self._sdk.set(name, values[name])
            if self._snapshot() != values:
                raise RuntimeError("Emergent settings restoration did not match")
            self._geometry()
            self._probe_frame_period()
        except Exception as error:
            self._connection.fault = f"Settings restoration failed: {error}"
            raise

    def snapshot_advanced_settings(self, setting: str | None = None) -> dict[str, Any]:
        with self._idle():
            return self._snapshot()

    def restore_advanced_settings(self, previous: dict[str, Any]) -> None:
        with self._idle():
            self._restore(previous)

    def set_bit_depth(self, bit_depth: int) -> int:
        CameraImageFormat._validate_bit_depth(bit_depth)
        if bit_depth not in (8, 10):
            raise ValueError("Emergent supports unpacked 8 or 10 bits")
        with self._idle():
            previous = self._snapshot()
            try:
                if self._frame_rate_limit is not None:
                    self._sdk.set(
                        "FrameRate", self._sdk.describe("FrameRate")["minimum"]
                    )
                self._set_if_changed("PixelFormat", f"Mono{bit_depth}")
                if any(
                    self._sdk.get(n) != previous[n]
                    for n in ("Width", "Height", "OffsetX", "OffsetY", "Exposure")
                ):
                    raise RuntimeError("Pixel format changed geometry or exposure")
                self._probe_frame_period()
                if self._frame_rate_limit is not None:
                    self._apply_exposure(previous["Exposure"] / 1e6)
                return self.get_bit_depth()
            except Exception as original:
                try:
                    self._restore(previous)
                except Exception as cleanup:
                    raise original from cleanup
                raise

    def set_sensor_mode(self, mode: str) -> None:
        if mode != "Normal":
            raise ValueError("Emergent supports Normal area mode only")

    def set_readout_direction(self, mode: str) -> None:
        raise ValueError("Emergent has no rolling-shutter readout direction")

    def set_line_interval(self, line_interval_time: float) -> bool:
        raise ValueError("Emergent has no rolling-shutter line interval")

    def calculate_light_sheet_exposure_time(
        self, full_chip_exposure_time: float, shutter_width: int
    ) -> tuple[float, float, float]:
        raise ValueError("Emergent does not support Light-Sheet sensor mode")

    def set_binning(self, binning: str = "1x1") -> bool:
        if binning != "1x1":
            raise ValueError("Emergent supports only 1x1 binning")
        with self._idle():
            self._check_mode()
        return True

    def set_ROI(
        self,
        roi_width: int = 5120,
        roi_height: int = 4096,
        center_x: int = 2560,
        center_y: int = 2048,
    ) -> bool:
        with self._idle():
            geometry = self._geometry()
            for size, center, axis in (
                (roi_width, center_x, "x"),
                (roi_height, center_y, "y"),
            ):
                if (
                    any(
                        isinstance(v, bool) or not isinstance(v, int)
                        for v in (size, center)
                    )
                    or not geometry[f"{axis}_pixels_min"]
                    <= size
                    <= geometry[f"{axis}_pixels_max"]
                    or (size - geometry[f"{axis}_pixels_min"])
                    % geometry[f"{axis}_pixels_step"]
                    or center - size // 2 < 0
                    or center - size // 2 + size > geometry[f"{axis}_pixels_max"]
                ):
                    raise ValueError("ROI violates sensor limits or increments")
            previous = self._snapshot()
            try:
                if self._frame_rate_limit is not None:
                    self._sdk.set(
                        "FrameRate", self._sdk.describe("FrameRate")["minimum"]
                    )
                for name in ("OffsetX", "OffsetY"):
                    self._sdk.set(name, 0)
                for name, value in (
                    ("Width", roi_width),
                    ("Height", roi_height),
                    ("OffsetX", center_x - roi_width // 2),
                    ("OffsetY", center_y - roi_height // 2),
                ):
                    if name == "Height":
                        self._set_if_changed(name, value)
                    else:
                        self._sdk.set(name, value)
                self._geometry()
                self._probe_frame_period()
                if self._frame_rate_limit is not None:
                    self._apply_exposure(previous["Exposure"] / 1e6)
            except Exception as original:
                try:
                    self._restore(previous)
                except Exception as cleanup:
                    raise original from cleanup
                raise
        return True

    def set_ROI_and_binning(
        self,
        roi_width: int = 5120,
        roi_height: int = 4096,
        center_x: int = 2560,
        center_y: int = 2048,
        binning: str = "1x1",
    ) -> bool:
        self.set_binning(binning)
        return self.set_ROI(roi_width, roi_height, center_x, center_y)

    def _exposure_us(self, value: float) -> int:
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            raise ValueError("Exposure must be finite positive seconds")
        info = self._sdk.describe("Exposure")
        increment = max(1, info["increment"])
        requested = value * 1e6
        if not info["minimum"] <= requested <= info["maximum"]:
            raise ValueError("Exposure outside camera limits")
        maximum = (
            info["minimum"]
            + ((info["maximum"] - info["minimum"]) // increment) * increment
        )
        return min(
            maximum,
            info["minimum"]
            + math.floor((requested - info["minimum"]) / increment + 0.5) * increment,
        )

    def _apply_exposure(self, seconds: float) -> None:
        if self._frame_rate_limit is not None:
            self._sdk.set("FrameRate", self._sdk.describe("FrameRate")["minimum"])
        value = self._exposure_us(seconds)
        self._sdk.set("Exposure", value)
        if self._frame_rate_limit is not None:
            limits = self._sdk.describe("FrameRate")
            target = limits["maximum"]
            if self._frame_rate_limit:
                target = min(target, self._frame_rate_limit)
            if target < limits["minimum"]:
                raise ValueError("Configured frame rate is below camera minimum")
            target = limits["minimum"] + (
                (target - limits["minimum"]) // max(1, limits["increment"])
            ) * max(1, limits["increment"])
            self._sdk.set("FrameRate", target)
            if self._sdk.describe("Exposure")["maximum"] < value:
                # Firmware 3.49's advertised FrameRate maximum can make its
                # Exposure maximum a few microseconds shorter than requested.
                # Search legal rate increments; never silently shorten exposure.
                minimum = limits["minimum"]
                increment = max(1, limits["increment"])
                low, high = 0, (target - minimum) // increment
                while low < high:
                    middle = (low + high + 1) // 2
                    self._sdk.set("FrameRate", minimum + middle * increment)
                    if self._sdk.describe("Exposure")["maximum"] >= value:
                        low = middle
                    else:
                        high = middle - 1
                self._sdk.set("FrameRate", minimum + low * increment)
                # Setting a too-fast rate may have clamped Exposure already.
                self._sdk.set("Exposure", value)
            if (
                self._sdk.describe("Exposure")["maximum"] < value
                or self._sdk.get("Exposure") != value
            ):
                raise RuntimeError("Frame rate changed the confirmed exposure")

    def set_exposure_time(self, exposure_time: float) -> bool:
        with self._connection.lock:
            if self.is_acquiring:
                # Firmware can narrow the writable range while armed. An exact
                # repeat of the confirmed readback is a no-op, not a new write.
                if (
                    not isinstance(exposure_time, bool)
                    and math.isfinite(exposure_time)
                    and math.isclose(
                        exposure_time,
                        self.get_exposure_time(),
                        rel_tol=0,
                        abs_tol=1e-12,
                    )
                ):
                    return True
                raise RuntimeError("Emergent exposure changes require idle acquisition")
            with self._idle():
                previous = self._snapshot()
                try:
                    self._check_mode()
                    self._apply_exposure(exposure_time)
                except Exception:
                    self._restore(previous)
                    raise
        return True

    def get_exposure_time(self) -> float:
        with self._connection.lock:
            return self._sdk.get("Exposure") / 1e6

    def confirm_exposure_timing(
        self, exposure_time: float, shutter_width: int | None = None
    ) -> CameraExposureTiming:
        if shutter_width is not None:
            raise ValueError("Emergent has no light-sheet shutter width")
        with self._idle():
            previous = self._snapshot()
            try:
                self._check_mode()
                self._apply_exposure(exposure_time)
                actual = self.get_exposure_time()
                timing = CameraExposureTiming(actual, actual)
            except Exception as original:
                try:
                    self._restore(previous)
                except Exception as cleanup:
                    raise original from cleanup
                raise
            self._restore(previous)
            return timing

    def _probe_frame_period(self) -> None:
        """Estimate the minimum period at shortest exposure, only while idle."""
        exposure, rate = self._sdk.get("Exposure"), self._sdk.get("FrameRate")
        try:
            self._sdk.set("FrameRate", self._sdk.describe("FrameRate")["minimum"])
            self._sdk.set("Exposure", self._sdk.describe("Exposure")["minimum"])
            maximum = self._sdk.describe("FrameRate")["maximum"]
            if isinstance(maximum, bool) or not math.isfinite(maximum) or maximum <= 0:
                raise RuntimeError("Emergent maximum FrameRate is unavailable")
        finally:
            self._sdk.set("Exposure", exposure)
            self._sdk.set("FrameRate", rate)
        self._minimum_sensor_period = 1.0 / maximum

    def calculate_readout_time(self) -> float:
        """Return a minimum-frame-period estimate, not a measured sensor readout.

        This is probed at minimum exposure for the current ROI/format. The saved
        FrameRate limiter belongs to acquisition pacing, not this estimate.
        """
        return self._minimum_sensor_period

    def set_trigger_mode(self, trigger_source: str = "Software") -> None:
        if trigger_source not in ("Software", "External"):
            raise ValueError("Emergent supports Software or External triggering")
        debounce = self.camera_parameters.get("external_trigger_debounce_count", 50)
        if type(debounce) is not int or not 0 <= debounce <= 65535:
            raise ValueError("Invalid external trigger debounce count")
        with self._idle():
            # The AS-B bank must be selected explicitly. Failed preparation cannot
            # silently leave a different bank armed on a later capture.
            try:
                if self._sdk.describe("TriggerSelector")["available"]:
                    choices = self._sdk.describe("TriggerSelector")["choices"]
                    for bank in choices:
                        if bank != "AcquisitionStart":
                            self._sdk.set("TriggerSelector", bank)
                            self._sdk.set("TriggerMode", "Off")
                    self._sdk.set("TriggerSelector", "AcquisitionStart")
                self._sdk.set("TriggerMode", "Off")
                for name, value in (
                    ("AcquisitionMode", "MultiFrame"),
                    (
                        "TriggerSource",
                        "Software" if trigger_source == "Software" else "Hardware",
                    ),
                    ("AcquisitionFrameCount", 1),
                ):
                    self._sdk.set(name, value)
                if self._sdk.describe("PtpMode")["available"]:
                    self._sdk.set("PtpMode", "Off")
                if trigger_source == "External":
                    for name, value in (
                        ("GPI_4_Mode", "Exposure"),
                        ("GPI_Start_Exp_Mode", "GPI_4"),
                        ("GPI_Start_Exp_Event", "Rising_Edge"),
                        ("GPI_End_Exp_Mode", "Internal"),
                        ("GPI_4_Debounce_Count", debounce),
                        ("Trigger_Delay", 0),
                    ):
                        self._sdk.set(name, value)
                self._sdk.set("TriggerMode", "On")
                self._trigger_source = trigger_source
            except Exception as error:
                self._connection.fault = f"Trigger configuration incomplete: {error}"
                raise

    def snapshot_trigger_settings(self) -> dict[str, Any]:
        """Save selector banks and GPIO settings for a bounded commissioning epoch."""
        with self._idle():
            names = (
                "AcquisitionMode",
                "AcquisitionFrameCount",
                "PtpMode",
                "GPI_4_Mode",
                "GPI_Start_Exp_Mode",
                "GPI_Start_Exp_Event",
                "GPI_End_Exp_Mode",
                "GPI_4_Debounce_Count",
                "Trigger_Delay",
                "GPO_0_Mode",
                "GPO_0_Polarity",
            )
            values = {
                n: self._sdk.get(n) for n in names if self._sdk.describe(n)["available"]
            }
            selector = self._sdk.get("TriggerSelector")
            banks = {}
            try:
                for bank in self._sdk.describe("TriggerSelector")["choices"]:
                    self._sdk.set("TriggerSelector", bank)
                    banks[bank] = {
                        n: self._sdk.get(n) for n in ("TriggerMode", "TriggerSource")
                    }
            finally:
                try:
                    self._sdk.set("TriggerSelector", selector)
                except Exception as error:
                    self._connection.fault = (
                        f"Trigger selector restoration failed: {error}"
                    )
                    raise
            return dict(
                values=values,
                banks=banks,
                selector=selector,
                source=self._trigger_source,
            )

    def restore_trigger_settings(self, saved: dict[str, Any]) -> None:
        """Restore all saved banks and GPIO nodes only after confirmed stream stop."""
        with self._idle():
            try:
                for bank in saved["banks"]:
                    self._sdk.set("TriggerSelector", bank)
                    self._sdk.set("TriggerMode", "Off")
                for name, value in saved["values"].items():
                    self._sdk.set(name, value)
                for bank, values in saved["banks"].items():
                    self._sdk.set("TriggerSelector", bank)
                    self._sdk.set("TriggerSource", values["TriggerSource"])
                    self._sdk.set("TriggerMode", values["TriggerMode"])
                self._sdk.set("TriggerSelector", saved["selector"])
                self._trigger_source = saved["source"]
            except Exception as error:
                self._connection.fault = f"Trigger settings restoration failed: {error}"
                raise

    def configure_exposure_output(self) -> dict[str, Any]:
        """Select active-high exposure feedback on TTL GPO_0 (12-pin port pin 7)."""
        with self._idle():
            for name, value in (("GPO_0_Mode", "Exposure"), ("GPO_0_Polarity", True)):
                self._sdk.set(name, value)
            return {n: self._sdk.get(n) for n in ("GPO_0_Mode", "GPO_0_Polarity")}

    def get_frame_receipt_capabilities(self) -> FrameReceiptCapabilities:
        """Report software-owned copies; host timestamps are not exposure times."""
        return FrameReceiptCapabilities(
            True, True, "emergent_frame_id_checked_delivery_count", "receipt_poll", ""
        )

    def arm_frame_receipts(self, stream: FrameStream) -> None:
        """Bind a unique slab stream before capture starts."""
        with self._condition:
            if self.is_acquiring or self._claimed:
                raise RuntimeError("Stop Emergent acquisition before arming receipts")
            self._frame_receipts.arm(stream)

    def disarm_frame_receipts(self) -> None:
        """Return a confirmed stopped capture to legacy polling."""
        with self._condition:
            if self.is_acquiring or self._claimed:
                raise RuntimeError(
                    "Stop Emergent acquisition before disarming receipts"
                )
            self._frame_receipts.disarm()

    def get_frame_receipts(
        self, timeout_ms: int = 0, *, max_frames: int | None = None
    ) -> FrameBatch:
        """Receive bounded batches, checking SDK frame-ID continuity before publication.

        Sequence zero is the first delivered frame, not proof that the first DAQ
        pulse was accepted. Slab accounting must compare independent NI counters.
        """
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= 5000:
            raise ValueError("Receipt timeout must be an integer from 0 to 5000 ms")
        if max_frames is not None and (type(max_frames) is not int or max_frames < 1):
            raise ValueError("Receipt batch limit must be a positive integer")
        with self._condition:
            state = self._frame_receipts
            state.require_stream()
            if state.issue is not None:
                return state.fail(state.issue.code, state.issue.detail)
            deadline = time.monotonic() + timeout_ms / 1000
            received = 0
            limit = min(state.capacity, max_frames or state.capacity)
            try:
                while state.running and received < limit and not self._cancel.is_set():
                    remaining = max(0, int((deadline - time.monotonic()) * 1000))
                    frames = self._poll_frame(timeout_ms=min(20, remaining))
                    if frames:
                        received += len(frames)
                    elif received or time.monotonic() >= deadline:
                        break
                if self._error:
                    raise self._error
            except Exception as error:
                return state.fail("emergent_capture_failed", str(error))
            return state.observe(
                state.count,
                (state.count - 1) % state.capacity if state.count else -1,
                source="emergent_frame_id_checked_delivery_count",
                status=(
                    "ready" if received else "timeout" if state.running else "stopped"
                ),
            )

    def copy_frame(self, receipt: FrameReceipt, target: np.ndarray) -> None:
        """Copy a checked generation while excluding the only CPU ring producer."""
        with self._condition:
            self._frame_receipts.validate_copy(receipt)
            if not self._buffers:
                raise RuntimeError("Emergent capture storage has been released")
            source = self._buffers[receipt.buffer_slot]
            if (
                not isinstance(target, np.ndarray)
                or target.shape != source.shape
                or target.dtype != source.dtype
                or not target.flags.c_contiguous
                or not target.flags.writeable
                or any(np.shares_memory(target, b) for b in self._buffers)
            ):
                raise ValueError(
                    "Stable copy requires matching independent writable storage"
                )
            np.copyto(target, source, casting="no")

    def initialize_image_series(
        self, data_buffer: Any = None, number_of_frames: int = 100
    ) -> None:
        with self._condition:
            self._frame_receipts.check_start(number_of_frames)
            self._initialize_image_series(data_buffer, number_of_frames)
            self._frame_receipts.started(number_of_frames)

    def _initialize_image_series(self, data_buffer: Any, number_of_frames: int) -> None:
        if self.is_acquiring or self._claimed:
            raise RuntimeError("Emergent acquisition already active")
        self.set_trigger_mode(self._trigger_source)
        with self._connection.lock:
            self._check_mode()
            self._geometry()
            fmt = self.get_image_format()
            if data_buffer is None and self._frame_receipts.enabled:
                data_buffer = [
                    np.empty((self.y_pixels, self.x_pixels), fmt.dtype)
                    for _ in range(number_of_frames)
                ]
            buffers = list(data_buffer) if data_buffer is not None else []
            if len(buffers) != number_of_frames or not buffers:
                raise ValueError("Emergent destination ring count differs")
            shape = (self.y_pixels, self.x_pixels)
            if any(
                not isinstance(b, np.ndarray)
                or b.shape != shape
                or b.dtype != np.dtype(fmt.dtype)
                or not b.flags.c_contiguous
                or not b.flags.writeable
                for b in buffers
            ):
                raise ValueError("Emergent destination ring shape/dtype/layout differs")
            spans = sorted(
                (int(b.ctypes.data), int(b.ctypes.data) + b.nbytes) for b in buffers
            )
            if any(right[0] < left[1] for left, right in zip(spans, spans[1:])):
                raise ValueError("Emergent destination slots must not overlap")
            self._connection.claim(self._owner)
            self._claimed = True
            self._buffers, self._index, self._last_id = buffers, 0, None
            self._pending, self._error = None, None
            self.requested = self.delivered = self.failed = 0
            self._timeout = self.get_exposure_time() + self._margin
            rate = self._sdk.get("FrameRate")
            if isinstance(rate, bool) or not math.isfinite(rate) or rate <= 0:
                raise RuntimeError("Emergent FrameRate readback is unavailable")
            self.minimum_frame_interval = max(
                1.0 / rate, self.get_exposure_time() + self.calculate_readout_time()
            )
            self._cancel.clear()
            try:
                self._connection.start(
                    self._owner, shape, fmt.bit_depth, self._pool_count
                )
                self.is_acquiring = True
            except Exception as original:
                try:
                    self.close_image_series()
                except Exception as cleanup:
                    raise original from cleanup
                raise

    def request_acquisition_stop(self) -> None:
        """Cancel waits without taking the SDK lock or freeing DMA memory."""
        self._cancel.set()

    def _fail(self, error: Exception) -> None:
        if self._error is None:
            self.failed += 1
            self._error = error
        self._cancel.set()
        self._condition.notify_all()

    def generate_new_frame(self) -> None:
        with self._condition:
            if self._trigger_source != "Software":
                raise RuntimeError("Software commands are disabled in External mode")
            while self._pending is not None and not self._cancel.is_set():
                remaining = self._pending - time.monotonic()
                if remaining <= 0:
                    self._fail(
                        TimeoutError(
                            "Emergent software exposure did not deliver a frame"
                        )
                    )
                    break
                self._condition.wait(min(0.05, remaining))
            if self._error:
                raise self._error
            if self._cancel.is_set():
                return
            if not self.is_acquiring:
                raise RuntimeError("Emergent acquisition is not armed")
            self._pending = time.monotonic() + self._timeout
            self.requested += 1
            try:
                self._connection.trigger(self._owner)
                self._condition.notify_all()
            except Exception as error:
                self._fail(error)
                raise

    def get_new_frame(self) -> list[int]:
        """Wait for a pending exposure using cancellable, finite native polls.

        Before the first command, return an empty poll after at most 500 ms.
        Once submitted, the exposure deadline governs the wait rather than the
        model's generic empty-poll counter. SDK locks are released between polls.
        """
        if self._frame_receipts.enabled:
            raise RuntimeError("Legacy polling cannot consume a receipt capture")
        idle_deadline = time.monotonic() + 0.5
        while True:
            frames = self._poll_frame()
            if frames or self._cancel.is_set() or not self.is_acquiring:
                return frames
            with self._condition:
                if self._pending is None:
                    remaining = idle_deadline - time.monotonic()
                    if remaining <= 0:
                        return []
                    if self._trigger_source == "Software":
                        self._condition.wait(min(0.05, remaining))
                    continue
            self._cancel.wait(0.001)

    def _poll_frame(self, timeout_ms: int | None = None) -> list[int]:
        with self._condition:
            if self._error:
                raise self._error
            if self._cancel.is_set() or not self.is_acquiring:
                return []
            try:
                identifier = self._connection.read_into(
                    self._owner,
                    self._buffers[self._index],
                    timeout_ms=(
                        timeout_ms
                        if timeout_ms is not None
                        else (
                            20
                            if self._trigger_source == "External"
                            or self._pending is not None
                            else 0
                        )
                    ),
                )
                if identifier is None:
                    if self._pending is not None and time.monotonic() >= self._pending:
                        raise TimeoutError("Emergent software exposure timed out")
                    return []
                if self._pending is None and self._trigger_source == "Software":
                    raise RuntimeError("Emergent delivered an unsolicited frame")
                modulus = 1 << self._counter_bits
                if (
                    not 0 <= identifier < modulus
                    or self._last_id is not None
                    and identifier != (self._last_id + 1) % modulus
                ):
                    raise RuntimeError("Emergent frame counter gap or duplicate")
                self._last_id = identifier
                self._pending = None
                self.delivered += 1
                self._frame_receipts.count = self.delivered
                index = self._index
                self._index = (index + 1) % len(self._buffers)
                self._condition.notify_all()
                return [index]
            except Exception as error:
                self._fail(error)
                raise

    def close_image_series(self) -> None:
        self.request_acquisition_stop()
        with self._condition, self._connection.lock:
            if self._claimed:
                self._connection.stop(self._owner)
                if self._frame_receipts.enabled and self._connection.discarded_on_stop:
                    self._frame_receipts.fail(
                        "late_frames_on_stop",
                        f"{self._connection.discarded_on_stop} unconsumed SDK frames during stop",
                    )
                self._connection.release(self._owner)
                self._claimed = False
            self.is_acquiring = False
            self._frame_receipts.running = False
            self._pending = None
            self._buffers = []
            self._condition.notify_all()

    def close_camera(self) -> None:
        if not self._closed:
            self.close_image_series()
            self._lease.close()
            self._closed = True
