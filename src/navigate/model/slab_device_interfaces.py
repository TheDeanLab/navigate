# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Required physical slab interfaces; no vendor commands or SDK imports.

PI, Zaber and other stages implement these operations in micrometres and must
report unsupported native row timing explicitly. An encoder connector alone is
not proof of finite scan, stop, position-readback or row-boundary capabilities.
"""

from __future__ import annotations
from abc import ABC, abstractmethod
from typing import Any, Callable
from navigate.config.slab_instrument import SlabInstrument
from navigate.model.sweep_contract import SweepSpec
from navigate.tools.slab_geometry import SlabPlan


class SlabMotionSession(ABC):
    """One retained motion owner; failed cleanup must remain recoverable."""

    @abstractmethod
    def set_cancel_check(self, check: Callable[[], None]) -> None:
        """Install the coordinator cancellation check for positioning."""

    @abstractmethod
    def prepare(self) -> None:
        """Claim the shared controller and prepare finite motion without starting it."""

    @abstractmethod
    def verify_ready(self) -> None:
        """Recheck exclusive manual controls and stationary state before camera arming."""

    @abstractmethod
    def start(self) -> None:
        """Start only after the coordinator has armed all receivers."""

    @abstractmethod
    def poll_idle(self) -> bool:
        """Check the complete travel envelope and return confirmed idle state."""

    @abstractmethod
    def wait_until_stopped(self) -> None:
        """Confirm stationary completion without issuing a stop command."""

    @abstractmethod
    def stop(self, *, natural: bool) -> None:
        """Stop owned motion, retaining ownership if confirmation fails."""

    @abstractmethod
    def restore(self) -> None:
        """Restore captured motion settings after confirmed stop."""

    @abstractmethod
    def finalize_position(self, *, success: bool) -> None:
        """Perform the guarded success-only return after durable disk close."""

    @abstractmethod
    def release(self) -> None:
        """Release ownership only after all motion restoration succeeds."""


class SlabStageAdapter(ABC):
    """Capabilities and sessions for an existing, shared stage connection."""

    supports_native_raster = False

    @abstractmethod
    def preflight(self, plan: SlabPlan, *, native: bool) -> None:
        """Validate identities, encoder scale, axes and travel without motion."""

    @abstractmethod
    def create_session(
        self, specs: tuple[SweepSpec, ...], evidence: dict[str, Any]
    ) -> SlabMotionSession:
        """Create a retained session without opening a second connection."""

    @abstractmethod
    def confirmed_context(self) -> dict[str, Any]:
        """Describe confirmed axes, limits and motion policies."""


class SlabCameraCapture(ABC):
    """Retained camera configuration; native stop is called by a bounded worker."""

    capture_started: bool = False
    receipts_armed: bool = False

    @abstractmethod
    def arm(self) -> None:
        """Snapshot settings, configure external triggers, then arm image capture."""

    @abstractmethod
    def stop_capture(self) -> bool:
        """Confirm capture stop; may block in the vendor SDK."""

    @abstractmethod
    def restore(self) -> None:
        """Restore the captured settings after the caller confirms capture stop."""


class SlabCameraAdapter(ABC):
    """Transport-independent camera configuration around the frame-receipt API."""

    @abstractmethod
    def preflight(self, *, exposure_ms: float, interval_ms: float) -> None:
        """Confirm identity, format and timing without starting acquisition."""

    @abstractmethod
    def create_capture(
        self, spec: SweepSpec, ring_capacity: int, evidence: dict[str, Any]
    ) -> SlabCameraCapture:
        """Create one camera epoch using the existing device connection."""


_STAGE_ADAPTERS: dict[str, type[SlabStageAdapter]] = {}
_CAMERA_ADAPTERS: dict[str, type[SlabCameraAdapter]] = {}


def register_slab_adapter(name: str, implementation: type, *, category: str) -> None:
    """Register an explicitly installed device implementation, never arbitrary YAML code."""
    base, registry = (
        (SlabStageAdapter, _STAGE_ADAPTERS)
        if category == "stage"
        else (
            (SlabCameraAdapter, _CAMERA_ADAPTERS)
            if category == "camera"
            else (None, None)
        )
    )
    if (
        base is None
        or not isinstance(implementation, type)
        or not issubclass(implementation, base)
    ):
        raise TypeError("Adapter must implement the selected required interface")
    if name in registry and registry[name] is not implementation:
        raise ValueError(f"Duplicate slab adapter: {name}")
    registry[name] = implementation


def make_slab_adapters(
    *, stage: Any, camera: Any, profile: SlabInstrument, controller_exclusive: bool
) -> tuple[SlabStageAdapter, SlabCameraAdapter]:
    """Resolve explicit adapter identifiers; never guess by available attributes."""
    from navigate.model.devices.stage.slab_asi import ASISlabStageAdapter
    from navigate.model.devices.camera.slab_hamamatsu import HamamatsuSlabAdapter

    register_slab_adapter("asi", ASISlabStageAdapter, category="stage")
    register_slab_adapter("hamamatsu", HamamatsuSlabAdapter, category="camera")
    data = profile.to_dict()
    try:
        stage_type = _STAGE_ADAPTERS[data["stage"]["adapter"]]
        camera_type = _CAMERA_ADAPTERS[data["camera"]["adapter"]]
    except KeyError as error:
        raise ValueError(
            f"No installed slab device adapter: {error.args[0]}"
        ) from error
    return stage_type(
        stage=stage, profile=profile, controller_exclusive=controller_exclusive
    ), camera_type(camera=camera, profile=profile)
