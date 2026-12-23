# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Deterministic, opt-in whole-sweep simulation with no hardware or wall clock.

The stage uses a continuous constant-velocity trajectory between the planned
approach and departure, with instantaneous velocity changes at its endpoints.
Encoder crossings include both planned endpoint planes. These are simulation
contracts, not claims about ASI pulse phases, camera timing, or physical motion.
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil, isclose, isfinite
from numbers import Integral, Real
from typing import Any, Callable

import numpy as np
import numpy.typing as npt

from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameIssue,
    FrameReceipt,
    FrameTimestamp,
)
from navigate.model.sweep_contract import SweepCapabilities, SweepObservation, SweepSpec
from navigate.tools.slab_geometry import SlabPlan, SweepPlan
from navigate.tools.slab_reconstruction import SweepTiming


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


class VirtualClock:
    """Advance integer nanoseconds through stable, bounded event ordering.

    Events at equal time run by increasing priority, then insertion order.
    Callbacks may schedule further events, but cannot move the clock recursively.
    """

    def __init__(
        self, now_ns: int = 0, *, max_events_per_advance: int = 1_000_000
    ) -> None:
        self._now_ns = _integer(now_ns, "Clock time")
        self.max_events_per_advance = _integer(
            max_events_per_advance, "Event budget", 1
        )
        self._queue: list[tuple[int, int, int, Callable[[], None]]] = []
        self._cancelled: set[int] = set()
        self._next_token = 0
        self._advancing = False

    @property
    def now_ns(self) -> int:
        """Return virtual time without changing it."""
        return self._now_ns

    def schedule_at(
        self, time_ns: int, callback: Callable[[], None], *, priority: int = 0
    ) -> int:
        """Schedule a callback at or after the current time."""
        time_ns = _integer(time_ns, "Event time")
        if time_ns < self.now_ns:
            raise ValueError("Cannot schedule an event in the past")
        if not callable(callback):
            raise TypeError("Event callback must be callable")
        priority = _integer(priority, "Event priority")
        token = self._next_token
        self._next_token += 1
        heapq.heappush(self._queue, (time_ns, priority, token, callback))
        return token

    def cancel(self, token: int) -> None:
        """Cancel a pending token; repeated cancellation is harmless."""
        token = _integer(token, "Event token")
        if any(event[2] == token for event in self._queue):
            self._cancelled.add(token)

    def _discard_cancelled(self) -> None:
        while self._queue and self._queue[0][2] in self._cancelled:
            self._cancelled.remove(heapq.heappop(self._queue)[2])

    @property
    def next_event_ns(self) -> int | None:
        """Return the next uncancelled event time, when one exists."""
        self._discard_cancelled()
        return self._queue[0][0] if self._queue else None

    def advance_to(self, target_ns: int) -> None:
        """Execute events through the requested time without sleeping."""
        target_ns = _integer(target_ns, "Target time")
        if target_ns < self.now_ns or self._advancing:
            raise ValueError("Clock advancement must be forward and nonrecursive")
        self._advancing = True
        try:
            count = 0
            while self.next_event_ns is not None and self.next_event_ns <= target_ns:
                if count >= self.max_events_per_advance:
                    raise RuntimeError("Virtual event budget exceeded")
                event_ns, _, _, callback = heapq.heappop(self._queue)
                self._now_ns = event_ns
                callback()
                count += 1
            self._now_ns = target_ns
        finally:
            self._advancing = False

    def run_next(self) -> bool:
        """Execute all events at the next instant, returning whether any existed."""
        next_ns = self.next_event_ns
        if next_ns is None:
            return False
        self.advance_to(next_ns)
        return True


