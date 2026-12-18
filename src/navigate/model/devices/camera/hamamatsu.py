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

from __future__ import annotations

# Standard Library Imports
import logging
import math
from dataclasses import replace
from typing import Any, Optional

from navigate.config.configuration_schema import SettingSpec
from navigate.model.devices.APIs.hamamatsu.HamamatsuAPI import DCAM

# Third Party Imports
# Local Imports
from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.format import (
    CameraExposureTiming,
    CameraImageFormat,
    CameraSettingCapability,
)
from navigate.model.devices.camera.frame_receipts import FrameReceiptCapabilities
from navigate.model.devices.camera.hamamatsu_outputs import HamamatsuOutputTriggers
from navigate.model.devices.camera.quest_slab import (
    QuestReadbacks,
    QuestSlabReadiness,
    evaluate_quest_slab,
)
from navigate.model.devices.device_types import SequenceDevice
from navigate.model.frame_pipeline import FrameBatch, FrameReceipt, FrameStream
from navigate.tools.decorators import log_initialization

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


@log_initialization
class HamamatsuBase(CameraBase, SequenceDevice):
    """HamamatsuOrca camera class.

    This is the default parent class for Hamamatsu Cameras.
    This includes the ORCA Flash 4.0, Fusion, Lightning, and Fire.
    """

    configuration_schema = {
        "defect_correct_mode": SettingSpec(
            float,
            default=1.0,
            label="Defect Correct Mode",
            choices=(1.0, 2.0),
            required=True,
            help_text=(
                "Enable the camera's pixel-defect correction. "
                "Use 1.0 for Off or 2.0 for On."
            ),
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
        """Initialize HamamatsuOrca class.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope
        """
        super().__init__(microscope_name, device_connection, configuration)

        #: str: Name of the microscope
        self.microscope_name = microscope_name

        #: object: Device connection
        self.device_connection = device_connection

        #: dict: Configuration settings
        self.configuration = configuration

        #: dict: Camera parameters
        self.camera_parameters["x_pixels"] = self.camera_controller.max_image_width
        self.camera_parameters["y_pixels"] = self.camera_controller.max_image_height
        self.camera_parameters["x_pixels_min"] = self.camera_controller.min_image_width
        self.camera_parameters["y_pixels_min"] = self.camera_controller.min_image_height
        self.camera_parameters["x_pixels_step"] = (
            self.camera_controller.step_image_width
        )
        self.camera_parameters["y_pixels_step"] = (
            self.camera_controller.step_image_height
        )
        self.minimum_exposure_time, _, _ = self.camera_controller.get_property_range(
            "exposure_time"
        )

        from navigate.config.camera_settings import seed_camera_defaults

        seed_camera_defaults(configuration)
        #: object: Camera controller
        if "scan_speed" not in configuration["experiment"]["CameraParameters"][
            microscope_name
        ] and self.camera_controller.get_property_value("readout_speed"):
            _, speed_max, _ = self.camera_controller.get_property_range("readout_speed")
            if speed_max is not None:
                self.camera_controller.set_property_value(
                    "readout_speed", int(speed_max)
                )
            else:
                self.camera_controller.set_property_value("readout_speed", 1)

        self.camera_parameters["pixel_size_in_microns"] = (
            self.camera_controller.get_property_value("pixel_width")
        )

        # Values are pulled from the CameraParameters section of the configuration.yml
        # file. Exposure time converted here from milliseconds to seconds.

        self.trigger_source = "Internal"

        self.set_trigger_mode()

        self.camera_parameters["supported_trigger_sources"] = [
            "External",
            "Internal",
            "Software",
        ]
        cooling_state = self._discrete_value(
            self.camera_controller.get_property_value("cooling")
        )
        self.camera_parameters["cooling"] = bool(
            cooling_state in (1, 2)
            and self.camera_controller.is_property_writable("cooling")
        )
        parameters = self.configuration["experiment"]["CameraParameters"][
            self.microscope_name
        ]
        if "cooling" not in parameters and cooling_state in (1, 2):
            parameters["cooling"] = "On" if cooling_state == 2 else "Off"

        self._image_format = CameraImageFormat()
        self._bit_depth_error = None
        try:
            self._refresh_image_format()
        except (ValueError, RuntimeError) as exc:
            # Keep the settings popup available to explain an unsupported layout.
            # Acquisition remains blocked until the device is reconfigured/reopened.
            self._bit_depth_error = str(exc)

    def _output_triggers(self) -> HamamatsuOutputTriggers:
        """Build a property-only timing-output adapter for the current sensor mode."""
        return HamamatsuOutputTriggers(
            self.camera_controller,
            lightsheet=self.camera_controller.get_property_value("sensor_mode") == 12,
        )

    def get_output_trigger_capabilities(self) -> dict:
        """Discover Hamamatsu output fields without changing their state."""
        result = self._output_triggers().capabilities()
        result["reason"] = self._setting_error() or (
            "Stop acquisition to change timing outputs." if self.is_acquiring else ""
        )
        return result

    def set_output_triggers(self, settings: dict) -> dict:
        """Apply an idle connector transaction and return confirmed selections."""
        if self.is_acquiring or self._setting_error():
            raise RuntimeError(
                self._setting_error() or "Stop acquisition to change timing outputs."
            )
        return self._output_triggers().apply(settings)

    def get_bit_depth(self) -> Optional[int]:
        """Read the SDK's meaningful output depth, leaving missing values unknown."""
        value = self.camera_controller.get_property_value("bits_per_channel")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(value) and value == int(value) and 1 <= value <= 16:
                return int(value)
        return None

    def get_image_format(self) -> CameraImageFormat:
        """Return the cached normalized format without issuing SDK calls."""
        return getattr(self, "_image_format", CameraImageFormat())

    def _refresh_image_format(self) -> CameraImageFormat:
        """Confirm current precision and that the native layout can be decoded."""
        layout = self.camera_controller.get_frame_layout()
        depth = self.get_bit_depth()
        native_bits = 8 if layout.dtype == "uint8" else 16
        if depth is not None and depth > native_bits:
            raise ValueError(
                "Native DCAM container cannot hold the reported precision."
            )
        self._image_format = (
            CameraImageFormat.for_bit_depth(depth)
            if depth is not None
            else CameraImageFormat()
        )
        return self._image_format

    def _snapshot_depth_settings(self) -> dict[str, float]:
        """Snapshot format and timing in their restoration dependency order."""
        sdk = self.camera_controller
        names = (
            "readout_speed",
            "image_pixel_type",
            "bits_per_channel",
            "internal_line_interval",
            "exposure_time",
        )
        previous = {name: sdk.get_property_value(name) for name in names}
        if previous["bits_per_channel"] != self.get_bit_depth() or previous[
            "image_pixel_type"
        ] not in (1, 2):
            raise RuntimeError("Cannot confirm the camera format snapshot.")
        if (
            previous["bits_per_channel"] is False
            or previous["bits_per_channel"] is None
        ):
            raise RuntimeError("Cannot snapshot unknown camera precision.")
        for name, value in previous.items():
            if (value is False or value is None) and sdk.is_property_writable(name):
                raise RuntimeError(f"Cannot snapshot writable camera property {name}.")
        return {
            name: value
            for name, value in previous.items()
            if value is not False and value is not None
        }

    def _restore_depth_settings(
        self, previous: dict[str, float], expected_geometry: Optional[dict] = None
    ) -> None:
        """Restore pixel type before precision and block capture on failure.

        Parameters
        ----------
        previous : dict[str, float]
            Settings in the order returned by ``_snapshot_depth_settings``.
        expected_geometry : dict, optional
            Confirmed ROI ranges required when restoring a named mode change.
        """
        sdk = self.camera_controller
        try:
            roi_names = (
                "subarray_hsize",
                "subarray_vsize",
                "subarray_hpos",
                "subarray_vpos",
            )
            # Restore mode/binning first, then normalize the ROI before a size
            # increase can collide with the current offset. Unsupported ROI
            # properties are absent from the snapshot and must not be written.
            # The snapshot puts the saved subarray mode after sizes/offsets,
            # and before timing properties that enabling the ROI can change.
            roi_checked = False
            for name, value in previous.items():
                if name in roi_names and not roi_checked:
                    roi_checked = True
                    if any(
                        current is False or current is None or current != previous[prop]
                        for prop in roi_names
                        if prop in previous
                        for current in (sdk.get_property_value(prop),)
                    ):
                        for prop, neutral in (
                            ("subarray_mode", 1),
                            ("subarray_hpos", 0),
                            ("subarray_vpos", 0),
                        ):
                            if prop in previous:
                                current = sdk.get_property_value(prop)
                                if (
                                    current is not False
                                    and current is not None
                                    and current == neutral
                                ):
                                    continue
                                if not sdk.set_property_value(prop, neutral):
                                    raise RuntimeError(f"Cannot normalize {prop}.")
                                current = sdk.get_property_value(prop)
                                if (
                                    current is False
                                    or current is None
                                    or current != neutral
                                ):
                                    raise RuntimeError(
                                        f"Cannot confirm neutral {prop}."
                                    )
                current = sdk.get_property_value(name)
                if current is False or current is None or current != value:
                    if not sdk.set_property_value(name, value):
                        raise RuntimeError(f"Cannot restore {name}.")
            if any(
                current is False or current is None or current != value
                for name, value in previous.items()
                for current in (sdk.get_property_value(name),)
            ):
                raise RuntimeError("Camera property rollback did not match readback.")
            self._refresh_image_format()
            self._refresh_depth_timing()
            if "sensor_mode" in previous:
                self._refresh_sensor_geometry(
                    strict=expected_geometry is not None, expected=expected_geometry
                )
        except Exception as exc:
            self._bit_depth_error = (
                "Camera bit-depth restoration failed; "
                "reconnect the camera before acquiring."
            )
            self.camera_controller._advanced_settings_error = self._bit_depth_error
            raise RuntimeError(self._setting_error()) from exc

    _advanced_properties = {
        "sensor_mode": "sensor_mode",
        "scan_speed": "readout_speed",
        "defect_correction": "defect_correct_mode",
        "hot_pixel_correction": "hot_pixel_correct_level",
    }

    def _setting_error(self) -> Optional[str]:
        """Share failed-restoration state among adapters for one DCAM handle."""
        return self.camera_controller.__dict__.get(
            "_advanced_settings_error"
        ) or getattr(self, "_bit_depth_error", None)

    @staticmethod
    def _discrete_value(value: Any) -> Optional[int]:
        """Reject SDK failure sentinels and malformed discrete readbacks."""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(value) and value == int(value):
                return int(value)
        return None

    def get_advanced_setting(self, name: str) -> Optional[int]:
        """Read an actual SDK value without probing or changing hardware."""
        if name == "bit_depth":
            return self.get_bit_depth()
        prop = self._advanced_properties.get(name)
        if prop is None or self._setting_error():
            return None
        return self._discrete_value(self.camera_controller.get_property_value(prop))

    def _get_scan_correction_capabilities(self) -> dict[str, CameraSettingCapability]:
        """Discover only complete SDK enums; never write during discovery."""
        capabilities = {}
        sdk = self.camera_controller
        format_error = None
        if not self.is_acquiring and not self._setting_error():
            try:
                if self._refresh_image_format().bit_depth is None:
                    format_error = "Camera precision could not be confirmed."
            except (ValueError, RuntimeError, TypeError) as exc:
                format_error = str(exc)
        for name, prop in self._advanced_properties.items():
            current, choices, labels = None, (), ()
            reason = self._setting_error() or format_error
            try:
                if not reason:
                    current = self.get_advanced_setting(name)
                if self.is_acquiring:
                    reason = reason or "Stop acquisition to change camera settings."
                if not reason:
                    values = sdk.get_property_values(prop)
                    parsed = tuple(self._discrete_value(v) for v in (values or ()))
                    if not parsed or None in parsed or len(set(parsed)) != len(parsed):
                        reason = "The camera did not report reliable choices."
                    else:
                        choices = (
                            tuple(v for v in parsed if v in (1, 12))
                            if name == "sensor_mode"
                            else parsed
                        )
                        get_text = getattr(
                            sdk, "get_property_value_text", lambda *args: None
                        )
                        labels = tuple(
                            (v, get_text(prop, v) or str(v)) for v in choices
                        )
                        if current is None or current not in choices:
                            reason = "The camera did not confirm its current setting."
                        elif len(choices) < 2:
                            reason = "This setting is fixed in the current camera mode."
                        elif not sdk.is_property_writable(prop):
                            reason = (
                                "This setting is read-only in the current camera mode."
                            )
            except (ValueError, RuntimeError, TypeError) as exc:
                reason = str(exc)
            capabilities[name] = CameraSettingCapability(
                current_value=current,
                choices=choices,
                writable=not bool(reason),
                reason=reason or "",
                value_labels=labels,
            )
        return capabilities

    def get_advanced_setting_capabilities(self) -> dict[str, CameraSettingCapability]:
        """Return precision and current-mode scan/correction capabilities."""
        return {
            **self._get_depth_capabilities(),
            **self._get_scan_correction_capabilities(),
        }

    def snapshot_advanced_settings(self, setting: Optional[str] = None) -> dict:
        """Capture ordered SDK properties and supported dependencies.

        Parameters
        ----------
        setting : str, optional
            A named sensor-mode change also requires a confirmed ROI snapshot.

        Returns
        -------
        dict
            Opaque transaction snapshot containing ``properties`` and
            ``timing_properties`` for strict post-change and rollback checks.
        """
        previous = self._snapshot_depth_settings()
        corrections = {}
        sdk = self.camera_controller
        for prop in ("defect_correct_mode", "hot_pixel_correct_level"):
            value = sdk.get_property_value(prop)
            if self._discrete_value(value) is not None:
                corrections[prop] = value
            elif sdk.is_property_writable(prop):
                raise RuntimeError(f"Cannot snapshot camera property {prop}.")
        timing = {
            name: previous.pop(name)
            for name in ("internal_line_interval", "exposure_time")
            if name in previous
        }
        mode = {}
        for prop in (
            "sensor_mode",
            "binning",
            "subarray_hsize",
            "subarray_vsize",
            "subarray_hpos",
            "subarray_vpos",
            "subarray_mode",
            "readout_direction",
        ):
            value = sdk.get_property_value(prop)
            if self._discrete_value(value) is not None:
                mode[prop] = value
            elif sdk.is_property_writable(prop):
                raise RuntimeError(f"Cannot snapshot camera property {prop}.")
        sensor = (
            {"sensor_mode": mode.pop("sensor_mode")} if "sensor_mode" in mode else {}
        )
        snapshot = {
            "properties": {**sensor, **previous, **mode, **corrections, **timing},
            "timing_properties": self._refresh_named_timing(),
        }
        snapshot["outputs"] = self._output_triggers().snapshot()
        if setting == "sensor_mode":
            snapshot["geometry"] = self._refresh_sensor_geometry(strict=True)
        return snapshot

    def validate_advanced_settings(self, previous: dict) -> None:
        """Reconfirm timing after dependent queries and before model persistence.

        Parameters
        ----------
        previous : dict
            Named-transaction snapshot with pre-change timing support.
        """
        self._refresh_named_timing(previous["timing_properties"])
        if "geometry" in previous:
            self._refresh_sensor_geometry(strict=True)

    def get_camera_geometry(self) -> dict:
        """Return a copy of the last strictly confirmed ROI ranges."""
        return dict(getattr(self, "_confirmed_geometry", {}))

    def restore_advanced_settings(self, previous: dict) -> None:
        """Restore all dependent SDK values, blocking every alias on failure."""
        try:
            self._restore_depth_settings(
                previous["properties"], previous.get("geometry")
            )
            self._refresh_named_timing(previous["timing_properties"])
            self._output_triggers().restore(previous.get("outputs", {}))
        except Exception:
            self.camera_controller._advanced_settings_error = (
                "Camera settings restoration failed; reconnect before acquiring."
            )
            raise RuntimeError(self.camera_controller._advanced_settings_error)

    def set_advanced_setting(self, name: str, value: Any) -> int:
        """Apply a supported idle setting with dependency readback and rollback."""
        if name == "bit_depth":
            return self.set_bit_depth(value)
        if self.is_acquiring or self._setting_error():
            raise RuntimeError(
                self._setting_error()
                or "Stop acquisition before changing camera settings."
            )
        capability = self._get_scan_correction_capabilities().get(name)
        if (
            capability is None
            or self._discrete_value(value) is None
            or value not in capability.choices
        ):
            raise ValueError(f"Unsupported camera setting: {name}={value}")
        if not capability.writable:
            if value == capability.current_value:
                return value
            raise RuntimeError(capability.reason)
        previous = self.snapshot_advanced_settings(name)
        sdk = self.camera_controller
        try:
            if value != capability.current_value:
                if name == "sensor_mode":
                    self._prepare_sensor_mode(value)
                if not sdk.set_property_value(self._advanced_properties[name], value):
                    raise RuntimeError("Camera rejected the requested setting.")
            if self.get_advanced_setting(name) != value:
                raise RuntimeError("Camera setting readback did not match.")
            self._refresh_image_format()
            if self.get_bit_depth() is None:
                raise RuntimeError("Camera precision could not be confirmed.")
            self.validate_advanced_settings(previous)
            refreshed = self._get_scan_correction_capabilities()
            if (
                refreshed[name].current_value != value
                or value not in refreshed[name].choices
            ):
                raise RuntimeError(
                    "Camera constraints changed while applying the setting."
                )
        except Exception as exc:
            self.restore_advanced_settings(previous)
            raise RuntimeError(
                f"Camera setting change failed and was restored: {exc}"
            ) from exc
        return value

    def _get_depth_capabilities(self) -> dict[str, CameraSettingCapability]:
        """Discover precision, restoring an idle MONO8 probe before returning.

        DCAM can hide MONO16 precision choices while MONO8 is selected. Only
        that state requires a temporary pixel-type change, with exact rollback.
        Acquiring, failed-restoration and coupled Lightning cameras never probe.
        """
        current = self.get_bit_depth()
        choices = ()
        reason = self._setting_error()
        if self.is_acquiring or reason:
            return {
                "bit_depth": CameraSettingCapability(
                    current_value=None if reason else current,
                    reason=reason or "Stop acquisition to change camera bit depth.",
                )
            }
        try:
            self._refresh_image_format()
            sdk = self.camera_controller
            values = sdk.get_property_values("bits_per_channel")
            depth_writable = sdk.is_property_writable("bits_per_channel")
            wide_current = current
            pixels = sdk.get_property_values("image_pixel_type") or ()
            pixel_switch = (
                getattr(self, "_pixel_type_depth_switching", True)
                and 1 in pixels
                and 2 in pixels
                and sdk.is_property_writable("image_pixel_type")
            )
            if (
                pixel_switch
                and current == 8
                and sdk.get_property_value("image_pixel_type") == 1
            ):
                previous = self._snapshot_depth_settings()
                output_snapshot = self._output_triggers().snapshot()
                try:
                    if (
                        not sdk.set_property_value("image_pixel_type", 2)
                        or sdk.get_property_value("image_pixel_type") != 2
                    ):
                        raise RuntimeError("Cannot discover MONO16 camera precision.")
                    values = sdk.get_property_values("bits_per_channel")
                    depth_writable = sdk.is_property_writable("bits_per_channel")
                    wide_current = self.get_bit_depth()
                finally:
                    self._restore_depth_settings(previous)
                    self._output_triggers().restore(output_snapshot)
            if not depth_writable and pixel_switch:
                values = () if wide_current is None else (wide_current,)
            discovered = {
                int(v)
                for v in (values or ())
                if math.isfinite(v) and v == int(v) and 1 <= v <= 16
            }
            if pixel_switch and discovered and current is not None:
                discovered.add(8)
            choices = tuple(sorted(discovered))
            if not reason:
                if not choices or current not in choices:
                    reason = "The camera did not report reliable bit-depth choices."
                elif len(choices) < 2:
                    reason = "This camera mode has a fixed bit depth."
                elif not (depth_writable or pixel_switch):
                    reason = "Bit depth is read-only in this camera mode."
        except (ValueError, RuntimeError, TypeError) as exc:
            reason = str(exc)
            if self._setting_error():
                current = None
        return {
            "bit_depth": CameraSettingCapability(
                current_value=current,
                choices=choices,
                writable=not bool(reason),
                reason=reason or "",
            )
        }

    def _refresh_named_timing(self, required_properties: tuple = ()) -> tuple:
        """Confirm named-transaction timing before updating any cached value.

        Parameters
        ----------
        required_properties : tuple
            Optional timing properties confirmed in the pre-change snapshot.
            A later failed query for one of these is not unsupported hardware.

        Returns
        -------
        tuple
            Supported optional timing properties to verify after a change or
            rollback. Legacy bit-depth timing retains its existing behavior.
        """
        sdk = self.camera_controller

        def valid(value: Any) -> bool:
            return (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and value >= 0
            )

        limits = sdk.get_property_range("exposure_time")
        if not all(valid(value) for value in limits) or limits[0] > limits[1]:
            raise RuntimeError("Camera timing exposure limits could not be confirmed.")
        exposure = sdk.get_property_value("exposure_time")
        readout = sdk.get_property_value("readout_time")
        if (
            not valid(exposure)
            or not limits[0] <= exposure <= limits[1]
            or not valid(readout)
        ):
            raise RuntimeError("Camera timing readback could not be confirmed.")
        optional = {}
        for name in ("internal_line_interval", "minimum_trigger_interval"):
            value = sdk.get_property_value(name)
            attributes = sdk.get_property_range(name)
            supported = name in required_properties or any(
                v is not None for v in attributes
            )
            if valid(value):
                optional[name] = value
            elif supported or value is not False and value is not None:
                raise RuntimeError(f"Camera timing {name} could not be confirmed.")
        # Commit the complete readback together; never retain the previous scan's
        # cache when a supported dependency fails to refresh.
        (
            self.minimum_exposure_time,
            self.maximum_exposure_time,
            self.exposure_time_step,
        ) = limits
        self.readout_time = readout
        if "internal_line_interval" in optional:
            self.camera_parameters["line_interval"] = optional["internal_line_interval"]
        else:
            self.camera_parameters.pop("line_interval", None)
        if "minimum_trigger_interval" in optional:
            self.minimum_frame_interval = optional["minimum_trigger_interval"]
        else:
            self.__dict__.pop("minimum_frame_interval", None)
        return tuple(optional)

    def _refresh_depth_timing(self) -> None:
        """Refresh timing limits after a change in output precision."""
        (
            self.minimum_exposure_time,
            self.maximum_exposure_time,
            self.exposure_time_step,
        ) = self.camera_controller.get_property_range("exposure_time")
        self.readout_time = self.camera_controller.get_property_value("readout_time")
        interval = self.camera_controller.get_property_value("internal_line_interval")
        if interval is not False:
            self.camera_parameters["line_interval"] = interval
        minimum = self.camera_controller.get_property_value("minimum_trigger_interval")
        if minimum is not False:
            self.minimum_frame_interval = minimum

    def set_bit_depth(self, bit_depth: int) -> int:
        """Apply an idle-only depth change with exact readback and rollback.

        Parameters
        ----------
        bit_depth : int
            An SDK-advertised precision supported by the normalized image format.

        Returns
        -------
        int
            Confirmed operating precision.
        """
        requested = CameraImageFormat.for_bit_depth(bit_depth).bit_depth
        if self.is_acquiring:
            raise RuntimeError("Stop acquisition before changing camera bit depth.")
        if self._setting_error():
            raise RuntimeError(self._setting_error())
        capability = self.get_advanced_setting_capabilities()["bit_depth"]
        if requested not in capability.choices:
            raise ValueError(f"Unsupported camera bit depth: {requested}")
        if requested == capability.current_value:
            self._refresh_depth_timing()
            return requested
        if not capability.writable:
            raise RuntimeError(capability.reason)
        sdk = self.camera_controller
        previous = self._snapshot_depth_settings()
        output_snapshot = self._output_triggers().snapshot()
        if previous["bits_per_channel"] != capability.current_value:
            raise RuntimeError(
                "Cannot confirm the camera format snapshot before changing depth."
            )
        try:
            pixel_type = 1 if requested <= 8 else 2
            pixel_types = sdk.get_property_values("image_pixel_type") or ()
            if (
                sdk.get_property_value("image_pixel_type") != pixel_type
                and pixel_type in pixel_types
                and sdk.is_property_writable("image_pixel_type")
            ):
                if (
                    not sdk.set_property_value("image_pixel_type", pixel_type)
                    or sdk.get_property_value("image_pixel_type") != pixel_type
                ):
                    raise RuntimeError("Camera rejected the requested pixel container.")
            if self.get_bit_depth() != requested:
                if not sdk.is_property_writable(
                    "bits_per_channel"
                ) or not sdk.set_property_value("bits_per_channel", requested):
                    raise RuntimeError("Camera rejected the requested bit depth.")
            if self.get_bit_depth() != requested:
                raise RuntimeError("Camera did not confirm the requested bit depth.")
            self._refresh_image_format()
            self._refresh_depth_timing()
            self._output_triggers().restore(output_snapshot)
        except Exception as exc:
            self._restore_depth_settings(previous)
            self._output_triggers().restore(output_snapshot)
            raise RuntimeError(
                f"Camera bit-depth change failed and was restored: {exc}"
            ) from exc
        return requested

    def __str__(self):
        """Return string representation of HamamatsuOrca class.

        Returns
        -------
        str
            String representation of HamamatsuOrca class.
        """
        return "HamamatsuBase"

    def __del__(self):
        """Delete HamamatsuOrca class."""
        self.camera_controller.dev_close()
        # self.close_camera()

    @classmethod
    def connect(cls, camera_id: str) -> DCAM:
        """Connect to HamamatsuOrca camera.

        Parameters
        ----------
        camera_id : int
            Camera ID.

        Returns
        -------
        camera_controller : object
            Camera controller object.
        """
        camera_controller = DCAM(camera_id)
        return camera_controller

    @property
    def serial_number(self) -> str:
        """Get Camera Serial Number

        Returns
        -------
        serial_number : str
            Serial number for the camera.
        """
        return self.camera_controller._serial_number

    def report_settings(self) -> None:
        """Print Camera Settings.

        Prints the current camera settings to the console and the log file."""
        params = [
            "defect_correct_mode",
            "sensor_mode",
            "binning",
            "subarray_mode",
            "subarray_vsize",
            "subarray_hsize",
            "readout_speed",
            "trigger_active",
            "trigger_mode",
            "trigger_polarity",
            "trigger_source",
            "internal_line_interval",
            "internal_line_speed",
            "image_height",
            "image_width",
            "exposure_time",
            "readout_time",
        ]
        for param in params:
            print(param, self.camera_controller.get_property_value(param))
            logger.info(f"{param}, {self.camera_controller.get_property_value(param)}")

        print(
            "*** exposure time range:",
            self.camera_controller.get_property_range("exposure_time"),
        )

    def close_camera(self) -> None:
        """Close HamamatsuOrca Camera"""
        self.camera_controller.dev_close()

    def set_trigger_mode(self, trigger_source: str = "External") -> None:
        """Set Hamamatsu trigger source and trigger mode.

        Parameters
        ----------
        trigger_source : str
            Trigger source: "External" or "Internal". Default is "External".
        """
        if self._setting_error():
            raise RuntimeError(self._setting_error())
        if trigger_source == "Software":
            self.trigger_source = "Software"
            # Standard trigger mode
            self.camera_controller.set_property_value("trigger_mode", 1)
            # Internal trigger.
            self.camera_controller.set_property_value("trigger_source", 3)
            logger.debug("Set camera trigger mode: Software Trigger.")

        elif trigger_source == "External":
            self.trigger_source = "External"
            self.camera_controller.set_property_value(
                "defect_correct_mode", self.camera_parameters["defect_correct_mode"]
            )
            self.camera_controller.set_property_value("trigger_active", 1.0)
            self.camera_controller.set_property_value("trigger_mode", 1)
            self.camera_controller.set_property_value("trigger_polarity", 2.0)
            self.camera_controller.set_property_value(
                "trigger_source", 2  # External trigger.
            )
            logger.debug("Set camera trigger mode: External Edge Trigger.")
        else:
            self.trigger_source = "Internal"
            # Standard trigger mode
            self.camera_controller.set_property_value("trigger_mode", 1)
            # Internal trigger.
            self.camera_controller.set_property_value("trigger_source", 1)
            logger.debug("Set camera trigger mode: Free running mode.")

    def _prepare_sensor_mode(self, mode: int) -> None:
        """Apply model-specific prerequisites before writing a sensor mode.

        Parameters
        ----------
        mode : int
            Requested DCAM sensor-mode value. Named transactions call this
            after taking their snapshot so prerequisite changes can roll back.
        """

    def set_sensor_mode(self, mode: str) -> None:
        """Set HamamatsuOrca sensor mode.

        Parameters
        ----------
        mode : str
            'Normal' or 'Light-Sheet'
        """
        if self._setting_error():
            raise RuntimeError(self._setting_error())
        modes_dict = {"Normal": 1, "Light-Sheet": 12}
        if mode in modes_dict:
            self._prepare_sensor_mode(modes_dict[mode])
            self.camera_controller.set_property_value("sensor_mode", modes_dict[mode])

            self._refresh_sensor_geometry()
            self._refresh_image_format()
        else:
            print("Camera mode not supported")
            logger.debug("Camera mode not supported")

    def _refresh_sensor_geometry(
        self, strict: bool = False, expected: Optional[dict] = None
    ) -> dict:
        """Read both ROI ranges before changing geometry caches.

        Parameters
        ----------
        strict : bool
            Require positive, finite integer bounds and steps for named mode
            transactions. Legacy sensor-mode setup retains its old tolerance.
        expected : dict, optional
            Exact pre-change geometry required during named-mode rollback.

        Returns
        -------
        dict
            Confirmed minimum, maximum and step for both dimensions.
        """
        geometry = {}
        for axis, name in (("x", "subarray_hsize"), ("y", "subarray_vsize")):
            values = self.camera_controller.get_property_range(name)
            if strict:
                if not isinstance(values, (tuple, list)) or len(values) != 3:
                    raise RuntimeError(
                        f"Camera geometry {name} could not be confirmed."
                    )
                parsed = tuple(self._discrete_value(value) for value in values)
                if (
                    any(value is None or value <= 0 for value in parsed)
                    or parsed[0] > parsed[1]
                ):
                    raise RuntimeError(
                        f"Camera geometry {name} could not be confirmed."
                    )
                values = parsed
            for key, value in zip(("min", "max", "step"), values):
                geometry[f"{axis}_pixels_{key}"] = value
        if expected is not None and geometry != expected:
            raise RuntimeError("Camera geometry restoration readback did not match.")
        # Both axes are confirmed before any of these shared caches are changed.
        self.camera_controller.min_image_width = geometry["x_pixels_min"]
        self.camera_controller.step_image_width = geometry["x_pixels_step"]
        self.camera_controller.min_image_height = geometry["y_pixels_min"]
        self.camera_controller.step_image_height = geometry["y_pixels_step"]
        self.camera_parameters.update(
            {
                name: value
                for name, value in geometry.items()
                if strict or not name.endswith("_max")
            }
        )
        if strict:
            self._confirmed_geometry = dict(geometry)
        return geometry

    def set_readout_direction(self, mode: str) -> None:
        """Set HamamatsuOrca readout direction.

        Parameters
        ----------
            mode : str
                'Top-to-Bottom', 'Bottom-to-Top', 'bytrigger', or 'diverge'.
        """
        readout_direction_dict = {
            "Top-to-Bottom": 1.0,
            "Bottom-to-Top": 2.0,
            "bytrigger": 3.0,
            "diverge": 5.0,
            "Bidirectional": 6.0,
            "Rev. Bidirectional": 7.0,
        }

        if mode in readout_direction_dict:
            self.camera_controller.set_property_value(
                "readout_direction", readout_direction_dict[mode]
            )
            self._refresh_image_format()
        else:
            print("Camera readout direction not supported")
            logger.debug("Camera readout direction not supported")

    def calculate_readout_time(self) -> float:
        """Get the duration of time needed to read out an image.

        Returns
        -------
        readout_time : float
            Duration of time needed to read out an image.
        """
        readout_time = self.camera_controller.get_property_value("readout_time")

        # with camera internal delay
        return readout_time  # + 4 * self.minimum_exposure_time

    def set_exposure_time(self, exposure_time: float) -> bool:
        """Set HamamatsuOrca exposure time.

        Note
        ----
            Units of the Hamamatsu API are in seconds.

        Parameters
        ----------
        exposure_time : float
            Exposure time in seconds.

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        return self.camera_controller.set_property_value("exposure_time", exposure_time)

    def set_line_interval(self, line_interval_time: float) -> bool:
        """Set HamamatsuOrca line interval.

        Parameters
        ----------
        line_interval_time : float
            Line interval duration.

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        return self.camera_controller.set_property_value(
            "internal_line_interval", line_interval_time
        )

    def get_line_interval(self) -> float:
        """Get HamamatsuOrca line interval.

        Returns
        -------
        line_interval_time : float
            Line interval duration.
        """
        line_interval = self.camera_controller.get_property_value(
            "internal_line_interval"
        )
        return line_interval

    def set_binning(self, binning_string: str) -> bool:
        """Set HamamatsuOrca binning mode.

        Parameters
        ----------
        binning_string : str
            Desired binning properties (e.g., '1x1', '2x2', '4x4', '8x8', '16x16',
            '1x2', '2x4')

        Returns
        -------
        result: bool
            True if successful, False otherwise.
        """
        binning_dict = {
            "1x1": 1,
            "2x2": 2,
            "4x4": 4,
            # '8x8': 8,
            # '16x16': 16,
            # '1x2': 102,
            # '2x4': 204
        }
        if binning_string not in binning_dict.keys():
            logger.debug(f"can't set binning to {binning_string}")
            print(f"can't set binning to {binning_string}")
            return False
        factor = binning_dict[binning_string]
        sdk = self.camera_controller
        actual = self._discrete_value(sdk.get_property_value("binning"))
        if actual != factor:
            if not sdk.set_property_value("binning", factor):
                logger.error("DCAM rejected %s binning", binning_string)
                return False
            actual = self._discrete_value(sdk.get_property_value("binning"))
        if actual != factor:
            logger.error("DCAM binning mismatch: expected %s, got %s", factor, actual)
            return False
        self._refresh_image_format()
        return True

    def set_ROI_and_binning(
        self,
        roi_width: int = 2048,
        roi_height: int = 2048,
        center_x: int = 1024,
        center_y: int = 1024,
        binning: str = "1x1",
    ) -> bool:
        """Confirm the sensor subarray first, then the final binned frame size."""
        if not super().set_ROI_and_binning(
            roi_width, roi_height, center_x, center_y, binning
        ):
            return False
        layout = self.camera_controller.get_frame_layout()
        x_bin, y_bin = map(int, binning.split("x"))
        if (layout.width * x_bin, layout.height * y_bin) != (roi_width, roi_height):
            logger.error(
                "DCAM returned %s x %s for %s x %s ROI with %s binning",
                layout.width,
                layout.height,
                roi_width,
                roi_height,
                binning,
            )
            return False
        return True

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
        # Get the Maximum Number of Pixels from the Configuration File
        camera_height = self.camera_parameters["y_pixels"]
        camera_width = self.camera_parameters["x_pixels"]

        roi_top = center_y - roi_height // 2
        roi_bottom = center_y + roi_height // 2
        roi_left = center_x - roi_width // 2
        roi_right = center_x + roi_width // 2

        step_image_height = self.camera_controller.step_image_height
        step_image_width = self.camera_controller.step_image_width

        if (
            roi_top < 0
            or roi_bottom > camera_height
            or roi_left < 0
            or roi_right > camera_width
            or roi_top % step_image_height != 0
            or roi_bottom % step_image_height != 0
            or roi_left % step_image_width != 0
            or roi_right % step_image_width != 0
        ):
            logger.debug(f"can't set roi to {roi_width} and {roi_height}")
            return False

        # DCAM returns image dimensions with the *previous* binning still
        # applied. Only subarray properties are in unbinned sensor coordinates.
        sdk = self.camera_controller
        sdk.set_ROI(roi_left, roi_top, roi_right, roi_bottom)
        for name, expected in (
            ("subarray_hpos", roi_left),
            ("subarray_vpos", roi_top),
            ("subarray_hsize", roi_width),
            ("subarray_vsize", roi_height),
        ):
            actual = self._discrete_value(sdk.get_property_value(name))
            if actual != expected:
                logger.error(
                    "DCAM %s mismatch: expected %s, got %s", name, expected, actual
                )
                return False
        self.x_pixels, self.y_pixels = int(roi_width), int(roi_height)
        return True

    def initialize_image_series(
        self, data_buffer: Optional[list] = None, number_of_frames: int = 100
    ) -> None:
        """Initialize HamamatsuOrca image series.

        Parameters
        ----------
        data_buffer :
            List of SharedNDArrays of shape=(self.img_height,
            self.img_width) and dtype="uint16"
            Default is None.
        number_of_frames : int
            Number of frames.  Default is 100.
        """
        if self._setting_error():
            raise RuntimeError(self._setting_error())
        image_format = self._refresh_image_format()
        self.camera_controller.configure_frame_format(image_format)
        if not self.camera_controller.start_acquisition(data_buffer, number_of_frames):
            raise RuntimeError("Hamamatsu camera could not start capture.")
        self.is_acquiring = True

    def close_image_series(self) -> None:
        """Close image series.

        Stops the acquisition and sets is_acquiring flag to False.
        """
        stopped = self.camera_controller.stop_acquisition()
        receipt_state = self.camera_controller.__dict__.get("_frame_receipts")
        if receipt_state is not None and receipt_state.enabled and not stopped:
            raise RuntimeError("Hamamatsu receipt capture cleanup failed.")
        self.is_acquiring = False

    def get_new_frame(self) -> list[int]:
        """Get frame from HamamatsuOrca camera.

        Returns
        -------
        frame_ids : list[int]
            Frame ids from HamamatsuOrca camera.
        """
        return self.camera_controller.get_frames()

    def get_frame_receipt_capabilities(self) -> FrameReceiptCapabilities:
        """Report shared DCAM receipt support and its ownership limitations."""
        return self.camera_controller.get_frame_receipt_capabilities()

    def arm_frame_receipts(self, stream: FrameStream) -> None:
        """Bind the shared camera controller before image-series initialization."""
        self.camera_controller.arm_frame_receipts(stream)

    def disarm_frame_receipts(self) -> None:
        """Restore legacy frame polling after the shared capture stops."""
        self.camera_controller.disarm_frame_receipts()

    def get_frame_receipts(
        self, timeout_ms: int = 0, *, max_frames: int | None = None
    ) -> FrameBatch:
        """Return checked transfer identities rather than reusable slot numbers."""
        if max_frames is None:
            return self.camera_controller.get_frame_receipts(timeout_ms)
        return self.camera_controller.get_frame_receipts(
            timeout_ms, max_frames=max_frames
        )

    def copy_frame(self, receipt: FrameReceipt, target: Any) -> None:
        """Delegate only to a qualified stable-copy implementation."""
        self.camera_controller.copy_frame(receipt, target)

    def generate_new_frame(self) -> None:
        if not self.is_acquiring:
            return
        if self.trigger_source == "Software":
            self.camera_controller.fire_software_trigger()

    def set_cooling(self, cooling: str) -> None:
        """Set adjustable cooling, leaving fixed camera cooling at its own setting.

        Parameters
        ----------
        cooling : str
            'On' or 'Off'
        """
        if not self.camera_parameters.get("cooling", False) or not (
            self.camera_controller.is_property_writable("cooling")
        ):
            return
        if cooling == "Off":
            self.camera_controller.set_property_value("cooling", 1)
            logger.info("Camera cooling turned Off.")
        # 1: "Off", 2: "On"
        elif cooling == "On":
            self.camera_controller.set_property_value("cooling", 2)
            logger.info("Camera cooling turned On.")

    def get_temperature(self) -> float:
        """Get camera cooling temperature.

        Returns
        -------
        temperature : float
            Camera cooling temperature in Celsius.
        """
        temperature = self.camera_controller.get_property_value("temperature")
        return temperature


@log_initialization
class HamamatsuOrcaQuest2Camera(HamamatsuBase):
    """ORCA-Quest 2 area and unidirectional light-sheet imaging through DCAM.

    Light-sheet timing uses pairs of sensor rows. USB frame pacing is kept
    separate from the illumination sweep through ``minimum_frame_interval``.
    """

    requires_exposure_confirmation = True

    def read_slab_readbacks(self) -> QuestReadbacks:
        """Inspect the existing shared camera without changing its settings."""
        return self.camera_controller.read_slab_readbacks()

    def enable_slab_frame_copy(self) -> None:
        """Opt into SDK-owned receipt buffers while idle; no device writes."""
        self.camera_controller.enable_slab_frame_copy()

    def get_slab_readiness(
        self,
        *,
        frame_period_ns: int,
        exposure_time_ns: int | None = None,
        safety_margin_ns: int = 0,
        expected_settings_digest: str | None = None,
    ) -> QuestSlabReadiness:
        """Validate exact installed settings, keeping physical acceptance pending."""
        return evaluate_quest_slab(
            self.read_slab_readbacks(),
            frame_period_ns=frame_period_ns,
            exposure_time_ns=exposure_time_ns,
            safety_margin_ns=safety_margin_ns,
            expected_settings_digest=expected_settings_digest,
        )

    configuration_schema = {
        **HamamatsuBase.configuration_schema,
        "reinitialize_on_restart": SettingSpec(
            bool,
            default=False,
            required=False,
            label="Reinitialize DCAM on Restart",
            help_text=(
                "Work around stale USB capture state on Linux DCAM 4.0.7087. "
                "Requires a single camera; adds startup delay."
            ),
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
        """Initialize the Quest 2 camera.

        Parameters
        ----------
        microscope_name : str
            Microscope name in the configuration.
        device_connection : Any
            Connected DCAM camera.
        configuration : dict[str, Any]
            Global microscope configuration.
        """
        super().__init__(microscope_name, device_connection, configuration)
        self.camera_parameters["supported_sensor_modes"] = ["Normal", "Light-Sheet"]
        self.camera_parameters["supported_readout_directions"] = [
            "Top-to-Bottom",
            "Bottom-to-Top",
        ]
        self.minimum_frame_interval = 0.0
        self.x_pixels = int(self.camera_parameters["x_pixels"])
        self.y_pixels = int(self.camera_parameters["y_pixels"])

    def __str__(self) -> str:
        """Return the camera model name."""
        return "HamamatsuOrcaQuest2"

    def get_advanced_setting(self, name: str) -> Optional[int]:
        """Read the effective setting, retaining raw scan preference in DCAM.

        Quest 2 accepts both raw scan values in progressive/Light-Sheet mode,
        but operates at Standard scan there (manual v1.2, section 5). Raw SDK
        values remain in transaction snapshots for exact rollback and for Area
        mode; experiment settings and acquisition metadata use effective scan.
        """
        value = super().get_advanced_setting(name)
        if name == "scan_speed" and value is not None:
            mode = super().get_advanced_setting("sensor_mode")
            if mode == 12:
                return 2 if value in (1, 2) else None
            if mode != 1:
                return None
        return value

    def _get_scan_correction_capabilities(self) -> dict[str, CameraSettingCapability]:
        """Apply verified Quest 2 labels and fixed Light-Sheet scan constraints."""
        capabilities = super()._get_scan_correction_capabilities()
        scan = capabilities["scan_speed"]
        fallback = {1: "Ultra quiet", 2: "Standard"}
        labels = tuple(
            (value, fallback.get(value, label) if label == str(value) else label)
            for value, label in scan.value_labels
        )
        scan = replace(scan, value_labels=labels)
        if (
            super().get_advanced_setting("sensor_mode") == 12
            and scan.current_value == 2
            and 2 in scan.choices
        ):
            scan = replace(
                scan,
                choices=(2,),
                writable=False,
                reason="ORCA-Quest 2 Light-Sheet mode uses fixed Standard scan.",
                value_labels=((2, dict(labels)[2]),),
            )
        capabilities["scan_speed"] = scan
        return capabilities

    def initialize_image_series(
        self, data_buffer: Optional[list] = None, number_of_frames: int = 100
    ) -> None:
        """Start capture, optionally resetting stale single-camera USB state."""
        if self._setting_error():
            raise RuntimeError(self._setting_error())
        if getattr(
            self, "_capture_started_before", False
        ) and self.camera_parameters.get("reinitialize_on_restart", False):
            try:
                if not self.camera_controller.reinitialize():
                    raise RuntimeError("DCAM restart did not confirm restoration.")
            except Exception as exc:
                self._bit_depth_error = (
                    "Camera restart restoration failed; "
                    "reconnect the camera before acquiring."
                )
                self.camera_controller._advanced_settings_error = self._bit_depth_error
                raise RuntimeError(self._setting_error()) from exc
        super().initialize_image_series(data_buffer, number_of_frames)
        self._capture_started_before = True
        self.is_acquiring = True

    def _set_checked(self, name: str, value: float) -> None:
        """Apply a DCAM property, raising on rejection instead of continuing."""
        if not self.camera_controller.set_property_value(name, value):
            raise RuntimeError(f"ORCA-Quest 2 could not set {name} to {value}.")

    def _prepare_sensor_mode(self, mode: int) -> None:
        """Disable binning before entering Quest 2 Light-Sheet mode.

        Parameters
        ----------
        mode : int
            Requested DCAM sensor-mode value.
        """
        if mode == 12:
            self._set_checked("binning", 1)

    def set_sensor_mode(self, mode: str) -> None:
        """Set area/light-sheet mode while stopped and refresh ROI constraints."""
        if mode not in ("Normal", "Light-Sheet"):
            raise ValueError(f"Unsupported ORCA-Quest 2 sensor mode: {mode}")
        if self.is_acquiring:
            raise RuntimeError("Stop acquisition before changing sensor mode.")
        # The base implementation refreshes mode-dependent ROI size limits.
        super().set_sensor_mode(mode)
        expected = 12 if mode == "Light-Sheet" else 1
        if self.camera_controller.get_property_value("sensor_mode") != expected:
            raise RuntimeError(f"ORCA-Quest 2 could not enter {mode} mode.")
        self.minimum_frame_interval = 0.0

    def set_readout_direction(self, mode: str) -> None:
        """Select forward/backward; alternating directions are not validated."""
        directions = {"Top-to-Bottom": 1, "Bottom-to-Top": 2}
        if mode not in directions:
            raise ValueError(f"Unsupported ORCA-Quest 2 readout direction: {mode}")
        self._set_checked("readout_direction", directions[mode])

    def set_binning(self, binning_string: str) -> bool:
        """Reject binning in light-sheet mode before changing image geometry."""
        if (
            self.camera_controller.get_property_value("sensor_mode") == 12
            and binning_string != "1x1"
        ):
            raise ValueError("ORCA-Quest 2 Light-Sheet mode requires 1x1 binning.")
        return super().set_binning(binning_string)

    def set_line_interval(self, line_interval_time: float) -> bool:
        """Apply the line interval and retain the actual DCAM readback.

        Parameters
        ----------
        line_interval_time : float
            Line interval in seconds.

        Returns
        -------
        bool
            True when DCAM accepted the setting; raises on rejection.
        """
        self._set_checked("internal_line_interval", line_interval_time)
        self.camera_parameters["line_interval"] = self.get_line_interval()
        return True

    def set_exposure_time(self, exposure_time: float) -> bool:
        """Apply exposure and refresh the transport-dependent trigger period.

        Parameters
        ----------
        exposure_time : float
            Exposure duration in seconds.

        Returns
        -------
        bool
            True when the setting and trigger-period query succeeded.
        """

        def valid(value: Any) -> bool:
            return (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and value >= 0
            )

        sdk = self.camera_controller
        interval = sdk.get_property_value("internal_line_interval")
        if not valid(interval) or interval == 0:
            raise RuntimeError("ORCA-Quest 2 exposure line interval unavailable.")
        if not valid(exposure_time):
            raise ValueError("Exposure time must be finite and nonnegative.")
        minimum, maximum, _ = sdk.get_property_range("exposure_time")
        if not valid(minimum) or not valid(maximum) or minimum > maximum:
            raise RuntimeError("ORCA-Quest 2 exposure limits unavailable.")
        requested = min(max(exposure_time, minimum), maximum)
        # Quest 2 rounds exposure in whole line periods, including its much
        # coarser Ultra quiet clock. A percentage tolerance rejects valid values.
        if not sdk.set_property_value(
            "exposure_time", exposure_time, absolute_tolerance=interval
        ):
            raise RuntimeError("ORCA-Quest 2 could not set exposure_time.")
        actual = sdk.get_property_value("exposure_time")
        if (
            not valid(actual)
            or not minimum <= actual <= maximum
            or not math.isclose(actual, requested, rel_tol=0, abs_tol=interval + 1e-12)
        ):
            raise RuntimeError("ORCA-Quest 2 exposure readback did not match.")
        period = self.camera_controller.get_property_value("minimum_trigger_interval")
        if not valid(period):
            raise RuntimeError("ORCA-Quest 2 minimum trigger interval unavailable.")
        self.camera_exposure_time = float(actual)
        self.minimum_frame_interval = float(period)
        return True

    def get_exposure_time(self) -> float:
        """Return the confirmed positive SDK exposure in seconds."""
        value = self.camera_controller.get_property_value("exposure_time")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise RuntimeError("ORCA-Quest 2 exposure readback unavailable.")
        return float(value)

    def confirm_exposure_timing(
        self, exposure_time: float, shutter_width: Optional[int] = None
    ) -> CameraExposureTiming:
        """Probe channel timing while idle, then restore the original timing.

        Waveforms use this readback before capture starts. Failed restoration
        blocks every adapter sharing the camera until it is reconnected.
        """
        if self.is_acquiring or self._setting_error():
            raise RuntimeError(
                self._setting_error() or "Stop acquisition before confirming exposure."
            )
        sdk = self.camera_controller
        mode = sdk.get_property_value("sensor_mode")
        if (mode, shutter_width is None) not in ((1, True), (12, False)):
            raise RuntimeError(
                "Exposure confirmation does not match camera sensor mode."
            )
        original = {
            "internal_line_interval": self.get_line_interval(),
            "exposure_time": self.get_exposure_time(),
        }
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
            for value in original.values()
        ):
            raise RuntimeError("Original camera timing unavailable.")
        old_exposure = getattr(self, "camera_exposure_time", original["exposure_time"])
        old_period = self.minimum_frame_interval
        had_line = "line_interval" in self.camera_parameters
        old_line = self.camera_parameters.get("line_interval")
        try:
            interval = None
            if shutter_width is not None:
                exposure_time, interval, _ = self.calculate_light_sheet_exposure_time(
                    exposure_time, shutter_width
                )
                self.set_line_interval(interval)
                interval = self.get_line_interval()
            self.set_exposure_time(exposure_time)
            actual = self.get_exposure_time()
            sweep = (
                actual
                if interval is None
                else (9 + self.y_pixels / 2) * interval + actual
            )
            return CameraExposureTiming(actual, sweep, interval)
        finally:
            try:
                for name, value in original.items():
                    if sdk.get_property_value(name) != value:
                        if not sdk.set_property_value(
                            name, value, absolute_tolerance=1e-12
                        ):
                            raise RuntimeError(f"Could not restore {name}.")
                    restored = sdk.get_property_value(name)
                    if isinstance(restored, bool) or not math.isclose(
                        restored, value, rel_tol=0, abs_tol=1e-12
                    ):
                        raise RuntimeError(f"Could not confirm restored {name}.")
            except Exception as exc:
                sdk._advanced_settings_error = (
                    "Exposure timing restoration failed; "
                    "reconnect the camera before acquiring."
                )
                raise RuntimeError(sdk._advanced_settings_error) from exc
            finally:
                self.camera_exposure_time = old_exposure
                self.minimum_frame_interval = old_period
                if had_line:
                    self.camera_parameters["line_interval"] = old_line
                else:
                    self.camera_parameters.pop("line_interval", None)

    def calculate_light_sheet_exposure_time(
        self, full_chip_exposure_time: float, shutter_width: int
    ) -> tuple[float, float, float]:
        """Convert sweep seconds and slit width in rows to Quest timing.

        Parameters
        ----------
        full_chip_exposure_time : float
            Requested full sweep duration in seconds.
        shutter_width : int
            Requested rolling slit width in sensor rows.

        Returns
        -------
        exposure_time : float
            Exposure duration for each row pair, in seconds.
        camera_line_interval : float
            Quantized line interval in seconds.
        full_chip_exposure_time : float
            Effective sweep duration in seconds.

        Notes
        -----
        Two rows advance per interval; the sweep includes 4H
        trigger delay and 5H readout overhead, matching Navigate's convention.
        Odd slit widths round up to a whole row pair. Interval limits and steps
        are queried in light-sheet mode from the connected camera.
        """
        if not math.isfinite(full_chip_exposure_time) or full_chip_exposure_time <= 0:
            raise ValueError("Light-sheet sweep duration must be finite and positive.")
        if (
            not math.isfinite(shutter_width)
            or int(shutter_width) != shutter_width
            or not 1 <= shutter_width <= self.y_pixels
        ):
            raise ValueError(
                "Light-sheet slit width must be whole rows within the ROI."
            )
        if self.camera_controller.get_property_value("sensor_mode") == 12:
            low, high, step = self.camera_controller.get_property_range(
                "internal_line_interval"
            )
        else:
            # The GUI previews waveforms before applying the sensor mode.
            # Normal mode reports a fixed interval, not the light-sheet range.
            # Use Quest 2 limits for preview; query DCAM again in actual mode.
            low, high, step = 7.2e-6, 237.6e-6, 0.24e-6
        if any(v is None or not math.isfinite(v) for v in (low, high, step)) or not (
            0 < low <= high and step > 0
        ):
            raise RuntimeError("ORCA-Quest 2 line-interval range unavailable.")
        pairs = math.ceil(shutter_width / 2)
        sweep_intervals = 9 + self.y_pixels / 2 + pairs
        requested = full_chip_exposure_time / sweep_intervals
        interval = min(high, max(low, requested))
        interval = min(high, low + math.ceil((interval - low) / step - 1e-9) * step)
        self.camera_parameters["line_interval"] = interval
        return pairs * interval, interval, sweep_intervals * interval


@log_initialization
class HamamatsuOrcaLightningCamera(HamamatsuBase):
    """HamamatsuOrcaLightning camera class."""

    _pixel_type_depth_switching = False

    def get_advanced_setting_capabilities(self) -> dict[str, CameraSettingCapability]:
        """Keep coupled full-well mode changes unavailable until validated."""
        capabilities = super().get_advanced_setting_capabilities()
        capability = capabilities["bit_depth"]
        return {
            **capabilities,
            "bit_depth": CameraSettingCapability(
                current_value=capability.current_value,
                choices=capability.choices,
                reason=(
                    "Lightning bit depth depends on full-well mode; "
                    "switching is not implemented."
                ),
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
        """Initialize HamamatsuOrcaLightning class.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope
        """
        HamamatsuBase.__init__(self, microscope_name, device_connection, configuration)

        self.camera_parameters["supported_readout_directions"] = ["Top-to-Bottom"]

        # self.minimum_exposure_time = 6.304 * 10 ** -6

    def __str__(self):
        """Return string representation of HamamatsuOrcaLightning class.

        Returns
        -------
        str
            String representation of HamamatsuOrcaLightning class.
        """
        return "HamamatsuOrcaLightning"

    def calculate_light_sheet_exposure_time(
        self, full_chip_exposure_time: float, shutter_width: int
    ) -> tuple[float, float, float]:
        """Calculate light sheet exposure time.

        Parameters
        ----------
        full_chip_exposure_time : float
            Full chip exposure time in seconds.
        shutter_width : int
            Shutter width.

        Returns
        -------
        exposure_time : float
            Exposure time in seconds.
        camera_line_interval : float
            Camera line interval in seconds.
        full_chip_exposure_time : float
            Full chip exposure time in seconds.
        """

        camera_line_interval = full_chip_exposure_time / (
            6 + (shutter_width + self.y_pixels) / 4
        )
        self.camera_parameters["line_interval"] = camera_line_interval

        maximum_internal_line_interval = 0.0002  # 200.0 us
        if camera_line_interval > maximum_internal_line_interval:
            camera_line_interval = maximum_internal_line_interval
            full_chip_exposure_time = camera_line_interval * (
                6 + (shutter_width + self.y_pixels) / 4
            )

        exposure_time = camera_line_interval * ((shutter_width + 3) // 4)
        return exposure_time, camera_line_interval, full_chip_exposure_time


@log_initialization
class HamamatsuOrcaFireCamera(HamamatsuBase):
    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        *args: Optional[Any],
        **kwargs: Optional[Any],
    ) -> None:
        """Initialize HamamatsuOrcaFire class.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope
        """
        HamamatsuBase.__init__(self, microscope_name, device_connection, configuration)
        self.camera_parameters["supported_readout_directions"] = [
            "Top-to-Bottom",
            "Bottom-to-Top",
            "Bidirectional",
            "Rev. Bidirectional",
        ]

        # self.minimum_exposure_time = 7.309 * 10 ** -6  # 7.309 us

        self.camera_parameters["x_pixels"] = self.camera_controller.get_property_value(
            "image_width"
        )

        self.camera_parameters["y_pixels"] = self.camera_controller.get_property_value(
            "image_height"
        )

    def __str__(self):
        """Return string representation of HamamatsuOrcaFire class.

        Returns
        -------
        str
            String representation of HamamatsuOrcaFire class.
        """
        return "HamamatsuOrcaFire"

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
        full_chip_exposure_time : float
            Updated full chip exposure time (s).
        """
        # 4H delay, (Vn/2+5)H readout
        camera_line_interval = full_chip_exposure_time / (
            9 + (shutter_width + self.y_pixels) / 2
        )

        maximum_internal_line_interval = 0.0002339  # 233.9 us
        if camera_line_interval > maximum_internal_line_interval:
            camera_line_interval = maximum_internal_line_interval
            full_chip_exposure_time = camera_line_interval * (
                9 + (shutter_width + self.y_pixels) / 2
            )

        self.camera_parameters["line_interval"] = camera_line_interval

        # round up exposure time
        exposure_time = camera_line_interval * ((shutter_width + 1) // 2)
        return exposure_time, camera_line_interval, full_chip_exposure_time


@log_initialization
class HamamatsuOrcaCamera(HamamatsuBase):
    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        *args: Optional[Any],
        **kwargs: Optional[Any],
    ) -> None:
        """Initialize HamamatsuOrca class.

        This is for controlling the Orca Flash 4.0.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope
        """
        HamamatsuBase.__init__(self, microscope_name, device_connection, configuration)

        self.camera_parameters["supported_readout_directions"] = [
            "Top-to-Bottom",
            "Bottom-to-Top",
        ]

        # self.minimum_exposure_time = 9.74436 * 10 ** -6

    def __str__(self):
        """Return string representation of HamamatsuOrca class.

        Returns
        -------
        str
            String representation of HamamatsuOrca class.
        """
        return "HamamatsuOrca"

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
        full_chip_exposure_time : float
            Updated full chip exposure time (s).
        """
        camera_line_interval = full_chip_exposure_time / (
            10 + shutter_width + self.y_pixels
        )

        maximum_internal_line_interval = 0.1  # 100ms
        if camera_line_interval > maximum_internal_line_interval:
            camera_line_interval = maximum_internal_line_interval
            full_chip_exposure_time = camera_line_interval * (
                10 + shutter_width + self.y_pixels
            )

        self.camera_parameters["line_interval"] = camera_line_interval * shutter_width

        # round up exposure time
        exposure_time = camera_line_interval * shutter_width
        return exposure_time, camera_line_interval, full_chip_exposure_time


@log_initialization
class HamamatsuOrcaFusionCamera(HamamatsuBase):
    """HamamatsuOrcaFusion camera class."""

    def __init__(
        self,
        microscope_name: str,
        device_connection: Any,
        configuration: dict[str, Any],
        *args: Optional[Any],
        **kwargs: Optional[Any],
    ) -> None:
        """Initialize HamamatsuOrcaFusion class.

        Parameters
        ----------
        microscope_name : str
            Name of microscope in configuration
        device_connection : Any
            Hardware device to connect to
        configuration : Dict[str, Any]
            Global configuration of the microscope
        """
        HamamatsuBase.__init__(self, microscope_name, device_connection, configuration)

        self.camera_parameters["supported_readout_directions"] = [
            "Top-to-Bottom",
            "Bottom-to-Top",
        ]

    def __str__(self):
        """Return string representation of HamamatsuOrcaFusion class.

        Returns
        -------
        str
            String representation of HamamatsuOrcaFusion class.
        """
        return "HamamatsuOrcaFusion"

    def calculate_light_sheet_exposure_time(
        self, full_chip_exposure_time: float, shutter_width: int
    ) -> tuple[float, float, float]:
        """Calculate light sheet exposure time.

        Parameters
        ----------
        full_chip_exposure_time : float
            Full chip exposure time in seconds.
        shutter_width : int
            Shutter width.

        Returns
        -------
        exposure_time : float
            Exposure time in seconds.
        camera_line_interval : float
            Camera line interval in seconds.
        full_chip_exposure_time : float
            Full chip exposure time in seconds.
        """

        camera_line_interval = full_chip_exposure_time / (
            4 + shutter_width + self.y_pixels
        )

        maximum_internal_line_interval = 963.8e-6  # 963.8 us
        if camera_line_interval > maximum_internal_line_interval:
            camera_line_interval = maximum_internal_line_interval
            full_chip_exposure_time = camera_line_interval * (
                4 + shutter_width + self.y_pixels
            )

        self.camera_parameters["line_interval"] = camera_line_interval * shutter_width

        # round up exposure time
        exposure_time = camera_line_interval * shutter_width
        return exposure_time, camera_line_interval, full_chip_exposure_time
