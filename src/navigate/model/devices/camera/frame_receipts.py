# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Camera-local receipt tracking; this module does not schedule acquisitions."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from numbers import Integral

from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameIssue,
    FrameReceipt,
    FrameStream,
    FrameTimestamp,
)


@dataclass(frozen=True)
class FrameReceiptCapabilities:
    """Observed adapter support, independent of physical trigger acceptance."""

    supported: bool = False
    stable_copy: bool = False
    sequence_source: str | None = None
    timestamp_source: str | None = None
    reason: str = "This camera adapter has no frame-receipt interface."


class CameraReceiptState:
    """Serialize one capture's lifecycle and retain explicit frame identities.

    The adapter must hold ``lock`` across producer writes, observations, and
    stable copies. This lock does not protect memory written by camera DMA.
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.armed: FrameStream | None = None
        self.stream: FrameStream | None = None
        self.used_streams: set[FrameStream] = set()
        self.enabled = False
        self.running = False
        self.capacity = 0
        self.count = 0
        self.observed_count = 0
        self.latest_total = 0
        self.origin: int | None = None
        self.issue: FrameIssue | None = None
        self.blocked_reason: str | None = None
        self.legacy_cleanup_unconfirmed = False

    def arm(self, stream: FrameStream) -> None:
        """Bind the next capture before any images can arrive."""
        if self.running or self.blocked_reason or self.legacy_cleanup_unconfirmed:
            raise RuntimeError(
                "Stop the current camera capture before arming receipts."
            )
        if not isinstance(stream, FrameStream):
            raise TypeError("Receipt acquisition requires a FrameStream.")
        if stream in self.used_streams:
            raise ValueError("A frame stream cannot be reused for another capture.")
        self.armed = stream
        self.enabled = True

    def disarm(self) -> None:
        """Explicitly return a stopped camera to the legacy slot interface."""
        if self.running or self.blocked_reason:
            raise RuntimeError(
                "Stop the current camera capture before disarming receipts."
            )
        self.enabled = False
        self.armed = None
        self.stream = None

    def check_start(self, capacity: int | None) -> None:
        """Reject ambiguous receipt restarts before the adapter mutates hardware."""
        if (self.running and self.enabled) or self.blocked_reason:
            raise RuntimeError("Camera capture is already active or cleanup failed.")
        if self.enabled and self.armed is None:
            raise RuntimeError(
                "Arm a new frame stream before restarting receipt capture."
            )
        # Existing synthetic microscope preparation may precede buffer creation.
        # Receipt capture always requires a concrete ring before it can start.
        if capacity is None and not self.enabled:
            return
        if (
            isinstance(capacity, bool)
            or not isinstance(capacity, Integral)
            or capacity < 1
        ):
            raise ValueError("Camera ring capacity must be a positive integer.")

    def started(self, capacity: int | None) -> None:
        """Commit the stream only after a successful capture start."""
        if capacity is None and self.enabled:
            raise ValueError("Receipt capture requires a concrete ring capacity.")
        self.capacity = 0 if capacity is None else int(capacity)
        self.count = self.observed_count = 0
        self.latest_total = 0
        self.origin = None
        self.issue = None
        self.running = True
        self.stream, self.armed = self.armed, None
        if self.stream is not None:
            self.used_streams.add(self.stream)

    def require_stream(self) -> FrameStream:
        """Return this capture's stream, rejecting unarmed/legacy use."""
        if not self.enabled or self.stream is None:
            raise RuntimeError("Frame receipts were not armed before capture started.")
        return self.stream

    def fail(self, code: str, detail: str) -> FrameBatch:
        """Latch an error so subsequent polls cannot hide an invalid capture."""
        self.issue = self.issue or FrameIssue(code, detail)
        return FrameBatch(
            issues=(self.issue,), camera_count=self.observed_count, status="error"
        )

    def observe(
        self,
        total: int,
        newest: int,
        *,
        source: str,
        status: str = "ready",
        max_frames: int | None = None,
    ) -> FrameBatch:
        """Convert a completed-frame counter into ordered, non-renumbered receipts.

        Counter regression, including an undocumented hardware rollover, fails
        explicitly. The adapter supplies actual counter width/provenance rather
        than assuming that transferred frames equal accepted trigger pulses.
        """
        stream = self.require_stream()
        if max_frames is not None and (
            isinstance(max_frames, bool)
            or not isinstance(max_frames, int)
            or max_frames < 1
        ):
            raise ValueError("Receipt batch limit must be a positive integer.")
        if self.issue is not None:
            return self.fail(self.issue.code, self.issue.detail)
        if total < max(self.observed_count, self.latest_total) or total < 0:
            return self.fail(
                "counter_regression", "Capture counter reset or unsupported rollover."
            )
        self.latest_total = total
        if total == 0:
            if newest not in (-1, 0):
                return self.fail(
                    "invalid_buffer_index", "Empty capture has an invalid newest slot."
                )
            return FrameBatch(camera_count=0, status=status)
        if not 0 <= newest < self.capacity:
            return self.fail(
                "invalid_buffer_index", "Newest frame is outside the attached ring."
            )
        origin = (newest - total + 1) % self.capacity
        if self.origin is not None and origin != self.origin:
            return self.fail(
                "buffer_order_changed",
                "Counter and newest slot disagree with the capture's ring order.",
            )
        self.origin = origin
        first = max(self.observed_count, total - self.capacity)
        stop = total if max_frames is None else min(total, first + max_frames)
        lost = first - self.observed_count
        issues = ()
        if lost:
            issues = (
                FrameIssue(
                    "buffer_overrun",
                    "Unread frames were overwritten in the camera ring.",
                    count=lost,
                    first_sequence=self.observed_count,
                ),
            )
        timestamp = FrameTimestamp(
            time.monotonic_ns(), "host_monotonic", "receipt_poll"
        )
        receipts = tuple(
            FrameReceipt(
                stream=stream,
                camera_sequence=sequence,
                buffer_slot=(origin + sequence) % self.capacity,
                buffer_generation=sequence // self.capacity,
                timestamp=timestamp,
                sequence_source=source,
            )
            for sequence in range(first, stop)
        )
        self.observed_count = stop
        return FrameBatch(
            receipts=receipts, issues=issues, camera_count=total, status=status
        )

    def validate_copy(self, receipt: FrameReceipt) -> None:
        """Reject receipts from a different capture or an overwritten generation."""
        stream = self.require_stream()
        if self.issue is not None:
            raise RuntimeError("Camera receipt capture has failed.")
        if not isinstance(receipt, FrameReceipt) or receipt.stream != stream:
            raise ValueError("Frame receipt belongs to a different camera capture.")
        sequence = receipt.camera_sequence
        if not max(0, self.count - self.capacity) <= sequence < self.count:
            raise RuntimeError("Frame receipt has been overwritten or is not captured.")
        if (
            receipt.buffer_slot != sequence % self.capacity
            or receipt.buffer_generation != sequence // self.capacity
        ):
            raise ValueError("Frame receipt has inconsistent buffer identity.")
