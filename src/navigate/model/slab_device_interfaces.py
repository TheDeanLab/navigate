# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Required physical slab interfaces; no vendor commands or SDK imports.

PI, Zaber and other stages implement these operations in micrometres and must
report unsupported native row timing explicitly. An encoder connector alone is
not proof of finite scan, stop, position-readback or row-boundary capabilities.
"""

from __future__ import annotations
from abc import ABC, abstractmethod
from math import isfinite
from typing import Any, Callable, Mapping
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

    @classmethod
    def max_frames_per_line(cls, stage: Mapping[str, Any]) -> int | None:
        """Return the configured controller's line ceiling without hardware I/O.

        None means the adapter declares no additional per-line frame limit.
        Camera batch budgets and device preflight still apply.
        """
        return None

    supports_native_raster = False
    #: bool: Opt in only when finite, divided position events reach the DAQ.
    supports_encoder_frame_events = False
    #: bool: A fixed geometric height need not correspond to a physical motor.
    supports_fixed_height = False
    #: bool: Adapter programs additional constant-velocity settling before imaging.
    supports_velocity_settling = False
    #: float: Additional pre-imaging settling time in milliseconds.
    settling_time_ms = 0.0

    def set_settling_time(self, milliseconds: float) -> None:
        """Set the frozen motion request without hardware I/O.

        Parameters
        ----------
        milliseconds : float
            Finite nonnegative extra velocity-settling time before imaging.
        """
        if (
            isinstance(milliseconds, bool)
            or not isinstance(milliseconds, (int, float))
            or not isfinite(milliseconds)
            or milliseconds < 0
        ):
            raise ValueError("Additional settling time must be finite and nonnegative")
        if milliseconds and not self.supports_velocity_settling:
            raise ValueError("This stage adapter does not support additional settling")
        self.settling_time_ms = float(milliseconds)

    @classmethod
    def resolve_stage(cls, stages: Mapping[str, Any], config: dict[str, Any]) -> Any:
        """Resolve motor bindings before opening a session.

        Parameters
        ----------
        stages : Mapping[str, Any]
            Existing microscope stages keyed by logical axis.
        config : dict
            Validated stage portion of the instrument profile.

        Returns
        -------
        Any
            Shared stage wrapper. A composite adapter may override this method
            to bind motors from different vendors without changing the model.
        """
        fixed = "fixed_height_um" in config
        if fixed and not cls.supports_fixed_height:
            raise ValueError("Stage adapter does not support fixed-height scans")
        roles = ("fast", "slow") if fixed else ("fast", "slow", "height")
        stage = stages.get(config["axes"]["fast"])
        if stage is None or any(
            stages.get(config["axes"][k]) is not stage for k in roles
        ):
            raise ValueError(
                "Configured slab axes must belong to one shared stage adapter"
            )
        return stage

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
    from navigate.model.devices.camera.slab_hamamatsu import HamamatsuSlabAdapter

    _register_stage_adapters()
    register_slab_adapter("hamamatsu", HamamatsuSlabAdapter, category="camera")
    data = profile.to_dict()
    try:
        stage_type = _STAGE_ADAPTERS[data["stage"]["adapter"]]
        camera_type = _CAMERA_ADAPTERS[data["camera"]["adapter"]]
    except KeyError as error:
        raise ValueError(
            f"No installed slab device adapter: {error.args[0]}"
        ) from error
    if "fixed_height_um" in data["stage"] and not stage_type.supports_fixed_height:
        raise ValueError("Stage adapter does not support fixed-height scans")
    return stage_type(
        stage=stage, profile=profile, controller_exclusive=controller_exclusive
    ), camera_type(camera=camera, profile=profile)


def _register_stage_adapters() -> None:
    """Register built-ins without importing their optional hardware SDKs."""
    from navigate.model.devices.stage.slab_asi import ASISlabStageAdapter
    from navigate.model.devices.stage.slab_zaber import ZaberSlabStageAdapter

    register_slab_adapter("asi", ASISlabStageAdapter, category="stage")
    register_slab_adapter("zaber", ZaberSlabStageAdapter, category="stage")


def stage_line_limit(stage: Mapping[str, Any]) -> int | None:
    """Query the selected adapter without opening a stage connection."""
    _register_stage_adapters()
    adapter = _STAGE_ADAPTERS.get(stage["adapter"])
    if adapter is None:
        raise ValueError(f"No installed slab stage adapter: {stage['adapter']}")
    limit = adapter.max_frames_per_line(stage)
    if limit is not None and (type(limit) is not int or limit < 2):
        raise ValueError("Stage line limit must allow at least two frames")
    return limit


def resolve_slab_stage(stages: Mapping[str, Any], profile: SlabInstrument) -> Any:
    """Let the selected adapter resolve existing, possibly composite bindings."""
    _register_stage_adapters()
    config = profile.to_dict()["stage"]
    try:
        implementation = _STAGE_ADAPTERS[config["adapter"]]
    except KeyError as error:
        raise ValueError(
            f"No installed slab stage adapter: {config['adapter']}"
        ) from error
    return implementation.resolve_stage(stages, config)
