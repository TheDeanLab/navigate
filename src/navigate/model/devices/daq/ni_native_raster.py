# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Hardware-latched native row boundaries for the installed scope-only profile.

PXIe-6363 P0.0 change detection exports both SYNC edges on PXI_Trig0.
Four extra PXIe-6612 counters latch encoder, trigger, exposure and 100 kHz
clock counts on that shared hardware event. Serial polling is not a row clock.
The input must be wired and electrically qualified before native motion.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
from math import isclose
from typing import Any

from navigate.model.devices.daq.encoder_program import (
    EncoderProgram,
    canonical_resource,
)
from navigate.model.devices.daq.ni_encoder import (
    NIEncoderError,
    NIEncoderExecutor,
    NIEncoderStatus,
    _edge_count,
)


class NativeLineBoundaries:
    """Validate SYNC row epochs and exact counts after trailing feedback drains."""

    def __init__(self, rows: int, frames_per_row: int) -> None:
        if type(rows) is not int or not 2 <= rows <= 8:
            raise ValueError("Native raster supports two to eight rows per batch")
        if type(frames_per_row) is not int or not 2 <= frames_per_row <= 600:
            raise ValueError("Invalid native row length")
        self.rows, self.frames_per_row = rows, frames_per_row
        self.events: list[dict[str, Any]] = []
        self.samples: list[dict[str, Any]] = []
        self.completed: list[tuple[int, int, int]] = []
        self.active = False
        self.baseline = (0, 0, 0)
        self.last_tick: int | None = None

    def observe(self, high: bool, counts: tuple[int, int, int], tick: int) -> None:
        """Accept one shared sample-clock event, rejecting any identity ambiguity."""
        if type(high) is not bool or len(counts) != 3:
            raise NIEncoderError("Invalid sampled native line event")
        counts = tuple(_edge_count(v, "latched boundary") for v in counts)
        tick = _edge_count(tick, "native timestamp")
        sample = {
            "high": high,
            "counts": counts,
            "tick_100khz": tick,
            "row": len(self.events) // 2,
        }
        if len(self.samples) < self.rows * 2 + 1:
            self.samples.append(sample)
        if self.last_tick is not None and tick <= self.last_tick:
            raise NIEncoderError("Native boundary clock regressed or wrapped")
        if high == self.active or len(self.events) >= self.rows * 2:
            raise NIEncoderError("Missing, duplicate, or extra native row boundary")
        if high:
            # ENC_INT_2 SYNC is a row marker, not a camera-completion gate.
            # At a subsequent start, every previous row's feedback must have
            # drained to exactly its budget. Never infer this from camera IDs.
            expected = (len(self.events) // 2 * self.frames_per_row,) * 3
            if counts != expected:
                raise NIEncoderError("Native row-start count mismatch")
            if self.events:
                self.completed.append((self.frames_per_row,) * 3)
            self.baseline = counts
        else:
            delta = tuple(v - b for v, b in zip(counts, self.baseline))
            position, launch, exposure = delta
            # The filtered encoder can latch one edge behind SYNC, and its
            # delayed trigger/exposure may lag a further edge. Exact totals
            # remain mandatory at the next start (or stopped final finish).
            if not (
                self.frames_per_row - 1 <= position <= self.frames_per_row
                and max(0, position - 1) <= launch <= position
                and max(0, launch - 1) <= exposure <= launch
            ):
                raise NIEncoderError(f"Native row boundary count mismatch: {delta}")
        self.events.append(sample)
        self.active, self.last_tick = high, tick

    def finish(self, totals: tuple[int, int, int]) -> None:
        """Require every marker and exact stopped totals, including trailing feedback."""
        expected = (self.rows * self.frames_per_row,) * 3
        if self.active or len(self.events) != self.rows * 2 or totals != expected:
            raise NIEncoderError("Native rows or final counts are incomplete")
        if len(self.completed) == self.rows - 1:
            self.completed.append((self.frames_per_row,) * 3)
        if len(self.completed) != self.rows:
            raise NIEncoderError("Native row accounting is incomplete")


@dataclass(frozen=True)
class NativeEncoderProgram(EncoderProgram):
    """Include the row receiver's devices and backplane routes in NI ownership."""

    @property
    def resources(self) -> tuple[str, ...]:
        return tuple(
            canonical_resource(r)
            for r in (
                *super().resources,
                "PXI1Slot2/port0/line0",
                "PXI1Slot2/PXI_Trig0",
                "PXI1Slot3/PXI_Trig0",
                *(f"PXI1Slot3/ctr{i}" for i in range(3, 7)),
            )
        )

    def to_dict(self) -> dict[str, Any]:
        result = super().to_dict()
        result["native_line_receiver"] = {
            "sync_input": "PXI1Slot2/port0/line0",
            "sample_clock": "PXI_Trig0",
            "timestamp_hz": 100000,
            "latched_roles": ["position", "frame_launch", "camera_exposure"],
        }
        return result

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> NativeEncoderProgram:
        fields = dict(value)
        receiver = fields.pop("native_line_receiver", None)
        result = super().from_dict(fields)
        if (
            receiver is not None
            and receiver != result.to_dict()["native_line_receiver"]
        ):
            raise ValueError("Unsupported native line receiver routing")
        return result


class NINativeRasterExecutor(NIEncoderExecutor):
    """Reuse finite waveform cleanup and add independently clocked row capture."""

    _LATCH = ("row_position", "row_launch", "row_exposure", "row_time")

    def __init__(self, program: NativeEncoderProgram, **kwargs: Any) -> None:
        if not isinstance(program, NativeEncoderProgram):
            raise TypeError("Native receiver resources must be explicitly reserved")
        super().__init__(program, **kwargs)
        self.boundaries: NativeLineBoundaries | None = None

    def configure_rows(self, rows: int, frames_per_row: int) -> None:
        """Freeze line accounting before creating tasks."""
        self._require("new")
        if rows * frames_per_row != self.program.expected_frames:
            raise NIEncoderError("Native row counts disagree with waveform budget")
        self.boundaries = NativeLineBoundaries(rows, frames_per_row)

    def _input_task_roles(self) -> tuple[str, ...]:
        return (*super()._input_task_roles(), *self._LATCH, "row_edges")

    def _discover(self) -> None:
        super()._discover()
        device = self._system.devices["PXI1Slot2"]
        self._record_device("PXI1Slot2", device)
        if device.is_simulated or device.product_type != "PXIe-6363":
            raise NIEncoderError("Native row input requires the physical PXIe-6363")
        if not self._has("PXI1Slot2/port0/line0", device.di_lines.channel_names):
            raise NIEncoderError("Native row SYNC input is unavailable")
        expected = (
            ("position", "PXI1Slot3/PFI39"),
            ("frame_launch", "PXI1Slot3/PFI35"),
            ("camera_exposure", "PXI1Slot3/PFI31"),
        )
        actual = tuple((c.role, c.terminal.lstrip("/")) for c in self.program.counters)
        if actual != expected:
            raise NIEncoderError(
                "Native receiver requires the installed counter wiring"
            )

    def _configure_counter_tasks(self) -> None:
        if self.boundaries is None:
            raise NIEncoderError("Configure native row counts before preparation")
        super()._configure_counter_tasks()
        constants = self.driver.constants
        # A low initial SYNC is mandatory; no output or motion is started here.
        level = self._new_task("row_edges")
        level.di_channels.add_di_chan("PXI1Slot2/port0/line0")
        try:
            initial = level.read(timeout=0.1)
            if initial is not False:
                raise NIEncoderError("Row SYNC must be low before arming")
        finally:
            if not self._close_task("row_edges"):
                raise NIEncoderError("Unconfirmed initial SYNC read cleanup")
        edges = self._new_task("row_edges")
        edges.di_channels.add_di_chan("PXI1Slot2/port0/line0")
        edges.timing.cfg_change_detection_timing(
            rising_edge_chan="PXI1Slot2/port0/line0",
            falling_edge_chan="PXI1Slot2/port0/line0",
            sample_mode=constants.AcquisitionType.CONTINUOUS,
            samps_per_chan=128,
        )
        edges.export_signals.export_signal(
            constants.Signal.CHANGE_DETECTION_EVENT, "/PXI1Slot2/PXI_Trig0"
        )
        sources = [v.terminal for v in self.program.counters]
        sources.append("/PXI1Slot3/100kHzTimebase")
        for index, (role, source) in enumerate(zip(self._LATCH, sources), 3):
            task = self._new_task(role)
            channel = task.ci_channels.add_ci_count_edges_chan(
                f"PXI1Slot3/ctr{index}",
                initial_count=0,
                edge=constants.Edge.RISING,
                count_direction=constants.CountDirection.COUNT_UP,
            )
            channel.ci_count_edges_term = source
            if role != "row_time":
                channel.ci_count_edges_dig_fltr_min_pulse_width = (
                    self.program.input_filter_ns / 1e9
                )
                channel.ci_count_edges_dig_fltr_enable = True
            task.timing.cfg_samp_clk_timing(
                1000,
                source="/PXI1Slot3/PXI_Trig0",
                sample_mode=constants.AcquisitionType.CONTINUOUS,
                samps_per_chan=128,
            )

    def _verify_readbacks(self) -> None:
        super()._verify_readbacks()
        edges = self._tasks["row_edges"]
        timing = edges.timing
        if (
            not self._has(
                timing.change_detect_di_rising_edge_physical_chans.name,
                ["PXI1Slot2/port0/line0"],
            )
            or not self._has(
                timing.change_detect_di_falling_edge_physical_chans.name,
                ["PXI1Slot2/port0/line0"],
            )
            or not self._has(
                edges.export_signals.change_detect_event_output_term,
                ["/PXI1Slot2/PXI_Trig0"],
            )
        ):
            raise NIEncoderError("Native SYNC event routing readback mismatch")
        sources = [v.terminal for v in self.program.counters] + [
            "/PXI1Slot3/100kHzTimebase"
        ]
        for role, source in zip(self._LATCH, sources):
            task = self._tasks[role]
            channel = task.ci_channels.all
            if (
                not self._has(channel.ci_count_edges_term, [source])
                or not self._has(task.timing.samp_clk_src, ["/PXI1Slot3/PXI_Trig0"])
                or task.timing.samp_clk_active_edge != self.driver.constants.Edge.RISING
            ):
                raise NIEncoderError(
                    "Native boundary counter routing readback mismatch"
                )
            if role != "row_time" and (
                channel.ci_count_edges_dig_fltr_enable is not True
                or not isclose(
                    channel.ci_count_edges_dig_fltr_min_pulse_width,
                    self.program.input_filter_ns / 1e9,
                    rel_tol=1e-9,
                    abs_tol=1e-12,
                )
            ):
                raise NIEncoderError("Native boundary counter filter readback mismatch")

    def poll(self) -> NIEncoderStatus:
        with self._lock:
            if self._armed and not self._released and "row_edges" in self._tasks:
                try:
                    roles = (*self._LATCH, "row_edges")
                    count = min(
                        self._tasks[r].in_stream.avail_samp_per_chan for r in roles
                    )
                    if count > 64:
                        raise NIEncoderError(
                            "Native boundary receiver exceeded its budget"
                        )
                    if count:
                        data = [
                            self._tasks[r].read(
                                number_of_samples_per_channel=count, timeout=0.01
                            )
                            for r in roles
                        ]
                        assert self.boundaries is not None
                        for values in zip(*data):
                            self.boundaries.observe(
                                values[4], tuple(values[:3]), values[3]
                            )
                except Exception as exc:
                    self._error("native boundaries", exc)
            status = super().poll()
            if (
                self._armed
                and not self._released
                and self.boundaries is not None
                and not self.boundaries.active
                and not status.errors
                and status.position_events is not None
                and status.position_events
                > (
                    self.boundaries.baseline[0]
                    + (self.boundaries.frames_per_row if self.boundaries.events else 0)
                    + 1
                )
            ):
                # Allow one edge of inter-task read skew while draining the
                # pending last pulse. Rising-boundary and final counts are exact.
                self._error("native boundaries", "Encoder activity without a row gate")
                return self._snapshot()
            return status

    def finish(self) -> NIEncoderStatus:
        with self._lock:
            if self._released:
                return self._snapshot()
            self.poll()
            try:
                assert self.boundaries is not None
                self.boundaries.finish(
                    tuple(self._counts.get(v.role, 0) for v in self.program.counters)
                )
                if any(
                    self._tasks[r].in_stream.avail_samp_per_chan
                    for r in (*self._LATCH, "row_edges")
                ):
                    raise NIEncoderError("Unmatched native boundary samples remain")
            except Exception as exc:
                self._error("native completion", exc)
            return super().finish()
