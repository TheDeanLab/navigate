# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Worker-facing contracts for complete, independently recoverable sweeps."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from numbers import Integral, Real
from typing import Any, Protocol

import numpy as np
import numpy.typing as npt

from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameCheckpoint,
    FrameIssue,
    FrameReceipt,
    FrameReconciliation,
    FrameRecord,
    FrameStream,
    OwnedFrame,
)
from navigate.tools.slab_geometry import SlabPlan, SweepPlan


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


@dataclass(frozen=True)
class CoordinatorOptions:
    """Bounded receiver, writer and deadline settings, independent of GUI state.

    Time intervals use integer nanoseconds except the real writer join timeout.
    The writer latency is a simulation parameter, not measured disk performance.
    """

    ring_capacity: int = 8
    pool_capacity: int = 8
    writer_capacity: int = 8
    poll_interval_ns: int = 1_000_000
    sweep_timeout_ns: int = 60_000_000_000
    drain_timeout_ns: int = 1_000_000_000
    writer_latency_ns: int = 0
    max_attempts: int = 1
    writer_close_timeout_s: float = 1.0
    max_batch_frames: int = 64
    max_buffer_bytes: int = 512 * 1024 * 1024
    #: Store one lossless Blosc LZ4 chunk per image with a decoded CRC-32.
    compress_pixels: bool = False

    def __post_init__(self) -> None:
        if type(self.compress_pixels) is not bool:
            raise TypeError("Pixel compression must be boolean")
        for name in (
            "ring_capacity",
            "pool_capacity",
            "writer_capacity",
            "poll_interval_ns",
            "sweep_timeout_ns",
            "drain_timeout_ns",
            "max_attempts",
            "max_batch_frames",
            "max_buffer_bytes",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if (
            isinstance(self.writer_latency_ns, bool)
            or not isinstance(self.writer_latency_ns, int)
            or self.writer_latency_ns < 0
        ):
            raise ValueError("writer_latency_ns must be a nonnegative integer")
        if (
            isinstance(self.writer_close_timeout_s, bool)
            or not isinstance(self.writer_close_timeout_s, Real)
            or not isfinite(self.writer_close_timeout_s)
            or self.writer_close_timeout_s < 0
        ):
            raise ValueError("writer_close_timeout_s must be finite and nonnegative")
        if self.writer_capacity > self.pool_capacity:
            raise ValueError("Writer capacity cannot exceed the owned buffer pool")


@dataclass(frozen=True)
class SweepCapabilities:
    """Adapter capabilities, including independently required exposure feedback."""

    camera_id: str
    dtype: str
    stable_copy: bool = True
    timing_modes: tuple[str, ...] = ("encoder", "cyclic")
    simulation: bool = True
    exposure_feedback_required: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.camera_id, str) or not self.camera_id.strip():
            raise ValueError("camera_id must be nonempty")
        dtype = np.dtype(self.dtype)
        if dtype.kind not in "uif":
            raise ValueError("A numeric camera dtype is required")
        object.__setattr__(self, "dtype", dtype.name)
        modes = tuple(self.timing_modes)
        if not modes or any(mode not in ("encoder", "cyclic") for mode in modes):
            raise ValueError("Unsupported sweep timing mode")
        object.__setattr__(self, "timing_modes", modes)
        if not isinstance(self.exposure_feedback_required, bool):
            raise TypeError("Exposure feedback requirement must be boolean")
        if not isinstance(self.stable_copy, bool) or not isinstance(
            self.simulation, bool
        ):
            raise TypeError("Capability flags must be boolean")


@dataclass(frozen=True)
class SweepSpec:
    """One immutable execution attempt, with explicit raw-array destinations."""

    sweep: SweepPlan
    stream: FrameStream
    timing_mode: str
    period_ns: int
    position_index: int
    channel_index: int
    destination_bounds: tuple[int, int, int, int]

    def __post_init__(self) -> None:
        if not isinstance(self.sweep, SweepPlan) or not isinstance(
            self.stream, FrameStream
        ):
            raise TypeError(
                "A sweep specification requires a SweepPlan and FrameStream"
            )
        if self.timing_mode not in ("encoder", "cyclic"):
            raise ValueError("Unsupported sweep timing mode")
        for name in ("period_ns", "position_index", "channel_index"):
            object.__setattr__(
                self,
                name,
                _integer(getattr(self, name), name, 1 if name == "period_ns" else 0),
            )
        bounds = tuple(
            _integer(value, "destination bound", 1) for value in self.destination_bounds
        )
        if len(bounds) != 4:
            raise ValueError(
                "Destination bounds require position, channel, timepoint, z"
            )
        if (
            self.position_index >= bounds[0]
            or self.channel_index >= bounds[1]
            or self.sweep.frame_count > bounds[3]
        ):
            raise ValueError("Sweep destination exceeds its declared bounds")
        object.__setattr__(self, "destination_bounds", bounds)


