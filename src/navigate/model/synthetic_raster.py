# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Deterministic native-raster event emulator, separate from physical acquisition.

One virtual motion launch covers every line. Independent line-edge events,
per-camera readiness/readout and writer acknowledgements exercise the native
input contract, including delayed readout across line boundaries. This is a
bounded control/identity simulation; it neither writes image pixels nor enables
the configuration-only ASI native session.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import partial
from typing import Any

from navigate.model.devices.APIs.asi.native_raster import NativeRasterProgram, _integer
from navigate.model.raster_monitor import (
    NativeRasterLineLedger,
    RasterFrameAddress,
    RasterIntegrityError,
    RasterMonitorResult,
)
from navigate.model.synthetic_sweep import VirtualClock


@dataclass(frozen=True)
class SyntheticRasterFault:
    """Inject one independently identifiable line/camera event failure."""

    kind: str
    line_index: int
    frame_ordinal: int = 0
    camera_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in (
            "missing_line",
            "duplicate_line",
            "wrong_line",
            "missing_end",
            "drop_frame",
            "duplicate_frame",
            "wrong_camera_line",
            "cross_line_launch",
        ):
            raise ValueError("Unknown synthetic native-raster fault")
        for name in ("line_index", "frame_ordinal"):
            object.__setattr__(self, name, _integer(getattr(self, name), name))
        if self.camera_id is not None and (
            not isinstance(self.camera_id, str) or not self.camera_id.strip()
        ):
            raise ValueError("Fault camera identity must be nonempty")
        if self.kind in (
            "missing_line",
            "duplicate_line",
            "wrong_line",
            "missing_end",
            "cross_line_launch",
        ) and (self.camera_id is not None or self.frame_ordinal != 0):
            raise ValueError("Line-level faults must not specify a camera or frame")


@dataclass(frozen=True)
class SyntheticRasterResult:
    """Virtual run result; retained addresses are a bounded diagnostic sample."""

    reconciliation: RasterMonitorResult
    motion_starts: int
    elapsed_ns: int
    addresses: tuple[RasterFrameAddress, ...]
    addresses_truncated: bool

    def to_dict(self) -> dict[str, Any]:
        """Return explicit simulation-only evidence suitable for tests or previews."""
        return {"schema_version": 1, "simulation": True, **asdict(self)}


