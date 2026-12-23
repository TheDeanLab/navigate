# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""One shared trajectory with independent camera identities and writer ownership.

This worker helper deliberately has no slab journal or GUI dependencies. The
caller must persist all pending member attempts atomically before calling it and
seal all returned results atomically afterward. A failed member invalidates the
whole acquisition group; healthy cameras still receive their own bounded drain.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, replace
from numbers import Integral
from pathlib import Path
from typing import Any, Callable, Protocol

import numpy as np
import numpy.typing as npt

from navigate.model.frame_pipeline import (
    FrameDestination,
    FrameIntegrityError,
    FrameIssue,
    FrameLedger,
    FrameReceipt,
    FrameReconciliation,
    FrameStream,
    OwnedFramePool,
)
from navigate.model.slab_preview import SlabPreviewPublisher
from navigate.model.slab_manifest import SlabProgress, _atomic_json
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SweepAttemptResult,
    SweepCapabilities,
    SweepClock,
    SweepObservation,
    SweepSpec,
    SweepWriter,
)

WriterFactory = Callable[
    [Path, SweepSpec, SweepCapabilities, CoordinatorOptions, SweepClock], SweepWriter
]


class MultiViewSession(Protocol):
    """Reserved cameras sharing exactly one stage, DAQ and time domain."""

    @property
    def clock(self) -> SweepClock:
        """Return a shared monotonic clock without advancing it."""
        ...

    def prepare(self) -> None:
        """Reserve shared motion and configure all members without launching."""
        ...

    def arm_camera(self, stream: FrameStream) -> None:
        """Arm one independently identified camera epoch."""
        ...

    def arm_daq(self) -> None:
        """Arm one preloaded waveform and its shared launch/event counters."""
        ...

    def arm_receiver(self, stream: FrameStream) -> None:
        """Ready one bounded receipt path before any shared launch."""
        ...

    def is_ready(self) -> bool:
        """Confirm every participating camera, receiver and shared resource."""
        ...

    def start_scan(self) -> None:
        """Start the common trajectory exactly once."""
        ...

    def collect_status(self, stream: FrameStream, max_frames: int) -> SweepObservation:
        """Read one bounded camera batch and independent shared-motion counters."""
        ...

    def copy_frame(self, receipt: FrameReceipt, target: npt.NDArray[Any]) -> None:
        """Copy this exact member and source generation into caller-owned memory."""
        ...

    def inhibit_outputs(self) -> None:
        """Inhibit all new illumination/exposures without discarding readouts."""
        ...

    def stop_stage(self) -> None:
        """Stop the shared trajectory while accepted camera exposures drain."""
        ...

    def stop_camera(self, stream: FrameStream) -> None:
        """Stop one camera after its bounded drain."""
        ...

    def restore_camera(self, stream: FrameStream) -> None:
        """Restore one camera even after partial preparation."""
        ...

    def restore_daq(self) -> None:
        """Restore the shared output owner without restarting illumination."""
        ...

    def restore_stage(self) -> None:
        """Restore and release the shared motion owner."""
        ...

    def restore_polling(self) -> None:
        """Restore prior idle-polling ownership independently."""
        ...


class MultiViewBackend(Protocol):
    """Inert group session construction, following whole-plan preflight."""

    def create_group_session(
        self, specs: tuple[SweepSpec, ...], ring_capacity: int
    ) -> MultiViewSession:
        """Create a group without device mutation, movement, or frame launch."""
        ...


