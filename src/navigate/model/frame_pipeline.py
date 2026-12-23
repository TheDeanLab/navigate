# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Explicit frame identity, sweep accounting, and bounded owned image storage.

These opt-in interfaces do not advance the ordinary per-frame acquisition loop.
Camera sequence numbers identify transferred images, not accepted trigger IDs.
Order-based coordinates remain provisional until independent counts reconcile.
A staging lease protects its own allocation; it cannot lock a camera DMA ring.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from math import isfinite
from numbers import Integral
from typing import Any, Callable, NoReturn

import numpy as np
import numpy.typing as npt


class FrameIntegrityError(RuntimeError):
    """A receipt, write acknowledgement, or ownership claim is inconsistent."""


class BufferExhausted(FrameIntegrityError):
    """No staging slot is available; continuous acquisition must fail promptly."""


def _integer(value: int, name: str, minimum: int = 0) -> None:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")


def _normalize_integers(record: object, names: tuple[str, ...]) -> None:
    """Keep accepted NumPy integer scalars safe for JSON metadata."""
    for name in names:
        value = getattr(record, name)
        if value is not None:
            _integer(value, name)
            object.__setattr__(record, name, int(value))


@dataclass(frozen=True)
class FrameStream:
    """One camera capture epoch within an independently retried sweep."""

    acquisition_id: str
    sweep_id: str
    attempt_id: int
    camera_id: str

    def __post_init__(self) -> None:
        for name in ("acquisition_id", "sweep_id", "camera_id"):
            _text(getattr(self, name), name)
        _integer(self.attempt_id, "attempt_id")
        _normalize_integers(self, ("attempt_id",))


@dataclass(frozen=True)
class FrameDestination:
    """Explicit output coordinates; z denotes a scan plane, not sample height."""

    position: int
    channel: int
    timepoint: int
    z: int

    def __post_init__(self) -> None:
        for name in ("position", "channel", "timepoint", "z"):
            _integer(getattr(self, name), name)
        _normalize_integers(self, ("position", "channel", "timepoint", "z"))


@dataclass(frozen=True)
class FrameTimestamp:
    """An observed time with its clock and measurement provenance retained."""

    value_ns: int
    clock: str
    source: str

    def __post_init__(self) -> None:
        _integer(self.value_ns, "value_ns")
        _text(self.clock, "clock")
        _text(self.source, "source")
        _normalize_integers(self, ("value_ns",))


@dataclass(frozen=True)
class FrameReceipt:
    """A zero-based absolute camera image sequence and source-slot generation."""

    stream: FrameStream
    camera_sequence: int
    buffer_slot: int
    buffer_generation: int
    timestamp: FrameTimestamp | None = None
    sequence_source: str = "camera_counter"

    def __post_init__(self) -> None:
        if not isinstance(self.stream, FrameStream):
            raise TypeError("stream must be a FrameStream")
        for name in ("camera_sequence", "buffer_slot", "buffer_generation"):
            _integer(getattr(self, name), name)
        if self.timestamp is not None and not isinstance(
            self.timestamp, FrameTimestamp
        ):
            raise TypeError("timestamp must be a FrameTimestamp or None")
        _text(self.sequence_source, "sequence_source")
        _normalize_integers(
            self, ("camera_sequence", "buffer_slot", "buffer_generation")
        )


@dataclass(frozen=True)
class FrameIssue:
    """A persistent loss or integrity observation, optionally identifying a gap."""

    code: str
    detail: str
    count: int | None = None
    first_sequence: int | None = None

    def __post_init__(self) -> None:
        _text(self.code, "code")
        _text(self.detail, "detail")
        for name in ("count", "first_sequence"):
            value = getattr(self, name)
            if value is not None:
                _integer(value, name)
        _normalize_integers(self, ("count", "first_sequence"))


@dataclass(frozen=True)
class FrameBatch:
    """Bounded camera observations; timeout and stop are distinct from errors."""

    receipts: tuple[FrameReceipt, ...] = ()
    issues: tuple[FrameIssue, ...] = ()
    camera_count: int | None = None
    status: str = "ready"

    def __post_init__(self) -> None:
        for name, kind in (("receipts", FrameReceipt), ("issues", FrameIssue)):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, kind) for value in values):
                raise TypeError(f"Invalid {name}")
            object.__setattr__(self, name, values)
        if self.camera_count is not None:
            _integer(self.camera_count, "camera_count")
        if self.status not in ("ready", "timeout", "stopped", "error"):
            raise ValueError("Invalid receipt batch status")
        _normalize_integers(self, ("camera_count",))


