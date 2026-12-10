# Copyright (c) 2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Emergent AS-D1 capture using the existing physical slab/NI lifecycle."""

from __future__ import annotations

import math
from typing import Any

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.devices.camera.emergent import EmergentHZ21000GCamera
from navigate.model.slab_device_interfaces import SlabCameraAdapter, SlabCameraCapture
from navigate.model.sweep_contract import SweepSpec


class EmergentSlabAdapter(SlabCameraAdapter):
    """Use Mono10 in the slab pipeline's existing uint16 storage contract."""

    def __init__(self, *, camera: Any, profile: SlabInstrument) -> None:
        if not isinstance(camera, EmergentHZ21000GCamera):
            raise TypeError("Emergent slab adapter requires an Emergent camera")
        self.camera, self.profile = camera, profile
        self.config = profile.to_dict()["camera"]
        self.exposure_ms: float | None = None
        self.interval_ms: float | None = None
        if self.config["transport"] != "emergent-esdk":
            raise ValueError("Emergent slab requires emergent-esdk transport")
        if self.config["trigger_polarity"] != "positive":
            raise ValueError("Emergent slab requires rising-edge GPI_4 triggers")
        if self.config["exposure_output"] != {
            "source": "GPO_0",
            "polarity": "positive",
        }:
            raise ValueError(
                "Emergent slab requires active-high GPO_0 exposure feedback"
            )
        if self.config["adapter_settings"] != {
            "PixelFormat": "Mono10",
            "OffsetX": 0,
            "OffsetY": 0,
        }:
            raise ValueError("Emergent slab requires explicit Mono10 and zero offsets")

    def preflight(self, *, exposure_ms: float, interval_ms: float) -> None:
        """Check identity, current format and a conservative software timing floor."""
        self.exposure_ms = self.interval_ms = None
        if any(
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(v)
            or v <= 0
            for v in (exposure_ms, interval_ms)
        ):
            raise ValueError("Emergent slab timing must be finite and positive")
        camera = self.camera
        with camera._idle():
            if (
                camera._connection.identity["serial_number"]
                != self.config["serial_number"]
            ):
                raise ValueError(
                    "Connected camera identity differs from instrument profile"
                )
            camera._check_mode()
            for name, expected in self.config["adapter_settings"].items():
                if camera._sdk.get(name) != expected:
                    raise ValueError(f"Camera format readback differs: {name}")
            geometry = camera.get_camera_geometry()
            if (camera.y_pixels, camera.x_pixels) != tuple(
                self.config["shape"]
            ) or self.config["dtype"] != "uint16":
                raise ValueError(
                    "Emergent shape or dtype differs from instrument profile"
                )
            # The first commissioning profile uses the complete sensor only.
            if self.config["shape"] != [
                geometry["y_pixels_max"],
                geometry["x_pixels_max"],
            ]:
                raise ValueError(
                    "Initial Emergent slab support requires the full sensor"
                )
        timing = camera.confirm_exposure_timing(exposure_ms / 1000)
        if not math.isclose(
            timing.exposure_time, exposure_ms / 1000, rel_tol=0, abs_tol=1e-12
        ):
            raise ValueError("Slab exposure does not match camera timing increment")
        if timing.exposure_time + camera.calculate_readout_time() >= interval_ms / 1000:
            raise ValueError(
                "Camera exposure plus minimum frame period does not fit the interval"
            )
        self.exposure_ms, self.interval_ms = exposure_ms, interval_ms

    def create_capture(
        self, spec: SweepSpec, ring_capacity: int, evidence: dict[str, Any]
    ) -> SlabCameraCapture:
        """Create a reversible capture epoch without opening another camera handle."""
        if self.exposure_ms is None:
            raise RuntimeError("Preflight camera before capture")
        return EmergentSlabCapture(self, spec, ring_capacity, evidence)


class EmergentSlabCapture(SlabCameraCapture):
    """Retain restoration obligations across partial starts and stop failures."""

    def __init__(
        self,
        adapter: EmergentSlabAdapter,
        spec: SweepSpec,
        ring_capacity: int,
        evidence: dict[str, Any],
    ) -> None:
        self.adapter, self.camera = adapter, adapter.camera
        self.spec, self.ring_capacity, self.evidence = spec, ring_capacity, evidence
        self.capture_started = self.receipts_armed = self.restored = False
        self.saved_settings: dict[str, Any] | None = None
        self.saved_triggers: dict[str, Any] | None = None

    def arm(self) -> None:
        """Recheck, snapshot, configure feedback and arm before NI enables pulses."""
        camera = self.camera
        self.adapter.preflight(
            exposure_ms=self.adapter.exposure_ms, interval_ms=self.adapter.interval_ms
        )
        self.saved_triggers = camera.snapshot_trigger_settings()
        self.saved_settings = camera.snapshot_advanced_settings()
        camera.set_exposure_time(self.adapter.exposure_ms / 1000)
        camera.set_trigger_mode("External")
        self.evidence["camera_output_confirmed"] = camera.configure_exposure_output()
        self.evidence["camera_confirmed"] = {
            **camera.snapshot_trigger_settings(),
            "Exposure": camera.get_exposure_time(),
            "exposure_units": "seconds",
            "minimum_sensor_period_s": camera.calculate_readout_time(),
            "external_cadence_physically_qualified": False,
        }
        camera.arm_frame_receipts(self.spec.stream)
        self.receipts_armed = True
        self.capture_started = True
        camera.initialize_image_series(None, self.ring_capacity)

    def stop_capture(self) -> bool:
        """Confirm native receive-pool release before allowing restoration."""
        self.camera.close_image_series()
        return not self.camera.is_acquiring and not self.camera._claimed

    def restore(self) -> None:
        """Restore software mode, selector banks, GPIO, geometry and timing."""
        if self.restored:
            return
        if self.camera.is_acquiring or self.camera._claimed:
            raise RuntimeError("Stop Emergent capture before restoring settings")
        if self.receipts_armed:
            self.camera.disarm_frame_receipts()
            self.receipts_armed = False
        if self.saved_settings is not None:
            self.camera.restore_advanced_settings(self.saved_settings)
        if self.saved_triggers is not None:
            self.camera.restore_trigger_settings(self.saved_triggers)
        self.restored = True