def validate_group(
    specs: tuple[SweepSpec, ...],
    capabilities: tuple[SweepCapabilities, ...],
    options: CoordinatorOptions,
    *,
    physical_pair: bool = False,
) -> None:
    """Reject incompatible resources, offsets or aggregate image allocations.

    Parameters
    ----------
    specs, capabilities : tuple
        Ordered, one-to-one member specifications and confirmed capabilities.
        Members must describe identical mechanical trajectories and launch
        periods, distinct views/cameras, and the same channel and attempt epoch.
    options : CoordinatorOptions
        The image byte limit applies to the sum of every ring and staging pool.
        Writer queues own those pool allocations and do not add image copies.
    """
    if (
        not isinstance(options, CoordinatorOptions)
        or len(specs) < (1 if physical_pair else 2)
        or len(specs) != len(capabilities)
        or any(not isinstance(item, SweepSpec) for item in specs)
        or any(not isinstance(item, SweepCapabilities) for item in capabilities)
    ):
        raise ValueError("A group requires matching specifications and capabilities")
    first = specs[0]
    fields = (
        "height_index",
        "row_index",
        "height_um",
        "slow_um",
        "focus_um",
        "channel",
        "fast_start_um",
        "fast_end_um",
        "signed_step_um",
        "speed_um_s",
        "approach_um",
        "departure_um",
        "frame_count",
        "valid_frame_start",
        "valid_frame_stop",
        "fast_direction",
    )
    if any(
        item.period_ns != first.period_ns
        or item.timing_mode != first.timing_mode
        or item.position_index != first.position_index
        or item.channel_index != first.channel_index
        or item.destination_bounds != first.destination_bounds
        or item.stream.acquisition_id != first.stream.acquisition_id
        or item.stream.attempt_id != first.stream.attempt_id
        or any(getattr(item.sweep, key) != getattr(first.sweep, key) for key in fields)
        for item in specs[1:]
    ):
        raise ValueError("Grouped cameras require one identical trajectory and epoch")
    for values in (
        [item.stream.camera_id for item in specs],
        [item.stream.sweep_id for item in specs],
        [item.sweep.view.view_id for item in specs],
    ):
        if len(set(values)) != len(values):
            raise ValueError(
                "Grouped cameras, views and sweep identities must be unique"
            )
    total_bytes = 0
    for spec, caps in zip(specs, capabilities):
        dtype = np.dtype(caps.dtype)
        if (
            caps.simulation == physical_pair
            or not caps.stable_copy
            or spec.timing_mode not in caps.timing_modes
            or spec.stream.camera_id != caps.camera_id
            or spec.stream.sweep_id != str(spec.sweep.sweep_id)
            or dtype.itemsize != spec.sweep.view.bytes_per_pixel
        ):
            raise ValueError("Grouped camera capability is unsupported or unqualified")
        total_bytes += (
            spec.sweep.view.shape[0]
            * spec.sweep.view.shape[1]
            * dtype.itemsize
            * (options.ring_capacity + options.pool_capacity)
        )
    if total_bytes > options.max_buffer_bytes:
        raise ValueError("Grouped camera and staging buffers exceed the memory budget")


@dataclass
class _Capture:
    spec: SweepSpec
    caps: SweepCapabilities
    path: Path
    sweep_index: int
    ledger: FrameLedger
    pool: OwnedFramePool
    writer: SweepWriter | None = None
    observation: SweepObservation | None = None
    reconciliation: FrameReconciliation | None = None
    received: int = 0
    saved: int = 0
    encoded_bytes: int | None = None
    drain_failed: bool = False