@dataclass(frozen=True)
class FrameRecord:
    """Immutable image identity, provisional geometry, and explicit destination.

    Planned positions are specimen coordinates in micrometers. They are not stage
    readbacks. A camera-order mapping is not proof that every trigger was accepted."""

    receipt: FrameReceipt
    frame_ordinal: int
    height_index: int
    row_index: int
    segment_index: int
    view_id: str
    channel_id: str
    destination: FrameDestination
    planned_position_um: tuple[float, float, float] | None = None
    timing_quality: str = "camera_order_unverified"

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, FrameReceipt):
            raise TypeError("receipt must be a FrameReceipt")
        if not isinstance(self.destination, FrameDestination):
            raise TypeError("destination must be a FrameDestination")
        for name in ("frame_ordinal", "height_index", "row_index", "segment_index"):
            _integer(getattr(self, name), name)
        _normalize_integers(
            self, ("frame_ordinal", "height_index", "row_index", "segment_index")
        )
        for name in ("view_id", "channel_id", "timing_quality"):
            _text(getattr(self, name), name)
        if self.planned_position_um is not None:
            values = tuple(float(value) for value in self.planned_position_um)
            if len(values) != 3 or not all(isfinite(value) for value in values):
                raise ValueError("planned_position_um must contain three finite values")
            object.__setattr__(self, "planned_position_um", values)


@dataclass(frozen=True)
class FrameCheckpoint:
    """Acknowledgement produced after an attempt-specific writer checkpoint."""

    stream: FrameStream
    written_ordinals: tuple[int, ...]
    storage_id: str
    successful: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.stream, FrameStream):
            raise TypeError("stream must be a FrameStream")
        values = tuple(self.written_ordinals)
        for value in values:
            _integer(value, "written ordinal")
        if len(set(values)) != len(values):
            raise ValueError("Checkpoint contains duplicate ordinals")
        object.__setattr__(
            self, "written_ordinals", tuple(int(value) for value in values)
        )
        _text(self.storage_id, "storage_id")
        if not isinstance(self.successful, bool):
            raise TypeError("successful must be boolean")


@dataclass(frozen=True)
class FrameReconciliation:
    """Snapshot of independent counts; unknown observations prevent completion."""

    stream: FrameStream
    expected_frames: int
    received_frames: int
    written_frames: int
    position_events: int | None
    frame_launches: int | None
    camera_frames: int | None
    checkpointed: bool
    issues: tuple[FrameIssue, ...]
    expected_position_events: int | None = None
    expected_frame_launches: int | None = None
    written_ordinals: tuple[int, ...] = ()
    exposure_events: int | None = None
    expected_exposure_events: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.stream, FrameStream):
            raise TypeError("stream must be a FrameStream")
        _integer(self.expected_frames, "expected_frames", 1)
        for name in ("received_frames", "written_frames"):
            _integer(getattr(self, name), name)
        for name in (
            "position_events",
            "frame_launches",
            "camera_frames",
            "expected_position_events",
            "expected_frame_launches",
            "exposure_events",
            "expected_exposure_events",
        ):
            value = getattr(self, name)
            if value is not None:
                _integer(value, name)
        if self.expected_frame_launches is None:
            object.__setattr__(self, "expected_frame_launches", self.expected_frames)
        if not isinstance(self.checkpointed, bool):
            raise TypeError("checkpointed must be boolean")
        issues = tuple(self.issues)
        if any(not isinstance(issue, FrameIssue) for issue in issues):
            raise TypeError("issues must contain FrameIssue records")
        ordinals = tuple(self.written_ordinals)
        for ordinal in ordinals:
            _integer(ordinal, "written ordinal")
        if len(set(ordinals)) != len(ordinals) or ordinals != tuple(sorted(ordinals)):
            raise ValueError("Written ordinals must be unique and sorted")
        if len(ordinals) != self.written_frames:
            raise ValueError("Written ordinal count disagrees with written_frames")
        object.__setattr__(self, "issues", issues)
        object.__setattr__(
            self, "written_ordinals", tuple(int(value) for value in ordinals)
        )
        _normalize_integers(
            self,
            (
                "expected_frames",
                "received_frames",
                "written_frames",
                "position_events",
                "frame_launches",
                "camera_frames",
                "expected_position_events",
                "expected_frame_launches",
                "exposure_events",
                "expected_exposure_events",
            ),
        )

    @property
    def ready_for_checkpoint(self) -> bool:
        """Whether every required count agrees, before the storage checkpoint."""
        return (
            not self.issues
            and self.received_frames == self.written_frames == self.expected_frames
            and self.camera_frames == self.expected_frames
            and self.frame_launches == self.expected_frame_launches
            and self.frame_launches is not None
            and (
                self.expected_position_events is None
                or self.position_events == self.expected_position_events
            )
            and (
                self.expected_exposure_events is None
                or self.exposure_events == self.expected_exposure_events
            )
            and self.written_ordinals == tuple(range(self.expected_frames))
        )

    @property
    def complete(self) -> bool:
        """Whether reconciliation and a successful writer checkpoint both passed."""
        return self.checkpointed and self.ready_for_checkpoint


