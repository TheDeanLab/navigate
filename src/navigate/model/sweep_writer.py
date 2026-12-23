# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Bounded writer ports for real workers and deterministic sweep simulation."""

from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import replace
from numbers import Integral, Real
from typing import Protocol

from navigate.model.features.indexed_frame_writer import IndexedFrameWriter
from navigate.model.frame_pipeline import (
    BufferExhausted,
    FrameCheckpoint,
    FrameIntegrityError,
    FrameIssue,
    FrameReconciliation,
    FrameRecord,
    OwnedFrame,
)
from navigate.model.sweep_contract import WriterProgress


class _Clock(Protocol):
    @property
    def now_ns(self) -> int:
        """Return the current virtual time in nanoseconds."""
        ...


class _WriterState:
    """Shared ownership/accounting; subclasses choose when storage work runs."""

    def __init__(self, writer: IndexedFrameWriter, capacity: int) -> None:
        if not isinstance(writer, IndexedFrameWriter):
            raise TypeError("writer must be an IndexedFrameWriter")
        if (
            isinstance(capacity, bool)
            or not isinstance(capacity, Integral)
            or capacity < 1
        ):
            raise ValueError("Writer capacity must be a positive integer")
        self.writer = writer
        self.capacity = int(capacity)
        self._lock = threading.RLock()
        self._queue: deque[OwnedFrame] = deque()
        self._accepted: dict[int, OwnedFrame] = {}
        self._encoded_bytes = 0 if writer.compress_pixels else None
        self._finished: list[tuple[OwnedFrame, FrameRecord | None]] = []
        self._issues: list[FrameIssue] = []
        self._active: OwnedFrame | None = None
        self._closing = False
        self._sealed = False
        self._failed = False
        self._sink_closed = False

    @property
    def pending(self) -> int:
        """Count accepted frames, including completed but unpolled acknowledgments."""
        with self._lock:
            return len(self._accepted)

    def _accept(self, frame: OwnedFrame) -> None:
        """Transfer ownership only when validation and capacity checks succeed."""
        if self._closing or self._sealed or self._failed:
            raise FrameIntegrityError("Sweep writer is closed, sealed, or failed")
        if not isinstance(frame, OwnedFrame):
            raise TypeError("frame must be an OwnedFrame")
        frame.validate()
        if id(frame) in self._accepted:
            raise FrameIntegrityError("This owned frame was already submitted")
        if len(self._accepted) >= self.capacity:
            raise BufferExhausted("Sweep writer queue and acknowledgments are full")
        self._accepted[id(frame)] = frame
        self._queue.append(frame)

    def _issue(self, code: str, error: BaseException) -> None:
        self._failed = True
        issue = FrameIssue(code, str(error) or type(error).__name__)
        if issue not in self._issues and len(self._issues) < 64:
            self._issues.append(issue)

    def _discard_queued(self) -> None:
        """Release every unconsumed job, without touching an active consumer."""
        while self._queue:
            frame = self._queue.popleft()
            try:
                if frame.active:
                    frame.release()
            except Exception as error:  # noqa: BLE001 - continue other lease cleanup
                self._issue("writer_cleanup", error)
            else:
                self._finished.append((frame, None))

    def _progress(self) -> WriterProgress:
        records = tuple(record for _, record in self._finished if record is not None)
        for frame, _ in self._finished:
            del self._accepted[id(frame)]
        self._finished.clear()
        return WriterProgress(records, tuple(self._issues), self._encoded_bytes)

    def _finish(self, frame: OwnedFrame, record: FrameRecord | None) -> None:
        """Snapshot storage accounting under the acknowledgment lock."""
        if record is not None and self._encoded_bytes is not None:
            self._encoded_bytes = self.writer.encoded_bytes
        self._finished.append((frame, record))

    def _write(self, frame: OwnedFrame) -> FrameRecord | None:
        try:
            return self.writer.write_frame(frame)
        except BaseException as error:  # noqa: BLE001 - retain worker failure evidence
            with self._lock:
                self._issue("writer_failure", error)
                # IndexedFrameWriter normally releases through consume(). Retain
                # failures from adapters while attempting safe unconsumed cleanup.
                try:
                    if frame.active:
                        frame.release()
                except Exception as cleanup:  # noqa: BLE001 - preserve owned resources
                    self._issue("writer_cleanup", cleanup)
                self._discard_queued()
            return None

    def checkpoint(
        self, report: FrameReconciliation, *, outstanding_leases: int
    ) -> FrameCheckpoint:
        """Checkpoint only after every accepted frame has been acknowledged."""
        with self._lock:
            if self._closing or self._sink_closed:
                raise FrameIntegrityError("Cannot checkpoint a closed sweep writer")
            if self._accepted or self._active is not None:
                raise FrameIntegrityError(
                    "Drain writer acknowledgments before checkpoint"
                )
            issues = tuple(dict.fromkeys((*report.issues, *self._issues)))
            checked = replace(report, issues=issues)
            self._sealed = True
            try:
                token = self.writer.checkpoint(
                    checked, outstanding_leases=outstanding_leases
                )
            except Exception as error:
                self._issue("writer_checkpoint", error)
                raise
            return replace(token, successful=False) if self._failed else token

    @staticmethod
    def _timeout(timeout_s: float) -> float:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, Real)
            or not math.isfinite(timeout_s)
            or timeout_s < 0
        ):
            raise ValueError("Writer close timeout must be finite and nonnegative")
        return float(timeout_s)

    def _close_sink(self) -> None:
        try:
            self.writer.close()
        except Exception as error:  # noqa: BLE001 - report close failures to the owner
            with self._lock:
                self._issue("writer_close", error)
        else:
            with self._lock:
                self._sink_closed = True


