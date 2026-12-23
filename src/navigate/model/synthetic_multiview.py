# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Deterministic cameras driven by one shared stage/DAQ event timeline.

Only the leader schedules motion, encoder crossings, waveform launches and the
scan-start signal. Each launch fans out to independently phased camera pulses,
busy/readout state and rings. Camera-only followers never own shared restoration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

import numpy as np
import numpy.typing as npt

from navigate.model.frame_pipeline import FrameReceipt, FrameStream
from navigate.model.multiview_sweep import validate_group
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SweepCapabilities,
    SweepObservation,
    SweepSpec,
)
from navigate.model.synthetic_sweep import (
    SyntheticSweepBackend,
    SyntheticSweepConfig,
    SyntheticSweepSession,
    VirtualClock,
)
from navigate.tools.slab_geometry import SlabPlan, SweepPlan, plan_sweep_groups

_SHARED_CONFIG = (
    "waveform_ns",
    "rearm_ns",
    "missing_start",
    "hang_motion",
    "speed_scale",
    "fault_attempt_ids",
)
_CAMERA_METHODS = {
    "prepare",
    "arm_camera",
    "arm_receiver",
    "is_ready",
    "collect_status",
    "copy_frame",
    "stop_camera",
    "restore_camera",
}


class _SharedTriggerSession(SyntheticSweepSession):
    """One stage/DAQ owner, with per-camera offsets on a common clock."""

    def __init__(
        self, backend: SyntheticSweepBackend, spec: SweepSpec, ring_capacity: int
    ) -> None:
        super().__init__(backend, spec, ring_capacity)
        self.followers: tuple[_CameraOnlySession, ...] = ()

    @property
    def _trigger_receivers(self) -> tuple[SyntheticSweepSession, ...]:
        return (self, *self.followers)


class _CameraOnlySession(SyntheticSweepSession):
    """Reuse camera receipt logic while borrowing the leader's actual trajectory."""

    def __init__(
        self,
        backend: SyntheticSweepBackend,
        spec: SweepSpec,
        ring_capacity: int,
        leader: _SharedTriggerSession,
    ) -> None:
        super().__init__(backend, spec, ring_capacity)
        self.leader = leader

    def prepare(self) -> None:
        self._call("prepare")
        if self._prepared or self._started:
            raise RuntimeError("Grouped camera was already prepared")
        self.backend.settings.update(
            channel=self.spec.sweep.channel, view=self.spec.sweep.view.view_id
        )
        self._prepared = True

    @property
    def camera_done(self) -> bool:
        return (
            self.leader.daq_done or self._camera_stopped
        ) and self._pending_exposures == 0

    def position_at(self, time_ns: int) -> float:
        return self.leader.position_at(time_ns)

    def is_ready(self) -> bool:
        self._call("is_ready")
        return (
            self._prepared
            and self._camera_armed
            and self._receiver_armed
            and not self._started
            and not self._inhibited
        )