@dataclass(frozen=True)
class SyntheticSweepConfig:
    """Simulated timing and explicit fault injection, never hardware settings.

    Exposure completion is last-row exposure end plus readout_ns. A separately
    supplied camera_busy_ns permits modeled pipelining. Normally insufficient
    camera/DAQ timing rejects preflight; allow_busy_rejection enables deliberate
    runtime rejection tests. Fault attempt IDs scope injected faults, not normal
    configured exposure/readout durations.

    An explicit ``timing`` models a camera trigger delayed from each encoder
    pulse, then camera latency and native row integrations. These runs sample
    a common virtual specimen and count exposure starts independently from
    trigger pulses and received frames. Untimed runs retain the index pattern.
    """

    exposure_ns: int = 1_000_000
    readout_ns: int = 0
    row_interval_ns: int = 0
    camera_busy_ns: int | None = None
    waveform_ns: int = 1_000
    rearm_ns: int = 0
    allow_busy_rejection: bool = False
    drop_launches: tuple[int, ...] = ()
    duplicate_sequences: tuple[int, ...] = ()
    missing_start: bool = False
    hang_motion: bool = False
    fail_methods: tuple[str, ...] = ()
    fault_attempt_ids: tuple[int, ...] | None = None
    speed_scale: float = 1.0
    max_ring_bytes: int = 256 * 1024 * 1024
    timing: SweepTiming | None = None
    camera_id: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "exposure_ns",
            "readout_ns",
            "row_interval_ns",
            "waveform_ns",
            "rearm_ns",
            "max_ring_bytes",
        ):
            value = _integer(
                getattr(self, name),
                name,
                1 if name in ("exposure_ns", "waveform_ns", "max_ring_bytes") else 0,
            )
            object.__setattr__(self, name, value)
        if self.camera_id is not None and (
            not isinstance(self.camera_id, str) or not self.camera_id.strip()
        ):
            raise ValueError("Synthetic camera identity must be nonempty")
        if self.timing is not None:
            if not isinstance(self.timing, SweepTiming):
                raise TypeError("Synthetic camera timing must be a SweepTiming")
            if self.timing.row_model == "linearized_grouped":
                raise ValueError("Simulation requires native sensor row timing")
            if (
                self.exposure_ns != self.timing.exposure_ns
                or self.row_interval_ns not in (0, self.timing.row_interval_ns)
            ):
                raise ValueError(
                    "Synthetic exposure or row interval disagrees with timing"
                )
            object.__setattr__(self, "row_interval_ns", self.timing.row_interval_ns)
        if self.camera_busy_ns is not None:
            object.__setattr__(
                self,
                "camera_busy_ns",
                _integer(self.camera_busy_ns, "camera_busy_ns", 1),
            )
        for name in ("allow_busy_rejection", "missing_start", "hang_motion"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be boolean")
        for name in ("drop_launches", "duplicate_sequences", "fault_attempt_ids"):
            values = getattr(self, name)
            if values is None and name == "fault_attempt_ids":
                continue
            if values is None:
                raise ValueError(f"{name} must be a sequence of indices")
            values = tuple(_integer(value, name) for value in values)
            if len(set(values)) != len(values):
                raise ValueError(f"{name} must contain unique indices")
            object.__setattr__(self, name, values)
        names = tuple(self.fail_methods)
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError("Failure methods must be nonempty names")
        object.__setattr__(self, "fail_methods", names)
        if (
            isinstance(self.speed_scale, bool)
            or not isinstance(self.speed_scale, Real)
            or not isfinite(self.speed_scale)
            or self.speed_scale <= 0
        ):
            raise ValueError("speed_scale must be finite and positive")

    @property
    def trigger_delay_ns(self) -> int:
        """Return the delay from an encoder edge to this camera's trigger."""
        return self.timing.trigger_delay_ns if self.timing is not None else 0


@dataclass(frozen=True)
class SyntheticExposure:
    """Simulated exposure/readout telemetry in the virtual clock domain."""

    launch_index: int
    trigger_ns: int
    completion_ns: int
    row_start_ns: tuple[int, ...]
    row_positions_um: tuple[float, ...]


class SyntheticSweepBackend:
    """Create deterministic sessions without touching legacy synthetic devices.

    ``retain_stage_position`` models consecutive passes without an implicit stage
    return during cleanup. Inter-pass moves are instantaneous in virtual time;
    aggregate distances describe simulated travel, not measured throughput.
    Set ``retain_diagnostics=False`` for disk runs to discard diagnostic traces
    and per-row exposure histories, and release the pixel ring after each pass.
    """

    def __init__(
        self,
        config: SyntheticSweepConfig | None = None,
        *,
        clock: VirtualClock | None = None,
        retain_stage_position: bool = False,
        retain_diagnostics: bool = True,
    ) -> None:
        if config is None:
            config = SyntheticSweepConfig()
        if not isinstance(config, SyntheticSweepConfig):
            raise TypeError("Expected SyntheticSweepConfig")
        if not isinstance(retain_stage_position, bool):
            raise TypeError("retain_stage_position must be boolean")
        if not isinstance(retain_diagnostics, bool):
            raise TypeError("retain_diagnostics must be boolean")
        self.retain_diagnostics = retain_diagnostics
        self.config = config
        self.retain_stage_position = retain_stage_position
        self.clock = clock if clock is not None else VirtualClock()
        self.sessions: list[SyntheticSweepSession] = []
        self.trace: list[tuple[int, str, int]] = []
        self.settings: dict[str, Any] = {
            "height_um": 0.0,
            "slow_um": 0.0,
            "focus_um": None,
            "fast_um": 0.0,
            "channel": None,
            "view": None,
            "camera_armed": False,
            "daq_armed": False,
            "polling": True,
        }
        # A fixed-size accumulator can be shared by a multiview leader adapter.
        # No extra per-frame or per-pass history is retained here.
        self._stage_motion_state: dict[str, Any] = {
            "position_confirmed": True,
            "prepared_passes": 0,
            "distance_um": dict.fromkeys(("fast", "slow", "height", "focus"), 0.0),
            "axis_moves": dict.fromkeys(("fast", "slow", "height", "focus"), 0),
            "unknown_focus_moves": 0,
        }

    def stage_transition_summary(self) -> dict[str, Any]:
        """Return detached, bounded simulated travel totals for offline provenance.

        Fast-axis distance counts only dark travel to the next approach position,
        excluding scan motion. Other axes count preparation moves independently.
        An initially unknown focus position contributes an unknown move count,
        never an invented distance from zero. Move duration is not modeled.
        """
        return {
            "model": "synthetic_instantaneous_position_moves",
            "retain_stage_position": self.retain_stage_position,
            "position_confirmed": self._stage_motion_state["position_confirmed"],
            "prepared_passes": self._stage_motion_state["prepared_passes"],
            "distance_um": dict(self._stage_motion_state["distance_um"]),
            "axis_moves": dict(self._stage_motion_state["axis_moves"]),
            "unknown_focus_moves": self._stage_motion_state["unknown_focus_moves"],
        }

    def describe(self, sweep: SweepPlan) -> SweepCapabilities:
        """Describe simulated format and copying without changing any state."""
        if sweep.view.bytes_per_pixel not in (1, 2, 4, 8):
            raise ValueError(
                "Synthetic sweep requires an unsigned 8/16/32/64-bit format"
            )
        return SweepCapabilities(
            self.config.camera_id or sweep.view.view_id,
            np.dtype(f"u{sweep.view.bytes_per_pixel}").name,
            exposure_feedback_required=self.config.timing is not None,
        )

    def _validate_sweep(
        self, sweep: SweepPlan, period_ns: int, timing_mode: str
    ) -> None:
        _integer(sweep.frame_count, "Frame count", 1)
        _integer(period_ns, "Frame period", 1)
        values = (
            sweep.fast_start_um,
            sweep.fast_end_um,
            sweep.signed_step_um,
            sweep.speed_um_s,
            sweep.approach_um,
            sweep.departure_um,
            sweep.slow_um,
            sweep.height_um,
        )
        if (
            not all(isfinite(value) for value in values)
            or sweep.signed_step_um == 0
            or sweep.speed_um_s <= 0
        ):
            raise ValueError(
                "Sweep motion must be finite with positive speed and nonzero spacing"
            )
        direction = 1 if sweep.signed_step_um > 0 else -1
        if not isclose(
            sweep.fast_end_um,
            sweep.frame_position(sweep.frame_count - 1),
            rel_tol=1e-10,
            abs_tol=1e-9,
        ):
            raise ValueError("Sweep endpoints disagree with inclusive frame positions")
        if (
            direction * (sweep.fast_start_um - sweep.approach_um) < 0
            or direction * (sweep.departure_um - sweep.fast_end_um) < 0
        ):
            raise ValueError("Sweep approach and departure do not bracket imaging")
        self.describe(sweep)
        for dimension in sweep.view.shape:
            _integer(dimension, "Image dimension", 1)
        timing = self.config.timing
        if timing is None:
            latency = (
                self.config.exposure_ns
                + (sweep.view.shape[0] - 1) * self.config.row_interval_ns
                + self.config.readout_ns
            )
        else:
            if timing_mode != "encoder":
                raise ValueError("Phased synthetic acquisition requires encoder timing")
            end_ns = timing.exposure_end_ns(sweep.view.shape[0])
            remaining_um = direction * (sweep.departure_um - sweep.fast_end_um)
            if remaining_um + 1e-9 < end_ns * sweep.speed_um_s / 1e9:
                raise ValueError("Motion would end before the last sensor integration")
            latency = end_ns - timing.trigger_delay_ns + self.config.readout_ns
        busy = (
            self.config.camera_busy_ns
            if self.config.camera_busy_ns is not None
            else latency
        )
        if not self.config.allow_busy_rejection:
            if busy > period_ns:
                raise ValueError(
                    "Camera busy interval exceeds the planned frame period"
                )
            rearm = self.config.rearm_ns if timing_mode == "encoder" else 0
            if (
                self.config.trigger_delay_ns + self.config.waveform_ns + rearm
                > period_ns
            ):
                raise ValueError(
                    "DAQ waveform and rearm interval exceed the planned frame period"
                )

    def preflight(self, plan: SlabPlan) -> None:
        """Validate the whole plan without movement, allocation, or trace entries."""
        if not isinstance(plan, SlabPlan) or not plan.sweeps:
            raise ValueError("Expected a nonempty SlabPlan")
        if plan.request.timing_mode not in ("encoder", "cyclic"):
            raise ValueError("Unsupported synthetic timing mode")
        timings = dict(plan.view_timings)
        for sweep in plan.sweeps:
            if timings.get(sweep.view.view_id) != self.config.timing:
                raise ValueError("Synthetic camera timing disagrees with the slab plan")
            period_ns = round(
                abs(sweep.signed_step_um) / sweep.speed_um_s * 1_000_000_000
            )
            self._validate_sweep(sweep, period_ns, plan.request.timing_mode)

    def create_session(
        self, spec: SweepSpec, ring_capacity: int
    ) -> SyntheticSweepSession:
        """Create one inert attempt with a bounded camera ring."""
        if not isinstance(spec, SweepSpec):
            raise TypeError("Expected SweepSpec")
        capacity = _integer(ring_capacity, "Ring capacity", 1)
        self._validate_sweep(spec.sweep, spec.period_ns, spec.timing_mode)
        caps = self.describe(spec.sweep)
        if (
            spec.stream.camera_id != caps.camera_id
            or spec.timing_mode not in caps.timing_modes
        ):
            raise ValueError(
                "Stream identity or timing mode disagrees with this camera"
            )
        pixels = spec.sweep.view.shape[0] * spec.sweep.view.shape[1]
        if (
            capacity * pixels * np.dtype(caps.dtype).itemsize
            > self.config.max_ring_bytes
        ):
            raise ValueError("Synthetic camera ring exceeds the configured byte bound")
        if any(not session.restored for session in self.sessions):
            raise RuntimeError(
                "Restore the previous synthetic session before creating another"
            )
        session = SyntheticSweepSession(self, spec, capacity)
        self.sessions.append(session)
        return session


class SyntheticSweepSession:
    """One stage, preloaded DAQ, and camera driven by a shared virtual clock."""

    def __init__(
        self, backend: SyntheticSweepBackend, spec: SweepSpec, ring_capacity: int
    ) -> None:
        self.backend, self.spec, self.clock = backend, spec, backend.clock
        self.config = backend.config
        self.ring_capacity = ring_capacity
        self.dtype = np.dtype(backend.describe(spec.sweep).dtype)
        self.shape = spec.sweep.view.shape
        self.trace: list[tuple[int, str, int]] = []
        self.exposures: list[SyntheticExposure] = []
        self.position_events = self.frame_launches = self.camera_frames = 0
        self._waveform_count = 0
        self.accepted_exposures = self.rejected_exposures = self.rejected_launches = 0
        self.motion_done = self.daq_done = False
        self._prepared = self._camera_armed = self._daq_armed = self._receiver_armed = (
            False
        )
        self._started = self._inhibited = self._stage_stopped = self._camera_stopped = (
            False
        )
        self._input_closed = False
        self._pending_exposures = 0
        self._camera_busy_until = self._daq_busy_until = self._waveform_until = 0
        self._cursor = 0
        self._ring: dict[int, tuple[FrameReceipt, npt.NDArray[Any]]] = {}
        self._duplicates: deque[FrameReceipt] = deque()
        self._issues: list[FrameIssue] = []
        self._saved = dict(backend.settings)
        self._restored_parts: set[str] = set()
        self._start_ns: int | None = None
        self._first_ns = self._motion_end_ns = 0
        self._stopped_position: float | None = None
        self._stop_ns: int | None = None
        self._faults = (
            self.config.fault_attempt_ids is None
            or spec.stream.attempt_id in self.config.fault_attempt_ids
        )
        self._speed = spec.sweep.speed_um_s * (
            self.config.speed_scale if self._faults else 1.0
        )

    @property
    def restored(self) -> bool:
        """Return whether every component restoration completed."""
        return self._restored_parts == {"camera", "daq", "stage", "polling"}

    @property
    def camera_done(self) -> bool:
        """Readout may outlast both motion and the final DAQ waveform."""
        return (self.daq_done or self._camera_stopped) and self._pending_exposures == 0

    def _trace(self, event: str) -> None:
        if not self.backend.retain_diagnostics:
            return
        record = (self.clock.now_ns, event, self.spec.sweep.sweep_id)
        self.trace.append(record)
        self.backend.trace.append(record)

    def _call(self, method: str) -> None:
        self._trace(method)
        if self._faults and method in self.config.fail_methods:
            raise RuntimeError(f"Injected synthetic failure: {method}")

    def _issue(self, code: str, detail: str) -> None:
        issue = FrameIssue(code, detail)
        if issue not in self._issues and len(self._issues) < 64:
            self._issues.append(issue)

    def _move_stage(self, axis: str, target: float | None) -> None:
        """Confirm one modeled preparation move before changing its position."""
        if target is None:
            return
        previous = self.backend.settings[f"{axis}_um"]
        if previous == target:
            return
        self._call(f"move_{axis}")
        state = self.backend._stage_motion_state
        if previous is None:
            if axis != "focus":
                raise RuntimeError(
                    "Cannot move from an unknown synthetic stage position"
                )
            state["unknown_focus_moves"] += 1
        else:
            state["distance_um"][axis] += abs(target - previous)
        state["axis_moves"][axis] += 1
        self.backend.settings[f"{axis}_um"] = target

    def prepare(self) -> None:
        """Move between sweeps and snapshot simulated shared-device settings."""
        self._call("prepare")
        if self._prepared or self._started:
            raise RuntimeError("Sweep was already prepared")
        sweep = self.spec.sweep
        if self.backend.retain_stage_position:
            if not self.backend._stage_motion_state["position_confirmed"]:
                raise RuntimeError("Synthetic stage position is not confirmed")
            self.backend.settings["polling"] = False
            for axis, target in (
                ("height", sweep.height_um),
                ("slow", sweep.slow_um),
                ("focus", sweep.focus_um),
                ("fast", sweep.approach_um),
            ):
                self._move_stage(axis, target)
            self.backend.settings.update(channel=sweep.channel, view=sweep.view.view_id)
            self.backend._stage_motion_state["prepared_passes"] += 1
        else:
            self.backend.settings.update(
                height_um=sweep.height_um,
                slow_um=sweep.slow_um,
                focus_um=sweep.focus_um,
                fast_um=sweep.approach_um,
                channel=sweep.channel,
                view=sweep.view.view_id,
                polling=False,
            )
        self._prepared = True

    def arm_camera(self) -> None:
        """Arm one camera before accepting any simulated frame launches."""
        self._call("arm_camera")
        if not self._prepared or self._started:
            raise RuntimeError("Prepare before arming the camera")
        self._camera_armed = True
        self.backend.settings["camera_armed"] = True

    def arm_daq(self) -> None:
        """Load/arm one finite sweep; no per-frame host task restart occurs."""
        self._call("arm_daq")
        if not self._prepared or self._started:
            raise RuntimeError("Prepare before arming the DAQ")
        self._daq_armed = True
        self.backend.settings["daq_armed"] = True

    def arm_receiver(self) -> None:
        """Declare the bounded receipt receiver ready before motion."""
        self._call("arm_receiver")
        if not self._prepared or self._started:
            raise RuntimeError("Prepare before arming the receiver")
        self._receiver_armed = True

    def is_ready(self) -> bool:
        """Require every receiver/output component and a not-yet-started stage."""
        self._call("is_ready")
        return (
            self._prepared
            and self._camera_armed
            and self._daq_armed
            and self._receiver_armed
            and not self._started
            and not self._inhibited
        )

    def _travel_ns(self, distance_um: float) -> int:
        return ceil(
            Fraction(str(abs(distance_um))) * 1_000_000_000 / Fraction(str(self._speed))
        )

    def position_at(self, time_ns: int) -> float:
        """Return ground-truth simulated fast-axis position at a virtual instant."""
        time_ns = _integer(time_ns, "Position time")
        sweep = self.spec.sweep
        if self._stop_ns is not None and time_ns >= self._stop_ns:
            assert self._stopped_position is not None
            return self._stopped_position
        if self._start_ns is None or time_ns <= self._start_ns:
            return sweep.approach_um
        if time_ns >= self._motion_end_ns:
            return sweep.departure_um
        direction = 1 if sweep.signed_step_um > 0 else -1
        return (
            sweep.approach_um
            + direction * self._speed * (time_ns - self._start_ns) / 1_000_000_000
        )

    def start_scan(self) -> None:
        """Start motion only once and only after every component is armed."""
        self._call("start_scan")
        if (
            not (
                self._prepared
                and self._camera_armed
                and self._daq_armed
                and self._receiver_armed
            )
            or self._started
            or self._inhibited
        ):
            raise RuntimeError("All receivers must be ready before starting a sweep")
        self._started = True
        if self.backend.retain_stage_position:
            self.backend._stage_motion_state["position_confirmed"] = False
        self._start_ns = self.clock.now_ns
        sweep = self.spec.sweep
        self._first_ns = self._start_ns + self._travel_ns(
            sweep.fast_start_um - sweep.approach_um
        )
        self._motion_end_ns = self._start_ns + self._travel_ns(
            sweep.departure_um - sweep.approach_um
        )
        if self._faults and self.config.speed_scale != 1:
            self._issue(
                "stage_velocity_mismatch",
                "Simulated actual stage velocity differs from the planned velocity",
            )
        self.clock.schedule_at(self._first_ns, self._scan_start, priority=2)
        self.clock.schedule_at(self._first_ns, lambda: self._encoder(0), priority=2)
        self.clock.schedule_at(self._motion_end_ns, self._motion_finished, priority=3)

    def _scan_start(self) -> None:
        if self._stage_stopped or self._inhibited:
            return
        if self._faults and self.config.missing_start:
            return
        self._trace("scan_start")
        if self.spec.timing_mode == "cyclic":
            self._cyclic_launch(0)

    def _encoder(self, ordinal: int) -> None:
        if self._stage_stopped:
            return
        self.position_events += 1
        self._trace("encoder")
        if self.spec.timing_mode == "encoder" and not (
            self._faults and self.config.missing_start and ordinal == 0
        ):
            self._launch()
        if ordinal + 1 < self.spec.sweep.frame_count:
            assert self._start_ns is not None
            next_ns = self._start_ns + self._travel_ns(
                self.spec.sweep.frame_position(ordinal + 1)
                - self.spec.sweep.approach_um
            )
            self.clock.schedule_at(
                next_ns, lambda: self._encoder(ordinal + 1), priority=2
            )
        elif self.spec.timing_mode == "encoder":
            self._input_closed = True
            self._finish_daq_when_ready()

    def _cyclic_launch(self, ordinal: int) -> None:
        if self._inhibited:
            return
        self._launch()
        if ordinal + 1 < self.spec.sweep.frame_count:
            next_ns = self._first_ns + (ordinal + 1) * self.spec.period_ns
            self.clock.schedule_at(
                next_ns, lambda: self._cyclic_launch(ordinal + 1), priority=2
            )
        else:
            self._input_closed = True
            self._finish_daq_when_ready()

    @property
    def _trigger_receivers(self) -> tuple[SyntheticSweepSession, ...]:
        """Return the independently triggered cameras sharing this waveform."""
        return (self,)

    def _launch(self) -> None:
        if self._inhibited or not self._daq_armed:
            return
        if self.clock.now_ns < self._daq_busy_until:
            self.rejected_launches += 1
            self._issue(
                "daq_busy",
                "DAQ rejected a trigger before waveform completion and rearm",
            )
            return
        launch = self._waveform_count
        self._waveform_count += 1
        receivers = self._trigger_receivers
        last_delay = max(member.config.trigger_delay_ns for member in receivers)
        self._waveform_until = self.clock.now_ns + last_delay + self.config.waveform_ns
        self._daq_busy_until = self._waveform_until + (
            self.config.rearm_ns if self.spec.timing_mode == "encoder" else 0
        )
        for member in receivers:
            delay = member.config.trigger_delay_ns
            if delay:
                self.clock.schedule_at(
                    self.clock.now_ns + delay,
                    lambda member=member: self._deliver_trigger(member, launch),
                    priority=2,
                )
            else:
                self._deliver_trigger(member, launch)

    def _deliver_trigger(self, member: SyntheticSweepSession, launch: int) -> None:
        # Cancellation between A and B suppresses only edges that have not
        # occurred. An already accepted exposure can still complete and drain.
        if self._inhibited or self._stage_stopped:
            return
        member.frame_launches += 1
        member._trace("frame_launch")
        member._camera_trigger(launch)

    def _finish_daq_when_ready(self) -> None:
        if self._input_closed:
            self.clock.schedule_at(
                max(self.clock.now_ns, self._waveform_until),
                self._daq_finished,
                priority=1,
            )

    def _daq_finished(self) -> None:
        if self._input_closed and not self.daq_done:
            self.daq_done = True
            self._trace("daq_done")

    def _motion_finished(self) -> None:
        if self._stage_stopped or (self._faults and self.config.hang_motion):
            return
        self.motion_done = True
        self.backend.settings["fast_um"] = self.spec.sweep.departure_um
        if self.backend.retain_stage_position:
            self.backend._stage_motion_state["position_confirmed"] = True
        self._trace("motion_done")

    def _camera_trigger(self, launch: int) -> None:
        if not self._camera_armed or self._camera_stopped:
            return
        if self.clock.now_ns < self._camera_busy_until:
            self.rejected_exposures += 1
            self._issue("camera_busy", "Camera rejected a launch before becoming ready")
            self._trace("camera_rejected")
            return
        start = self.clock.now_ns
        timing = self.config.timing
        rows = range(self.shape[0])
        if timing is None:
            row_times = tuple(start + row * self.config.row_interval_ns for row in rows)
        else:
            first = start + timing.trigger_latency_ns
            row_times = tuple(
                first + (row // timing.row_group_size) * timing.row_interval_ns
                for row in (rows if timing.row_direction == 1 else reversed(rows))
            )
        finish = max(row_times) + self.config.exposure_ns + self.config.readout_ns
        busy = (
            self.config.camera_busy_ns
            if self.config.camera_busy_ns is not None
            else finish - start
        )
        self._camera_busy_until = start + busy
        if timing is not None and timing.trigger_latency_ns:
            self.clock.schedule_at(
                start + timing.trigger_latency_ns, self._exposure_started, priority=2
            )
        else:
            self._exposure_started()
        self._pending_exposures += 1
        exposure = SyntheticExposure(
            launch,
            start,
            finish,
            row_times,
            self._row_positions(row_times),
        )
        index = len(self.exposures)
        if self.backend.retain_diagnostics:
            self.exposures.append(exposure)
        self.clock.schedule_at(
            finish, lambda: self._frame_completed(exposure, index), priority=0
        )

    def _exposure_started(self) -> None:
        if not self._camera_stopped:
            self.accepted_exposures += 1
            if self.config.timing is not None:
                self._trace("exposure_start")

    def _row_positions(self, starts: tuple[int, ...]) -> tuple[float, ...]:
        """Sample actual stage motion at each row's illumination midpoint."""
        timing = self.config.timing
        if timing is None:
            midpoint = self.config.exposure_ns // 2
        else:
            midpoint = (
                timing.midpoint_ns - timing.trigger_delay_ns - timing.trigger_latency_ns
            )
        offset = int(midpoint)
        if midpoint == offset:
            return tuple(self.position_at(start + offset) for start in starts)
        # An odd integration duration has a half-nanosecond midpoint.
        return tuple(
            (self.position_at(start + offset) + self.position_at(start + offset + 1))
            / 2
            for start in starts
        )

    def _frame_completed(self, exposure: SyntheticExposure, index: int) -> None:
        if self._camera_stopped:
            return
        self._pending_exposures -= 1
        exposure = replace(
            exposure,
            row_positions_um=self._row_positions(exposure.row_start_ns),
        )
        if self.backend.retain_diagnostics:
            self.exposures[index] = exposure
        if self._faults and exposure.launch_index in self.config.drop_launches:
            self._issue(
                "frame_dropped",
                "Injected image-transfer loss after an accepted exposure",
            )
            self._trace("frame_dropped")
            return
        sequence = self.camera_frames
        receipt = FrameReceipt(
            self.spec.stream,
            sequence,
            sequence % self.ring_capacity,
            sequence // self.ring_capacity,
            FrameTimestamp(
                min(exposure.row_start_ns), "synthetic_virtual", "exposure_start"
            ),
            "synthetic_transfer_count",
        )
        if self.config.timing is None:
            rows, columns = np.indices(self.shape, dtype=np.uint64)
            # Integer casting provides modular wrap without a floating conversion.
            pixels = (exposure.launch_index * 17 + rows * 3 + columns).astype(
                self.dtype
            )
        else:
            pixels = self._sample_specimen(exposure)
        pixels.flags.writeable = False
        self._ring[receipt.buffer_slot] = (receipt, pixels)
        self.camera_frames += 1
        self._trace("frame_complete")

    def _sample_specimen(self, exposure: SyntheticExposure) -> npt.NDArray[Any]:
        """Sample one continuous specimen in XYZ, independent of frame order.

        Each row uses the simulated stage position, never a nominal frame
        ordinal or reconstruction affine. Projecting a few oblique sinusoidal
        gratings into the sensor avoids allocating a full frame of XYZ triples.
        """
        sweep = self.spec.sweep
        height, width = self.shape
        displacement = np.asarray(exposure.row_positions_um) - sweep.fast_start_um
        axis = np.sign(sweep.signed_step_um) * np.asarray(sweep.fast_direction)
        rows = np.arange(height) - (height - 1) / 2
        centers = (
            np.asarray(sweep.origin_um)
            + displacement[:, None] * axis
            + rows[:, None] * np.asarray(sweep.view.row_vector_um)
        )
        columns = np.arange(width) - (width - 1) / 2
        frequencies = np.array(
            ((0.81, 0.19, -0.32), (-0.48, 1.08, 0.53), (1.73, -0.67, 1.26))
        )
        row_phase = centers @ frequencies.T
        column_phase = (frequencies @ sweep.view.column_vector_um)[:, None] * columns
        scale = min(65535, np.iinfo(self.dtype).max) / (2 * len(frequencies))
        pixels = np.empty(self.shape, dtype=self.dtype)
        for start in range(0, height, 64):
            block = pixels[start : start + 64]
            signal = np.full(block.shape, len(frequencies), dtype=np.float64)
            for index, phase in enumerate(column_phase):
                signal += np.sin(row_phase[start : start + 64, index, None] + phase)
            block[:] = np.rint(scale * signal)
        return pixels

    def collect_status(self, max_frames: int) -> SweepObservation:
        """Return a bounded batch without advancing time or dropping queued IDs."""
        self._call("collect_status")
        max_frames = _integer(max_frames, "Receipt batch size", 1)
        receipts: list[FrameReceipt] = []
        oldest = max(0, self.camera_frames - self.ring_capacity)
        if self._cursor < oldest:
            if len(self._issues) < 64:
                self._issues.append(
                    FrameIssue(
                        "buffer_overrun",
                        "Unread simulated frames were overwritten",
                        oldest - self._cursor,
                        self._cursor,
                    )
                )
            self._cursor = oldest
        while len(receipts) < max_frames and (
            self._duplicates or self._cursor < self.camera_frames
        ):
            if self._duplicates:
                receipts.append(self._duplicates.popleft())
                continue
            receipt = self._ring[self._cursor % self.ring_capacity][0]
            receipts.append(receipt)
            self._cursor += 1
            if (
                self._faults
                and receipt.camera_sequence in self.config.duplicate_sequences
            ):
                self._duplicates.append(receipt)
        status = "stopped" if self.camera_done else ("ready" if receipts else "timeout")
        batch = FrameBatch(
            tuple(receipts), tuple(self._issues), self.camera_frames, status
        )
        return SweepObservation(
            batch,
            self.position_events,
            self.frame_launches,
            self.camera_frames,
            self.motion_done,
            self.daq_done,
            self.camera_done,
            exposure_events=(
                self.accepted_exposures if self.config.timing is not None else None
            ),
        )

    def copy_frame(self, receipt: FrameReceipt, target: npt.NDArray[Any]) -> None:
        """Copy a current virtual frame; no event can advance during this call."""
        self._call("copy_frame")
        current = self._ring.get(receipt.buffer_slot)
        if (
            receipt.stream != self.spec.stream
            or current is None
            or current[0] != receipt
        ):
            raise RuntimeError(
                "Simulated frame was overwritten or belongs to another capture"
            )
        pixels = current[1]
        if (
            target.shape != self.shape
            or target.dtype != self.dtype
            or not target.flags.writeable
            or not target.flags.c_contiguous
            or np.shares_memory(target, pixels)
        ):
            raise ValueError(
                "Stable copy requires independent matching writable pixels"
            )
        np.copyto(target, pixels, casting="no")

    def inhibit_outputs(self) -> None:
        """Prevent future launches while allowing already accepted readouts to drain."""
        self._call("inhibit_outputs")
        self._inhibited = True
        self._input_closed = True
        # Only the pulse already in progress can still need drain time. A
        # suppressed future edge must not keep the DAQ busy until its phase.
        self._waveform_until = min(
            self._waveform_until, self.clock.now_ns + self.config.waveform_ns
        )
        self._finish_daq_when_ready()

    def stop_stage(self) -> None:
        """Freeze the continuous trajectory and cancel later encoder crossings."""
        self._call("stop_stage")
        self._stopped_position = (
            self.backend.settings["fast_um"]
            if self.backend.retain_stage_position and not self._prepared
            else self.position_at(self.clock.now_ns)
        )
        self._stop_ns = self.clock.now_ns
        self.backend.settings["fast_um"] = self._stopped_position
        self._stage_stopped = True
        self.motion_done = True
        if self.backend.retain_stage_position:
            self.backend._stage_motion_state["position_confirmed"] = True

    def stop_camera(self) -> None:
        """Stop accepting frames and cancel readouts that have not yet completed."""
        self._call("stop_camera")
        if self._pending_exposures:
            self._issue(
                "camera_aborted", "Camera stopped with pending simulated readout"
            )
        self._camera_stopped = True
        self._camera_armed = False
        self._pending_exposures = 0

    def restore_camera(self) -> None:
        """Restore the camera state even after partial preparation."""
        self._call("restore_camera")
        self._camera_stopped = True
        self._camera_armed = False
        self._pending_exposures = 0
        self.backend.settings["camera_armed"] = self._saved["camera_armed"]
        if not self.backend.retain_diagnostics:
            self._ring.clear()
        self._restored_parts.add("camera")

    def restore_daq(self) -> None:
        """Restore DAQ state and prevent pending scheduled callbacks launching."""
        self._call("restore_daq")
        self._inhibited = True
        self._input_closed = True
        self.daq_done = True
        self.backend.settings["daq_armed"] = self._saved["daq_armed"]
        self._restored_parts.add("daq")

    def restore_stage(self) -> None:
        """Restore settings, optionally retaining only confirmed stage positions."""
        self._call("restore_stage")
        if (
            self.backend.retain_stage_position
            and not self.backend._stage_motion_state["position_confirmed"]
        ):
            raise RuntimeError("Cannot restore an unconfirmed moving synthetic stage")
        self._stage_stopped = True
        self.motion_done = True
        names = (
            ("channel", "view")
            if self.backend.retain_stage_position
            else ("height_um", "slow_um", "focus_um", "fast_um", "channel", "view")
        )
        for name in names:
            self.backend.settings[name] = self._saved[name]
        self._restored_parts.add("stage")

    def restore_polling(self) -> None:
        """Restore idle-polling state independently of other cleanup operations."""
        self._call("restore_polling")
        self.backend.settings["polling"] = self._saved["polling"]
        self._restored_parts.add("polling")