@dataclass(frozen=True)
class SweepObservation:
    """Observed event counts and independent end-of-motion/readout flags.

    Counts remain available after stopping/restoring devices. A backend must
    report rejected events as batch issues even when other counts match.
    """

    batch: FrameBatch
    position_events: int | None
    frame_launches: int | None
    camera_frames: int | None
    motion_done: bool
    daq_done: bool
    camera_done: bool
    exposure_events: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.batch, FrameBatch):
            raise TypeError("Sweep observation requires a FrameBatch")
        for name in (
            "position_events",
            "frame_launches",
            "camera_frames",
            "exposure_events",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _integer(value, name))
        for name in ("motion_done", "daq_done", "camera_done"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a confirmed boolean")


@dataclass(frozen=True)
class WriterProgress:
    """Storage acknowledgements and sticky writer faults, collected nonblocking."""

    records: tuple[FrameRecord, ...] = ()
    issues: tuple[FrameIssue, ...] = ()
    #: Cumulative compressed bytes through the last acknowledged frame.
    encoded_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.encoded_bytes is not None:
            _integer(self.encoded_bytes, "encoded_bytes")
        for name, kind in (("records", FrameRecord), ("issues", FrameIssue)):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, kind) for value in values):
                raise TypeError(f"Invalid writer {name}")
            object.__setattr__(self, name, values)


@dataclass(frozen=True)
class SweepAttemptResult:
    """Execution result distinct from the raw writer's data checkpoint."""

    stream: FrameStream
    output_path: str
    status: str
    reconciliation: FrameReconciliation | None
    error: str | None
    cleanup_errors: tuple[str, ...]
    started_ns: int
    finished_ns: int

    def __post_init__(self) -> None:
        if not isinstance(self.stream, FrameStream):
            raise TypeError("Attempt result requires a FrameStream")
        if self.status not in ("complete", "failed", "cancelled"):
            raise ValueError("Invalid attempt status")
        if not isinstance(self.output_path, str):
            raise TypeError("Output path must be text")
        if self.error is not None and not isinstance(self.error, str):
            raise TypeError("Error must be text or None")
        if self.reconciliation is not None and (
            not isinstance(self.reconciliation, FrameReconciliation)
            or self.reconciliation.stream != self.stream
        ):
            raise ValueError("Attempt reconciliation belongs to another stream")
        errors = tuple(self.cleanup_errors)
        if any(not isinstance(error, str) for error in errors):
            raise TypeError("Cleanup errors must contain text")
        object.__setattr__(self, "cleanup_errors", errors)
        for name in ("started_ns", "finished_ns"):
            object.__setattr__(self, name, _integer(getattr(self, name), name))
        if self.finished_ns < self.started_ns:
            raise ValueError("Attempt clock moved backwards")

    @property
    def complete(self) -> bool:
        """Require both validated data and successful execution cleanup."""
        return (
            self.status == "complete"
            and self.error is None
            and not self.cleanup_errors
            and self.reconciliation is not None
            and self.reconciliation.complete
        )