class SyntheticMultiViewBackend(SyntheticSweepBackend):
    """Synthetic singleton, simultaneous and interleaved camera groups.

    Parameters
    ----------
    config : SyntheticSweepConfig, optional
        Common stage/DAQ settings and default camera timing/faults.
    view_configs : mapping, optional
        Per-view camera timing and camera fault overrides. Shared motion/DAQ
        settings must remain identical to ``config``. A follower cannot inject
        a shared lifecycle failure through its camera-only configuration.
    clock : VirtualClock, optional
        One event queue and monotonic clock for all cameras and groups.
    retain_stage_position : bool, optional
        Keep confirmed terminal positions between groups so only the leader
        performs the next dark approach and stationary-axis moves.
    retain_diagnostics : bool, optional
        Keep simulated camera traces, row histories and rings for inspection.
    """

    def __init__(
        self,
        config: SyntheticSweepConfig | None = None,
        *,
        view_configs: Mapping[str, SyntheticSweepConfig] | None = None,
        clock: VirtualClock | None = None,
        retain_stage_position: bool = False,
        retain_diagnostics: bool = True,
    ) -> None:
        super().__init__(
            config,
            clock=clock,
            retain_stage_position=retain_stage_position,
            retain_diagnostics=retain_diagnostics,
        )
        if view_configs is not None and not isinstance(view_configs, Mapping):
            raise TypeError("View configurations must be a mapping")
        self.view_configs = MappingProxyType(dict(view_configs or {}))
        if any(
            not isinstance(key, str)
            or not key.strip()
            or not isinstance(value, SyntheticSweepConfig)
            for key, value in self.view_configs.items()
        ):
            raise ValueError(
                "View configuration requires named synthetic camera settings"
            )
        for value in self.view_configs.values():
            if any(
                getattr(value, key) != getattr(self.config, key)
                for key in _SHARED_CONFIG
            ):
                raise ValueError(
                    "Per-view configuration cannot change shared motion or DAQ settings"
                )
            if any(name not in _CAMERA_METHODS for name in value.fail_methods):
                raise ValueError(
                    "Per-view failures must belong to camera lifecycle methods"
                )
        self.group_sessions: list[SyntheticMultiViewSession] = []

    def configuration_for(self, view_id: str) -> SyntheticSweepConfig:
        """Return the exact camera timing configuration for recorded provenance."""
        return self.view_configs.get(view_id, self.config)

    def _adapter(self, view_id: str, *, shared: bool) -> SyntheticSweepBackend:
        config = self.configuration_for(view_id)
        if shared:
            # Camera overrides replace default camera faults, but cannot erase
            # the sole stage/DAQ owner's requested failures. Preparation also
            # belongs to that shared owner, even though followers prepare only
            # their camera configuration through the same method name.
            shared_failures = tuple(
                name
                for name in self.config.fail_methods
                if name not in _CAMERA_METHODS or name == "prepare"
            )
            config = replace(
                config,
                fail_methods=tuple(
                    dict.fromkeys((*shared_failures, *config.fail_methods))
                ),
            )
        backend = SyntheticSweepBackend(
            config,
            clock=self.clock,
            retain_stage_position=self.retain_stage_position,
            retain_diagnostics=self.retain_diagnostics,
        )
        backend.trace = self.trace
        if shared:
            backend.settings = self.settings
            backend._stage_motion_state = self._stage_motion_state
        return backend

    def describe(self, sweep: SweepPlan) -> SweepCapabilities:
        """Bind the stream to the selected camera, including singleton runs."""
        return self._adapter(sweep.view.view_id, shared=False).describe(sweep)

    def preflight(self, plan: SlabPlan) -> None:
        """Check every camera against the common frame rate before any allocation."""
        if not isinstance(plan, SlabPlan) or not plan.sweeps:
            raise ValueError("A nonempty slab plan is required")
        timings = dict(plan.view_timings)
        for sweep in plan.sweeps:
            if self.configuration_for(sweep.view.view_id).timing != timings.get(
                sweep.view.view_id
            ):
                raise ValueError("Synthetic camera timing disagrees with the slab plan")
            self._adapter(sweep.view.view_id, shared=False)._validate_sweep(
                sweep,
                round(1_000_000_000 / plan.sampling.frame_rate_hz),
                plan.request.timing_mode,
            )
        # This validates grouped common geometry without configuring any camera.
        for indices in plan_sweep_groups(plan):
            if len(indices) < 2:
                continue
            views = [plan.sweeps[index].view.view_id for index in indices]
            identities = {
                self.configuration_for(view).camera_id or view for view in views
            }
            if len(identities) != len(views):
                raise ValueError("Grouped synthetic camera identities must be unique")
            for view in views[1:]:
                config = self.configuration_for(view)
                if view in self.view_configs and any(
                    name not in _CAMERA_METHODS for name in config.fail_methods
                ):
                    raise ValueError("A follower cannot own shared resource failures")

    def create_session(
        self, spec: SweepSpec, ring_capacity: int
    ) -> SyntheticSweepSession:
        """Run ungrouped views using the same ordinary single-sweep lifecycle."""
        if any(not session.restored for session in self.sessions):
            raise RuntimeError("Restore all previous cameras before another sweep")
        backend = self._adapter(spec.sweep.view.view_id, shared=True)
        session = backend.create_session(spec, ring_capacity)
        self.sessions.append(session)
        return session

    def create_group_session(
        self, specs: tuple[SweepSpec, ...], ring_capacity: int
    ) -> SyntheticMultiViewSession:
        """Create inert camera rings sharing exactly one stage/DAQ owner."""
        if type(ring_capacity) is not int or ring_capacity < 1:
            raise ValueError("Ring capacity must be a positive integer")
        if any(not session.restored for session in self.sessions):
            raise RuntimeError("Restore all previous cameras before another group")
        caps = tuple(self.describe(spec.sweep) for spec in specs)
        # Actual aggregate allocation is bounded by the coordinator. This check
        # independently enforces group compatibility before constructing members.
        validate_group(specs, caps, CoordinatorOptions(max_buffer_bytes=2**63 - 1))
        for spec in specs:
            backend = self._adapter(spec.sweep.view.view_id, shared=False)
            backend._validate_sweep(spec.sweep, spec.period_ns, spec.timing_mode)
            if (
                ring_capacity
                * int(np.prod(spec.sweep.view.shape))
                * spec.sweep.view.bytes_per_pixel
                > backend.config.max_ring_bytes
            ):
                raise ValueError(
                    "Synthetic camera ring exceeds its configured byte bound"
                )
        leader = _SharedTriggerSession(
            self._adapter(specs[0].sweep.view.view_id, shared=True),
            specs[0],
            ring_capacity,
        )
        followers = tuple(
            _CameraOnlySession(
                self._adapter(spec.sweep.view.view_id, shared=False),
                spec,
                ring_capacity,
                leader,
            )
            for spec in specs[1:]
        )
        leader.followers = followers
        session = SyntheticMultiViewSession(leader, followers)
        self.sessions.extend((leader, *followers))
        self.group_sessions.append(session)
        return session


