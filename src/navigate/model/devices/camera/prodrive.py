# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Yooka camera adapter using Navigate's existing CameraBase contract.

The optional vendor transport is imported only when connecting real hardware.
Producer buffers remain owned until copied and returned; no SDK-backed view is
published as a Navigate image. Full-rate dual-grabber operation and slab timing
still require physical qualification with the installed producer and firmware.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, ClassVar

import numpy as np

from navigate.config.camera_settings import seed_camera_defaults
from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.format import (
    CameraExposureTiming,
    CameraImageFormat,
    CameraSettingCapability,
)
from navigate.model.devices.camera.frame_receipts import FrameReceiptCapabilities
from navigate.model.devices.camera.shared_connection import (
    CameraConnectionLease,
    CameraConnectionSpec,
)
from navigate.model.devices.device_types import SharedCameraDevice
from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameIssue,
    FrameReceipt,
    FrameStream,
    FrameTimestamp,
)


class ProdriveYooka21FCamera(CameraBase, SharedCameraDevice):
    """Global-shutter area acquisition with checked GenICam readbacks.

    Only unpacked Mono8/Mono10/Mono12 and unbinned acquisition are supported by
    this initial adapter. External wiring must be named explicitly in hardware
    configuration. AcquisitionStart triggering is disabled; FrameStart selects
    either that configured input or internal free running acquisition.
    """

    requires_exposure_confirmation = True
    requires_idle_exposure = True
    _formats: ClassVar[dict[str, int]] = {"Mono8": 8, "Mono10": 10, "Mono12": 12}

    @staticmethod
    def connection_spec(hardware: dict[str, Any]) -> CameraConnectionSpec:
        """Identify one physical serial and its canonical producer path."""
        serial = hardware.get("serial_number")
        cti = hardware.get("cti_path")
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError("Yooka requires an explicit serial_number string")
        if not isinstance(cti, str) or not cti.strip():
            raise ValueError("Yooka requires the installed vendor cti_path")
        path = os.path.normcase(os.path.realpath(os.path.expanduser(cti)))
        return CameraConnectionSpec(
            ("prodrive_yooka", serial), ("gentl", path), (path, serial)
        )

    @staticmethod
    def connect(cti_path: str, serial_number: str) -> Any:
        """Open the optional SDK only for an explicitly selected real camera."""
        from navigate.model.devices.APIs.prodrive.gentl import GenTLConnection

        return GenTLConnection.open(cti_path, serial_number, expected_model="Yooka-21F")

    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if not isinstance(device_connection, CameraConnectionLease):
            raise TypeError(
                "Yooka cameras must use the shared startup connection factory"
            )
        self._lease = device_connection
        self._connection = device_connection.connection
        self._owner = device_connection.owner_token
        self._claimed = False
        self._closed = False
        self._readiness_restore: dict[str, Any] | None = None
        self._buffers: list[Any] = []
        self._pending: dict[int, tuple[FrameReceipt, Any]] = {}
        self._unissued: list[Any] = []
        self._stream: FrameStream | None = None
        self._armed: FrameStream | None = None
        self._used_streams: set[FrameStream] = set()
        self._receipts_enabled = False
        self._origin: int | None = None
        self._last_sequence = -1
        self._issue: FrameIssue | None = None
        supplied_pixel_size = (
            configuration.get("configuration", {})
            .get("microscopes", {})
            .get(microscope_name, {})
            .get("camera", {})
            .get("pixel_size_in_microns")
        )
        super().__init__(
            microscope_name, self._connection, configuration, *args, **kwargs
        )
        if (
            self._connection.identity.get("model") != "Yooka-21F"
            or self._connection.identity.get("serial_number")
            != self.camera_parameters["hardware"]["serial_number"]
        ):
            raise ValueError("Camera identity is not the configured Yooka-21F")
        self.camera_parameters["supported_sensor_modes"] = ["Normal"]
        self.camera_parameters["supported_readout_directions"] = []
        self.camera_parameters["supported_trigger_sources"] = ["External", "Internal"]
        self.camera_parameters["cooling"] = False
        if supplied_pixel_size is None:
            self.camera_parameters["pixel_size_in_microns"] = 4.5
        seed_camera_defaults(configuration)
        with self._idle():
            geometry = self._refresh_geometry()
            self.camera_parameters["x_pixels"] = geometry["x_pixels_max"]
            self.camera_parameters["y_pixels"] = geometry["y_pixels_max"]
            self.get_image_format()
            self._check_binning()
            self.minimum_exposure_time = (
                self._positive(
                    self._connection.describe_node("ExposureTime")["minimum"],
                    "minimum exposure",
                )
                / 1e6
            )

    def __str__(self) -> str:
        return "Prodrive Yooka 21F"

    @staticmethod
    def _positive(value: Any, name: str) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"{name} must be a finite positive number")
        return float(value)

    @contextmanager
    def _idle(self) -> Iterator[None]:
        with self._connection.lock:
            if self._closed or self.is_acquiring or self._claimed:
                raise RuntimeError("Stop camera acquisition before changing settings")
            self._connection.claim(self._owner)
            try:
                yield
            finally:
                self._connection.release(self._owner)

    def _write(self, values: dict[str, Any]) -> dict[str, Any]:
        return self._connection.write_nodes(self._owner, values)

    def _rollback_failed(self, error: Exception) -> None:
        self._connection.mark_cleanup_failed(
            self._owner, f"Camera settings restoration failed: {error}"
        )

    def _check_binning(self) -> None:
        if any(
            self._connection.read_node(name) != 1
            for name in ("BinningHorizontal", "BinningVertical")
        ):
            raise ValueError("The Yooka adapter currently supports only 1x1 binning")

    def _refresh_geometry(self) -> dict[str, int]:
        geometry = {}
        for axis, node in (("x", "Width"), ("y", "Height")):
            info = self._connection.describe_node(node)
            for suffix, key in (("min", "minimum"), ("step", "increment")):
                value = info.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise RuntimeError(f"Missing camera geometry: {node} {key}")
                geometry[f"{axis}_pixels_{suffix}"] = value
            maximum = self._connection.read_node(node + "Max")
            if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 1:
                raise RuntimeError(f"Missing camera geometry: {node}Max")
            geometry[f"{axis}_pixels_max"] = maximum
        self.x_pixels = int(self._connection.read_node("Width"))
        self.y_pixels = int(self._connection.read_node("Height"))
        self.min_image_width, self.min_image_height = (
            geometry["x_pixels_min"],
            geometry["y_pixels_min"],
        )
        self.step_image_width, self.step_image_height = (
            geometry["x_pixels_step"],
            geometry["y_pixels_step"],
        )
        self.camera_parameters.update(geometry)
        return geometry

    def get_camera_geometry(self) -> dict[str, int]:
        with self._connection.lock:
            return self._refresh_geometry()

    def get_image_format(self) -> CameraImageFormat:
        with self._connection.lock:
            pixel_format = self._connection.read_node("PixelFormat")
            if pixel_format not in self._formats:
                raise ValueError(
                    f"Unsupported Yooka pixel format: {pixel_format}; "
                    "select unpacked Mono8, Mono10 or Mono12"
                )
            return CameraImageFormat.for_bit_depth(self._formats[pixel_format])

    def get_bit_depth(self) -> int:
        depth = self.get_image_format().bit_depth
        assert depth is not None
        return depth

    def get_advanced_setting_capabilities(self) -> dict[str, CameraSettingCapability]:
        capabilities = super().get_advanced_setting_capabilities()
        with self._connection.lock:
            info = self._connection.describe_node("PixelFormat")
            choices = tuple(
                self._formats[value]
                for value in info.get("choices", ())
                if value in self._formats
            )
            capabilities["bit_depth"] = CameraSettingCapability(
                self.get_bit_depth(),
                choices,
                bool(info.get("writable")) and not self.is_acquiring,
                reason="Only unpacked monochrome formats are supported.",
            )
        return capabilities

    def snapshot_advanced_settings(self, setting: str | None = None) -> dict[str, Any]:
        """Snapshot format, geometry and coupled timing before idle edits."""
        with self._idle():
            return self._settings_snapshot()

    def _settings_snapshot(self) -> dict[str, Any]:
        return {
            name: self._connection.read_node(name)
            for name in (
                "PixelFormat",
                "Width",
                "Height",
                "OffsetX",
                "ExposureMode",
                "ExposureTime",
                "AcquisitionFrameRate",
                "AcquisitionFrameRateEnable",
            )
        }

    def restore_advanced_settings(self, previous: dict[str, Any]) -> None:
        with self._idle():
            self._restore_settings(previous)

    def _restore_settings(self, previous: dict[str, Any]) -> None:
        try:
            self._write({"PixelFormat": previous["PixelFormat"]})
            self._write({"OffsetX": 0})
            self._write({"Width": previous["Width"], "Height": previous["Height"]})
            self._write({"OffsetX": previous["OffsetX"]})
            # Format and ROI may clamp the rate. Shorten exposure first so the
            # old rate can be restored without violating the current period.
            if (
                self._connection.read_node("AcquisitionFrameRate")
                != previous["AcquisitionFrameRate"]
            ):
                self._write(
                    {
                        "ExposureMode": "Timed",
                        "ExposureTime": self._connection.describe_node("ExposureTime")[
                            "minimum"
                        ],
                    }
                )
                self._write({"AcquisitionFrameRateEnable": True})
                self._write({"AcquisitionFrameRate": previous["AcquisitionFrameRate"]})
            self._write(
                {
                    "ExposureMode": previous["ExposureMode"],
                    "ExposureTime": previous["ExposureTime"],
                }
            )
            if (
                self._connection.read_node("AcquisitionFrameRateEnable")
                != previous["AcquisitionFrameRateEnable"]
            ):
                self._write(
                    {
                        "AcquisitionFrameRateEnable": previous[
                            "AcquisitionFrameRateEnable"
                        ]
                    }
                )
            if self._settings_snapshot() != previous:
                raise RuntimeError(
                    "Camera format, ROI or timing restoration readback differs"
                )
            self._refresh_geometry()
        except Exception as error:
            self._rollback_failed(error)
            raise

    def set_bit_depth(self, bit_depth: int) -> int:
        CameraImageFormat._validate_bit_depth(bit_depth)
        if bit_depth not in self._formats.values():
            raise ValueError("Yooka supports unpacked 8, 10 or 12 bit images")
        with self._idle():
            previous = self._settings_snapshot()
            try:
                self._write({"PixelFormat": f"Mono{bit_depth}"})
                self._check_binning()
                self._refresh_geometry()
                if any(
                    self._connection.read_node(name) != previous[name]
                    for name in ("Width", "Height", "OffsetX")
                ):
                    raise RuntimeError("Changing precision altered the requested ROI")
                return self.get_bit_depth()
            except Exception:
                self._restore_settings(previous)
                raise

    def set_sensor_mode(self, mode: str) -> None:
        if mode != "Normal":
            raise ValueError("Yooka supports Normal global-shutter area mode only")

    def set_readout_direction(self, mode: str) -> None:
        raise ValueError("Yooka has no rolling-shutter readout direction")

    def set_line_interval(self, line_interval_time: float) -> bool:
        raise ValueError("Yooka has no rolling-shutter line interval")

    def calculate_light_sheet_exposure_time(
        self, full_chip_exposure_time: float, shutter_width: int
    ) -> tuple[float, float, float]:
        raise ValueError("Yooka does not support rolling-shutter Light-Sheet mode")

    def set_binning(self, binning: str = "1x1") -> bool:
        if binning != "1x1":
            raise ValueError("The Yooka adapter currently supports only 1x1 binning")
        with self._idle():
            self._check_binning()
        return True

    def set_ROI(
        self,
        roi_width: int = 2048,
        roi_height: int = 2048,
        center_x: int = 1024,
        center_y: int = 1024,
    ) -> bool:
        with self._idle():
            geometry = self._refresh_geometry()
            for size, center, axis in (
                (roi_width, center_x, "x"),
                (roi_height, center_y, "y"),
            ):
                if (
                    any(
                        isinstance(value, bool) or not isinstance(value, int)
                        for value in (size, center)
                    )
                    or not geometry[f"{axis}_pixels_min"]
                    <= size
                    <= geometry[f"{axis}_pixels_max"]
                    or (size - geometry[f"{axis}_pixels_min"])
                    % geometry[f"{axis}_pixels_step"]
                ):
                    raise ValueError(
                        "ROI must match the live camera limits and increments"
                    )
            if center_y != geometry["y_pixels_max"] // 2:
                raise ValueError("Yooka vertical ROI is centered; OffsetY is read-only")
            offset_x = center_x - roi_width // 2
            if offset_x < 0 or offset_x + roi_width > geometry["x_pixels_max"]:
                raise ValueError("ROI is outside the sensor")
            previous = self._settings_snapshot()
            try:
                self._write({"OffsetX": 0})
                self._write({"Width": roi_width, "Height": roi_height})
                self._write({"OffsetX": offset_x})
                if (
                    self._connection.read_node("OffsetY")
                    != (geometry["y_pixels_max"] - roi_height) // 2
                ):
                    raise RuntimeError(
                        "Camera did not confirm the centered vertical ROI"
                    )
                self._refresh_geometry()
            except Exception:
                self._restore_settings(previous)
                raise
        return True

    def set_ROI_and_binning(
        self,
        roi_width: int = 2048,
        roi_height: int = 2048,
        center_x: int = 1024,
        center_y: int = 1024,
        binning: str = "1x1",
    ) -> bool:
        self.set_binning(binning)
        return self.set_ROI(roi_width, roi_height, center_x, center_y)

    def set_exposure_time(self, exposure_time: float) -> bool:
        exposure = self._positive(exposure_time, "Exposure time") * 1e6
        with self._connection.lock:
            if self.is_acquiring:
                if self._connection.read_node(
                    "ExposureMode"
                ) == "Timed" and math.isclose(
                    self._connection.read_node("ExposureTime"),
                    exposure,
                    rel_tol=0.0,
                    abs_tol=1e-3,
                ):
                    return True
                raise RuntimeError(
                    "Yooka exposure cannot change during acquisition; all channels "
                    "must use the same confirmed exposure"
                )
        with self._idle():
            self._write({"ExposureMode": "Timed", "ExposureTime": exposure})
        return True

    def get_exposure_time(self) -> float:
        with self._connection.lock:
            return (
                self._positive(
                    self._connection.read_node("ExposureTime"), "ExposureTime readback"
                )
                / 1e6
            )

    def confirm_exposure_timing(
        self, exposure_time: float, shutter_width: int | None = None
    ) -> CameraExposureTiming:
        if shutter_width is not None:
            raise ValueError("Yooka does not support Light-Sheet shutter width")
        value = self._positive(exposure_time, "Exposure time") * 1e6
        with self._idle():
            previous = {
                name: self._connection.read_node(name)
                for name in ("ExposureMode", "ExposureTime")
            }
            try:
                self._write({"ExposureMode": "Timed", "ExposureTime": value})
                confirmed = self.get_exposure_time()
                return CameraExposureTiming(confirmed, confirmed)
            finally:
                try:
                    self._write(previous)
                except Exception as error:
                    self._rollback_failed(error)
                    raise

    def calculate_readout_time(self) -> float:
        """Return conservative legacy pacing, not measured readout/trigger timing.

        One full period at the camera's live maximum AcquisitionFrameRate is
        added to exposure by the legacy scheduler. This deliberately does not
        claim overlapping acquisition or qualify external trigger acceptance.
        """
        with self._connection.lock:
            maximum = self._connection.describe_node("AcquisitionFrameRate").get(
                "maximum"
            )
            return 1 / self._positive(maximum, "AcquisitionFrameRate maximum")

    def set_trigger_mode(self, trigger_source: str = "External") -> None:
        if trigger_source not in ("External", "Internal"):
            raise ValueError("Trigger source must be External or Internal")
        source = self.camera_parameters["hardware"].get("trigger_source")
        if trigger_source == "External" and source not in ("Line0", "LinkTrigger0"):
            raise ValueError(
                "Configure the actual Yooka external trigger_source: "
                "Line0 or LinkTrigger0"
            )
        with self._idle():
            selector = self._connection.read_node("TriggerSelector")
            acquisition = {
                name: self._connection.read_node(name)
                for name in ("AcquisitionMode", "ExposureMode")
            }
            banks = {}
            try:
                for bank in ("AcquisitionStart", "FrameStart"):
                    self._write({"TriggerSelector": bank})
                    banks[bank] = {
                        name: self._connection.read_node(name)
                        for name in (
                            "TriggerMode",
                            "TriggerSource",
                            "TriggerActivation",
                        )
                    }
                self._write(
                    {"TriggerSelector": "AcquisitionStart", "TriggerMode": "Off"}
                )
                self._write({"TriggerSelector": "FrameStart", "TriggerMode": "Off"})
                if trigger_source == "External":
                    self._write(
                        {
                            "TriggerSource": source,
                            "TriggerActivation": "RisingEdge",
                            "TriggerMode": "On",
                        }
                    )
                self._write({"AcquisitionMode": "Continuous", "ExposureMode": "Timed"})
            except Exception:
                try:
                    for bank, values in banks.items():
                        self._write({"TriggerSelector": bank, "TriggerMode": "Off"})
                        self._write(
                            {
                                "TriggerSource": values["TriggerSource"],
                                "TriggerActivation": values["TriggerActivation"],
                                "TriggerMode": values["TriggerMode"],
                            }
                        )
                    self._write({"TriggerSelector": selector})
                    self._write(acquisition)
                except Exception as error:  # noqa: BLE001 - retain ownership
                    self._rollback_failed(error)
                raise

    def get_frame_receipt_capabilities(self) -> FrameReceiptCapabilities:
        return FrameReceiptCapabilities(
            True,
            bool(self._connection.stable_copy),
            "gentl_frame_id_relative_to_first",
            "producer_or_host_receipt",
            "First-frame loss cannot be inferred from a relative frame ID; "
            "independent event counts are required.",
        )

    def arm_frame_receipts(self, stream: FrameStream) -> None:
        with self._connection.lock:
            if self.is_acquiring or self._pending or self._claimed:
                raise RuntimeError("Stop the current capture before arming receipts")
            if not isinstance(stream, FrameStream):
                raise TypeError("Receipt capture requires a FrameStream")
            if stream in self._used_streams:
                raise ValueError("A frame stream cannot be reused")
            self._armed, self._receipts_enabled = stream, True

    def disarm_frame_receipts(self) -> None:
        with self._connection.lock:
            if self.is_acquiring or self._pending or self._claimed:
                raise RuntimeError("Stop the current capture before disarming receipts")
            self._armed = self._stream = None
            self._receipts_enabled = False

    def initialize_image_series(
        self, data_buffer: list[Any] | None = None, number_of_frames: int = 100
    ) -> None:
        with self._connection.lock:
            if self._closed or self.is_acquiring or self._claimed:
                raise RuntimeError(
                    "Camera capture is already active or cleanup is unresolved"
                )
            if (
                not data_buffer
                or isinstance(number_of_frames, bool)
                or not isinstance(number_of_frames, int)
                or number_of_frames < 1
            ):
                raise ValueError(
                    "Camera capture requires a nonempty image ring "
                    "and positive frame count"
                )
            if self._receipts_enabled and self._armed is None:
                raise RuntimeError("Arm a new frame stream before restarting capture")
            self._connection.claim(self._owner)
            self._claimed = True
            try:
                self._refresh_geometry()
                image_format = self.get_image_format()
                self._check_binning()
                buffers = list(data_buffer)
                for buffer in buffers:
                    array = np.asarray(buffer)
                    if (
                        array.shape != (self.y_pixels, self.x_pixels)
                        or array.dtype != np.dtype(image_format.dtype)
                        or not array.flags.c_contiguous
                        or not array.flags.writeable
                    ):
                        raise ValueError(
                            "Camera image ring shape/dtype/storage "
                            "does not match live settings"
                        )
                hardware = self.camera_parameters["hardware"]
                producer_buffers = hardware.get(
                    "producer_buffers", min(len(buffers), 8)
                )
                memory_budget = hardware.get("max_buffer_bytes", 512 * 1024 * 1024)
                if any(
                    isinstance(value, bool) or not isinstance(value, int) or value < 1
                    for value in (producer_buffers, memory_budget)
                ):
                    raise ValueError(
                        "Camera producer count and memory budget "
                        "must be positive integers"
                    )
                payload = self._connection.transport_info.get("payload_size")
                frame_bytes = (
                    self.x_pixels * self.y_pixels * image_format.bytes_per_pixel
                )
                if payload != frame_bytes:
                    raise ValueError(
                        "Camera payload does not match the unpacked image format"
                    )
                if frame_bytes * (len(buffers) + producer_buffers) > memory_budget:
                    raise ValueError(
                        "Camera host ring plus producer buffers exceed max_buffer_bytes"
                    )
                self._write({"AcquisitionMode": "Continuous"})
                self._producer_capacity = producer_buffers
                self._connection.start(self._owner, producer_buffers)
                self.is_acquiring = True
                timeout = self._positive(
                    self.camera_parameters["hardware"].get("ready_timeout_s", 5.0),
                    "Camera ready timeout",
                )
                deadline = time.monotonic() + timeout
                while self._connection.read_node("ptDeviceState") != "Active":
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            "Yooka did not confirm Active acquisition state"
                        )
                    time.sleep(min(0.005, timeout))
                self._buffers = buffers
                self._stream, self._armed = self._armed, None
                if self._stream is not None:
                    self._used_streams.add(self._stream)
                self._origin, self._last_sequence, self._issue = None, -1, None
            except Exception:
                self._connection.stop(self._owner)
                self._confirm_stopped()
                self.is_acquiring = False
                self._connection.release(self._owner)
                self._claimed = False
                raise

    def _fetch(self, timeout_s: float) -> tuple[Any, int] | None:
        if self._issue is not None:
            raise RuntimeError(self._issue.detail)
        # Harvesters treats zero as an unbounded wait; polling must stay bounded.
        frame = self._connection.fetch(self._owner, max(timeout_s, 0.001))
        if frame is None:
            return None
        self._unissued.append(frame)
        raw = frame.frame_id
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise RuntimeError("Invalid producer frame ID")
        if self._origin is None:
            self._origin = raw
        sequence = raw - self._origin
        if sequence != self._last_sequence + 1:
            self._issue = FrameIssue(
                (
                    "camera_sequence_gap"
                    if sequence > self._last_sequence
                    else "counter_regression"
                ),
                "Producer frame ID skipped, repeated or regressed; capture is invalid.",
            )
            frame.release()
            self._unissued.remove(frame)
            raise RuntimeError(self._issue.detail)
        self._last_sequence = sequence
        return frame, sequence

    def get_new_frame(self) -> list[int]:
        with self._connection.lock:
            if self._receipts_enabled:
                raise RuntimeError(
                    "Use the armed frame receipt interface for this capture"
                )
            if not self.is_acquiring:
                return []
            try:
                result = self._fetch(0.0)
                if result is None:
                    return []
                frame, sequence = result
                slot = sequence % len(self._buffers)
                frame.copy(self._buffers[slot])
                frame.release()
                self._unissued.remove(frame)
                return [slot]
            except Exception as error:
                self._issue = self._issue or FrameIssue(
                    "camera_transport_error", str(error)
                )
                raise

    def get_frame_receipts(
        self, timeout_ms: int = 0, max_frames: int = 64
    ) -> FrameBatch:
        """Collect a bounded batch without exceeding retained producer capacity.

        Parameters
        ----------
        timeout_ms : int
            First-frame wait in milliseconds. Later fetches use the producer's
            shortest bounded wait; a zero SDK timeout must not wait forever.
        max_frames : int
            Maximum receipts to collect, further limited by available buffers.

        Returns
        -------
        FrameBatch
            Available receipts and any latched transport or sequence fault.
        """
        with self._connection.lock:
            if not self._receipts_enabled or self._stream is None:
                raise RuntimeError("Frame receipts were not armed before capture")
            if (
                isinstance(timeout_ms, bool)
                or not isinstance(timeout_ms, int)
                or timeout_ms < 0
            ):
                raise ValueError("Receipt timeout must be a nonnegative integer")
            if (
                isinstance(max_frames, bool)
                or not isinstance(max_frames, int)
                or max_frames < 1
            ):
                raise ValueError("Receipt batch limit must be a positive integer")
            if self._issue:
                return FrameBatch(
                    issues=(self._issue,),
                    camera_count=self._last_sequence + 1,
                    status="error",
                )
            if not self.is_acquiring:
                return FrameBatch(
                    camera_count=self._last_sequence + 1, status="stopped"
                )
            if len(self._pending) >= min(len(self._buffers), self._producer_capacity):
                self._issue = FrameIssue(
                    "buffer_backpressure",
                    "All camera buffers are retained by outstanding receipts",
                )
                return FrameBatch(
                    issues=(self._issue,),
                    camera_count=self._last_sequence + 1,
                    status="error",
                )
            receipts = []
            available = min(len(self._buffers), self._producer_capacity) - len(
                self._pending
            )
            try:
                for index in range(min(max_frames, available)):
                    result = self._fetch(timeout_ms / 1000 if index == 0 else 0.0)
                    if result is None:
                        break
                    frame, sequence = result
                    timestamp = (
                        FrameTimestamp(
                            frame.timestamp_ns, "camera", "producer_timestamp"
                        )
                        if frame.timestamp_ns is not None
                        else FrameTimestamp(
                            time.monotonic_ns(), "host_monotonic", "receipt_poll"
                        )
                    )
                    receipt = FrameReceipt(
                        self._stream,
                        sequence,
                        sequence % len(self._buffers),
                        sequence // len(self._buffers),
                        timestamp,
                        "gentl_frame_id_relative_to_first",
                    )
                    self._pending[sequence] = (receipt, frame)
                    self._unissued.remove(frame)
                    receipts.append(receipt)
                return FrameBatch(
                    tuple(receipts),
                    camera_count=self._last_sequence + 1,
                    status="ready" if receipts else "timeout",
                )
            except Exception as error:  # noqa: BLE001 - preserve SDK fault
                self._issue = self._issue or FrameIssue(
                    "camera_transport_error", str(error)
                )
                return FrameBatch(
                    tuple(receipts),
                    issues=(self._issue,),
                    camera_count=self._last_sequence + 1,
                    status="error",
                )

    def copy_frame(self, receipt: FrameReceipt, target: Any) -> None:
        with self._connection.lock:
            pending = (
                self._pending.get(receipt.camera_sequence)
                if isinstance(receipt, FrameReceipt)
                else None
            )
            if pending is None or pending[0] != receipt:
                raise ValueError("Frame receipt is foreign, stale or already consumed")
            frame = pending[1]
            try:
                frame.copy(target)
            except Exception as error:
                self._issue = self._issue or FrameIssue("camera_copy_error", str(error))
                raise
            finally:
                try:
                    frame.release()
                except Exception as error:
                    self._issue = self._issue or FrameIssue(
                        "camera_release_error", str(error)
                    )
                    raise
                else:
                    del self._pending[receipt.camera_sequence]

    def close_image_series(self) -> None:
        """Stop after caller-owned receipts have been copied.

        Stop is not a declaration that the producer's tail has been drained.
        The acquisition coordinator must reconcile its expected count first.
        """
        with self._connection.lock:
            if self._pending and self._issue is None:
                raise RuntimeError(
                    "Copy outstanding frame receipts before stopping the camera"
                )
            # Failed captures may discard remaining leases, but a failed queue
            # keeps its exact frame for a later cleanup retry.
            for sequence, (_, frame) in tuple(self._pending.items()):
                frame.release()
                del self._pending[sequence]
            if not self._claimed:
                return
            for frame in tuple(self._unissued):
                frame.release()
                self._unissued.remove(frame)
            self._connection.stop(self._owner)
            self._confirm_stopped()
            self.is_acquiring = False
            self._connection.release(self._owner)
            self._claimed = False

    def _confirm_stopped(self) -> None:
        timeout = self._positive(
            self.camera_parameters["hardware"].get("ready_timeout_s", 5.0),
            "Camera stop timeout",
        )
        deadline = time.monotonic() + timeout
        while self._connection.read_node("ptDeviceState") != "Idle":
            if time.monotonic() >= deadline:
                self._connection.mark_cleanup_failed(
                    self._owner, "Camera did not confirm Idle after implicit stop"
                )
                raise RuntimeError(
                    "Yooka stop did not confirm Idle; ownership retained"
                )
            time.sleep(min(0.005, timeout))

    def close_camera(self) -> None:
        if not self._closed:
            self.close_image_series()
            self._lease.close()
            self._closed = True

    def get_slab_readiness(self, *, frame_period_ns: int, **kwargs: Any) -> Any:
        """Evaluate the existing optional slab-readiness interface from readbacks."""
        from navigate.model.devices.camera.yooka_slab import (
            YookaReadinessError,
            evaluate_yooka_slab,
            read_yooka_readbacks,
        )

        try:
            with self._idle():
                selector = self._connection.read_node("TriggerSelector")
                self._readiness_restore = {"TriggerSelector": selector}
                try:
                    self._write({"TriggerSelector": "AcquisitionStart"})
                    acquisition_trigger = self._connection.read_node("TriggerMode")
                finally:
                    try:
                        self._write({"TriggerSelector": selector})
                    except Exception as error:
                        self._rollback_failed(error)
                        raise
                self._readiness_restore = None
                readbacks = read_yooka_readbacks(
                    self._connection,
                    timing_nodes=self.camera_parameters["hardware"].get("timing_nodes"),
                    acquisition_start_trigger_mode=acquisition_trigger,
                )
                return evaluate_yooka_slab(
                    readbacks, frame_period_ns=frame_period_ns, **kwargs
                )
        except Exception as error:
            if self._connection.cleanup_failed:
                raise YookaReadinessError(
                    str(error),
                    recovery_required=True,
                    recover=(
                        self.recover_slab_readiness
                        if getattr(self, "_readiness_restore", None)
                        else None
                    ),
                ) from error
            raise

    def recover_slab_readiness(self) -> bool:
        """Retry only the selector restoration retained by this camera's preview."""
        with self._connection.lock:
            values = getattr(self, "_readiness_restore", None)
            if not values:
                raise RuntimeError("No retained readiness restoration is available")
            self._connection.restore_failed_settings(self._owner, values)
            self._connection.release(self._owner)
            self._readiness_restore = None
            return True