@dataclass(frozen=True)
class SlabRunResult:
    """Ordered attempts, including failed attempts retained before retries."""

    attempts: tuple[SweepAttemptResult, ...]
    expected_sweeps: int
    cancelled: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "expected_sweeps",
            _integer(self.expected_sweeps, "expected_sweeps", 1),
        )
        attempts = tuple(self.attempts)
        if any(not isinstance(attempt, SweepAttemptResult) for attempt in attempts):
            raise TypeError("Expected sweep attempt results")
        if len({attempt.stream for attempt in attempts}) != len(attempts):
            raise ValueError("A capture stream was reused across attempts")
        if not isinstance(self.cancelled, bool):
            raise TypeError("cancelled must be boolean")
        object.__setattr__(self, "attempts", attempts)

    @property
    def complete(self) -> bool:
        """Every planned sweep must have a complete attempt and safe cleanup."""
        return (
            not self.cancelled
            and not any(attempt.cleanup_errors for attempt in self.attempts)
            and len(
                {
                    attempt.stream.sweep_id
                    for attempt in self.attempts
                    if attempt.complete
                }
            )
            == self.expected_sweeps
            and self.expected_sweeps > 0
        )


class SweepClock(Protocol):
    """Clock controlled by the adapter; simulation never sleeps in real time."""

    @property
    def now_ns(self) -> int:
        """Return monotonic integer nanoseconds without advancing the clock."""
        ...

    def advance_to(self, target_ns: int) -> None:
        """Allow events through a bounded poll deadline in this clock domain."""
        ...


class SweepSession(Protocol):
    """One reserved attempt; cleanup methods must tolerate partial preparation."""

    @property
    def clock(self) -> SweepClock:
        """Return the session clock without allowing the coordinator to replace it."""
        ...

    def prepare(self) -> None:
        """Snapshot changed settings and move to the planned height/row/approach."""
        ...

    def arm_camera(self) -> None:
        """Configure and arm this stream with camera sequence baseline zero."""
        ...

    def arm_daq(self) -> None:
        """Preload the complete sweep and arm its outputs and event counters."""
        ...

    def arm_receiver(self) -> None:
        """Ready bounded receipt delivery before any frame launches."""
        ...

    def is_ready(self) -> bool:
        """Confirm all receivers, outputs, and counters are armed."""
        ...

    def start_scan(self) -> None:
        """Start the fast trajectory once, after readiness has been confirmed."""
        ...

    def collect_status(self, max_frames: int) -> SweepObservation:
        """Return at most max_frames receipts and independent observed counts."""
        ...

    def copy_frame(self, receipt: FrameReceipt, target: npt.NDArray[Any]) -> None:
        """Copy a validated source generation while excluding producer overwrite."""
        ...

    def inhibit_outputs(self) -> None:
        """Inhibit new illumination and exposures before stopping motion."""
        ...

    def stop_stage(self) -> None:
        """Stop motion while allowing already accepted camera readouts to drain."""
        ...

    def stop_camera(self) -> None:
        """End capture after bounded draining; retain observed event counts."""
        ...

    def restore_camera(self) -> None:
        """Restore camera settings, including after partial preparation."""
        ...

    def restore_daq(self) -> None:
        """Restore DAQ settings without re-enabling unfinished sweep outputs."""
        ...

    def restore_stage(self) -> None:
        """Restore changed motion settings and release the stage reservation."""
        ...

    def restore_polling(self) -> None:
        """Restore the pre-sweep idle polling state independently."""
        ...


class SweepBackend(Protocol):
    """Read-only whole-plan validation followed by no-I/O session creation."""

    def preflight(self, plan: SlabPlan) -> None:
        """Validate all sweeps without allocation, device mutation, or motion."""
        ...

    def describe(self, sweep: SweepPlan) -> SweepCapabilities:
        """Return confirmed format, ownership, and timing support without I/O."""
        ...

    def create_session(self, spec: SweepSpec, ring_capacity: int) -> SweepSession:
        """Create an inert attempt; failures must not leave changed hardware."""
        ...


class SweepWriter(Protocol):
    """Bounded asynchronous ownership transfer; reject submission without taking it."""

    @property
    def pending(self) -> int:
        """Count every accepted frame whose acknowledgement has not been polled."""
        ...

    def submit(self, frame: OwnedFrame) -> None:
        """Transfer ownership only on success; fail immediately when full."""
        ...

    def poll(self) -> WriterProgress:
        """Collect bounded acknowledgements and sticky storage errors."""
        ...

    def checkpoint(
        self, report: FrameReconciliation, *, outstanding_leases: int
    ) -> FrameCheckpoint:
        """Confirm exact written ordinals after all owned images are released."""
        ...

    def close(self, timeout_s: float) -> bool:
        """Confirm shutdown within the timeout, retaining any active write lease."""
        ...