class FrameLedger:
    """Single-worker accounting for one fixed, bounded sweep attempt.

    Parameters
    ----------
    stream : FrameStream
        Capture epoch fixed before arming the camera.
    expected_frames : int
        Planned image count including reconstruction padding.
    first_camera_sequence : int, optional
        Known baseline at arming, never inferred from the first received image.
    expected_position_events : int or None, optional
        Independent expected encoder count; None means this domain is not required.
    expected_frame_launches : int or None, optional
        Expected accepted launch count. Defaults to expected_frames.
    indexed_planes : bool, optional
        Require destination Z to equal the local ordinal. Drop heavyweight
        records after writer acknowledgment and retain the exact ordinal set.

    Notes
    -----
    The coordinator must report pool exhaustion, copy failures and writer errors
    through report_issue(). Reconcile after draining; unknown or mismatched final
    counts latch an incomplete attempt. This object does not initiate hardware I/O."""

    def __init__(
        self,
        stream: FrameStream,
        expected_frames: int,
        *,
        first_camera_sequence: int = 0,
        expected_position_events: int | None = None,
        expected_frame_launches: int | None = None,
        expected_exposure_events: int | None = None,
        indexed_planes: bool = False,
    ) -> None:
        if not isinstance(stream, FrameStream):
            raise TypeError("stream must be a FrameStream")
        _integer(expected_frames, "expected_frames", 1)
        _integer(first_camera_sequence, "first_camera_sequence")
        if expected_position_events is not None:
            _integer(expected_position_events, "expected_position_events")
        if expected_frame_launches is None:
            expected_frame_launches = expected_frames
        _integer(expected_frame_launches, "expected_frame_launches", 1)
        self.stream = stream
        self.expected_frames = expected_frames
        self.first_camera_sequence = first_camera_sequence
        self.expected_position_events = expected_position_events
        self.expected_frame_launches = expected_frame_launches
        if expected_exposure_events is not None:
            _integer(expected_exposure_events, "expected_exposure_events", 1)
        self.expected_exposure_events = expected_exposure_events
        self._indexed_planes = indexed_planes
        self._received: dict[int, FrameReceipt] = {}
        self._records: dict[int, FrameRecord] = {}
        self._destinations: set[FrameDestination] = set()
        self._generations: dict[int, int] = {}
        self._written: set[int] = set()
        self._issues: list[FrameIssue] = []
        self._camera_count: int | None = None
        self._checkpointed = False
        self._sealed = False
        self._last_report: FrameReconciliation | None = None

    @property
    def issues(self) -> tuple[FrameIssue, ...]:
        """Return bounded sticky failures for status and persistence."""
        return tuple(self._issues)

    def report_issue(self, issue: FrameIssue) -> None:
        """Latch an integrity failure; later matching counts cannot erase it."""
        if not isinstance(issue, FrameIssue):
            raise TypeError("issue must be a FrameIssue")
        if issue not in self._issues and len(self._issues) < 64:
            self._issues.append(issue)
        self._checkpointed = False
        self._last_report = None

    def _fail(self, code: str, detail: str) -> NoReturn:
        self.report_issue(FrameIssue(code, detail))
        raise FrameIntegrityError(detail)

    def _open(self) -> None:
        if self._sealed:
            self._fail("after_checkpoint", "Attempt was already checkpointed")
        self._last_report = None

    def receive(self, batch: FrameBatch) -> tuple[FrameReceipt, ...]:
        """Validate identities before making them available for spatial mapping."""
        self._open()
        if not isinstance(batch, FrameBatch):
            raise TypeError("batch must be a FrameBatch")
        for issue in batch.issues:
            self.report_issue(issue)
        if batch.status == "error":
            self.report_issue(FrameIssue("camera_error", "Camera reported an error"))
        if batch.camera_count is not None:
            if (
                not self.first_camera_sequence
                <= batch.camera_count
                <= (self.first_camera_sequence + self.expected_frames)
            ):
                self._fail(
                    "counter_mismatch", "Observed camera count is outside the sweep"
                )
            if (
                self._camera_count is not None
                and batch.camera_count < self._camera_count
            ):
                self._fail("counter_reset", "Camera count regressed within an attempt")
            self._camera_count = batch.camera_count
        accepted = []
        for receipt in batch.receipts:
            if receipt.stream != self.stream:
                self._fail("wrong_stream", "Receipt belongs to another capture epoch")
            ordinal = receipt.camera_sequence - self.first_camera_sequence
            if not 0 <= ordinal < self.expected_frames:
                self._fail("unexpected_frame", "Camera sequence is outside the sweep")
            if ordinal in self._received or ordinal in self._written:
                self._fail("duplicate_frame", "Camera sequence was received twice")
            previous = self._generations.get(receipt.buffer_slot, -1)
            if receipt.buffer_generation <= previous:
                self._fail("stale_buffer", "Source slot generation did not advance")
            if (
                batch.camera_count is not None
                and receipt.camera_sequence >= batch.camera_count
            ):
                self._fail("counter_mismatch", "Receipt exceeds observed camera count")
            self._received[ordinal] = receipt
            self._generations[receipt.buffer_slot] = receipt.buffer_generation
            accepted.append(receipt)
        return tuple(accepted)

    def record(
        self,
        receipt: FrameReceipt,
        destination: FrameDestination,
        *,
        height_index: int = 0,
        row_index: int = 0,
        segment_index: int = 0,
        view_id: str,
        channel_id: str,
        planned_position_um: tuple[float, float, float] | None = None,
        timing_quality: str = "camera_order_unverified",
    ) -> FrameRecord:
        """Attach explicit coordinates to a validated, never-renumbered receipt."""
        self._open()
        ordinal = receipt.camera_sequence - self.first_camera_sequence
        if self._received.get(ordinal) != receipt:
            self._fail(
                "unvalidated_frame", "Validate receipt before assigning coordinates"
            )
        if self._indexed_planes and destination.z != ordinal:
            self._fail(
                "write_identity", "Indexed destination does not match the frame ordinal"
            )
        if ordinal in self._records or destination in self._destinations:
            self._fail(
                "duplicate_destination", "Image or output destination already assigned"
            )
        record = FrameRecord(
            receipt,
            ordinal,
            height_index,
            row_index,
            segment_index,
            view_id,
            channel_id,
            destination,
            planned_position_um,
            timing_quality,
        )
        self._records[ordinal] = record
        self._destinations.add(destination)
        return record

    def mark_written(self, record: FrameRecord) -> None:
        """Acknowledge only the exact validated record after successful storage."""
        self._open()
        ordinal = record.frame_ordinal
        if self._records.get(ordinal) != record or ordinal in self._written:
            self._fail(
                "write_identity", "Unknown, changed, or duplicate write acknowledgement"
            )
        self._written.add(ordinal)
        if self._indexed_planes:
            # Ordinal == destination.z, so the retained set protects both
            # receipt and destination uniqueness even after retirement.
            del self._received[ordinal]
            del self._records[ordinal]
            self._destinations.remove(record.destination)

    def reconcile(
        self,
        *,
        position_events: int | None = None,
        frame_launches: int | None = None,
        camera_frames: int | None = None,
        exposure_events: int | None = None,
    ) -> FrameReconciliation:
        """Reconcile final, drained event counts without inventing missing values.

        camera_frames is the observed image count for this sweep, independent of the
        absolute sequence baseline. Frame launches must be measured independently of
        the camera's transfer counter. This is a final check, not a progress query."""
        for name, value, expected in (
            ("position_events", position_events, self.expected_position_events),
            ("frame_launches", frame_launches, self.expected_frame_launches),
            ("camera_frames", camera_frames, self.expected_frames),
            ("exposure_events", exposure_events, self.expected_exposure_events),
        ):
            if value is not None:
                _integer(value, name)
            if expected is not None and value != expected:
                self.report_issue(
                    FrameIssue(
                        "count_mismatch",
                        f"{name}: expected {expected}, observed {value}",
                    )
                )
        if self._camera_count is not None and (
            camera_frames is None
            or camera_frames < self._camera_count - self.first_camera_sequence
        ):
            self.report_issue(
                FrameIssue(
                    "counter_mismatch",
                    "Final camera count disagrees with receipt observations",
                )
            )
        received = len(self._received) + (
            len(self._written) if self._indexed_planes else 0
        )
        if received != self.expected_frames:
            self.report_issue(
                FrameIssue(
                    "missing_frames",
                    "Planned camera images are missing",
                    self.expected_frames - received,
                )
            )
        if len(self._written) != self.expected_frames:
            self.report_issue(
                FrameIssue(
                    "missing_writes",
                    "Planned images were not all written",
                    self.expected_frames - len(self._written),
                )
            )
        self._last_report = FrameReconciliation(
            self.stream,
            self.expected_frames,
            received,
            len(self._written),
            position_events,
            frame_launches,
            camera_frames,
            self._checkpointed,
            self.issues,
            self.expected_position_events,
            self.expected_frame_launches,
            tuple(sorted(self._written)),
            exposure_events,
            self.expected_exposure_events,
        )
        return self._last_report

    def checkpoint(
        self, checkpoint: FrameCheckpoint, *, outstanding_leases: int = 0
    ) -> FrameReconciliation:
        """Seal an attempt after storage acknowledges exactly its written images."""
        _integer(outstanding_leases, "outstanding_leases")
        if not isinstance(checkpoint, FrameCheckpoint):
            raise TypeError("checkpoint must be a FrameCheckpoint")
        if self._sealed or self._last_report is None:
            self._fail(
                "checkpoint_order", "Reconcile once before checkpointing the writer"
            )
        if (
            checkpoint.stream != self.stream
            or not checkpoint.successful
            or tuple(sorted(checkpoint.written_ordinals))
            != tuple(sorted(self._written))
            or outstanding_leases
        ):
            self._fail(
                "checkpoint_failed",
                "Writer checkpoint or outstanding ownership disagrees",
            )
        self._sealed = True
        self._checkpointed = True
        self._last_report = replace(self._last_report, checkpointed=True)
        return self._last_report