class _PairProgress:
    """Sample the whole physical batch instead of alternating per-view events."""

    def __init__(self, captures: list[_Capture]) -> None:
        self.captures = captures
        self.pools = {id(c.pool): c.pool for c in captures}
        self.previous: tuple[float, list[int], int, int] | None = None
        self.next_update = 0.0

    def sample(self, session: Any, stamp: float) -> tuple[_Capture, dict[str, Any]]:
        """Report camera delivery, acknowledged image bytes and shared staging."""
        data = session.live_counts()
        frames = data["cameras"]
        n = self.captures[0].spec.sweep.frame_count
        width = len(frames)
        row = min(
            len(self.captures) // width - 1,
            max(0, data["edges"].get("enc", 0) - 1) // n,
        )
        saved = sum(c.saved for c in self.captures)
        size = sum(
            c.saved
            * int(np.prod(c.spec.sweep.view.shape))
            * np.dtype(c.caps.dtype).itemsize
            for c in self.captures
        )
        data.update(
            batch_frames=n * len(self.captures),
            saved=saved,
            backlog=sum(
                c.writer.pending for c in self.captures if c.writer is not None
            ),
            staging=sum(p.outstanding for p in self.pools.values()),
            capacity=sum(p.capacity for p in self.pools.values()),
        )
        encoded = sum(c.encoded_bytes or 0 for c in self.captures)
        if self.previous:
            then, counts, written, last_encoded = self.previous
            dt = stamp - then
            if dt > 0:
                data.update(
                    fps=[(a - b) / dt for a, b in zip(frames, counts)],
                    bytes_per_second=(size - written) / dt,
                )
                if any(c.encoded_bytes is not None for c in self.captures):
                    data["encoded_bytes_per_second"] = (encoded - last_encoded) / dt
        self.previous = (stamp, frames, size, encoded)
        self.next_update = stamp + 0.5
        return self.captures[width * row], data


class _Cancelled(RuntimeError):
    """A user cancellation invalidates the group without triggering a retry."""


