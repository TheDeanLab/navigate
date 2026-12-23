# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Hamamatsu adapter for external-trigger slab capture over DCAM."""

from __future__ import annotations
import math
from typing import Any
from navigate.config.slab_instrument import SlabInstrument
from navigate.model.slab_device_interfaces import SlabCameraAdapter, SlabCameraCapture
from navigate.model.devices.camera.hamamatsu_outputs import HamamatsuOutputTriggers
from navigate.model.devices.camera.quest_slab import DCAMRestartRefused
from navigate.model.sweep_contract import SweepSpec


class HamamatsuSlabAdapter(SlabCameraAdapter):
    """Bind an existing camera; leave transport recovery policy to its wrapper."""

    def __init__(
        self, *, camera: Any, profile: SlabInstrument, path: str | None = None
    ) -> None:
        self.camera, self.profile = camera, profile
        self.global_reset = path is not None
        data = profile.to_dict()
        self.config = (data if path is None else data["paths"][path])["camera"]
        if self.global_reset and "scope_illumination" in data["daq"]:
            # Keep the any-row counter monitor on output 1. The scope needs
            # the common integration window, not the entire rolling readout.
            self.config["exposure_output"]["connectors"]["3"] = {
                "kind": "global_exposure",
                "polarity": "positive",
            }
        self.exposure_ms = self.interval_ms = None
        if self.config["transport"] != "dcam":
            raise ValueError("Hamamatsu slab adapter requires the DCAM transport")

    def preflight(self, *, exposure_ms: float, interval_ms: float) -> None:
        camera = self.camera
        dcam = camera.camera_controller
        if getattr(camera, "is_acquiring", False):
            raise RuntimeError("Camera already owns an acquisition")
        if str(dcam._serial_number) != self.config["serial_number"]:
            raise ValueError(
                "Connected camera identity differs from instrument profile"
            )
        h, w = self.config["shape"]
        expected = {
            **self.config["adapter_settings"],
            "image_width": w,
            "image_height": h,
            "image_row_bytes": w * 2,
            "image_pixel_type": 2,
        }
        for name, value in expected.items():
            if dcam.get_property_value(name) != value:
                raise ValueError(f"Camera format readback differs: {name}")
        readout = dcam.get_property_value("readout_time")
        if (
            isinstance(readout, bool)
            or not isinstance(readout, (int, float))
            or not math.isfinite(readout)
            or readout <= 0
            or readout + exposure_ms / 1000 >= interval_ms / 1000
        ):
            raise ValueError("Camera readout plus exposure does not fit the interval")
        self.exposure_ms, self.interval_ms = exposure_ms, interval_ms

    def create_capture(
        self, spec: SweepSpec, ring_capacity: int, evidence: dict[str, Any]
    ) -> SlabCameraCapture:
        if self.exposure_ms is None:
            raise RuntimeError("Preflight camera before capture")
        return HamamatsuSlabCapture(self, spec, ring_capacity, evidence)