class OwnedFrame:
    """Exclusive staging lease; pixel views are valid only until release."""

    def __init__(
        self, pool: OwnedFramePool, slot: int, generation: int, record: FrameRecord
    ) -> None:
        self._pool = pool
        self._slot = slot
        self._generation = generation
        self._record = record
        self._released = False
        self._consuming = False

    @property
    def record(self) -> FrameRecord:
        """Immutable identity bound to these pixels when the slot was acquired."""
        return self._record

    @property
    def active(self) -> bool:
        """Whether this exact pool-slot generation is still owned."""
        with self._pool._lock:
            return not self._released and self._pool._owners[self._slot] is self

    def validate(self) -> None:
        """Reject stale and released handles before exposing their allocation."""
        if not self.active:
            raise FrameIntegrityError("Staging lease is no longer active")

    @property
    def pixels(self) -> npt.NDArray[Any]:
        """Read-only pixels, protected from reuse until this lease is released."""
        with self._pool._lock:
            self.validate()
            view = self._pool._buffers[self._slot].view()
            view.flags.writeable = False
            return view

    def release(self) -> None:
        """Release after consumption, rejecting stale or duplicate releases."""
        with self._pool._lock:
            self.validate()
            if self._consuming:
                raise FrameIntegrityError("Cannot release a buffer during consumption")
            self._pool._owners[self._slot] = None
            self._released = True

    @contextmanager
    def consume(self) -> Iterator[npt.NDArray[Any]]:
        """Hold exclusive consumption ownership through a synchronous write.

        Other staging slots remain available. Concurrent release cannot make
        this slot reusable during storage, and exiting always releases it.
        """
        with self._pool._lock:
            self.validate()
            if self._consuming:
                raise FrameIntegrityError("Frame already has a consumer")
            self._consuming = True
            pixels = self.pixels
        try:
            yield pixels
        finally:
            with self._pool._lock:
                self._consuming = False
                self.release()