class SyntheticMultiViewSession:
    """One group whose independent camera members share a real virtual timeline."""

    def __init__(
        self, leader: _SharedTriggerSession, followers: tuple[_CameraOnlySession, ...]
    ) -> None:
        self.leader, self.followers = leader, followers
        self.members: tuple[SyntheticSweepSession, ...] = (leader, *followers)
        self._by_stream = {member.spec.stream: member for member in self.members}

    @property
    def clock(self) -> VirtualClock:
        """Return the group's single event queue clock."""
        return self.leader.clock

    @property
    def trigger_offsets_ns(self) -> tuple[int, ...]:
        """Return ordered encoder-to-trigger offsets for the group metadata."""
        return tuple(member.config.trigger_delay_ns for member in self.members)

    @property
    def restored(self) -> bool:
        """All camera and shared-resource cleanup must have completed."""
        return all(member.restored for member in self.members)

    def _member(self, stream: FrameStream) -> SyntheticSweepSession:
        try:
            return self._by_stream[stream]
        except KeyError as exc:
            raise ValueError("Camera stream does not belong to this group") from exc

    def prepare(self) -> None:
        """Move once, then prepare camera-only followers without extra motion."""
        self.leader.prepare()
        for member in self.followers:
            member.prepare()

    def arm_camera(self, stream: FrameStream) -> None:
        """Arm one independent camera epoch."""
        self._member(stream).arm_camera()

    def arm_daq(self) -> None:
        """Preload and arm the common DAQ once."""
        self.leader.arm_daq()

    def arm_receiver(self, stream: FrameStream) -> None:
        """Ready one independent receipt delivery path."""
        self._member(stream).arm_receiver()

    def is_ready(self) -> bool:
        """Confirm every camera, receiver and the common output path."""
        return all(member.is_ready() for member in self.members)

    def start_scan(self) -> None:
        """Schedule one trajectory after every member is armed."""
        if self.is_ready() is not True:
            raise RuntimeError("Every camera must be ready before shared motion")
        self.leader.start_scan()
        for member in self.followers:
            member._started = True

    def collect_status(self, stream: FrameStream, max_frames: int) -> SweepObservation:
        """Share encoder and motion state, keeping each pulse counter separate."""
        observed = self._member(stream).collect_status(max_frames)
        return replace(
            observed,
            position_events=self.leader.position_events,
            motion_done=self.leader.motion_done,
            daq_done=self.leader.daq_done,
        )

    def copy_frame(self, receipt: FrameReceipt, target: npt.NDArray[Any]) -> None:
        """Dispatch exact stream/generation copies to the camera that owns them."""
        self._member(receipt.stream).copy_frame(receipt, target)

    def inhibit_outputs(self) -> None:
        """Inhibit the common launcher before stopping motion."""
        self.leader.inhibit_outputs()

    def stop_stage(self) -> None:
        """Stop the sole stage owner without cancelling camera readouts."""
        self.leader.stop_stage()

    def stop_camera(self, stream: FrameStream) -> None:
        """Stop one camera; other camera draining remains independent."""
        self._member(stream).stop_camera()

    def restore_camera(self, stream: FrameStream) -> None:
        """Restore one camera's settings, including partial preparation."""
        self._member(stream).restore_camera()

    def _restore_shared(self, name: str, part: str) -> None:
        getattr(self.leader, name)()
        for member in self.followers:
            member._restored_parts.add(part)
        if part == "stage":
            for member in self.followers:
                member.backend.settings.update(
                    view=member._saved["view"], channel=member._saved["channel"]
                )

    def restore_daq(self) -> None:
        """Restore shared outputs once and release every camera's borrowed owner."""
        self._restore_shared("restore_daq", "daq")

    def restore_stage(self) -> None:
        """Restore the sole stage owner and its borrowed references."""
        self._restore_shared("restore_stage", "stage")

    def restore_polling(self) -> None:
        """Restore the shared idle polling state once."""
        self._restore_shared("restore_polling", "polling")