class HamamatsuSlabCapture(SlabCameraCapture):
    """Keep partial setup snapshots until the stop worker confirms SDK release."""

    def __init__(
        self,
        adapter: HamamatsuSlabAdapter,
        spec: SweepSpec,
        ring_capacity: int,
        evidence: dict[str, Any],
    ) -> None:
        self.adapter, self.spec, self.ring_capacity = adapter, spec, ring_capacity
        self.camera = adapter.camera
        self.dcam = self.camera.camera_controller
        self.evidence = evidence
        self.camera_saved = {}
        self.output_saved = self.outputs = None
        self.capture_started = self.receipts_armed = False
        self._camera_restart_failed = False
        self.restored = False

    def arm(self) -> None:
        camera = self.camera
        dcam = self.dcam
        previous_capture = getattr(camera, "_capture_started_before", False) is True
        previous_capture = previous_capture or bool(dcam._receipt_state().used_streams)
        if (
            camera.camera_parameters.get("reinitialize_on_restart", False) is True
            and previous_capture
        ):
            # The existing Quest USB restart workaround must run BEFORE receipt
            # arming, while the shared controller has no active SDK buffers.
            # Starting directly on DCAM otherwise bypasses the wrapper's hook.
            try:
                if dcam.reinitialize() is not True:
                    raise RuntimeError("Quest DCAM restart did not confirm restoration")
            except DCAMRestartRefused:
                # The shared-runtime guard refused before changing the camera.
                raise
            except BaseException:
                self._camera_restart_failed = True
                raise
            self.evidence["camera_reinitialized_before_arming"] = True
        fields = (
            "trigger_source",
            "trigger_active",
            "trigger_mode",
            "trigger_polarity",
            "exposure_time",
        )
        # DCAMPROP_TRIGGER_GLOBALEXPOSURE / GLOBALRESET. Keep numeric
        # property IDs out of the user profile and restore the original value.
        global_mode = 0x001F0300
        if self.adapter.global_reset:
            fields = (*fields[:-1], global_mode, fields[-1])
            self.outputs = HamamatsuOutputTriggers(dcam)
            if self.outputs.field("kind", 2)["current"] != "low":
                raise RuntimeError(
                    "Timing Output 2 must already be low for pair commissioning"
                )
            self.output_saved = self.outputs.snapshot()
        saved = {name: dcam.get_property_value(name) for name in fields}
        if any(
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            for value in saved.values()
        ):
            raise RuntimeError("Camera property snapshot failed")
        self.camera_saved = saved
        for name, value in (
            ("trigger_active", 1),
            ("trigger_mode", 1),
            (
                "trigger_polarity",
                2 if self.adapter.config["trigger_polarity"] == "positive" else 1,
            ),
            ("trigger_source", 2),
            *(((global_mode, 5),) if self.adapter.global_reset else ()),
            ("exposure_time", self.adapter.exposure_ms / 1000),
        ):
            if not dcam.set_property_value(name, value):
                raise RuntimeError(f"Could not configure camera {name}")
        if self.outputs is None:
            self.outputs = HamamatsuOutputTriggers(dcam)
            self.output_saved = self.outputs.snapshot()
        self.evidence["camera_output_confirmed"] = self.outputs.apply(
            self.adapter.config["exposure_output"]
        )
        confirmed = {name: dcam.get_property_value(name) for name in fields}
        confirmed["readout_time"] = dcam.get_property_value("readout_time")
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in confirmed.values()
        ):
            raise RuntimeError("Invalid camera timing readbacks")
        if (
            confirmed["readout_time"] + confirmed["exposure_time"]
            >= self.adapter.interval_ms / 1000
        ):
            raise RuntimeError("Camera timing no longer fits the tested cadence")
        if any(
            confirmed[name] != value
            for name, value in (
                ("trigger_source", 2),
                ("trigger_active", 1),
                ("trigger_mode", 1),
                (
                    "trigger_polarity",
                    2 if self.adapter.config["trigger_polarity"] == "positive" else 1,
                ),
            )
        ):
            raise RuntimeError("Camera trigger configuration did not stick")
        if self.adapter.global_reset:
            if (
                confirmed.pop(global_mode) != 5
                or abs(confirmed["exposure_time"] - 0.001) > 8e-6
                or self.outputs.field("kind", 2)["current"] != "low"
            ):
                raise RuntimeError("Camera global-reset timing did not verify")
            confirmed["global_reset_edge"] = True
        self.evidence["camera_confirmed"] = confirmed
        camera.enable_slab_frame_copy()
        capabilities = camera.get_frame_receipt_capabilities()
        if capabilities.supported is not True or capabilities.stable_copy is not True:
            raise RuntimeError("Camera adapter did not confirm owned image copies")
        camera.arm_frame_receipts(self.spec.stream)
        self.receipts_armed = True
        # Use the shared SDK connection directly: Quest's legacy USB restart
        # hook may replace it after receipts have been armed.
        self.capture_started = True
        # Retain restart history even if the SDK raises after capture side
        # effects. Successful cleanup is still required before another attempt.
        camera._capture_started_before = True
        if not dcam.start_acquisition([], self.ring_capacity):
            raise RuntimeError("Quest capture did not arm")
        camera.is_acquiring = True

    def stop_capture(self) -> bool:
        return self.dcam.stop_acquisition() is True

    def restore(self) -> None:
        if self.restored:
            return
        if self._camera_restart_failed:
            raise RuntimeError(
                "DCAM restart restoration failed; camera reconnection required"
            )
        if self.receipts_armed:
            self.camera.disarm_frame_receipts()
            self.receipts_armed = False
        if self.output_saved is not None:
            self.outputs.restore(self.output_saved)
        for name, value in self.camera_saved.items():
            if not self.dcam.set_property_value(name, value, absolute_tolerance=1e-12):
                raise RuntimeError(f"Camera restore failed: {name}")
        self.restored = True