def run_group_attempt(
    backend: MultiViewBackend,
    specs: tuple[SweepSpec, ...],
    capabilities: tuple[SweepCapabilities, ...],
    paths: tuple[Path, ...],
    options: CoordinatorOptions,
    writer_factory: WriterFactory,
    *,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[SlabProgress], None] | None = None,
    sweep_indices: tuple[int, ...] | None = None,
    completed_frames: int = 0,
    total_sweeps: int | None = None,
    native_raster: bool = False,
    physical_pair: bool = False,
    preview_publisher: SlabPreviewPublisher | None = None,
) -> tuple[SweepAttemptResult, ...]:
    """Run one shared trajectory; return separate, jointly valid attempt results.

    Writers and receipt ledgers are independent. Every camera is armed before
    the shared start, and every camera drains before shared restoration. A fault
    in one member invalidates all execution results; it never closes a missing
    frame gap or lets a healthy sibling satisfy a later group retry by itself.
    Output paths must already be reserved in the caller's durable journal.
    """
    width = (
        2
        if physical_pair
        and getattr(backend, "path_mode", "interleaved") == "interleaved"
        else 1
    )
    if physical_pair and not getattr(backend, "physical_interleaved", False):
        raise ValueError("Physical camera grouping requires a paired backend")
    if native_raster:
        from navigate.model.physical_native_raster import validate_native_group

        if width == 2:
            if len(specs) % 2:
                raise ValueError("Native pairing requires complete A/B rows")
            for camera in (0, 1):
                validate_native_group(
                    specs[camera::2], capabilities[camera::2], options
                )
            for i in range(0, len(specs), 2):
                validate_group(
                    specs[i : i + 2],
                    capabilities[i : i + 2],
                    options,
                    physical_pair=True,
                )
        else:
            validate_native_group(specs, capabilities, options)
    else:
        if physical_pair and len(specs) != width:
            raise ValueError("Camera group does not match the selected path")
        validate_group(specs, capabilities, options, physical_pair=physical_pair)
    paths = tuple(Path(path).expanduser().resolve() for path in paths)
    if len(paths) != len(specs) or len(set(paths)) != len(paths):
        raise ValueError("A group requires separate member output paths")
    if any(
        first in second.parents
        for first in paths
        for second in paths
        if first != second
    ):
        raise ValueError("Group output paths must not contain one another")
    if any(path.exists() for path in paths):
        raise FileExistsError("A group attempt cannot overwrite existing output")
    indices = tuple(range(len(specs))) if sweep_indices is None else sweep_indices
    total = len(specs) if total_sweeps is None else total_sweeps
    if (
        len(indices) != len(specs)
        or type(total) is not int
        or total < len(specs)
        or len(set(indices)) != len(indices)
        or any(type(index) is not int or not 0 <= index < total for index in indices)
    ):
        raise ValueError("Invalid group progress indices")
    if any(item is not None and not callable(item) for item in (progress, cancelled)):
        raise TypeError("Progress and cancellation must be callable")
    # Native rows share one camera epoch and one bounded staging budget. Keep
    # row identity on every lease while allowing the active row to use all slots.
    shared_pools = {}
    if native_raster:
        for spec, caps in zip(specs, capabilities):
            camera = spec.stream.camera_id
            if camera not in shared_pools:
                shared_pools[camera] = OwnedFramePool(
                    options.pool_capacity,
                    spec.sweep.view.shape,
                    caps.dtype,
                    streams=tuple(
                        s.stream for s in specs if s.stream.camera_id == camera
                    ),
                )
    captures = [
        _Capture(
            spec,
            caps,
            path,
            index,
            FrameLedger(
                spec.stream,
                spec.sweep.frame_count,
                indexed_planes=physical_pair,
                expected_position_events=spec.sweep.frame_count,
                expected_exposure_events=(
                    spec.sweep.frame_count if caps.exposure_feedback_required else None
                ),
            ),
            shared_pools.get(spec.stream.camera_id)
            or OwnedFramePool(options.pool_capacity, spec.sweep.view.shape, caps.dtype),
        )
        for spec, caps, path, index in zip(specs, capabilities, paths, indices)
    ]
    streams = [asdict(spec.stream) for spec in specs]
    token = hashlib.sha256(
        json.dumps(streams, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    session = None
    error = None
    cleanup_errors: list[str] = []
    was_cancelled = False
    started = finished = last_clock = 0

    def issue_all(code: str, detail: str) -> None:
        for capture in captures:
            capture.ledger.report_issue(FrameIssue(code, detail))

    tracker = (
        _PairProgress(captures) if physical_pair and progress is not None else None
    )

    def report(capture: _Capture, status: str) -> None:
        if progress is None:
            return
        try:
            telemetry = None
            if (
                tracker is not None
                and status == "running"
                and hasattr(session, "live_counts")
            ):
                stamp = time.monotonic()
                if stamp < tracker.next_update:
                    return
                capture, telemetry = tracker.sample(session, stamp)
                telemetry["completed_frames"] = completed_frames
            spec = capture.spec
            progress(
                SlabProgress(
                    spec.stream.acquisition_id,
                    spec.stream.sweep_id,
                    spec.stream.attempt_id,
                    spec.sweep.height_index,
                    spec.sweep.row_index,
                    capture.sweep_index,
                    total,
                    capture.received,
                    capture.saved,
                    spec.sweep.frame_count,
                    status,
                    telemetry,
                )
            )
        except Exception:  # noqa: BLE001, S110 - advisory observer
            pass

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise _Cancelled("Multiview group cancelled")

    def now() -> int:
        nonlocal last_clock
        assert session is not None
        value = session.clock.now_ns
        if (
            isinstance(value, bool)
            or not isinstance(value, Integral)
            or value < last_clock
        ):
            raise ValueError("Group clock must report monotonic integer nanoseconds")
        last_clock = int(value)
        return last_clock

    def advance(deadline: int) -> None:
        assert session is not None
        before = now()
        if before >= deadline:
            raise TimeoutError("Group sweep or final-frame drain deadline expired")
        session.clock.advance_to(min(deadline, before + options.poll_interval_ns))
        if now() <= before:
            raise RuntimeError("Group clock failed to advance")

    def collect_writes(capture: _Capture) -> None:
        if capture.writer is None:
            return
        value = capture.writer.poll()
        capture.encoded_bytes = value.encoded_bytes
        for issue in value.issues:
            capture.ledger.report_issue(issue)
        for record in value.records:
            capture.ledger.mark_written(record)
            capture.saved += 1

    def collect(capture: _Capture) -> bool:
        assert session is not None and capture.writer is not None
        collect_writes(capture)
        batch_limit = min(
            options.max_batch_frames,
            capture.pool.capacity - capture.pool.outstanding,
            options.writer_capacity - capture.writer.pending,
        )
        if batch_limit <= 0:
            # Leave receipts in the bounded camera ring until storage releases a
            # lease. The outer loop still checks cancellation and deadlines; the
            # receiver detects ring overwrite if storage cannot keep up.
            return False
        status = session.collect_status(capture.spec.stream, batch_limit)
        if not isinstance(status, SweepObservation):
            raise TypeError("Group backend must return a SweepObservation")
        capture.observation = status
        if len(status.batch.receipts) > batch_limit:
            raise FrameIntegrityError(
                "Group backend exceeded its bounded receipt batch"
            )
        receipts = capture.ledger.receive(status.batch)
        capture.received += len(receipts)
        spec = capture.spec
        active_session = session
        for receipt in receipts:
            ordinal = receipt.camera_sequence
            record = capture.ledger.record(
                receipt,
                FrameDestination(spec.position_index, spec.channel_index, 0, ordinal),
                height_index=spec.sweep.height_index,
                row_index=spec.sweep.row_index,
                segment_index=spec.sweep.segment_index,
                view_id=spec.sweep.view.view_id,
                channel_id=spec.sweep.channel,
                planned_position_um=spec.sweep.image_center(ordinal),
                timing_quality="camera_order_unverified",
            )
            frame = capture.pool.capture(
                record,
                lambda target, item=receipt: active_session.copy_frame(item, target),
            )
            if preview_publisher is not None:
                preview_publisher.offer(frame, spec)
            try:
                capture.writer.submit(frame)
            except BaseException:
                if frame.active:
                    frame.release()
                raise
        collect_writes(capture)
        report(capture, "running")
        return bool(receipts)

    def cleanup(name: str, capture: _Capture | None = None) -> None:
        if session is None:
            return
        try:
            operation = getattr(session, name)
            operation() if capture is None else operation(capture.spec.stream)
        except Exception as exc:  # noqa: BLE001 - attempt every independent owner
            member = "shared" if capture is None else capture.spec.stream.camera_id
            detail = f"{name} ({member}): {exc}"
            cleanup_errors.append(detail)
            issue_all("cleanup_failed", detail)

    try:
        check_cancel()
        session = backend.create_group_session(specs, options.ring_capacity)
        bind_cancel = getattr(session, "set_cancel_check", None)
        if callable(bind_cancel):
            bind_cancel(check_cancel)
        started = now()
        group = {
            "schema_version": 1,
            "group_token": token,
            "members": streams,
            "mode": (
                "native_raster"
                if native_raster
                else ("single" if len(specs) == 1 else "simultaneous")
            ),
            "shared_start_ns": None,
            "trigger_offsets_ns": None,
            "native_global_sequence_offsets": (
                [(i // width) * s.sweep.frame_count for i, s in enumerate(specs)]
                if native_raster
                else None
            ),
        }
        if not native_raster or physical_pair:
            offsets = list(getattr(session, "trigger_offsets_ns", (0,) * len(specs)))
            if len(offsets) != len(specs) or any(
                type(offset) is not int or not 0 <= offset < specs[0].period_ns
                for offset in offsets
            ):
                raise ValueError(
                    "Each camera trigger offset must be within the encoder period"
                )
            group["trigger_offsets_ns"] = offsets
            if len(set(offsets)) > 1:
                group["mode"] = "native_interleaved" if native_raster else "interleaved"
        for capture in captures:
            report(capture, "preparing")
            capture.writer = writer_factory(
                capture.path, capture.spec, capture.caps, options, session.clock
            )
            _atomic_json(
                capture.path / "sweep.json",
                {
                    "schema_version": 1,
                    "spec": asdict(capture.spec),
                    "capabilities": asdict(capture.caps),
                    "options": asdict(options),
                },
            )
            _atomic_json(capture.path / "group.json", group)
        check_cancel()
        session.prepare()
        for capture in captures:
            check_cancel()
            session.arm_camera(capture.spec.stream)
        check_cancel()
        session.arm_daq()
        for capture in captures:
            check_cancel()
            session.arm_receiver(capture.spec.stream)
        check_cancel()
        if session.is_ready() is not True:
            raise RuntimeError("Not every grouped camera or shared resource is ready")
        check_cancel()
        group["shared_start_ns"] = now()
        for capture in captures:
            _atomic_json(capture.path / "group.json", group)
        check_cancel()
        session.start_scan()
        deadline = now() + options.sweep_timeout_ns
        drain_deadline = None
        while True:
            check_cancel()
            collected = False
            for capture in captures:
                collected |= collect(capture)
                if capture.ledger.issues:
                    raise FrameIntegrityError(
                        "A grouped camera reported an integrity fault"
                    )
            observations = [capture.observation for capture in captures]
            if all(
                item is not None and item.motion_done and item.daq_done
                for item in observations
            ):
                if drain_deadline is None:
                    drain_deadline = now() + options.drain_timeout_ns
                if all(
                    capture.observation is not None
                    and capture.observation.camera_done
                    and not capture.observation.batch.receipts
                    and capture.writer is not None
                    and capture.writer.pending == 0
                    for capture in captures
                ):
                    break
                if collected and any(
                    item is not None and item.camera_done and item.batch.receipts
                    for item in observations
                ):
                    continue
            advance(
                deadline if drain_deadline is None else min(deadline, drain_deadline)
            )
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
        error = str(exc) or type(exc).__name__
        was_cancelled = isinstance(exc, (_Cancelled, KeyboardInterrupt))
        issue_all("cancelled" if was_cancelled else "group_failed", error)
    finally:
        for capture in captures:
            report(capture, "draining")
        cleanup("inhibit_outputs")
        cleanup("stop_stage")
        if session is not None and error is not None:
            try:
                deadline = now() + options.drain_timeout_ns
                while True:
                    pending_receipts = False
                    for capture in captures:
                        if capture.writer is None:
                            continue
                        try:
                            collect_writes(capture)
                        except Exception as exc:  # noqa: BLE001
                            capture.ledger.report_issue(
                                FrameIssue("writer_drain_failed", str(exc))
                            )
                        if not capture.drain_failed:
                            try:
                                collected = collect(capture)
                            except Exception as exc:  # noqa: BLE001
                                capture.drain_failed = True
                                capture.ledger.report_issue(
                                    FrameIssue("camera_drain_failed", str(exc))
                                )
                                collected = False
                        else:
                            collected = False
                        item = capture.observation
                        pending_receipts |= bool(
                            item
                            and collected
                            and item.camera_done
                            and item.batch.receipts
                            and not capture.drain_failed
                        )
                    if all(
                        capture.writer is None
                        or (
                            capture.writer.pending == 0
                            and (
                                capture.drain_failed
                                or capture.observation is not None
                                and capture.observation.camera_done
                                and not capture.observation.batch.receipts
                            )
                        )
                        for capture in captures
                    ):
                        break
                    if not pending_receipts:
                        advance(deadline)
            except Exception as exc:  # noqa: BLE001
                issue_all("drain_failed", str(exc) or type(exc).__name__)
        for capture in captures:
            cleanup("stop_camera", capture)
            cleanup("restore_camera", capture)
        for name in (
            ("restore_daq", "restore_stage")
            if native_raster or physical_pair
            else ("restore_daq", "restore_stage", "restore_polling")
        ):
            cleanup(name)
        for capture in captures:
            if capture.writer is None:
                continue
            try:
                collect_writes(capture)
                counts = capture.observation
                value = capture.ledger.reconcile(
                    position_events=counts.position_events if counts else None,
                    frame_launches=counts.frame_launches if counts else None,
                    camera_frames=counts.camera_frames if counts else None,
                    exposure_events=counts.exposure_events if counts else None,
                )
                if capture.writer.pending or capture.pool.outstanding:
                    raise RuntimeError("Cannot checkpoint outstanding image ownership")
                checkpoint = capture.writer.checkpoint(
                    value, outstanding_leases=capture.pool.outstanding
                )
                capture.reconciliation = capture.ledger.checkpoint(
                    checkpoint, outstanding_leases=capture.pool.outstanding
                )
            except Exception as exc:  # noqa: BLE001
                error = error or f"Group writer finalization failed: {exc}"
                issue_all("checkpoint_failed", str(exc) or type(exc).__name__)
            try:
                if capture.writer.close(options.writer_close_timeout_s) is not True:
                    raise TimeoutError("Group writer retains active image ownership")
            except Exception as exc:  # noqa: BLE001
                detail = f"writer.close ({capture.spec.stream.camera_id}): {exc}"
                cleanup_errors.append(detail)
                issue_all("cleanup_failed", detail)
        if (native_raster or physical_pair) and session is not None:
            try:
                session.finalize_position(
                    success=(
                        error is None
                        and not cleanup_errors
                        and all(
                            c.reconciliation is not None
                            and c.reconciliation.complete
                            and not c.ledger.issues
                            for c in captures
                        )
                    )
                )
            except Exception as exc:
                # A paired row correction can still observe Cancel after the
                # writers close. Record the cause without releasing ownership
                # until Recover confirms that the new motion has stopped.
                reason = exc.__cause__ if isinstance(exc.__cause__, _Cancelled) else exc
                if isinstance(reason, _Cancelled):
                    was_cancelled = True
                    issue_all("cancelled", str(reason))
                cleanup_errors.append(f"finalize_position: {exc}")
                error = error or cleanup_errors[-1]
                issue_all("cleanup_failed", cleanup_errors[-1])
            cleanup("restore_polling")
        if session is not None:
            try:
                finished = now()
            except Exception as exc:  # noqa: BLE001
                finished = last_clock
                cleanup_errors.append(f"clock: {exc}")
                issue_all("cleanup_failed", cleanup_errors[-1])

    complete = (
        error is None
        and not cleanup_errors
        and all(
            capture.reconciliation is not None
            and capture.reconciliation.complete
            and not capture.ledger.issues
            for capture in captures
        )
    )
    if not complete:
        error = error or "A multiview group member did not complete"
        issue_all("group_incomplete", error)
    results = []
    for capture in captures:
        value = capture.reconciliation
        if value is not None and capture.ledger.issues != value.issues:
            value = replace(value, issues=capture.ledger.issues, checkpointed=False)
        results.append(
            SweepAttemptResult(
                capture.spec.stream,
                str(capture.path),
                "complete" if complete else "cancelled" if was_cancelled else "failed",
                value,
                error,
                tuple(cleanup_errors),
                started,
                finished,
            )
        )
    persistence_errors = []
    for capture, result in zip(captures, results):
        try:
            capture.path.mkdir(parents=True, exist_ok=True)
            _atomic_json(
                capture.path / "attempt_result.json",
                {"schema_version": 1, "complete": result.complete, **asdict(result)},
            )
        except Exception as exc:  # noqa: BLE001 - invalidate the entire group
            persistence_errors.append(
                f"result metadata ({capture.spec.stream.camera_id}): {exc}"
            )
    if persistence_errors:
        results = [
            replace(
                result,
                status="failed",
                error=result.error or persistence_errors[0],
                cleanup_errors=(*result.cleanup_errors, *persistence_errors),
            )
            for result in results
        ]
    for capture, result in zip(captures, results):
        report(capture, "checkpointing" if result.complete else result.status)
    return tuple(results)