def simulate_native_raster(
    program: NativeRasterProgram,
    camera_ids: tuple[str, ...],
    *,
    camera_busy_ns: int = 0,
    readout_ns: int = 0,
    writer_latency_ns: int = 0,
    buffer_capacity: int = 8,
    camera_ring_capacity: int = 8,
    turnaround_ns: int = 1_000_000,
    minimum_turnaround_ns: int = 0,
    faults: tuple[SyntheticRasterFault, ...] = (),
    max_frames: int = 1_000_000,
    max_recorded_addresses: int = 1024,
) -> SyntheticRasterResult:
    """Execute one bounded virtual raster with independent camera/write timing.

    Faults stop further motion/launch generation. Already accepted write
    acknowledgements are drained without reusing their slots; the result remains
    incomplete after any loss. No wait, device command, or filesystem IO occurs.
    """
    camera_busy_ns = _integer(camera_busy_ns, "Camera busy time")
    readout_ns = _integer(readout_ns, "Camera readout latency")
    writer_latency_ns = _integer(writer_latency_ns, "Writer latency")
    turnaround_ns = _integer(turnaround_ns, "Turnaround")
    camera_ring_capacity = _integer(camera_ring_capacity, "Camera ring capacity", 1)
    max_recorded_addresses = _integer(
        max_recorded_addresses, "Diagnostic address budget"
    )
    max_frames = _integer(max_frames, "Simulation frame budget", 1)
    ledger = NativeRasterLineLedger(
        program,
        camera_ids,
        buffer_capacity=buffer_capacity,
        minimum_turnaround_ns=minimum_turnaround_ns,
    )
    cameras = ledger.camera_ids
    if (
        len(program.slow_positions_mm) * program.frames_per_line * len(cameras)
        > max_frames
    ):
        raise ValueError("Native simulation exceeds its frame budget")
    faults = tuple(faults)
    if any(not isinstance(fault, SyntheticRasterFault) for fault in faults):
        raise TypeError("Invalid synthetic raster fault")
    if any(
        fault.line_index >= len(program.slow_positions_mm)
        or fault.frame_ordinal >= program.frames_per_line
        or fault.camera_id is not None
        and fault.camera_id not in cameras
        for fault in faults
    ):
        raise ValueError("Fault address is outside the native program")

    def has(kind: str, line: int, ordinal: int = 0, camera: str | None = None) -> bool:
        return any(
            fault.kind == kind
            and fault.line_index == line
            and fault.frame_ordinal == ordinal
            and (fault.camera_id is None or fault.camera_id == camera)
            for fault in faults
        )

    clock = VirtualClock()
    ready = {camera: 0 for camera in cameras}
    inflight = {camera: 0 for camera in cameras}
    addresses: list[RasterFrameAddress] = []
    received = 0
    edges = 0
    stopped = False

    def complete_frame(line: int, camera: str, ordinal: int) -> None:
        nonlocal received
        inflight[camera] -= 1
        if has("drop_frame", line, ordinal, camera):
            return
        observed_line = (
            line + 1 if has("wrong_camera_line", line, ordinal, camera) else line
        )
        address = ledger.receive(observed_line, camera, ordinal, clock.now_ns)
        received += 1
        if len(addresses) < max_recorded_addresses:
            addresses.append(address)
        clock.schedule_at(
            clock.now_ns + writer_latency_ns,
            lambda: ledger.acknowledge(address, clock.now_ns),
        )
        if has("duplicate_frame", line, ordinal, camera):
            ledger.receive(observed_line, camera, ordinal, clock.now_ns)

    try:
        for line in range(len(program.slow_positions_mm)):
            start = clock.now_ns
            sequence = line + 1 if has("wrong_line", line) else line
            if not has("missing_line", line):
                edges += 1
                ledger.begin_line(sequence, start)
            if has("duplicate_line", line):
                edges += 1
                ledger.begin_line(sequence, start)
            for ordinal in range(program.frames_per_line):
                clock.advance_to(start + ordinal * program.period_ns)
                ledger.position_event(line, ordinal, clock.now_ns)
                ledger.launch(line, ordinal, clock.now_ns)
                for camera in cameras:
                    if clock.now_ns < ready[camera]:
                        ledger.fail("Native camera rejected a launch while busy")
                    if inflight[camera] >= camera_ring_capacity:
                        ledger.fail("Native camera ring exceeded its bounded capacity")
                    ready[camera] = clock.now_ns + camera_busy_ns
                    inflight[camera] += 1
                    clock.schedule_at(
                        clock.now_ns + readout_ns,
                        partial(complete_frame, line, camera, ordinal),
                    )
            clock.advance_to(start + program.frames_per_line * program.period_ns)
            if not has("missing_end", line):
                ledger.end_line(line, clock.now_ns)
            if has("cross_line_launch", line):
                ledger.launch(line, program.frames_per_line, clock.now_ns)
            if line + 1 < len(program.slow_positions_mm):
                clock.advance_to(clock.now_ns + turnaround_ns)
        while clock.run_next():
            pass
    except RasterIntegrityError:
        stopped = True
        # Launches are inhibited; delayed callbacks can only drain or add faults.
        while clock.next_event_ns is not None:
            try:
                clock.run_next()
            except RasterIntegrityError:
                continue
    result = ledger.finish(
        observed_line_edges=edges,
        motion_done=not stopped,
        drained=not any(inflight.values()),
    )
    return SyntheticRasterResult(
        result, 1, clock.now_ns, tuple(addresses), received > len(addresses)
    )
