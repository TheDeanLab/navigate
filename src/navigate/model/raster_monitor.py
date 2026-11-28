# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Independent native-line identity and bounded per-camera receipt accounting.

This is an input contract for a future physical line-event adapter. Counts and
line IDs must come from independent captured events; elapsed host time and
serial SCAN state are not substitutes. A successful simulation is not electrical
qualification and cannot enable the staged native ASI start method.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from navigate.model.devices.APIs.asi.native_raster import (
    NativeRasterProgram,
    _integer,
    _number,
)


class RasterIntegrityError(RuntimeError):
    """Line identity, gating, camera receipts or buffer ownership was lost."""


@dataclass(frozen=True)
class RasterFrameAddress:
    """Verified explicit destination within the original independently saved sweep."""

    line_index: int
    camera_id: str
    sweep_id: str
    frame_ordinal: int
    fast_mm: float
    slow_mm: float

    def __post_init__(self) -> None:
        for name in ("line_index", "frame_ordinal"):
            object.__setattr__(self, name, _integer(getattr(self, name), name))
        for name in ("fast_mm", "slow_mm"):
            object.__setattr__(self, name, _number(getattr(self, name), name))
        for name in ("camera_id", "sweep_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be nonempty text")


@dataclass(frozen=True)
class RasterMonitorResult:
    """Final line/camera count reconciliation, with bounded failure diagnostics."""

    complete: bool
    observed_lines: int
    planned_lines: int
    received_frames: int
    written_frames: int
    pending_frames: int
    max_pending_frames: int
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return detached diagnostics without claiming measured image geometry."""
        return {"schema_version": 1, **asdict(self)}


class NativeRasterLineLedger:
    """Validate independently identified lines, triggers, cameras and write ACKs.

    Parameters
    ----------
    program : NativeRasterProgram
        Frozen complete-line geometry and sweep identities.
    camera_ids : tuple of str
        Camera identity in the program's per-line view order.
    buffer_capacity : int
        Maximum received frames not yet acknowledged by the writer, shared by
        all cameras and lines. A full buffer faults; a moving stage cannot wait.
    minimum_turnaround_ns : int
        Required measured or synthetic dark interval from line end to next start.
        This input is not itself a qualification of any physical turnaround.
    """

    def __init__(
        self,
        program: NativeRasterProgram,
        camera_ids: tuple[str, ...],
        *,
        buffer_capacity: int,
        minimum_turnaround_ns: int = 0,
        max_line_camera_entries: int = 100_000,
    ) -> None:
        if not isinstance(program, NativeRasterProgram):
            raise TypeError("Expected a NativeRasterProgram")
        cameras = tuple(camera_ids)
        if (
            len(cameras) != len(program.line_sweep_ids[0])
            or any(not isinstance(value, str) or not value.strip() for value in cameras)
            or len(set(cameras)) != len(cameras)
        ):
            raise ValueError("Camera identities must uniquely match each line's views")
        self.program, self.camera_ids = program, cameras
        self.buffer_capacity = _integer(buffer_capacity, "Buffer capacity", 1)
        self.minimum_turnaround_ns = _integer(minimum_turnaround_ns, "Turnaround")
        if len(program.slow_positions_mm) * len(cameras) > _integer(
            max_line_camera_entries, "Line/camera metadata budget", 1
        ):
            raise ValueError("Native line/camera metadata exceeds its budget")
        self._next_line = 0
        self._active: int | None = None
        self._previous_end: int | None = None
        self._time_ns = 0
        self._finalized = False
        self._errors: list[str] = []
        self._positions = [0] * len(program.slow_positions_mm)
        self._launches = [0] * len(program.slow_positions_mm)
        self._received = [[0] * len(cameras) for _ in self._positions]
        self._written = [[0] * len(cameras) for _ in self._positions]
        self._pending: dict[tuple[int, int, int], RasterFrameAddress] = {}
        self._max_pending = 0

    def _fail(self, message: str) -> None:
        if message not in self._errors and len(self._errors) < 16:
            self._errors.append(message[:512])
        raise RasterIntegrityError(message)

    def fail(self, message: str) -> None:
        """Latch an independent capture/driver fault and inhibit further launches."""
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A raster fault requires an explanation")
        self._fail(message)

    def _time(self, timestamp_ns: int, *, draining: bool = False) -> None:
        stamp = _integer(timestamp_ns, "Event timestamp")
        if self._finalized:
            self._fail("Raster observation arrived after finalization")
        if self._errors and not draining:
            raise RasterIntegrityError(self._errors[0])
        if stamp < self._time_ns:
            self._fail("Raster event timestamps moved backwards")
        self._time_ns = stamp

    def begin_line(self, line_sequence: int, timestamp_ns: int) -> None:
        """Consume an absolute zero-based captured start edge, never infer it."""
        self._time(timestamp_ns)
        sequence = _integer(line_sequence, "Line sequence")
        if self._active is not None or sequence != self._next_line:
            self._fail("Duplicate, missing or reordered native start-of-line edge")
        if sequence >= len(self._positions):
            self._fail("Unexpected extra native line")
        if (
            self._previous_end is not None
            and timestamp_ns - self._previous_end < self.minimum_turnaround_ns
        ):
            self._fail("Native dark turnaround is shorter than its declared bound")
        self._active = sequence
        self._next_line += 1

    def position_event(
        self, line_sequence: int, ordinal: int, timestamp_ns: int
    ) -> None:
        """Consume a line-gated independently counted encoder event."""
        self._time(timestamp_ns)
        line = _integer(line_sequence, "Line sequence")
        ordinal = _integer(ordinal, "Encoder event ordinal")
        if line != self._active or ordinal != self._positions[line]:
            self._fail("Encoder event lies outside its line gate or has a gap")
        if ordinal >= self.program.frames_per_line:
            self._fail("Extra encoder event within native line")
        self._positions[line] += 1

    def launch(self, line_sequence: int, ordinal: int, timestamp_ns: int) -> None:
        """Consume an accepted common camera launch inside its captured line gate."""
        self._time(timestamp_ns)
        line = _integer(line_sequence, "Line sequence")
        ordinal = _integer(ordinal, "Launch ordinal")
        if line != self._active or ordinal != self._launches[line]:
            self._fail("Camera launch lies outside its line gate or has a gap")
        if ordinal >= self.program.frames_per_line:
            self._fail("Extra camera launch within native line")
        self._launches[line] += 1

    def end_line(self, line_sequence: int, timestamp_ns: int) -> None:
        """Close illumination/launch gating independently of later camera draining."""
        self._time(timestamp_ns)
        line = _integer(line_sequence, "Line sequence")
        if line != self._active:
            self._fail("Native line-end edge has no matching active line")
        if (
            self._positions[line] != self.program.frames_per_line
            or self._launches[line] != self.program.frames_per_line
        ):
            self._fail("Native encoder/launch counts disagree at the line boundary")
        self._active = None
        self._previous_end = timestamp_ns

    def receive(
        self, line_sequence: int, camera_id: str, ordinal: int, timestamp_ns: int
    ) -> RasterFrameAddress:
        """Reserve a bounded owned slot after validating explicit trigger identity."""
        self._time(timestamp_ns)
        line, ordinal = _integer(line_sequence, "Line sequence"), _integer(
            ordinal, "Frame ordinal"
        )
        if camera_id not in self.camera_ids or line >= self._next_line:
            self._fail("Camera receipt references an unknown camera or uncaptured line")
        camera = self.camera_ids.index(camera_id)
        if ordinal != self._received[line][camera] or ordinal >= self._launches[line]:
            self._fail(
                "Camera receipt is missing, duplicated or has no accepted launch"
            )
        if len(self._pending) >= self.buffer_capacity:
            self._fail("Native writer backlog exhausted the owned frame buffer")
        self._received[line][camera] += 1
        start, stop = self.program.line_endpoints_mm(line)
        position = (
            start
            if self.program.frames_per_line == 1
            else (start + ordinal * (stop - start) / (self.program.frames_per_line - 1))
        )
        address = RasterFrameAddress(
            line,
            camera_id,
            self.program.line_sweep_ids[line][camera],
            ordinal,
            position,
            self.program.slow_positions_mm[line],
        )
        self._pending[line, camera, ordinal] = address
        self._max_pending = max(self._max_pending, len(self._pending))
        return address

    def acknowledge(self, address: RasterFrameAddress, timestamp_ns: int) -> None:
        """Release only the exact owned frame after a successful writer ACK."""
        self._time(timestamp_ns, draining=True)
        if (
            not isinstance(address, RasterFrameAddress)
            or address.camera_id not in self.camera_ids
        ):
            self._fail("Writer acknowledgement has no known camera identity")
        camera = self.camera_ids.index(address.camera_id)
        key = address.line_index, camera, address.frame_ordinal
        if self._pending.get(key) != address:
            self._fail(
                "Writer acknowledgement is duplicate or belongs to another sweep"
            )
        del self._pending[key]
        self._written[address.line_index][camera] += 1

    def finish(
        self, *, observed_line_edges: int, motion_done: bool, drained: bool
    ) -> RasterMonitorResult:
        """Reconcile after stopped motion and an independently confirmed final drain."""
        observed = _integer(observed_line_edges, "Observed line edges")
        if type(motion_done) is not bool or type(drained) is not bool:
            raise TypeError("Motion and drain observations must be boolean")
        complete = (
            not self._errors
            and not self._finalized
            and motion_done
            and drained
            and observed == self._next_line == len(self._positions)
            and self._active is None
            and not self._pending
            and all(
                value == self.program.frames_per_line
                for row in self._received
                for value in row
            )
            and all(
                value == self.program.frames_per_line
                for row in self._written
                for value in row
            )
        )
        if not complete and not self._errors:
            self._errors.append(
                "Native line/camera completion or final drain is incomplete"
            )
        self._finalized = True
        return RasterMonitorResult(
            complete,
            self._next_line,
            len(self._positions),
            sum(map(sum, self._received)),
            sum(map(sum, self._written)),
            len(self._pending),
            self._max_pending,
            tuple(self._errors),
        )