class OwnedFramePool:
    """Preallocated, nonblocking storage for explicitly owned capture streams.

    Parameters
    ----------
    capacity : int
        Maximum number of outstanding images, including writer-owned images.
    shape : tuple of int
        Fixed two-dimensional image shape.
    dtype : str or numpy.dtype
        Exact storage dtype; implicit narrowing or widening is not allowed.
    streams : tuple of FrameStream, optional
        Fixed allowlist for a shared native camera epoch. By default the first
        capture binds the pool to one stream for its entire lifetime.

    Notes
    -----
    capture() requires a driver callback guaranteeing a stable completed-frame
    copy. Checking a DMA ring counter before/after a raw memcpy alone is not such
    a guarantee. Pool exhaustion must abort an attempt, not wait for a moving stage."""

    def __init__(
        self,
        capacity: int,
        shape: tuple[int, int],
        dtype: npt.DTypeLike,
        *,
        streams: tuple[FrameStream, ...] | None = None,
    ) -> None:
        _integer(capacity, "capacity", 1)
        dimensions = tuple(shape)
        if len(dimensions) != 2:
            raise ValueError("Expected a two-dimensional image shape")
        for value in dimensions:
            _integer(value, "shape", 1)
        dtype_value = np.dtype(dtype)
        if dtype_value.kind not in "uif":
            raise ValueError("Expected a numeric image dtype")
        if streams is not None and (
            not streams
            or any(not isinstance(stream, FrameStream) for stream in streams)
            or len(set(streams)) != len(streams)
            or len({(s.acquisition_id, s.attempt_id, s.camera_id) for s in streams})
            != 1
        ):
            raise ValueError(
                "Shared pool requires distinct row streams in one camera epoch"
            )
        self.capacity = capacity
        self.shape = (int(dimensions[0]), int(dimensions[1]))
        self.dtype = dtype_value
        self._lock = threading.RLock()
        self._buffers = [
            np.empty(self.shape, dtype=dtype_value) for _ in range(capacity)
        ]
        self._owners: list[OwnedFrame | None] = [None] * capacity
        self._generations = [0] * capacity
        self._stream: FrameStream | None = None
        self._streams = frozenset(streams) if streams is not None else None

    @property
    def outstanding(self) -> int:
        """Number of slots unavailable to the receiver, including active copies."""
        with self._lock:
            return sum(owner is not None for owner in self._owners)

    def capture(
        self, record: FrameRecord, copy_into: Callable[[npt.NDArray[Any]], None]
    ) -> OwnedFrame:
        """Reserve storage and perform one driver-guaranteed stable copy."""
        if not isinstance(record, FrameRecord):
            raise TypeError("record must be a FrameRecord")
        with self._lock:
            if (
                self._streams is not None and record.receipt.stream not in self._streams
            ) or (
                self._streams is None
                and self._stream is not None
                and self._stream != record.receipt.stream
            ):
                raise FrameIntegrityError("Pool belongs to another capture stream")
            try:
                slot = self._owners.index(None)
            except ValueError as error:
                raise BufferExhausted(
                    "No free staging buffer; writer has fallen behind"
                ) from error
            self._stream = record.receipt.stream
            self._generations[slot] += 1
            owned = OwnedFrame(self, slot, self._generations[slot], record)
            self._owners[slot] = owned
            buffer = self._buffers[slot]
            buffer.flags.writeable = True
        try:
            copy_into(buffer)
            buffer.flags.writeable = False
        except BaseException:
            owned.release()
            raise
        return owned

    def copy(self, record: FrameRecord, pixels: npt.NDArray[Any]) -> OwnedFrame:
        """Copy a stable caller-owned image; never use directly on a live DMA ring."""
        if pixels.shape != self.shape or pixels.dtype != self.dtype:
            raise ValueError("Image shape or dtype disagrees with the staging pool")
        return self.capture(
            record, lambda target: np.copyto(target, pixels, casting="no")
        )