class ThreadedSweepWriter(_WriterState):
    """Run local storage on a dedicated worker with bounded submissions and ACKs.

    Parameters
    ----------
    writer : IndexedFrameWriter
        Exclusive sink for one attempt. Do not use it outside this port.
    capacity : int
        Bound on accepted, unacknowledged frames, including the active write.

    Notes
    -----
    submit() never waits for queue space and transfers ownership only on success.
    The caller must release a rejected frame. poll() never performs file I/O.
    A failed bounded close leaves an active write's lease and store intact; the
    worker closes its sink after that write exits. Never reuse those resources
    until a later close confirms termination.
    """

    def __init__(self, writer: IndexedFrameWriter, capacity: int) -> None:
        super().__init__(writer, capacity)
        self._wake = threading.Condition(self._lock)
        self._worker = threading.Thread(
            target=self._run, name="navigate-sweep-writer", daemon=True
        )
        self._worker.start()

    def submit(self, frame: OwnedFrame) -> None:
        """Accept one active lease without blocking for capacity or storage."""
        with self._wake:
            self._accept(frame)
            self._wake.notify()

    def poll(self) -> WriterProgress:
        """Drain bounded acknowledgments and repeat any sticky worker issues."""
        with self._lock:
            return self._progress()

    def _run(self) -> None:
        try:
            while True:
                with self._wake:
                    while not self._queue and not self._closing:
                        self._wake.wait()
                    if self._closing:
                        break
                    frame = self._queue.popleft()
                    self._active = frame
                record = self._write(frame)
                with self._lock:
                    self._active = None
                    self._finish(frame, record)
        finally:
            self._close_sink()

    def close(self, timeout_s: float) -> bool:
        """Cancel waiting jobs and wait boundedly; never release the active write."""
        timeout = self._timeout(timeout_s)
        with self._wake:
            self._closing = True
            self._discard_queued()
            self._wake.notify()
            if not self._worker.is_alive() and not self._sink_closed:
                # A prior close error may be retried, but never run storage I/O
                # on the coordinator thread or exceed its bounded join policy.
                self._worker = threading.Thread(
                    target=self._close_sink,
                    name="navigate-sweep-writer-close",
                    daemon=True,
                )
                self._worker.start()
        self._worker.join(timeout)
        if self._worker.is_alive():
            return False
        return self._sink_closed


class ScheduledSweepWriter(_WriterState):
    """Model serialized write latency on a virtual clock, only for simulation.

    Parameters
    ----------
    writer : IndexedFrameWriter
        Real local sink, preserving testable identities and pixels on reopen.
    capacity : int
        Bound on accepted frames and unpolled acknowledgments.
    clock : object
        Virtual clock exposing an integer now_ns property.
    latency_ns : int, optional
        Simulated serial storage duration per frame.

    Notes
    -----
    poll() writes due jobs synchronously. Filesystem wall time is not simulated
    hardware timing. Physical acquisition must use ThreadedSweepWriter instead.
    """

    def __init__(
        self,
        writer: IndexedFrameWriter,
        capacity: int,
        clock: _Clock,
        latency_ns: int = 0,
    ) -> None:
        if (
            isinstance(latency_ns, bool)
            or not isinstance(latency_ns, Integral)
            or latency_ns < 0
        ):
            raise ValueError("Simulated writer latency must be a nonnegative integer")
        super().__init__(writer, capacity)
        self.clock = clock
        self.latency_ns = int(latency_ns)
        self._deadlines: deque[int] = deque()
        self._last_deadline = self._now()

    def _now(self) -> int:
        value = self.clock.now_ns
        if isinstance(value, bool) or not isinstance(value, Integral) or value < 0:
            raise ValueError(
                "Virtual writer clock must expose nonnegative integer nanoseconds"
            )
        return int(value)

    def submit(self, frame: OwnedFrame) -> None:
        """Reserve a serialized virtual completion time and transfer the lease."""
        with self._lock:
            now = self._now()
            self._accept(frame)
            self._last_deadline = max(now, self._last_deadline) + self.latency_ns
            self._deadlines.append(self._last_deadline)

    def poll(self) -> WriterProgress:
        """Perform at most capacity due writes and drain their acknowledgments."""
        with self._lock:
            now = self._now()
            while self._queue and self._deadlines[0] <= now:
                self._deadlines.popleft()
                frame = self._queue.popleft()
                self._active = frame
                record = self._write(frame)
                self._active = None
                self._finish(frame, record)
                if self._failed:
                    self._deadlines.clear()
                    break
            return self._progress()

    def close(self, timeout_s: float) -> bool:
        """Cancel future virtual jobs, releasing their leases before closing."""
        self._timeout(timeout_s)
        with self._lock:
            self._closing = True
            self._discard_queued()
            self._deadlines.clear()
            self._close_sink()
            return self._sink_closed
